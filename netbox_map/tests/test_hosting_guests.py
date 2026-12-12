"""Guests (VMs / LXCs) with no application deployed: all_guests=1 and the impact endpoint."""
from dcim.models import Device, Site
from django.db.models import Q
from django.test import TestCase
from django.urls import reverse
from users.models import User
from virtualization.models import VirtualMachine

from netbox_map import hosting
from netbox_map.models import Application, ApplicationDeployment

from .test_hosting import HostingTestData


class GuestTestData(HostingTestData):
    """
    HostingTestData plus VMs without any deployment:

    - guest-solo: on solo-1 (failover mode unset: pinned)
    - guest-manual: on pve-2, cluster PVE, failover mode manual
    - guest-ha: on pve-3, cluster PVE, failover mode ha
    - guest-float: floating in cluster PVE (no device)
    - guest-offline: on pve-2, manual, status offline
    - guest-far: on far-1, a host in another site that nothing else uses
    - guest-loose: no device, no cluster (never shown)
    """

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.site = cls.solo.site
        cls.far_site = Site.objects.create(name='Far Site', slug='far-site')
        cls.far = Device.objects.create(
            name='far-1', site=cls.far_site, device_type=cls.solo.device_type, role=cls.solo.role,
        )

        def vm(name, mode=None, **kwargs):
            data = {'failover_mode': mode} if mode else {}
            return VirtualMachine.objects.create(name=name, custom_field_data=data, **kwargs)

        cls.guest_solo = vm('guest-solo', device=cls.solo)
        cls.guest_manual = vm('guest-manual', 'manual', device=cls.pve[1], cluster=cls.cluster)
        cls.guest_ha = vm('guest-ha', 'ha', device=cls.pve[2], cluster=cls.cluster)
        cls.guest_float = vm('guest-float', cluster=cls.cluster)
        cls.guest_offline = vm('guest-offline', 'manual', device=cls.pve[1], cluster=cls.cluster, status='offline')
        cls.guest_far = vm('guest-far', device=cls.far)
        cls.guest_loose = vm('guest-loose')

    def nid(self, obj):
        prefix = 'vm' if isinstance(obj, VirtualMachine) else 'device' if isinstance(obj, Device) else 'app'
        return f'{prefix}-{obj.pk}'


class BuildGraphWithGuestsTest(GuestTestData, TestCase):

    def deployments(self, *apps):
        qs = ApplicationDeployment.objects.select_related('application')
        return qs.filter(application__in=apps) if apps else qs

    def test_default_has_only_deployed_vms(self):
        graph = hosting.build_hosting_graph(self.deployments())
        vm_ids = {n['id'] for n in graph['nodes'] if n['node_type'] == 'vm'}
        self.assertEqual(vm_ids, {self.nid(v) for v in (self.vm_pinned, self.vm_ha, self.vm_cloud, self.vm_loose)})
        self.assertEqual(graph, hosting.build_hosting_graph(self.deployments(), guests=None, guests_on_hosts=False))

    def test_unfiltered_scope_adds_every_placed_vm(self):
        guests, on_hosts = hosting.guest_scope(filtered=False)
        self.assertFalse(on_hosts)
        graph = hosting.build_hosting_graph(self.deployments(), guests=guests)
        by_id = {n['id']: n for n in graph['nodes']}
        for guest in (self.guest_solo, self.guest_manual, self.guest_ha, self.guest_float,
                      self.guest_offline, self.guest_far):
            self.assertIn(self.nid(guest), by_id)
        self.assertNotIn(self.nid(self.guest_loose), by_id)
        self.assertIn(self.nid(self.vm_loose), by_id)  # deployed: still there
        self.assertIn(self.nid(self.far), by_id)  # a guest brings in its host

        edges = {(e['edge_type'], e['source'], e['target']) for e in graph['edges']}
        cl = f'cluster-{self.cluster.pk}'
        self.assertIn(('runs_on', self.nid(self.guest_solo), self.nid(self.solo)), edges)
        self.assertIn(('runs_on', self.nid(self.guest_manual), self.nid(self.pve[1])), edges)
        self.assertIn(('runs_on', self.nid(self.guest_ha), self.nid(self.pve[2])), edges)
        self.assertIn(('failover_to', self.nid(self.guest_ha), cl), edges)
        self.assertNotIn(('failover_to', self.nid(self.guest_manual), cl), edges)
        self.assertIn(('runs_on', self.nid(self.guest_float), cl), edges)
        self.assertIn(('runs_on', self.nid(self.guest_far), self.nid(self.far)), edges)
        self.assertFalse(any(e['source'] == self.nid(self.guest_far) and e['edge_type'] == 'deployed_on'
                             for e in graph['edges']))

        node = by_id[self.nid(self.guest_manual)]
        self.assertEqual(
            (node['placement'], node['failover_mode'], node['failover_mode_effective'], node['host_device']),
            ('pinned', 'manual', 'manual', 'pve-2'),
        )
        self.assertEqual(by_id[self.nid(self.guest_solo)]['failover_mode_effective'], 'pinned')
        self.assertEqual(len(by_id), len(graph['nodes']))  # no duplicates

    def test_filtered_scope_keeps_guests_on_graph_hosts(self):
        # Only App Pinned (vm-pinned on solo-1): solo-1 is the only host in the graph
        guests, on_hosts = hosting.guest_scope()
        graph = hosting.build_hosting_graph(self.deployments(self.app_pinned), guests=guests, guests_on_hosts=on_hosts)
        vm_ids = {n['id'] for n in graph['nodes'] if n['node_type'] == 'vm'}
        self.assertEqual(vm_ids, {self.nid(self.vm_pinned), self.nid(self.guest_solo)})
        self.assertNotIn(self.nid(self.far), {n['id'] for n in graph['nodes']})

    def test_filtered_scope_follows_clusters_and_members(self):
        # App HA floats in PVE: the cluster and its members are in the graph
        guests, on_hosts = hosting.guest_scope()
        graph = hosting.build_hosting_graph(self.deployments(self.app_ha), guests=guests, guests_on_hosts=on_hosts)
        vm_ids = {n['id'] for n in graph['nodes'] if n['node_type'] == 'vm'}
        self.assertEqual(vm_ids, {self.nid(v) for v in (
            self.vm_ha, self.guest_manual, self.guest_ha, self.guest_float, self.guest_offline,
        )})

    def test_site_tenant_and_device_scope(self):
        guests, on_hosts = hosting.guest_scope(site_ids=[self.far_site.pk])
        graph = hosting.build_hosting_graph(self.deployments(self.app_pinned), guests=guests, guests_on_hosts=on_hosts)
        ids = {n['id'] for n in graph['nodes']}
        self.assertIn(self.nid(self.guest_far), ids)
        self.assertIn(self.nid(self.far), ids)

        guests, on_hosts = hosting.guest_scope(device_ids=[self.far.pk])
        graph = hosting.build_hosting_graph([], guests=guests, guests_on_hosts=on_hosts)
        self.assertEqual({n['id'] for n in graph['nodes']}, {self.nid(self.guest_far), self.nid(self.far)})

        from tenancy.models import Tenant
        tenant = Tenant.objects.create(name='Guest Tenant', slug='guest-tenant')
        VirtualMachine.objects.filter(pk=self.guest_far.pk).update(tenant=tenant)
        guests, on_hosts = hosting.guest_scope(tenant_id=tenant.pk)
        graph = hosting.build_hosting_graph([], guests=guests, guests_on_hosts=on_hosts)
        self.assertIn(self.nid(self.guest_far), {n['id'] for n in graph['nodes']})

    def test_query_count_is_constant_with_guests(self):
        deployments = list(self.deployments())
        hosting.build_hosting_graph(deployments)  # warm the content type cache
        unfiltered, _ = hosting.guest_scope(filtered=False)
        filtered, _ = hosting.guest_scope(site_ids=[self.far_site.pk])

        def check():
            with self.assertNumQueries(3):  # VMs (deployed + guests), devices, clusters
                hosting.build_hosting_graph(deployments, guests=unfiltered)
            with self.assertNumQueries(4):  # deployed VMs, guests on their hosts, devices, clusters
                hosting.build_hosting_graph(deployments, guests=filtered, guests_on_hosts=True)

        check()
        for i in range(5):
            VirtualMachine.objects.create(name=f'guest-extra-{i}', device=self.pve[i % 3], cluster=self.cluster)
            VirtualMachine.objects.create(name=f'guest-far-{i}', device=self.far)
        check()


class AppTopologyAllGuestsTest(GuestTestData, TestCase):

    def setUp(self):
        self.user = User.objects.create_user(username='guests-user', password='testpass')
        self.client.force_login(self.user)
        self.url = reverse('plugins:netbox_map:topology_app_data')

    def vm_ids(self, data):
        return {n['id'] for n in data['nodes'] if n['node_type'] == 'vm'}

    def test_without_all_guests_output_is_unchanged(self):
        for params in ({}, {'app_ids': f'{self.app_pinned.pk},{self.app_ha.pk}'}, {'device_ids': str(self.solo.pk)}):
            base = self.client.get(self.url, {**params, 'include_hosting': '1'})
            self.assertEqual(base.content, self.client.get(
                self.url, {**params, 'include_hosting': '1', 'all_guests': '0'},
            ).content)
            self.assertFalse(self.vm_ids(base.json()) & {self.nid(self.guest_solo), self.nid(self.guest_far)})
            # all_guests is ignored without include_hosting
            self.assertEqual(
                self.client.get(self.url, params).content,
                self.client.get(self.url, {**params, 'all_guests': '1'}).content,
            )

    def test_unfiltered(self):
        data = self.client.get(self.url, {'include_hosting': '1', 'all_guests': '1'}).json()
        vm_ids = self.vm_ids(data)
        self.assertIn(self.nid(self.guest_far), vm_ids)
        self.assertIn(self.nid(self.guest_solo), vm_ids)
        self.assertNotIn(self.nid(self.guest_loose), vm_ids)
        by_id = {n['id']: n for n in data['nodes']}
        # Real status of a guest counts like any VM, and is not an app down count
        self.assertEqual(by_id[self.nid(self.guest_offline)]['host_status'], 'down')
        self.assertEqual(data['stats']['down_count'], 0)
        self.assertEqual(data['stats']['node_count'], len(data['nodes']))

    def test_filtered_by_apps(self):
        data = self.client.get(self.url, {
            'include_hosting': '1', 'all_guests': '1', 'app_ids': str(self.app_pinned.pk),
        }).json()
        self.assertEqual(self.vm_ids(data), {self.nid(self.vm_pinned), self.nid(self.guest_solo)})

    def test_filtered_by_site(self):
        data = self.client.get(self.url, {
            'include_hosting': '1', 'all_guests': '1', 'site_id': str(self.far_site.pk),
        }).json()
        # No app in that site, but its guests and their host still show
        self.assertEqual({n['id'] for n in data['nodes']}, {self.nid(self.guest_far), self.nid(self.far)})

    def test_device_ids_without_apps(self):
        data = self.client.get(self.url, {
            'include_hosting': '1', 'all_guests': '1', 'device_ids': str(self.far.pk),
        }).json()
        self.assertEqual({n['id'] for n in data['nodes']}, {self.nid(self.guest_far), self.nid(self.far)})
        empty = self.client.get(self.url, {'include_hosting': '1', 'device_ids': str(self.far.pk)}).json()
        self.assertEqual(empty['nodes'], [])


class ImpactWithGuestsTest(GuestTestData, TestCase):

    def setUp(self):
        self.client.force_login(User.objects.create_user(username='guest-impact'))
        self.url = reverse('plugins:netbox_map:topology_impact')

    def impact(self, *nodes):
        return self.client.get(self.url, {'node': [self.nid(n) for n in nodes]}).json()

    def test_pinned_guest_without_apps_is_down(self):
        data = self.impact(self.solo)
        self.assertIn(self.nid(self.guest_solo), data['down'])
        self.assertNotIn(self.nid(self.guest_solo), data['recoverable'])
        self.assertEqual(data['reasons'][self.nid(self.guest_solo)], ['solo-1'])
        self.assertEqual(data['names'][self.nid(self.guest_solo)], 'guest-solo')
        self.assertNotIn(self.nid(self.guest_far), data['down'])

    def test_standalone_host_with_guests_only(self):
        data = self.impact(self.far)
        self.assertEqual(data['down'], [self.nid(self.guest_far), self.nid(self.far)])
        self.assertEqual(data['already_down'], [])

    def test_manual_guest_recoverable_and_offline_guest_already_down(self):
        data = self.impact(self.pve[1])
        manual, offline = self.nid(self.guest_manual), self.nid(self.guest_offline)
        self.assertIn(manual, data['down'])
        self.assertIn(manual, data['recoverable'])
        self.assertEqual(data['reasons'][manual], ['pve-2'])
        # Already offline in NetBox: reported once, apart, never recoverable
        self.assertEqual(data['already_down'], [offline])
        self.assertNotIn(offline, data['down'])
        self.assertNotIn(offline, data['recoverable'])
        self.assertNotIn(offline, data['degraded'])
        self.assertEqual(data['reasons'][offline], ['status: Offline'])
        self.assertEqual(data['names'][offline], 'guest-offline')
        # Guests on the other members are not affected
        for guest in (self.guest_ha, self.guest_solo):
            self.assertNotIn(self.nid(guest), data['down'] + data['degraded'])

    def test_ha_guest_degraded_and_floating_guest(self):
        data = self.impact(self.pve[2])
        self.assertIn(self.nid(self.guest_ha), data['degraded'])
        self.assertIn(self.nid(self.guest_float), data['degraded'])  # floating, ha by inference
        data = self.impact(*self.pve)
        self.assertIn(self.nid(self.guest_ha), data['down'])
        self.assertIn(self.nid(self.guest_float), data['down'])
        self.assertIn(self.nid(self.guest_manual), data['down'])
        self.assertNotIn(self.nid(self.guest_manual), data['recoverable'])  # no member left

    def test_failing_an_offline_guest_directly(self):
        data = self.impact(self.guest_offline)
        self.assertEqual(data['failed'], [self.nid(self.guest_offline)])
        self.assertEqual(data['already_down'], [])

    def test_app_on_offline_vm_is_down_not_recoverable(self):
        app = Application.objects.create(name='App on offline guest')
        self.deploy(app, self.guest_offline)
        data = self.impact(self.pve[1])
        self.assertIn(self.nid(app), data['down'])
        self.assertNotIn(self.nid(app), data['recoverable'])

    def test_impact_for_nodes_uses_vm_guests_query(self):
        # The guests filter is what brings app-less VMs into the impact graph
        graph = hosting.build_hosting_graph([], guests=Q(pk__in=[self.guest_solo.pk]))
        self.assertEqual({n['id'] for n in graph['nodes']}, {self.nid(self.guest_solo), self.nid(self.solo)})
