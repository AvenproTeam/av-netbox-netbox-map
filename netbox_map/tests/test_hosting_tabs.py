"""Hosting-aware object tabs (Device / VM / Cluster) and the application "Hosting stack" panel."""
from dcim.models import Device, Interface
from django.contrib.contenttypes.models import ContentType
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from users.models import ObjectPermission, User
from virtualization.models import Cluster, VirtualMachine

from netbox_map import hosting, tables
from netbox_map.models import Application, ApplicationDeployment
from netbox_map.views import ClusterApplicationsTabView, DeviceApplicationsTabView, _count_device_apps

from .test_hosting import HostingTestData, _plugin_config
from .test_hosting_reach import InfraTestData


def _hosting(enabled):
    return _plugin_config(hosting_view=enabled)


class TabTestData(HostingTestData):
    """
    ``HostingTestData`` plus:

    - vm-idle: on solo-1, failover mode "pinned", no application
    - vm-pve1: on pve-1 in cluster PVE, failover mode "ha", runs App PVE1 as standby
    - vm-float-idle: floating in PVE, no application
    """

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.vm_idle = VirtualMachine.objects.create(
            name='vm-idle', device=cls.solo, custom_field_data={'failover_mode': 'pinned'},
        )
        cls.vm_pve1 = VirtualMachine.objects.create(
            name='vm-pve1', device=cls.pve[0], cluster=cls.cluster, custom_field_data={'failover_mode': 'ha'},
        )
        cls.vm_float_idle = VirtualMachine.objects.create(name='vm-float-idle', cluster=cls.cluster)
        cls.app_pve1 = Application.objects.create(name='App PVE1')
        cls.dep_pve1 = ApplicationDeployment.objects.create(
            application=cls.app_pve1, host_type=cls.vm_ct, host_id=cls.vm_pve1.pk, role='standby', port=8443,
        )
        cls.dep_direct = ApplicationDeployment.objects.get(application=cls.app_direct)
        cls.dep_pinned = ApplicationDeployment.objects.get(application=cls.app_pinned)
        cls.dep_ha = ApplicationDeployment.objects.get(application=cls.app_ha)
        cls.dep_cloud = ApplicationDeployment.objects.get(application=cls.app_cloud)

    def login(self, superuser=True, deployment_perm=True):
        user = User.objects.create_user(username=f'tabs-{User.objects.count()}', is_superuser=superuser)
        if not superuser:
            models = [Device, VirtualMachine, Cluster] + ([ApplicationDeployment] if deployment_perm else [])
            perm = ObjectPermission.objects.create(name=f'view-{user.username}', actions=['view'])
            perm.object_types.set([ContentType.objects.get_for_model(m) for m in models])
            perm.users.add(user)
        self.client.force_login(user)
        return user

    def tab_url(self, obj):
        prefix = {Device: 'dcim:device', VirtualMachine: 'virtualization:virtualmachine',
                  Cluster: 'virtualization:cluster'}[type(obj)]
        return reverse(f'{prefix}_applications', kwargs={'pk': obj.pk})

    def get_tab(self, obj, enabled=True, **params):
        with self.settings(PLUGINS_CONFIG=_hosting(enabled)):
            return self.client.get(self.tab_url(obj), params)


class HostingQuerysetTest(TabTestData, TestCase):

    def test_deployments_on_device(self):
        self.assertEqual(
            set(hosting.deployments_on_device(self.solo)), {self.dep_direct, self.dep_pinned},
        )
        self.assertEqual(set(hosting.deployments_on_device(self.pve[0])), {self.dep_pve1})
        self.assertEqual(set(hosting.deployments_on_device(self.pve[1])), set())

    def test_deployments_on_cluster(self):
        self.assertEqual(set(hosting.deployments_on_cluster(self.cluster)), {self.dep_ha, self.dep_pve1})
        self.assertEqual(set(hosting.deployments_on_cluster(self.cloud)), {self.dep_cloud})

    def test_guest_on_member_device_without_cluster_counts_for_cluster(self):
        vm = VirtualMachine.objects.create(name='vm-member-only', device=self.pve[1])
        self.assertIn(vm, hosting.guests_on_cluster(self.cluster))

    def test_guests_without_applications(self):
        self.assertEqual(list(hosting.guests_without_applications(hosting.guests_on_device(self.solo))), [self.vm_idle])
        self.assertEqual(
            set(hosting.guests_without_applications(hosting.guests_on_cluster(self.cluster))), {self.vm_float_idle},
        )

    def test_guest_entries(self):
        entries = hosting.guest_entries(VirtualMachine.objects.all())
        self.assertEqual(
            [e['object'].name for e in entries.values()],
            sorted(vm.name for vm in VirtualMachine.objects.all()),
        )
        ha = entries[self.vm_ha.pk]
        self.assertEqual((ha['placement'], ha['host'], ha['cluster']), ('cluster', None, self.cluster))
        self.assertEqual((ha['failover_effective'], ha['failover_inferred']), ('ha', True))
        pve1 = entries[self.vm_pve1.pk]
        self.assertEqual((pve1['host'], pve1['failover_mode'], pve1['failover_inferred']), (self.pve[0], 'ha', False))
        self.assertEqual(pve1['failover_label'], 'HA')
        self.assertEqual(entries[self.vm_cloud.pk]['failover_effective'], 'cloud')
        self.assertEqual(entries[self.vm_loose.pk]['failover_effective'], 'unplaced')
        self.assertEqual(entries[self.vm_idle.pk]['failover_effective'], 'pinned')

    def test_guest_entries_strict_cluster_mode(self):
        with self.settings(PLUGINS_CONFIG=_plugin_config(cluster_failure_mode='strict')):
            entries = hosting.guest_entries(VirtualMachine.objects.filter(pk=self.vm_ha.pk))
        self.assertEqual(entries[self.vm_ha.pk]['failover_effective'], 'pinned')

    def test_deployment_rows(self):
        rows = hosting.deployment_rows(ApplicationDeployment.objects.select_related('host_type'))
        direct = rows[self.dep_direct.pk]
        self.assertEqual((direct['via'], direct['guest'], direct['guest_type'], direct['host']),
                         ('direct', self.solo, 'Device', self.solo))
        self.assertIsNone(direct['failover_effective'])
        pinned = rows[self.dep_pinned.pk]
        self.assertEqual((pinned['via'], pinned['guest'], pinned['host']), ('guest', self.vm_pinned, self.solo))
        self.assertEqual(pinned['failover_effective'], 'pinned')
        floating = rows[self.dep_ha.pk]
        self.assertEqual(
            (floating['host'], floating['cluster'], floating['placement']), (None, self.cluster, 'cluster'),
        )
        self.assertEqual(rows[self.dep_cloud.pk]['placement'], 'cloud')
        self.assertEqual(rows[self.dep_pve1.pk]['role_color'], 'yellow')

    def test_deployment_rows_query_count_is_fixed(self):
        hosting.deployment_rows(ApplicationDeployment.objects.select_related('host_type'))  # warm caches
        with CaptureQueriesContext(connection) as small:
            hosting.deployment_rows(ApplicationDeployment.objects.select_related('host_type'))
        for i in range(6):
            vm = VirtualMachine.objects.create(name=f'extra-{i}', device=self.pve[i % 3], cluster=self.cluster)
            self.deploy(Application.objects.create(name=f'Extra {i}'), vm)
            self.deploy(Application.objects.create(name=f'Extra direct {i}'), self.pve[i % 3])
            VirtualMachine.objects.create(name=f'extra-float-{i}', cluster=self.cluster)
        with CaptureQueriesContext(connection) as large:
            rows = hosting.deployment_rows(ApplicationDeployment.objects.select_related('host_type'))
        self.assertEqual(len(rows), ApplicationDeployment.objects.count())
        self.assertEqual(len(small), len(large))


class DeviceTabTest(TabTestData, TestCase):

    def test_hosting_on_lists_direct_and_guest_deployments(self):
        self.login()
        response = self.get_tab(self.solo)
        self.assertEqual(response.status_code, 200)
        table = response.context['table']
        self.assertIsInstance(table, tables.HostingDeploymentTable)
        self.assertEqual({row.record for row in table.rows}, {self.dep_direct, self.dep_pinned})
        self.assertEqual(table.hosting_rows[self.dep_direct.pk]['via'], 'direct')
        self.assertEqual(table.hosting_rows[self.dep_pinned.pk]['via'], 'guest')
        html = response.content.decode()
        self.assertIn(self.vm_pinned.get_absolute_url(), html)
        self.assertIn('Guests Without Applications', html)
        guests = response.context['hosting_guests_table']
        self.assertEqual([row.record for row in guests.rows], [self.vm_idle])
        self.assertIn('vm-idle', html)

    def test_hosting_off_is_upstream(self):
        self.login()
        response = self.get_tab(self.solo, enabled=False)
        table = response.context['table']
        self.assertIs(type(table), tables.ApplicationDeploymentTable)
        self.assertEqual([row.record for row in table.rows], [self.dep_direct])
        self.assertNotIn('hosting_guests_table', response.context)
        self.assertNotIn('Guests Without Applications', response.content.decode())

    def test_badge(self):
        with self.settings(PLUGINS_CONFIG=_hosting(True)):
            self.assertEqual(_count_device_apps(self.solo), 2)
            self.assertEqual(DeviceApplicationsTabView.tab.render(self.solo)['badge'], 2)
        with self.settings(PLUGINS_CONFIG=_hosting(False)):
            self.assertEqual(_count_device_apps(self.solo), 1)
            self.assertEqual(DeviceApplicationsTabView.tab.render(self.solo)['badge'], 1)

    def test_tab_shown_for_guests_without_apps_only_with_hosting(self):
        host = self.pve[2]
        VirtualMachine.objects.create(name='vm-idle-pve3', device=host, cluster=self.cluster)
        with self.settings(PLUGINS_CONFIG=_hosting(True)):
            self.assertEqual(DeviceApplicationsTabView.tab.render(host)['badge'], 0)
            self.assertIsNone(DeviceApplicationsTabView.tab.render(self.pve[1]))  # nothing at all
        with self.settings(PLUGINS_CONFIG=_hosting(False)):
            self.assertIsNone(DeviceApplicationsTabView.tab.render(host))

    def test_tab_on_device_page_requires_deployment_permission(self):
        url = self.tab_url(self.solo)
        self.login(superuser=False, deployment_perm=False)
        for enabled in (True, False):
            with self.settings(PLUGINS_CONFIG=_hosting(enabled)):
                self.assertNotIn(url, self.client.get(self.solo.get_absolute_url()).content.decode())
        self.login(superuser=False)
        for enabled in (True, False):
            with self.settings(PLUGINS_CONFIG=_hosting(enabled)):
                self.assertIn(url, self.client.get(self.solo.get_absolute_url()).content.decode())

    def test_rows_restricted_to_viewable_deployments(self):
        self.login(superuser=False, deployment_perm=False)
        response = self.get_tab(self.solo)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(list(response.context['table'].rows), [])
        # Guests are listed per the VM permission, which this user has
        self.assertEqual([r.record for r in response.context['hosting_guests_table'].rows], [self.vm_idle])

    def test_htmx_partial(self):
        self.login()
        with self.settings(PLUGINS_CONFIG=_hosting(True)):
            response = self.client.get(self.tab_url(self.solo), HTTP_HX_REQUEST='true')
        self.assertEqual(response.status_code, 200)
        self.assertIn(self.vm_pinned.get_absolute_url(), response.content.decode())

    def test_query_count_does_not_grow_with_rows(self):
        self.login()
        self.get_tab(self.solo)  # warm caches
        with CaptureQueriesContext(connection) as small:
            self.get_tab(self.solo)
        for i in range(8):
            vm = VirtualMachine.objects.create(name=f'solo-guest-{i}', device=self.solo)
            self.deploy(Application.objects.create(name=f'Solo App {i}'), vm)
            VirtualMachine.objects.create(name=f'solo-idle-{i}', device=self.solo)
        with CaptureQueriesContext(connection) as large:
            response = self.get_tab(self.solo)
        self.assertEqual(len(response.context['table'].rows), 10)
        self.assertEqual(len(response.context['hosting_guests_table'].rows), 9)
        self.assertEqual(len(small), len(large))


class ClusterTabTest(TabTestData, TestCase):

    def test_hosting_on_lists_guest_deployments(self):
        self.login()
        response = self.get_tab(self.cluster)
        self.assertEqual(response.status_code, 200)
        table = response.context['table']
        self.assertIsInstance(table, tables.ClusterHostingDeploymentTable)
        self.assertEqual({row.record for row in table.rows}, {self.dep_ha, self.dep_pve1})
        floating = table.hosting_rows[self.dep_ha.pk]
        self.assertIsNone(floating['host'])
        self.assertEqual(floating['failover_effective'], 'ha')
        self.assertEqual(table.hosting_rows[self.dep_pve1.pk]['host'], self.pve[0])
        self.assertEqual([r.record for r in response.context['hosting_guests_table'].rows], [self.vm_float_idle])
        html = response.content.decode()
        self.assertIn(self.pve[0].get_absolute_url(), html)

    def test_cloud_cluster(self):
        self.login()
        response = self.get_tab(self.cloud)
        rows = response.context['table'].hosting_rows
        self.assertEqual(set(rows), {self.dep_cloud.pk})
        self.assertEqual((rows[self.dep_cloud.pk]['host'], rows[self.dep_cloud.pk]['failover_effective']),
                         (None, 'cloud'))
        self.assertNotIn('hosting_guests_table', response.context)  # empty: panel not shown

    def test_badge_and_visibility(self):
        tab = ClusterApplicationsTabView.tab
        empty = Cluster.objects.create(name='Empty', type=self.cluster.type)
        with self.settings(PLUGINS_CONFIG=_hosting(True)):
            self.assertEqual(tab.render(self.cluster)['badge'], 2)
            self.assertEqual(tab.render(self.cloud)['badge'], 1)
            self.assertIsNone(tab.render(empty))
            VirtualMachine.objects.create(name='vm-empty-idle', cluster=empty)
            self.assertEqual(tab.render(empty)['badge'], 0)  # guests without apps
        with self.settings(PLUGINS_CONFIG=_hosting(False)):
            self.assertIsNone(tab.render(self.cluster))

    def test_hosting_off_404(self):
        self.login()
        self.assertEqual(self.get_tab(self.cluster, enabled=False).status_code, 404)

    def test_tab_on_cluster_page(self):
        url = self.tab_url(self.cluster)
        self.login(superuser=False, deployment_perm=False)
        with self.settings(PLUGINS_CONFIG=_hosting(True)):
            self.assertNotIn(url, self.client.get(self.cluster.get_absolute_url()).content.decode())
        self.login(superuser=False)
        with self.settings(PLUGINS_CONFIG=_hosting(True)):
            self.assertIn(url, self.client.get(self.cluster.get_absolute_url()).content.decode())
        with self.settings(PLUGINS_CONFIG=_hosting(False)):
            self.assertNotIn(url, self.client.get(self.cluster.get_absolute_url()).content.decode())

    def test_query_count_does_not_grow_with_rows(self):
        self.login()
        self.get_tab(self.cluster)
        with CaptureQueriesContext(connection) as small:
            self.get_tab(self.cluster)
        for i in range(8):
            vm = VirtualMachine.objects.create(name=f'pve-guest-{i}', cluster=self.cluster,
                                               device=self.pve[i % 3] if i % 2 else None)
            self.deploy(Application.objects.create(name=f'PVE App {i}'), vm)
            VirtualMachine.objects.create(name=f'pve-idle-{i}', cluster=self.cluster)
        with CaptureQueriesContext(connection) as large:
            response = self.get_tab(self.cluster)
        self.assertEqual(len(response.context['table'].rows), 10)
        self.assertEqual(len(small), len(large))


class VMTabTest(TabTestData, TestCase):

    def test_placement_panel(self):
        self.login()
        response = self.get_tab(self.vm_ha)
        self.assertEqual(response.status_code, 200)
        placement = response.context['hosting_placement']
        self.assertEqual((placement['host'], placement['cluster']), (None, self.cluster))
        self.assertEqual((placement['failover_mode'], placement['failover_effective']), (None, 'ha'))
        html = response.content.decode()
        self.assertIn('Effective Failover', html)
        self.assertIn('Floating in cluster', html)
        # The table itself is unchanged
        self.assertIs(type(response.context['table']), tables.ApplicationDeploymentTable)
        self.assertEqual([r.record for r in response.context['table'].rows], [self.dep_ha])

    def test_placement_with_explicit_mode(self):
        self.login()
        placement = self.get_tab(self.vm_pve1).context['hosting_placement']
        self.assertEqual((placement['host'], placement['failover_mode'], placement['failover_inferred']),
                         (self.pve[0], 'ha', False))

    def test_hosting_off(self):
        self.login()
        response = self.get_tab(self.vm_ha, enabled=False)
        self.assertNotIn('hosting_placement', response.context)
        self.assertNotIn('Effective Failover', response.content.decode())
        self.assertEqual([r.record for r in response.context['table'].rows], [self.dep_ha])


class ApplicationHostingStackTest(TabTestData, TestCase):

    def get_app(self, app, enabled=True):
        with self.settings(PLUGINS_CONFIG=_hosting(enabled)):
            return self.client.get(app.get_absolute_url())

    def test_stack_rows(self):
        cases = {
            self.app_direct: ('direct', self.solo, self.solo, None, None),
            self.app_pinned: ('guest', self.vm_pinned, self.solo, None, 'pinned'),
            self.app_ha: ('guest', self.vm_ha, None, self.cluster, 'ha'),
            self.app_cloud: ('guest', self.vm_cloud, None, self.cloud, 'cloud'),
            self.app_loose: ('guest', self.vm_loose, None, None, 'unplaced'),
            self.app_pve1: ('guest', self.vm_pve1, self.pve[0], self.cluster, 'ha'),
        }
        for app, expected in cases.items():
            (row,) = hosting.hosting_stack_for_application(app)
            self.assertEqual(
                (row['via'], row['guest'], row['host'], row['cluster'], row['failover_effective']), expected, app,
            )

    def test_primaries_first(self):
        self.deploy(self.app_pve1, self.vm_pinned)  # primary
        stack = hosting.hosting_stack_for_application(self.app_pve1)
        self.assertEqual([row['deployment'].role for row in stack], ['primary', 'standby'])

    def test_panel_on_and_off(self):
        self.login()
        response = self.get_app(self.app_ha)
        self.assertEqual(len(response.context['hosting_stack']), 1)
        html = response.content.decode()
        self.assertIn('Hosting Stack', html)
        self.assertIn(self.cluster.get_absolute_url(), html)
        self.assertIn('Floating', html)
        response = self.get_app(self.app_ha, enabled=False)
        self.assertNotIn('hosting_stack', response.context)
        self.assertNotIn('Hosting Stack', response.content.decode())

    def test_unplaced_and_direct(self):
        self.login()
        self.assertIn('Unplaced', self.get_app(self.app_loose).content.decode())
        html = self.get_app(self.app_direct).content.decode()
        self.assertIn('direct on device', html)
        self.assertIn(self.solo.get_absolute_url(), html)


class FirstHopTest(InfraTestData, TestCase):
    """First-hop network devices on the infra fixture (patch panel, dual homing, LAG)."""

    def test_first_hops(self):
        h1, h2, h3, h4 = self.hosts
        hops = hosting.first_hop_devices([h.pk for h in self.hosts])
        names = {pk: [hop['device'].name for hop in value] for pk, value in hops.items()}
        self.assertEqual(names[h1.pk], ['sw-a'])
        self.assertEqual(names[h2.pk], ['sw-a', 'sw-b'])
        self.assertEqual(names[h3.pk], ['sw-b'])  # through the patch panel
        self.assertNotIn(h4.pk, hops)
        self.assertEqual(hosting.first_hop_devices([]), {})

    def test_lag_name_shown(self):
        h4 = self.hosts[3]
        lag = Interface.objects.create(device=h4, name='bond0', type='lag')
        for _ in range(2):
            self.link(h4, self.core)
        members = Interface.objects.filter(device=h4).exclude(pk=lag.pk)
        members.update(lag=lag)
        (hop,) = hosting.first_hop_devices([h4.pk])[h4.pk]
        self.assertEqual((hop['device'], hop['interfaces']), (self.core, ['bond0']))

    def test_planned_cable_ignored(self):
        from dcim.models import Cable

        h4 = self.hosts[3]
        Cable(
            a_terminations=[Interface.objects.create(device=self.sw_a, name='planned-a', type='1000base-t')],
            b_terminations=[Interface.objects.create(device=h4, name='planned-b', type='1000base-t')],
            status='planned',
        ).save()
        self.assertEqual(hosting.first_hop_devices([h4.pk]), {})

    def test_stack_uplinks(self):
        (row,) = hosting.hosting_stack_for_application(self.apps[2])  # vm-3 on host-3
        self.assertEqual(row['host'], self.hosts[2])
        self.assertEqual([hop['device'] for hop in row['uplinks']], [self.sw_b])
        self.assertEqual(row['cluster'], self.cluster)

    def test_stack_page_shows_first_hops(self):
        self.client.force_login(User.objects.create_user(username='hop-user', is_superuser=True))
        with self.settings(PLUGINS_CONFIG=_hosting(True)):
            html = self.client.get(self.apps[1].get_absolute_url()).content.decode()
        self.assertIn(self.sw_a.get_absolute_url(), html)
        self.assertIn(self.sw_b.get_absolute_url(), html)

    def test_stack_query_count_does_not_grow(self):
        app = self.apps[0]
        ApplicationDeployment.objects.create(
            application=app, host_type=ContentType.objects.get_for_model(Device), host_id=self.sw_a.pk,
        )
        hosting.hosting_stack_for_application(app)
        with CaptureQueriesContext(connection) as small:
            hosting.hosting_stack_for_application(app)
        for host in self.hosts[1:]:
            vm = VirtualMachine.objects.create(name=f'{host.name}-extra', device=host, cluster=host.cluster)
            ApplicationDeployment.objects.create(
                application=app, host_type=ContentType.objects.get_for_model(VirtualMachine), host_id=vm.pk,
            )
        ApplicationDeployment.objects.create(
            application=app, host_type=ContentType.objects.get_for_model(Device), host_id=self.sw_b.pk,
        )
        with CaptureQueriesContext(connection) as large:
            stack = hosting.hosting_stack_for_application(app)
        self.assertEqual(len(stack), 6)
        self.assertEqual(len(small), len(large))
