from dcim.models import Device, DeviceRole, DeviceType, Manufacturer, Site
from django.conf import settings
from django.contrib.contenttypes.models import ContentType
from django.test import TestCase
from django.urls import reverse
from users.models import User
from virtualization.models import Cluster, ClusterType, VirtualMachine

from netbox_map import hosting
from netbox_map.models import Application, ApplicationDependency, ApplicationDeployment


class HostingTestData:
    """
    Shared fixture:

    - cluster "PVE" with member hosts pve-1, pve-2, pve-3
    - standalone host solo-1 (not in a cluster)
    - cluster "Cloud" with no member devices
    - VMs: vm-pinned (on solo-1), vm-ha (floats in PVE), vm-cloud (in Cloud), vm-loose (no placement)
    - one app per VM, plus app-direct deployed straight on solo-1
    """

    @classmethod
    def setUpTestData(cls):
        site = Site.objects.create(name='Hosting Site', slug='hosting-site')
        manufacturer = Manufacturer.objects.create(name='Hosting Mfr', slug='hosting-mfr')
        device_type = DeviceType.objects.create(manufacturer=manufacturer, model='Hyp', slug='hyp')
        role = DeviceRole.objects.create(name='Hypervisor', slug='hypervisor')
        cluster_type = ClusterType.objects.create(name='Proxmox', slug='proxmox')

        cls.cluster = Cluster.objects.create(name='PVE', type=cluster_type)
        cls.cloud = Cluster.objects.create(name='Cloud', type=cluster_type)
        cls.pve = [
            Device.objects.create(
                name=f'pve-{i}', site=site, device_type=device_type, role=role, cluster=cls.cluster,
            )
            for i in range(1, 4)
        ]
        cls.solo = Device.objects.create(name='solo-1', site=site, device_type=device_type, role=role)

        cls.vm_pinned = VirtualMachine.objects.create(name='vm-pinned', device=cls.solo)
        cls.vm_ha = VirtualMachine.objects.create(name='vm-ha', cluster=cls.cluster)
        cls.vm_cloud = VirtualMachine.objects.create(name='vm-cloud', cluster=cls.cloud)
        cls.vm_loose = VirtualMachine.objects.create(name='vm-loose')

        cls.vm_ct = ContentType.objects.get_for_model(VirtualMachine)
        cls.device_ct = ContentType.objects.get_for_model(Device)

        cls.app_pinned = Application.objects.create(name='App Pinned')
        cls.app_ha = Application.objects.create(name='App HA')
        cls.app_cloud = Application.objects.create(name='App Cloud')
        cls.app_loose = Application.objects.create(name='App Loose')
        cls.app_direct = Application.objects.create(name='App Direct')
        for app, vm in (
            (cls.app_pinned, cls.vm_pinned),
            (cls.app_ha, cls.vm_ha),
            (cls.app_cloud, cls.vm_cloud),
            (cls.app_loose, cls.vm_loose),
        ):
            ApplicationDeployment.objects.create(application=app, host_type=cls.vm_ct, host_id=vm.pk)
        ApplicationDeployment.objects.create(
            application=cls.app_direct, host_type=cls.device_ct, host_id=cls.solo.pk,
        )

    def deploy(self, app, host, role='primary'):
        ct = self.vm_ct if isinstance(host, VirtualMachine) else self.device_ct
        return ApplicationDeployment.objects.create(application=app, host_type=ct, host_id=host.pk, role=role)

    def graph(self, apps=None):
        """Full graph (app nodes, dependency edges, hosting graph) as the impact view builds it."""
        apps = list(apps if apps is not None else Application.objects.all())
        app_ids = [a.pk for a in apps]
        nodes = [{'id': f'app-{a.pk}', 'node_type': 'application', 'name': a.name} for a in apps]
        edges = [
            {
                'id': f'dep-{d.pk}', 'edge_type': 'dependency',
                'source': f'app-{d.source_application_id}', 'target': f'app-{d.target_application_id}',
                'dependency_type': d.dependency_type,
            }
            for d in ApplicationDependency.objects.filter(
                source_application_id__in=app_ids, target_application_id__in=app_ids,
            )
        ]
        built = hosting.build_hosting_graph(
            ApplicationDeployment.objects.filter(application_id__in=app_ids).select_related('application')
        )
        return {'nodes': nodes + built['nodes'], 'edges': edges + built['edges']}


class ResolvePlacementTest(HostingTestData, TestCase):

    def test_pinned(self):
        placement = hosting.resolve_placement(self.vm_pinned)
        self.assertEqual(placement.kind, hosting.PLACEMENT_PINNED)
        self.assertEqual(placement.device_id, self.solo.pk)

    def test_pinned_wins_over_cluster(self):
        vm = VirtualMachine.objects.create(name='vm-both', cluster=self.cluster, device=self.pve[0])
        placement = hosting.resolve_placement(vm)
        self.assertEqual(placement.kind, hosting.PLACEMENT_PINNED)
        self.assertEqual(placement.device_id, self.pve[0].pk)
        self.assertEqual(placement.cluster_id, self.cluster.pk)

    def test_cluster(self):
        placement = hosting.resolve_placement(self.vm_ha)
        self.assertEqual(placement.kind, hosting.PLACEMENT_CLUSTER)
        self.assertEqual(placement.cluster_id, self.cluster.pk)
        self.assertIsNone(placement.device_id)

    def test_cloud(self):
        self.assertEqual(hosting.resolve_placement(self.vm_cloud).kind, hosting.PLACEMENT_CLOUD)

    def test_unplaced(self):
        placement = hosting.resolve_placement(self.vm_loose)
        self.assertEqual(placement, hosting.Placement(hosting.PLACEMENT_UNPLACED, None, None))

    def test_bulk_member_map_avoids_queries(self):
        members = {self.cluster.pk: [d.pk for d in self.pve], self.cloud.pk: []}
        with self.assertNumQueries(0):
            self.assertEqual(hosting.resolve_placement(self.vm_ha, members).kind, hosting.PLACEMENT_CLUSTER)
            self.assertEqual(hosting.resolve_placement(self.vm_cloud, members).kind, hosting.PLACEMENT_CLOUD)


class BuildHostingGraphTest(HostingTestData, TestCase):

    def _build(self):
        return hosting.build_hosting_graph(ApplicationDeployment.objects.select_related('application'))

    def test_nodes(self):
        graph = self._build()
        by_id = {n['id']: n for n in graph['nodes']}
        expected = {f'vm-{vm.pk}' for vm in (self.vm_pinned, self.vm_ha, self.vm_cloud, self.vm_loose)}
        expected |= {f'cluster-{self.cluster.pk}', f'cluster-{self.cloud.pk}'}
        expected |= {f'device-{d.pk}' for d in [*self.pve, self.solo]}
        self.assertEqual(set(by_id), expected)

        vm = by_id[f'vm-{self.vm_ha.pk}']
        self.assertEqual(vm['node_type'], 'vm')
        self.assertEqual(vm['name'], 'vm-ha')
        self.assertEqual(vm['status_value'], 'active')
        self.assertEqual(vm['status'], 'Active')
        self.assertEqual(vm['cluster'], 'PVE')
        self.assertEqual(vm['placement'], hosting.PLACEMENT_CLUSTER)
        self.assertEqual(vm['url'], self.vm_ha.get_absolute_url())
        self.assertIn('vm_type', vm)
        self.assertIn('role', vm)
        self.assertEqual(by_id[f'vm-{self.vm_pinned.pk}']['placement'], hosting.PLACEMENT_PINNED)
        self.assertEqual(by_id[f'vm-{self.vm_cloud.pk}']['placement'], hosting.PLACEMENT_CLOUD)
        self.assertEqual(by_id[f'vm-{self.vm_loose.pk}']['placement'], hosting.PLACEMENT_UNPLACED)

        self.assertEqual(by_id[f'cluster-{self.cluster.pk}']['node_type'], 'cluster')
        self.assertEqual(by_id[f'cluster-{self.cluster.pk}']['member_count'], 3)
        self.assertTrue(by_id[f'cluster-{self.cloud.pk}']['cloud'])
        self.assertEqual(by_id[f'device-{self.solo.pk}']['node_type'], 'device')

    def test_vm_type(self):
        if not hosting._vm_has_type():
            self.skipTest('VirtualMachine.virtual_machine_type requires NetBox 4.7+')
        from virtualization.models import VirtualMachineType

        vm_type = VirtualMachineType.objects.create(name='LXC', slug='lxc')
        VirtualMachine.objects.filter(pk=self.vm_ha.pk).update(virtual_machine_type=vm_type)
        by_id = {n['id']: n for n in self._build()['nodes']}
        self.assertEqual(by_id[f'vm-{self.vm_ha.pk}']['vm_type'], 'LXC')
        self.assertEqual(by_id[f'vm-{self.vm_cloud.pk}']['vm_type'], '')

    def test_edges(self):
        edges = {(e['edge_type'], e['source'], e['target']) for e in self._build()['edges']}
        expected = {
            ('deployed_on', f'app-{self.app_pinned.pk}', f'vm-{self.vm_pinned.pk}'),
            ('deployed_on', f'app-{self.app_ha.pk}', f'vm-{self.vm_ha.pk}'),
            ('deployed_on', f'app-{self.app_cloud.pk}', f'vm-{self.vm_cloud.pk}'),
            ('deployed_on', f'app-{self.app_loose.pk}', f'vm-{self.vm_loose.pk}'),
            ('deployed_on', f'app-{self.app_direct.pk}', f'device-{self.solo.pk}'),
            ('runs_on', f'vm-{self.vm_pinned.pk}', f'device-{self.solo.pk}'),
            ('runs_on', f'vm-{self.vm_ha.pk}', f'cluster-{self.cluster.pk}'),
            ('runs_on', f'vm-{self.vm_cloud.pk}', f'cluster-{self.cloud.pk}'),
        }
        expected |= {('cluster_member', f'cluster-{self.cluster.pk}', f'device-{d.pk}') for d in self.pve}
        self.assertEqual(edges, expected)

    def test_query_count_is_constant(self):
        deployments = list(ApplicationDeployment.objects.select_related('application'))
        hosting.build_hosting_graph(deployments)  # warm the content type cache
        with self.assertNumQueries(3):  # VMs, devices, clusters
            hosting.build_hosting_graph(deployments)
        for i in range(5):
            vm = VirtualMachine.objects.create(name=f'vm-extra-{i}', cluster=self.cluster)
            self.deploy(Application.objects.create(name=f'Extra {i}'), vm)
        deployments = list(ApplicationDeployment.objects.select_related('application'))
        with self.assertNumQueries(3):
            hosting.build_hosting_graph(deployments)
        # all_guests: app-less guests do not add queries per object
        for i in range(5):
            VirtualMachine.objects.create(name=f'vm-guest-{i}', device=self.pve[i % 3], cluster=self.cluster)
        with self.assertNumQueries(3):  # deployed VMs and guests in one query
            hosting.build_hosting_graph(deployments, guests=hosting.guest_scope(filtered=False)[0])
        guests, on_hosts = hosting.guest_scope(site_ids=[self.solo.site_id])
        with self.assertNumQueries(4):  # + guests on the hosts already in the graph
            hosting.build_hosting_graph(deployments, guests=guests, guests_on_hosts=on_hosts)

    def test_empty(self):
        self.assertEqual(hosting.build_hosting_graph([]), {'nodes': [], 'edges': []})


class ComputeImpactTest(HostingTestData, TestCase):

    def impact(self, *failed, mode='ha', graph=None):
        return hosting.compute_impact(set(failed), graph or self.graph(), mode)

    def test_pinned_host_down(self):
        result = self.impact(f'device-{self.solo.pk}')
        self.assertIn(f'device-{self.solo.pk}', result['down'])
        self.assertIn(f'vm-{self.vm_pinned.pk}', result['down'])
        self.assertIn(f'app-{self.app_pinned.pk}', result['down'])
        self.assertIn(f'app-{self.app_direct.pk}', result['down'])
        self.assertEqual(result['reasons'][f'vm-{self.vm_pinned.pk}'], ['solo-1'])
        self.assertEqual(result['reasons'][f'app-{self.app_pinned.pk}'], ['vm-pinned'])
        for app in (self.app_ha, self.app_cloud, self.app_loose):
            self.assertNotIn(f'app-{app.pk}', result['down'] | result['degraded'])

    def test_one_cluster_host_down_ha(self):
        result = self.impact(f'device-{self.pve[0].pk}', mode='ha')
        self.assertIn(f'cluster-{self.cluster.pk}', result['degraded'])
        self.assertIn(f'vm-{self.vm_ha.pk}', result['degraded'])
        self.assertIn(f'app-{self.app_ha.pk}', result['degraded'])
        self.assertNotIn(f'app-{self.app_ha.pk}', result['down'])
        self.assertEqual(result['reasons'][f'cluster-{self.cluster.pk}'], ['pve-1'])

    def test_one_cluster_host_down_strict(self):
        result = self.impact(f'device-{self.pve[0].pk}', mode='strict')
        self.assertIn(f'cluster-{self.cluster.pk}', result['down'])
        self.assertIn(f'vm-{self.vm_ha.pk}', result['down'])
        self.assertIn(f'app-{self.app_ha.pk}', result['down'])

    def test_all_cluster_hosts_down(self):
        result = self.impact(*[f'device-{d.pk}' for d in self.pve], mode='ha')
        self.assertIn(f'cluster-{self.cluster.pk}', result['down'])
        self.assertIn(f'vm-{self.vm_ha.pk}', result['down'])
        self.assertIn(f'app-{self.app_ha.pk}', result['down'])

    def test_failed_cluster(self):
        result = self.impact(f'cluster-{self.cluster.pk}')
        self.assertIn(f'vm-{self.vm_ha.pk}', result['down'])
        self.assertIn(f'app-{self.app_ha.pk}', result['down'])
        self.assertNotIn(f'device-{self.pve[0].pk}', result['down'])

    def test_cloud_and_unplaced_vms_unaffected_by_devices(self):
        result = self.impact(*[f'device-{d.pk}' for d in Device.objects.all()])
        affected = result['down'] | result['degraded']
        for node_id in (
            f'vm-{self.vm_cloud.pk}', f'app-{self.app_cloud.pk}', f'cluster-{self.cloud.pk}',
            f'vm-{self.vm_loose.pk}', f'app-{self.app_loose.pk}',
        ):
            self.assertNotIn(node_id, affected)

    def test_vm_failure(self):
        result = self.impact(f'vm-{self.vm_cloud.pk}')
        self.assertEqual(result['down'], {f'vm-{self.vm_cloud.pk}', f'app-{self.app_cloud.pk}'})
        self.assertEqual(result['degraded'], set())

    def test_replica_keeps_app_degraded(self):
        self.deploy(self.app_pinned, self.vm_ha, role='replica')
        result = self.impact(f'device-{self.solo.pk}')
        self.assertIn(f'vm-{self.vm_pinned.pk}', result['down'])
        self.assertIn(f'app-{self.app_pinned.pk}', result['degraded'])
        self.assertNotIn(f'app-{self.app_pinned.pk}', result['down'])

        # Replica host gone as well -> down
        result = self.impact(f'device-{self.solo.pk}', f'vm-{self.vm_ha.pk}')
        self.assertIn(f'app-{self.app_pinned.pk}', result['down'])

    def test_standby_keeps_app_degraded(self):
        self.deploy(self.app_direct, self.vm_cloud, role='standby')
        result = self.impact(f'device-{self.solo.pk}')
        self.assertIn(f'app-{self.app_direct.pk}', result['degraded'])
        self.assertNotIn(f'app-{self.app_direct.pk}', result['down'])

    def test_hard_and_soft_dependency_cascade(self):
        hard_dependent = Application.objects.create(name='Hard Dependent')
        soft_dependent = Application.objects.create(name='Soft Dependent')
        second_level = Application.objects.create(name='Second Level')
        ApplicationDependency.objects.create(
            source_application=hard_dependent, target_application=self.app_pinned, dependency_type='hard',
        )
        ApplicationDependency.objects.create(
            source_application=soft_dependent, target_application=self.app_pinned, dependency_type='soft',
        )
        ApplicationDependency.objects.create(
            source_application=second_level, target_application=hard_dependent, dependency_type='hard',
        )
        result = self.impact(f'device-{self.solo.pk}')
        self.assertIn(f'app-{hard_dependent.pk}', result['down'])
        self.assertIn(f'app-{second_level.pk}', result['down'])
        self.assertIn(f'app-{soft_dependent.pk}', result['degraded'])
        self.assertEqual(result['reasons'][f'app-{hard_dependent.pk}'], ['App Pinned'])
        self.assertEqual(result['reasons'][f'app-{second_level.pk}'], ['Hard Dependent'])

    def test_hard_dependency_on_degraded_app_is_degraded(self):
        dependent = Application.objects.create(name='Dependent')
        ApplicationDependency.objects.create(
            source_application=dependent, target_application=self.app_ha, dependency_type='hard',
        )
        result = self.impact(f'device-{self.pve[0].pk}', mode='ha')
        self.assertIn(f'app-{dependent.pk}', result['degraded'])

    def test_dependency_cycle(self):
        a = Application.objects.create(name='Cycle A')
        b = Application.objects.create(name='Cycle B')
        ApplicationDependency.objects.create(source_application=a, target_application=b, dependency_type='hard')
        ApplicationDependency.objects.create(source_application=b, target_application=a, dependency_type='soft')
        ApplicationDependency.objects.create(
            source_application=a, target_application=self.app_pinned, dependency_type='soft',
        )
        result = self.impact(f'device-{self.solo.pk}')
        # A is degraded through its soft dependency on App Pinned, B through its soft dependency on A
        self.assertIn(f'app-{a.pk}', result['degraded'])
        self.assertIn(f'app-{b.pk}', result['degraded'])

        # Failing A directly: A stays down (B is only degraded), B is degraded, the cycle terminates
        result = self.impact(f'app-{a.pk}')
        self.assertIn(f'app-{a.pk}', result['down'])
        self.assertIn(f'app-{b.pk}', result['degraded'])  # B -> A is soft

    def test_cluster_failure_mode_from_settings(self):
        config = {**settings.PLUGINS_CONFIG}
        config['netbox_map'] = {**config.get('netbox_map', {}), 'cluster_failure_mode': 'strict'}
        with self.settings(PLUGINS_CONFIG=config):
            self.assertEqual(hosting.get_cluster_failure_mode(), 'strict')
        config['netbox_map'] = {**config['netbox_map'], 'cluster_failure_mode': 'bogus'}
        with self.settings(PLUGINS_CONFIG=config):
            self.assertEqual(hosting.get_cluster_failure_mode(), 'ha')


class CascadeRulesTest(TestCase):
    """The shared helpers on their own (also used by AppTopologyDataView)."""

    def test_classify_by_roles(self):
        down = {1: 'h1', 2: 'h2'}
        self.assertEqual(hosting.classify_by_roles([(3, 'primary')], down), (None, []))
        self.assertEqual(hosting.classify_by_roles([(1, 'primary')], down), ('down', ['h1']))
        self.assertEqual(hosting.classify_by_roles([(1, 'primary'), (3, 'replica')], down), ('degraded', ['h1']))
        self.assertEqual(hosting.classify_by_roles([(1, 'primary'), (2, 'standby')], down), ('down', ['h1', 'h2']))
        self.assertEqual(hosting.classify_by_roles([(1, 'primary'), (3, 'worker')], down), ('degraded', ['h1']))
        self.assertEqual(hosting.classify_by_roles([(3, 'primary'), (2, 'standby')], down), ('degraded', ['h2']))

    def test_cascade_cycle_terminates(self):
        nodes = {1: {'name': 'one', 'host_status': 'down'}, 2: {'name': 'two'}, 3: {'name': 'three'}}
        hosting.cascade_dependencies(nodes, [(2, 1, 'hard'), (3, 2, 'hard'), (2, 3, 'hard'), (1, 3, 'soft')])
        self.assertEqual(nodes[2]['host_status'], 'down')
        self.assertEqual(nodes[3]['host_status'], 'down')
        self.assertEqual(nodes[1]['dep_down_reasons'], ['three'])


class AppTopologyHostingFlagTest(HostingTestData, TestCase):

    def setUp(self):
        self.user = User.objects.create_user(username='hosting-user', password='testpass')
        self.client.force_login(self.user)
        self.url = reverse('plugins:netbox_map:topology_app_data')

    def test_flag_off_keeps_existing_output(self):
        Device.objects.filter(pk=self.solo.pk).update(status='offline')
        dependent = Application.objects.create(name='Dependent')
        ApplicationDependency.objects.create(
            source_application=dependent, target_application=self.app_direct, dependency_type='hard',
        )
        replica_app = Application.objects.create(name='Replicated')
        self.deploy(replica_app, self.solo, role='primary')
        self.deploy(replica_app, self.pve[0], role='replica')

        data = self.client.get(self.url).json()
        self.assertEqual(data, self.client.get(self.url, {'include_hosting': '0'}).json())
        node_types = {n['node_type'] for n in data['nodes']}
        self.assertEqual(node_types, {'application', 'device'})
        self.assertEqual(
            {e['target'] for e in data['edges'] if e['edge_type'] == 'deployed_on'},
            {f'device-{self.solo.pk}', f'device-{self.pve[0].pk}'},
        )
        by_id = {n['id']: n for n in data['nodes']}
        direct = by_id[f'app-{self.app_direct.pk}']
        self.assertEqual(
            (direct['host_status'], direct['host_down'], direct['host_down_reasons']), ('down', True, ['solo-1']),
        )
        dep_node = by_id[f'app-{dependent.pk}']
        self.assertEqual((dep_node['host_status'], dep_node['dep_down_reasons']), ('down', ['App Direct']))
        self.assertNotIn('host_down', dep_node)
        replicated = by_id[f'app-{replica_app.pk}']
        self.assertEqual((replicated['host_status'], replicated['host_down']), ('degraded', False))
        # VM-hosted apps are not touched in the default mode
        self.assertNotIn('host_status', by_id[f'app-{self.app_pinned.pk}'])
        self.assertEqual(data['stats']['down_count'], 2)
        self.assertEqual(data['stats']['degraded_count'], 1)
        self.assertNotIn('role', next(e for e in data['edges'] if e['edge_type'] == 'deployed_on'))

    def test_flag_on_adds_hosting_graph(self):
        data = self.client.get(self.url, {'include_hosting': '1'}).json()
        node_types = {n['node_type'] for n in data['nodes']}
        self.assertEqual(node_types, {'application', 'device', 'vm', 'cluster'})
        edge_types = {(e['edge_type'], e['source'], e['target']) for e in data['edges']}
        self.assertIn(('deployed_on', f'app-{self.app_ha.pk}', f'vm-{self.vm_ha.pk}'), edge_types)
        self.assertIn(('runs_on', f'vm-{self.vm_pinned.pk}', f'device-{self.solo.pk}'), edge_types)
        self.assertIn(('runs_on', f'vm-{self.vm_ha.pk}', f'cluster-{self.cluster.pk}'), edge_types)
        self.assertIn(('cluster_member', f'cluster-{self.cluster.pk}', f'device-{self.pve[0].pk}'), edge_types)
        self.assertEqual(data['stats']['node_count'], len(data['nodes']))
        self.assertEqual(data['stats']['edge_count'], len(data['edges']))
        self.assertEqual(data['stats']['down_count'], 0)
        self.assertFalse(any('host_status' in n for n in data['nodes']))

    def test_flag_on_uses_real_device_and_vm_status(self):
        Device.objects.filter(pk=self.solo.pk).update(status='failed')
        VirtualMachine.objects.filter(pk=self.vm_cloud.pk).update(status='offline')
        Device.objects.filter(pk=self.pve[1].pk).update(status='offline')
        dependent = Application.objects.create(name='Dependent')
        ApplicationDependency.objects.create(
            source_application=dependent, target_application=self.app_cloud, dependency_type='soft',
        )

        data = self.client.get(self.url, {'include_hosting': '1'}).json()
        by_id = {n['id']: n for n in data['nodes']}
        self.assertEqual(by_id[f'vm-{self.vm_pinned.pk}']['host_status'], 'down')
        pinned = by_id[f'app-{self.app_pinned.pk}']
        self.assertEqual(
            (pinned['host_status'], pinned['host_down'], pinned['host_down_reasons']), ('down', True, ['vm-pinned']),
        )
        self.assertEqual(by_id[f'app-{self.app_direct.pk}']['host_status'], 'down')
        self.assertEqual(by_id[f'app-{self.app_cloud.pk}']['host_status'], 'down')
        self.assertEqual(by_id[f'cluster-{self.cluster.pk}']['host_status'], 'degraded')
        self.assertEqual(by_id[f'app-{self.app_ha.pk}']['host_status'], 'degraded')
        self.assertFalse(by_id[f'app-{self.app_ha.pk}']['host_down'])
        dep_node = by_id[f'app-{dependent.pk}']
        self.assertEqual((dep_node['host_status'], dep_node['dep_down_reasons']), ('degraded', ['App Cloud']))
        self.assertNotIn('host_status', by_id[f'app-{self.app_loose.pk}'])
        self.assertEqual(data['stats']['down_count'], 3)
        self.assertEqual(data['stats']['degraded_count'], 2)


class TopologyImpactViewTest(HostingTestData, TestCase):

    def setUp(self):
        self.user = User.objects.create_user(username='impact-user', password='testpass')
        self.url = reverse('plugins:netbox_map:topology_impact')

    def test_login_required(self):
        response = self.client.get(self.url, {'node': f'device-{self.solo.pk}'})
        self.assertEqual(response.status_code, 302)

    def test_invalid_node(self):
        self.client.force_login(self.user)
        self.assertEqual(self.client.get(self.url).status_code, 400)
        response = self.client.get(self.url, {'node': ['device-x']})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()['invalid'], ['device-x'])

    def test_device_failure(self):
        dependent = Application.objects.create(name='Dependent')
        ApplicationDependency.objects.create(
            source_application=dependent, target_application=self.app_pinned, dependency_type='soft',
        )
        self.client.force_login(self.user)
        data = self.client.get(self.url, {'node': f'device-{self.solo.pk}'}).json()
        self.assertEqual(data['failed'], [f'device-{self.solo.pk}'])
        self.assertEqual(data['down'], [
            f'app-{self.app_pinned.pk}', f'app-{self.app_direct.pk}',
            f'vm-{self.vm_pinned.pk}', f'device-{self.solo.pk}',
        ])
        self.assertEqual(data['degraded'], [f'app-{dependent.pk}'])
        self.assertEqual(data['reasons'][f'app-{dependent.pk}'], ['App Pinned'])
        self.assertEqual(data['cluster_failure_mode'], 'ha')

    def test_repeated_nodes_and_cluster_member(self):
        self.client.force_login(self.user)
        data = self.client.get(self.url, {'node': [f'device-{self.pve[0].pk}', f'vm-{self.vm_cloud.pk}']}).json()
        self.assertEqual(data['failed'], [f'vm-{self.vm_cloud.pk}', f'device-{self.pve[0].pk}'])
        self.assertEqual(data['down'], [
            f'app-{self.app_cloud.pk}', f'vm-{self.vm_cloud.pk}', f'device-{self.pve[0].pk}',
        ])
        self.assertEqual(data['degraded'], [
            f'app-{self.app_ha.pk}', f'vm-{self.vm_ha.pk}', f'cluster-{self.cluster.pk}',
        ])

    def test_strict_mode_setting(self):
        config = {**settings.PLUGINS_CONFIG}
        config['netbox_map'] = {**config.get('netbox_map', {}), 'cluster_failure_mode': 'strict'}
        self.client.force_login(self.user)
        with self.settings(PLUGINS_CONFIG=config):
            data = self.client.get(self.url, {'node': f'device-{self.pve[0].pk}'}).json()
        self.assertIn(f'app-{self.app_ha.pk}', data['down'])
        self.assertEqual(data['cluster_failure_mode'], 'strict')

    def test_app_failure(self):
        dependent = Application.objects.create(name='Dependent')
        ApplicationDependency.objects.create(
            source_application=dependent, target_application=self.app_loose, dependency_type='hard',
        )
        self.client.force_login(self.user)
        data = self.client.get(self.url, {'node': f'app-{self.app_loose.pk}'}).json()
        self.assertEqual(data['down'], [f'app-{self.app_loose.pk}', f'app-{dependent.pk}'])
        self.assertEqual(data['degraded'], [])


def _plugin_config(**overrides):
    config = {**settings.PLUGINS_CONFIG}
    config['netbox_map'] = {**config.get('netbox_map', {}), **overrides}
    return config


class FailoverFieldTest(TestCase):

    def _run_handler(self):
        from django.apps import apps

        from netbox_map.signals import create_vm_failover_field
        create_vm_failover_field(sender=apps.get_app_config('netbox_map'))

    def test_created_on_migrate_and_idempotent(self):
        from extras.models import CustomField, CustomFieldChoiceSet

        # post_migrate already ran when the test database was set up
        field = CustomField.objects.get(name='failover_mode')
        self._run_handler()
        self._run_handler()
        self.assertEqual(CustomField.objects.filter(name='failover_mode').count(), 1)
        self.assertEqual(CustomFieldChoiceSet.objects.filter(name=hosting.FAILOVER_CHOICE_SET_NAME).count(), 1)
        field.refresh_from_db()
        self.assertEqual(field.label, 'Failover mode')
        self.assertEqual(field.group_name, 'Hosting')
        self.assertEqual(field.type, 'select')
        self.assertFalse(field.required)
        self.assertIsNone(field.default)
        self.assertEqual([list(c) for c in field.choice_set.extra_choices], hosting.FAILOVER_CHOICES)
        self.assertEqual(
            [(ot.app_label, ot.model) for ot in field.object_types.all()], [('virtualization', 'virtualmachine')],
        )

    def test_admin_edits_are_kept(self):
        from extras.models import CustomField

        field = hosting.ensure_vm_failover_field()
        field.label = 'Edited'
        field.save()
        choice_set = field.choice_set
        choice_set.extra_choices = [['ha', 'Edited HA']]
        choice_set.save()
        self._run_handler()
        field = CustomField.objects.get(pk=field.pk)
        self.assertEqual(field.label, 'Edited')
        self.assertEqual([list(c) for c in field.choice_set.extra_choices], [['ha', 'Edited HA']])

    def test_recreated_with_custom_name(self):
        from extras.models import CustomField

        with self.settings(PLUGINS_CONFIG=_plugin_config(vm_failover_field='ha_mode')):
            self._run_handler()
        self.assertTrue(CustomField.objects.filter(name='ha_mode').exists())

    def test_not_managed(self):
        from extras.models import CustomField

        CustomField.objects.filter(name='failover_mode').delete()
        with self.settings(PLUGINS_CONFIG=_plugin_config(manage_vm_failover_field=False)):
            self._run_handler()
            self.assertIsNone(hosting.ensure_vm_failover_field())
        self.assertFalse(CustomField.objects.filter(name='failover_mode').exists())


class FailoverModeTest(HostingTestData, TestCase):
    """VMs in cluster PVE (pve-1..3); "hosted" VMs currently run on pve-1."""

    def vm(self, mode=None, hosted=True):
        data = {'failover_mode': mode} if mode else {}
        vm = VirtualMachine.objects.create(
            name=f'vm-{mode or "unset"}-{"hosted" if hosted else "floating"}',
            cluster=self.cluster, device=self.pve[0] if hosted else None, custom_field_data=data,
        )
        app = Application.objects.create(name=f'App on {vm.name}')
        self.deploy(app, vm)
        return vm, app

    def impact(self, *failed, mode='ha'):
        return hosting.compute_impact(set(failed), self.graph(), mode)

    def status(self, result, node):
        node_id = node if isinstance(node, str) else f'{"vm" if isinstance(node, VirtualMachine) else "app"}-{node.pk}'
        if node_id in result['down']:
            return 'down'
        return 'degraded' if node_id in result['degraded'] else None

    def test_vm_mode_helpers(self):
        vm, _app = self.vm('manual')
        self.assertEqual(hosting.vm_failover_mode(vm), 'manual')
        self.assertIsNone(hosting.vm_failover_mode(self.vm_ha))
        vm.custom_field_data = {'failover_mode': 'bogus'}
        self.assertIsNone(hosting.vm_failover_mode(vm))
        eff = hosting.effective_failover_mode
        self.assertEqual(eff(None, hosting.PLACEMENT_PINNED), 'pinned')
        self.assertEqual(eff(None, hosting.PLACEMENT_CLUSTER, 'ha'), 'ha')
        self.assertEqual(eff(None, hosting.PLACEMENT_CLUSTER, 'strict'), 'pinned')
        self.assertEqual(eff('ha', hosting.PLACEMENT_PINNED), 'ha')
        self.assertEqual(eff('pinned', hosting.PLACEMENT_CLOUD), 'cloud')
        self.assertEqual(eff('ha', hosting.PLACEMENT_UNPLACED), 'unplaced')

    def test_ha_with_host(self):
        vm, app = self.vm('ha')
        result = self.impact(f'device-{self.pve[0].pk}')
        self.assertEqual(self.status(result, vm), 'degraded')
        self.assertEqual(self.status(result, app), 'degraded')  # HA restart elsewhere: degraded, not down
        self.assertEqual(result['reasons'][f'vm-{vm.pk}'], ['pve-1'])
        self.assertIsNone(self.status(self.impact(f'device-{self.pve[1].pk}'), vm))  # other member: no effect
        result = self.impact(*[f'device-{d.pk}' for d in self.pve])
        self.assertEqual(self.status(result, vm), 'down')
        self.assertEqual(self.status(result, app), 'down')

    def test_ha_without_host(self):
        vm, app = self.vm('ha', hosted=False)
        self.assertEqual(self.status(self.impact(f'device-{self.pve[0].pk}', mode='strict'), vm), 'degraded')
        self.assertEqual(self.status(self.impact(*[f'device-{d.pk}' for d in self.pve]), app), 'down')

    def test_manual_with_host(self):
        vm, app = self.vm('manual')
        dependent = Application.objects.create(name='Hard Dependent')
        ApplicationDependency.objects.create(
            source_application=dependent, target_application=app, dependency_type='hard',
        )
        result = self.impact(f'device-{self.pve[0].pk}')
        self.assertEqual(self.status(result, vm), 'down')
        self.assertEqual(self.status(result, app), 'down')
        self.assertEqual(self.status(result, dependent), 'down')
        self.assertEqual(result['recoverable'], {f'vm-{vm.pk}', f'app-{app.pk}', f'app-{dependent.pk}'})
        result = self.impact(*[f'device-{d.pk}' for d in self.pve])
        self.assertEqual(self.status(result, vm), 'down')
        self.assertEqual(result['recoverable'], set())

    def test_manual_without_host(self):
        vm, app = self.vm('manual', hosted=False)
        result = self.impact(f'device-{self.pve[2].pk}')
        self.assertEqual(self.status(result, vm), 'down')
        self.assertIn(f'vm-{vm.pk}', result['recoverable'])
        self.assertIn(f'app-{app.pk}', result['recoverable'])
        result = self.impact(*[f'device-{d.pk}' for d in self.pve])
        self.assertNotIn(f'vm-{vm.pk}', result['recoverable'])

    def test_pinned_with_and_without_host(self):
        hosted, _app = self.vm('pinned')
        floating, _app = self.vm('pinned', hosted=False)
        result = self.impact(f'device-{self.pve[0].pk}')
        self.assertEqual(self.status(result, hosted), 'down')
        self.assertEqual(self.status(result, floating), 'down')
        self.assertEqual(result['recoverable'], set())
        result = self.impact(f'device-{self.pve[1].pk}')
        self.assertIsNone(self.status(result, hosted))
        self.assertEqual(self.status(result, floating), 'down')

    def test_replica_with_degraded_ha_vm(self):
        vm, app = self.vm('ha')
        self.deploy(app, self.vm_pinned, role='replica')
        result = self.impact(f'device-{self.pve[0].pk}')
        self.assertEqual(self.status(result, app), 'degraded')

    def test_cloud_ignores_mode(self):
        VirtualMachine.objects.filter(pk=self.vm_cloud.pk).update(custom_field_data={'failover_mode': 'pinned'})
        result = self.impact(*[f'device-{d.pk}' for d in Device.objects.all()])
        self.assertIsNone(self.status(result, self.vm_cloud))
        self.assertIsNone(self.status(result, self.app_cloud))

    def test_missing_field_falls_back_to_inference(self):
        vm, app = self.vm('ha')
        with self.settings(PLUGINS_CONFIG=_plugin_config(vm_failover_field='no_such_field')):
            graph = self.graph()
            node = next(n for n in graph['nodes'] if n['id'] == f'vm-{vm.pk}')
            self.assertIsNone(node['failover_mode'])
            self.assertEqual(node['failover_mode_effective'], 'pinned')
            result = hosting.compute_impact({f'device-{self.pve[0].pk}'}, graph, 'ha')
        self.assertEqual(self.status(result, vm), 'down')
        self.assertFalse(any(e['edge_type'] == 'failover_to' for e in graph['edges']))

    def test_graph_output(self):
        ha_vm, _app = self.vm('ha')
        manual_vm, _app = self.vm('manual')
        unset_vm, _app = self.vm()
        graph = self.graph()
        by_id = {n['id']: n for n in graph['nodes']}
        edges = {(e['edge_type'], e['source'], e['target']) for e in graph['edges']}
        dev, cl = f'device-{self.pve[0].pk}', f'cluster-{self.cluster.pk}'

        self.assertEqual(by_id[f'vm-{ha_vm.pk}']['failover_mode'], 'ha')
        self.assertEqual(by_id[f'vm-{ha_vm.pk}']['failover_mode_effective'], 'ha')
        self.assertEqual(by_id[f'vm-{ha_vm.pk}']['host_device_id'], self.pve[0].pk)
        self.assertEqual(by_id[f'vm-{unset_vm.pk}']['failover_mode'], None)
        self.assertEqual(by_id[f'vm-{unset_vm.pk}']['failover_mode_effective'], 'pinned')
        self.assertEqual(by_id[f'vm-{self.vm_cloud.pk}']['failover_mode_effective'], 'cloud')
        self.assertEqual(by_id[f'vm-{self.vm_loose.pk}']['failover_mode_effective'], 'unplaced')

        for vm in (ha_vm, manual_vm, unset_vm):
            self.assertIn(('runs_on', f'vm-{vm.pk}', dev), edges)
        self.assertIn(('failover_to', f'vm-{ha_vm.pk}', cl), edges)
        self.assertNotIn(('failover_to', f'vm-{manual_vm.pk}', cl), edges)
        self.assertNotIn(('failover_to', f'vm-{unset_vm.pk}', cl), edges)
        self.assertIn(cl, by_id)
        for d in self.pve:
            self.assertIn(('cluster_member', cl, f'device-{d.pk}'), edges)

    def test_failover_to_brings_in_cluster(self):
        """A hosted HA VM alone still gets its cluster node and members."""
        ApplicationDeployment.objects.exclude(host_type=self.vm_ct, host_id=self.vm_pinned.pk).delete()
        VirtualMachine.objects.filter(pk=self.vm_pinned.pk).update(
            cluster=self.cluster, device=self.pve[0], custom_field_data={'failover_mode': 'ha'},
        )
        graph = hosting.build_hosting_graph(ApplicationDeployment.objects.select_related('application'), 'ha')
        ids = {n['id'] for n in graph['nodes']}
        expected = {f'vm-{self.vm_pinned.pk}', f'cluster-{self.cluster.pk}', *(f'device-{d.pk}' for d in self.pve)}
        self.assertEqual(ids, expected)
        self.assertEqual(
            sorted(e['edge_type'] for e in graph['edges']),
            ['cluster_member'] * 3 + ['deployed_on', 'failover_to', 'runs_on'],
        )

    def test_impact_view_recoverable(self):
        vm, app = self.vm('manual')
        self.client.force_login(User.objects.create_user(username='failover-user'))
        data = self.client.get(
            reverse('plugins:netbox_map:topology_impact'), {'node': f'device-{self.pve[0].pk}'},
        ).json()
        self.assertEqual(data['recoverable'], [f'app-{app.pk}', f'vm-{vm.pk}'])
        self.assertIn(f'vm-{vm.pk}', data['down'])
