"""Back-end pieces used by the hosting UI (topology_hosting.js)."""
from dcim.models import Device
from django.test import TestCase
from django.urls import reverse
from users.models import User

from netbox_map import hosting

from .test_hosting import HostingTestData, _plugin_config


class TopologyPageFlagTest(TestCase):

    def setUp(self):
        self.user = User.objects.create_user(username='ui-user', password='testpass', is_superuser=True)
        self.client.force_login(self.user)
        self.url = reverse('plugins:netbox_map:topology')

    def test_flag_off_renders_no_hosting_ui(self):
        with self.settings(PLUGINS_CONFIG=_plugin_config(hosting_view=False)):
            response = self.client.get(self.url, {'mode': 'hosting'})
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.context['hosting_view'])
        html = response.content.decode()
        for marker in ('topology_hosting.js', 'topology_hosting.css', 'mode-hosting', 'legend-hosting',
                       'data-hosting-view', 'data-impact-url', 'hosting-guests-toggle', 'hosting-stats'):
            self.assertNotIn(marker, html)

    def test_flag_on_renders_hosting_ui(self):
        with self.settings(PLUGINS_CONFIG=_plugin_config(hosting_view=True)):
            response = self.client.get(self.url, {'mode': 'hosting'})
        self.assertTrue(response.context['hosting_view'])
        html = response.content.decode()
        for marker in ('topology_hosting.js', 'topology_hosting.css', 'id="mode-hosting"', 'id="legend-hosting"',
                       'data-hosting-view="1"', reverse('plugins:netbox_map:topology_impact'),
                       'id="hosting-guests-toggle"', 'id="hosting-stats"'):
            self.assertIn(marker, html)
        self.assertIn('data-topology-mode="hosting"', html)


class HostingUiDataTest(HostingTestData, TestCase):

    def setUp(self):
        self.user = User.objects.create_user(username='ui-data', password='testpass')
        self.client.force_login(self.user)

    def test_vm_node_has_host_name(self):
        nodes = {n['id']: n for n in hosting.build_hosting_graph(
            hosting.ApplicationDeployment.objects.select_related('application'))['nodes']}
        self.assertEqual(nodes[f'vm-{self.vm_pinned.pk}']['host_device'], 'solo-1')
        self.assertEqual(nodes[f'vm-{self.vm_ha.pk}']['host_device'], '')

    def test_app_ids_on_devices(self):
        self.assertEqual(hosting.app_ids_on_devices([]), set())
        self.assertEqual(
            hosting.app_ids_on_devices([self.solo.pk]), {self.app_pinned.pk, self.app_direct.pk},
        )
        # A cluster member brings in the VMs floating in its cluster
        self.assertEqual(hosting.app_ids_on_devices([self.pve[0].pk]), {self.app_ha.pk})

    def test_device_ids_filter_with_hosting(self):
        url = reverse('plugins:netbox_map:topology_app_data')
        params = {'device_ids': str(self.solo.pk)}
        plain = self.client.get(url, params).json()
        self.assertEqual(
            {n['id'] for n in plain['nodes'] if n['node_type'] == 'application'}, {f'app-{self.app_direct.pk}'},
        )
        with_hosting = self.client.get(url, {**params, 'include_hosting': '1'}).json()
        self.assertEqual(
            {n['id'] for n in with_hosting['nodes'] if n['node_type'] == 'application'},
            {f'app-{self.app_direct.pk}', f'app-{self.app_pinned.pk}'},
        )

    def test_impact_names(self):
        data = self.client.get(
            reverse('plugins:netbox_map:topology_impact'), {'node': f'device-{self.solo.pk}'},
        ).json()
        self.assertEqual(data['names'], {
            f'app-{self.app_pinned.pk}': 'App Pinned',
            f'app-{self.app_direct.pk}': 'App Direct',
            f'vm-{self.vm_pinned.pk}': 'vm-pinned',
            f'device-{self.solo.pk}': 'solo-1',
        })

    def test_impact_names_include_devices_outside_the_hosting_graph(self):
        spare = Device.objects.create(
            name='spare-1', site=self.solo.site, device_type=self.solo.device_type, role=self.solo.role,
        )
        data = self.client.get(reverse('plugins:netbox_map:topology_impact'), {'node': f'device-{spare.pk}'}).json()
        self.assertEqual(data['names'], {f'device-{spare.pk}': 'spare-1'})
        self.assertEqual(data['down'], [f'device-{spare.pk}'])
