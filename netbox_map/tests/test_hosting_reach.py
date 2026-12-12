"""Infrastructure reach: network isolation and power cascades (hosting.py)."""
from dcim.models import (
    Cable,
    Device,
    DeviceRole,
    DeviceType,
    FrontPort,
    Interface,
    Manufacturer,
    PowerOutlet,
    PowerPort,
    RearPort,
    Site,
)
from django.conf import settings
from django.contrib.contenttypes.models import ContentType
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from users.models import User
from virtualization.models import Cluster, ClusterType, VirtualMachine

from netbox_map import hosting
from netbox_map.models import Application, ApplicationDependency, ApplicationDeployment


def _plugin_config(**overrides):
    config = {**settings.PLUGINS_CONFIG}
    config['netbox_map'] = {**config.get('netbox_map', {}), **overrides}
    return config


def _graph(neighbours=None, power=None, core=None):
    """InfraGraph from an edge list and a power map, for the pure reach tests."""
    adjacency = {}
    for a, b in neighbours or ():
        adjacency.setdefault(a, set()).add(b)
        adjacency.setdefault(b, set()).add(a)
    feeds = {dev: [frozenset(s) if s is not None else None for s in ports] for dev, ports in (power or {}).items()}
    return hosting.InfraGraph(adjacency, feeds, set(core) if core is not None else None)


class ComputeInfraReachTest(TestCase):
    """Pure graph rules (no database)."""

    def reach(self, failed, **kwargs):
        return hosting.compute_infra_reach(failed, _graph(**kwargs))

    def test_single_homed_host_behind_failed_switch(self):
        links = [('core', 'sw1'), ('core', 'sw2'), ('sw1', 'h1'), ('sw2', 'h2')]
        result = self.reach({'sw1'}, neighbours=links)
        self.assertEqual(result['isolated'], {'h1': ['sw1']})
        self.assertEqual(result['power_down'], {})

    def test_dual_homed_host_stays_connected(self):
        links = [('core', 'sw1'), ('core', 'sw2'), ('sw1', 'h1'), ('sw2', 'h1'), ('sw2', 'h2')]
        self.assertEqual(self.reach({'sw1'}, neighbours=links)['isolated'], {})

    def test_chain_core_failing_without_core_roles(self):
        # The largest remaining part (access + host) is the network now
        links = [('core', 'access'), ('access', 'host')]
        self.assertEqual(self.reach({'core'}, neighbours=links)['isolated'], {})

    def test_chain_core_failing_with_core_roles(self):
        links = [('core', 'access'), ('access', 'host')]
        result = self.reach({'core'}, neighbours=links, core={'core'})
        self.assertEqual(result['isolated'], {'access': ['core'], 'host': ['core']})

    def test_core_roles_keep_redundant_core(self):
        links = [('core1', 'access'), ('core2', 'access'), ('access', 'host')]
        self.assertEqual(self.reach({'core1'}, neighbours=links, core={'core1', 'core2'})['isolated'], {})

    def test_core_roles_ignore_parts_that_never_reached_core(self):
        links = [('core', 'sw'), ('lab-sw', 'lab-host'), ('lab-sw', 'lab-host2')]
        result = self.reach({'lab-sw'}, neighbours=links, core={'core'})
        self.assertEqual(result['isolated'], {})

    def test_tie_keeps_every_part_connected(self):
        links = [('a', 'sw'), ('sw', 'b')]
        self.assertEqual(self.reach({'sw'}, neighbours=links)['isolated'], {})

    def test_other_networks_untouched_without_core_roles(self):
        # A small separate network is not "isolated" just for being smaller
        links = [('core', 'sw1'), ('sw1', 'h1'), ('core', 'sw2'), ('sw2', 'h2'), ('x', 'y')]
        self.assertEqual(self.reach({'sw1'}, neighbours=links)['isolated'], {'h1': ['sw1']})

    def test_device_without_cables_never_isolated(self):
        links = [('core', 'sw'), ('sw', 'h1'), ('core', 'sw2')]
        result = self.reach({'sw'}, neighbours=links, core={'core'})
        self.assertNotIn('lonely', result['isolated'])
        self.assertEqual(set(result['isolated']), {'h1'})

    def test_single_power_feed(self):
        result = self.reach({'ups1'}, power={'host': [{'ups1'}]})
        self.assertEqual(result['power_down'], {'host': ['ups1']})

    def test_redundant_power_feeds(self):
        power = {'host': [{'ups1'}, {'ups2'}]}
        self.assertEqual(self.reach({'ups1'}, power=power)['power_down'], {})
        self.assertEqual(set(self.reach({'ups1', 'ups2'}, power=power)['power_down']), {'host'})

    def test_unknown_power_source_keeps_device_up(self):
        self.assertEqual(self.reach({'ups1'}, power={'host': [{'ups1'}, None]})['power_down'], {})

    def test_power_chain_fixed_point(self):
        power = {'pdu': [{'ups'}], 'host': [{'pdu'}], 'sw': [{'pdu'}, {'pdu2'}], 'pdu2': [{'host'}]}
        result = self.reach({'ups'}, power=power)
        self.assertEqual(set(result['power_down']), {'pdu', 'host', 'pdu2', 'sw'})
        self.assertEqual(result['power_down']['host'], ['pdu'])

    def test_power_down_device_cuts_network(self):
        links = [('core', 'sw1'), ('core', 'sw2'), ('sw1', 'h1'), ('sw2', 'h2')]
        result = self.reach({'ups'}, neighbours=links, power={'sw1': [{'ups'}]}, core={'core'})
        self.assertEqual(result['power_down'], {'sw1': ['ups']})
        self.assertEqual(result['isolated'], {'h1': ['sw1']})


class InfraTestData:
    """
    Fixture:

    - core-1 (role "core") cabled to access switches sw-a and sw-b
    - host-1: single-homed to sw-a, single power feed from ups-1
    - host-2: dual-homed (sw-a, sw-b), redundant power (ups-1, ups-2)
    - host-3: cabled to sw-b through patch panel pp-1 (front / rear port),
      powered by pdu-1, itself fed by ups-2
    - host-4: no cables at all
    - cluster "PVE" = host-1, host-2, host-3; one pinned VM + app per host
      (vm-1..vm-4), and vm-ha (failover mode "ha") currently on host-1
    """

    @classmethod
    def setUpTestData(cls):
        site = Site.objects.create(name='Reach Site', slug='reach-site')
        manufacturer = Manufacturer.objects.create(name='Reach Mfr', slug='reach-mfr')
        device_type = DeviceType.objects.create(manufacturer=manufacturer, model='Box', slug='box')
        roles = {
            slug: DeviceRole.objects.create(name=slug.title(), slug=slug)
            for slug in ('core', 'access', 'hypervisor', 'power', 'panel')
        }
        cluster_type = ClusterType.objects.create(name='Proxmox', slug='proxmox')
        cls.cluster = Cluster.objects.create(name='PVE', type=cluster_type)

        def device(name, role, cluster=None):
            return Device.objects.create(
                name=name, site=site, device_type=device_type, role=roles[role], cluster=cluster,
            )

        cls.core = device('core-1', 'core')
        cls.sw_a = device('sw-a', 'access')
        cls.sw_b = device('sw-b', 'access')
        cls.hosts = [device(f'host-{i}', 'hypervisor', cls.cluster if i < 4 else None) for i in range(1, 5)]
        cls.ups1 = device('ups-1', 'power')
        cls.ups2 = device('ups-2', 'power')
        cls.pdu = device('pdu-1', 'power')
        cls.panel = device('pp-1', 'panel')

        h1, h2, h3, _h4 = cls.hosts
        cls.link(cls.core, cls.sw_a)
        cls.link(cls.core, cls.sw_b)
        cls.link(cls.sw_a, h1)
        cls.link(cls.sw_a, h2)
        cls.link(cls.sw_b, h2)
        cls.link_through_panel(cls.sw_b, h3, cls.panel)

        cls.feed(cls.ups1, h1)
        cls.feed(cls.ups1, h2)
        cls.feed(cls.ups2, h2)
        cls.feed(cls.ups2, cls.pdu)
        cls.feed(cls.pdu, h3)

        vm_ct = ContentType.objects.get_for_model(VirtualMachine)
        cls.vms = []
        cls.apps = []
        for i, host in enumerate(cls.hosts, start=1):
            vm = VirtualMachine.objects.create(name=f'vm-{i}', device=host, cluster=host.cluster)
            app = Application.objects.create(name=f'App {i}')
            ApplicationDeployment.objects.create(application=app, host_type=vm_ct, host_id=vm.pk)
            cls.vms.append(vm)
            cls.apps.append(app)
        cls.vm_ha = VirtualMachine.objects.create(
            name='vm-ha', device=h1, cluster=cls.cluster, custom_field_data={'failover_mode': 'ha'},
        )
        cls.app_ha = Application.objects.create(name='App HA')
        ApplicationDeployment.objects.create(application=cls.app_ha, host_type=vm_ct, host_id=cls.vm_ha.pk)

    _counter = 0

    @classmethod
    def _name(cls, prefix):
        InfraTestData._counter += 1
        return f'{prefix}{InfraTestData._counter}'

    @classmethod
    def link(cls, a, b):
        Cable(
            a_terminations=[Interface.objects.create(device=a, name=cls._name('eth'), type='1000base-t')],
            b_terminations=[Interface.objects.create(device=b, name=cls._name('eth'), type='1000base-t')],
        ).save()

    @classmethod
    def link_through_panel(cls, a, b, panel):
        rear = RearPort.objects.create(device=panel, name=cls._name('rear'), type='8p8c', positions=1)
        try:
            from dcim.models import PortMapping
        except ImportError:  # NetBox < 4.5: front port points at its rear port
            front = FrontPort.objects.create(
                device=panel, name=cls._name('front'), type='8p8c', rear_port=rear, rear_port_position=1,
            )
        else:
            front = FrontPort.objects.create(device=panel, name=cls._name('front'), type='8p8c')
            PortMapping.objects.create(
                device=panel, front_port=front, front_port_position=1, rear_port=rear, rear_port_position=1,
            )
        Cable(
            a_terminations=[Interface.objects.create(device=a, name=cls._name('eth'), type='1000base-t')],
            b_terminations=[front],
        ).save()
        Cable(
            a_terminations=[rear],
            b_terminations=[Interface.objects.create(device=b, name=cls._name('eth'), type='1000base-t')],
        ).save()

    @classmethod
    def feed(cls, source, device):
        Cable(
            a_terminations=[PowerPort.objects.create(device=device, name=cls._name('psu'))],
            b_terminations=[PowerOutlet.objects.create(device=source, name=cls._name('outlet'))],
        ).save()

    def nid(self, obj):
        prefix = {Device: 'device', VirtualMachine: 'vm', Application: 'app'}[type(obj)]
        return f'{prefix}-{obj.pk}'


class LoadInfraGraphTest(InfraTestData, TestCase):

    def test_network_neighbours_follow_cable_paths(self):
        infra = hosting.load_infra_graph(core_roles=[])
        h1, h2, h3, h4 = (h.pk for h in self.hosts)
        self.assertEqual(infra.neighbours[self.core.pk], {self.sw_a.pk, self.sw_b.pk})
        self.assertEqual(infra.neighbours[self.sw_b.pk], {self.core.pk, h2, h3})  # through the patch panel
        self.assertEqual(infra.neighbours[h2], {self.sw_a.pk, self.sw_b.pk})
        self.assertNotIn(h4, infra.neighbours)
        self.assertNotIn(self.panel.pk, infra.neighbours)
        self.assertIsNone(infra.core)

    def test_power_feeds(self):
        infra = hosting.load_infra_graph(core_roles=[])
        h1, h2, h3, h4 = (h.pk for h in self.hosts)
        self.assertEqual(infra.power_feeds[h1], [frozenset({self.ups1.pk})])
        self.assertCountEqual(infra.power_feeds[h2], [frozenset({self.ups1.pk}), frozenset({self.ups2.pk})])
        self.assertEqual(infra.power_feeds[h3], [frozenset({self.pdu.pk})])
        self.assertNotIn(h4, infra.power_feeds)

    def test_planned_cable_ignored(self):
        h4 = self.hosts[3]
        Cable(
            a_terminations=[Interface.objects.create(device=self.sw_a, name='planned-a', type='1000base-t')],
            b_terminations=[Interface.objects.create(device=h4, name='planned-b', type='1000base-t')],
            status='planned',
        ).save()
        self.assertNotIn(h4.pk, hosting.load_infra_graph(core_roles=[]).neighbours)

    def test_core_roles(self):
        self.assertEqual(hosting.load_infra_graph(core_roles=['core']).core, {self.core.pk})
        with self.settings(PLUGINS_CONFIG=_plugin_config(network_core_roles=['core'])):
            self.assertEqual(hosting.load_infra_graph().core, {self.core.pk})

    def test_query_count_does_not_grow(self):
        hosting.load_infra_graph(core_roles=['core'])  # warm the content type cache
        no_core = self.settings(PLUGINS_CONFIG=_plugin_config(network_core_roles=[]))
        with no_core, CaptureQueriesContext(connection) as small:
            hosting.impact_for_nodes([self.nid(self.sw_a)])
        for i in range(5):
            extra_sw = Device.objects.create(
                name=f'extra-sw-{i}', site=self.core.site, device_type=self.core.device_type, role=self.sw_a.role,
            )
            extra_host = Device.objects.create(
                name=f'extra-host-{i}', site=self.core.site, device_type=self.core.device_type,
                role=self.hosts[0].role, cluster=self.cluster,
            )
            self.link(self.sw_a, extra_sw)
            self.link(extra_sw, extra_host)
            self.feed(self.ups1, extra_host)
            vm = VirtualMachine.objects.create(name=f'extra-vm-{i}', device=extra_host, cluster=self.cluster)
            app = Application.objects.create(name=f'Extra {i}')
            ApplicationDeployment.objects.create(
                application=app, host_type=ContentType.objects.get_for_model(VirtualMachine), host_id=vm.pk,
            )
        with no_core, CaptureQueriesContext(connection) as large:
            result = hosting.impact_for_nodes([self.nid(self.sw_a)])
        self.assertEqual(len(result['isolated']), 11)  # host-1, 5 extra switches and their hosts
        self.assertEqual(len(small), len(large))


class InfraImpactTest(InfraTestData, TestCase):

    def impact(self, *failed, **config):
        config.setdefault('network_core_roles', [])  # independent of the instance's own setting
        with self.settings(PLUGINS_CONFIG=_plugin_config(**config)):
            return hosting.impact_for_nodes([self.nid(f) for f in failed])

    def test_single_homed_host_behind_failed_switch(self):
        h1 = self.hosts[0]
        result = self.impact(self.sw_a)
        self.assertEqual(result['isolated'], [self.nid(h1)])
        self.assertEqual(result['reasons'][self.nid(h1)], ['network: sw-a'])
        self.assertNotIn(self.nid(h1), result['down'])
        # pinned VM on the isolated host is down, the HA VM restarts elsewhere
        self.assertIn(self.nid(self.vms[0]), result['down'])
        self.assertIn(self.nid(self.apps[0]), result['down'])
        self.assertEqual(result['reasons'][self.nid(self.vms[0])], ['host-1'])
        self.assertIn(self.nid(self.vm_ha), result['degraded'])
        self.assertIn(self.nid(self.app_ha), result['degraded'])
        self.assertIn(f'cluster-{self.cluster.pk}', result['degraded'])

    def test_dual_homed_host_stays_connected(self):
        for failed in (self.sw_a, self.sw_b):
            result = self.impact(failed)
            self.assertNotIn(self.nid(self.hosts[1]), result['isolated'] + result['down'])
            self.assertNotIn(self.nid(self.apps[1]), result['down'] + result['degraded'])

    def test_patch_panel_path_isolates_host(self):
        result = self.impact(self.sw_b, network_core_roles=['core'])
        self.assertEqual(result['isolated'], [self.nid(self.hosts[2])])
        self.assertIn(self.nid(self.apps[2]), result['down'])

    def test_core_failure_with_and_without_core_roles(self):
        self.assertEqual(self.impact(self.core)['isolated'], [])
        result = self.impact(self.core, network_core_roles=['core'])
        expected = [self.nid(d) for d in (*self.hosts[:3], self.sw_a, self.sw_b)]
        self.assertCountEqual(result['isolated'], expected)
        self.assertEqual(result['reasons'][self.nid(self.sw_a)], ['network: core-1'])
        self.assertEqual(result['reasons'][self.nid(self.hosts[0])], ['network: core-1'])
        # every cluster member is cut off: the HA VM has nowhere to go
        self.assertIn(self.nid(self.vm_ha), result['down'])
        self.assertIn(f'cluster-{self.cluster.pk}', result['down'])
        self.assertNotIn(self.nid(self.vms[3]), result['down'] + result['degraded'])

    def test_single_feed_ups_failure_cascades_to_apps(self):
        dependent = Application.objects.create(name='Dependent')
        ApplicationDependency.objects.create(
            source_application=dependent, target_application=self.apps[0], dependency_type='hard',
        )
        result = self.impact(self.ups1)
        h1 = self.nid(self.hosts[0])
        self.assertIn(h1, result['down'])
        self.assertEqual(result['reasons'][h1], ['power: ups-1'])
        self.assertNotIn(self.nid(self.hosts[1]), result['down'])  # redundant feed
        self.assertIn(self.nid(self.vms[0]), result['down'])
        self.assertIn(self.nid(self.apps[0]), result['down'])
        self.assertIn(self.nid(dependent), result['down'])
        self.assertNotIn(self.nid(self.apps[1]), result['down'] + result['degraded'])

    def test_redundant_power_feeds(self):
        result = self.impact(self.ups1, self.ups2)
        for host in self.hosts[:3]:
            self.assertIn(self.nid(host), result['down'])
        self.assertIn(self.nid(self.pdu), result['down'])
        self.assertEqual(result['reasons'][self.nid(self.hosts[2])], ['power: pdu-1'])
        self.assertNotIn(self.nid(self.hosts[3]), result['down'])

    def test_ups_chain_through_pdu(self):
        result = self.impact(self.ups2)
        self.assertIn(self.nid(self.pdu), result['down'])
        self.assertIn(self.nid(self.hosts[2]), result['down'])
        self.assertIn(self.nid(self.apps[2]), result['down'])
        self.assertNotIn(self.nid(self.hosts[1]), result['down'])

    def test_host_without_cables_unaffected(self):
        for failed in (self.core, self.sw_a, self.sw_b, self.ups1, self.ups2):
            result = self.impact(failed, network_core_roles=['core'])
            affected = result['down'] + result['degraded'] + result['isolated']
            self.assertNotIn(self.nid(self.hosts[3]), affected)
            self.assertNotIn(self.nid(self.vms[3]), affected)

    def test_no_device_failed_loads_nothing(self):
        with self.assertNumQueries(0):
            self.assertEqual(hosting.infra_impact([]), {'power_down': {}, 'isolated': {}, 'names': {}})

    def test_impact_view(self):
        user = User.objects.create_user(username='reach-user', password='testpass')
        self.client.force_login(user)
        url = reverse('plugins:netbox_map:topology_impact')
        with self.settings(PLUGINS_CONFIG=_plugin_config(network_core_roles=[])):
            data = self.client.get(url, {'node': self.nid(self.sw_a)}).json()
        self.assertEqual(data['isolated'], [self.nid(self.hosts[0])])
        self.assertEqual(data['reasons'][self.nid(self.hosts[0])], ['network: sw-a'])


class AppTopologyInfraTest(InfraTestData, TestCase):

    def test_real_down_switch_isolates_host(self):
        Device.objects.filter(pk=self.sw_a.pk).update(status='offline')
        user = User.objects.create_user(username='reach-data', password='testpass')
        self.client.force_login(user)
        with self.settings(PLUGINS_CONFIG=_plugin_config(network_core_roles=[])):
            data = self.client.get(
                reverse('plugins:netbox_map:topology_app_data'), {'include_hosting': '1'},
            ).json()
        by_id = {n['id']: n for n in data['nodes']}
        host = by_id[self.nid(self.hosts[0])]
        self.assertEqual((host['host_status'], host['host_down_reasons']), ('isolated', ['network: sw-a']))
        self.assertEqual(by_id[self.nid(self.vms[0])]['host_status'], 'down')
        self.assertEqual(by_id[self.nid(self.apps[0])]['host_status'], 'down')
        self.assertEqual(by_id[self.nid(self.vm_ha)]['host_status'], 'degraded')
        self.assertNotIn('host_status', by_id[self.nid(self.apps[1])])

    def test_flag_off_unchanged(self):
        Device.objects.filter(pk=self.sw_a.pk).update(status='offline')
        user = User.objects.create_user(username='reach-data2', password='testpass')
        self.client.force_login(user)
        data = self.client.get(reverse('plugins:netbox_map:topology_app_data')).json()
        self.assertFalse(any('host_status' in n for n in data['nodes']))
