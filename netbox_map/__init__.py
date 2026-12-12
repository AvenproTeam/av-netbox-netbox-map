from netbox.plugins import PluginConfig


class MapConfig(PluginConfig):
    name = 'netbox_map'
    verbose_name = 'NetBox Map'
    author = 'Christian Rose'
    description = 'Interactive floor plan visualization for NetBox sites'
    version = '0.12.0'
    base_url = 'map'
    min_version = '4.5.0'
    default_settings = {
        'default_grid_width': 20,
        'default_grid_height': 20,
        'default_tile_size': 60,
        # Hosting chain (app -> VM -> host / cluster). `hosting_view` is the UI
        # feature flag; `cluster_failure_mode` is "ha" (a VM floating in a
        # cluster is degraded until every member host is down) or "strict"
        # (down as soon as one member host is down).
        'hosting_view': False,
        'cluster_failure_mode': 'ha',
        # VM custom field (select: ha / manual / pinned) telling what happens to
        # a VM when its host fails. Created on `migrate` unless
        # `manage_vm_failover_field` is False; read whenever it exists.
        'vm_failover_field': 'failover_mode',
        'manage_vm_failover_field': True,
        # Device role slugs forming the network core. A failed device isolates
        # the hosts that can no longer reach a live core device; when empty,
        # the largest part of the network that is left counts as the core.
        'network_core_roles': [],
    }

    def ready(self):
        super().ready()
        from . import (
            dashboard,  # noqa: F401 — registers dashboard widgets
            signals,  # noqa: F401
        )


config = MapConfig
