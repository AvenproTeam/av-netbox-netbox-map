"""
Hosting chain: application -> virtual machine -> host device or cluster.

Pure helpers (no views) used by the application topology endpoints:

- ``resolve_placement(vm)`` classifies where a VM runs (pinned / cluster /
  cloud / unplaced) from NetBox data alone.
- ``build_hosting_graph(deployments)`` returns VM, cluster and host device
  nodes plus ``deployed_on`` / ``runs_on`` / ``cluster_member`` edges in the
  same node/edge dict format as the topology data views.
- ``compute_impact(failed_node_ids, graph)`` propagates a failure through
  the hosting chain and the app->app dependency graph.
- ``load_infra_graph()`` / ``compute_infra_reach()`` extend a device failure
  over the infrastructure: devices cut off from the network core
  (``isolated``) and devices whose every power feed is gone (power down).
  ``infra_impact()`` combines both for the views.
- ``deployments_on_device()`` / ``deployments_on_cluster()``,
  ``guest_entries()``, ``deployment_rows()`` and
  ``hosting_stack_for_application()`` feed the object tabs and the
  application "Hosting stack" panel (bulk queries, no per-row lookups).

A VM's optional "failover mode" custom field (``ha`` / ``manual`` /
``pinned``, created by ``ensure_vm_failover_field``) separates where the VM
runs now (``vm.device``) from what happens when that host fails. Without it
the mode is inferred: device set = pinned, cluster only = per
``cluster_failure_mode``.

``classify_by_roles`` and ``cascade_dependencies`` hold the primary /
replica / standby rules and the app->app cascade shared with
``AppTopologyDataView``.
"""
from collections import deque, namedtuple

from dcim.models import Device
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import FieldDoesNotExist
from django.db.models import Q
from virtualization.models import Cluster, VirtualMachine

from .choices import DeploymentRoleChoices
from .models import Application, ApplicationDependency, ApplicationDeployment

__all__ = (
    'CLUSTER_FAILURE_MODES',
    'DOWN_STATUSES',
    'FAILOVER_ROLES',
    'PLACEMENT_CLOUD',
    'PLACEMENT_CLUSTER',
    'PLACEMENT_PINNED',
    'PLACEMENT_UNPLACED',
    'Placement',
    'app_ids_on_devices',
    'apply_hosting_to_app_topology',
    'build_hosting_graph',
    'cascade_dependencies',
    'classify_by_roles',
    'compute_impact',
    'compute_infra_reach',
    'deployment_rows',
    'deployments_on_cluster',
    'deployments_on_device',
    'device_node',
    'effective_failover_mode',
    'ensure_vm_failover_field',
    'first_hop_devices',
    'get_cluster_failure_mode',
    'get_network_core_roles',
    'guest_entries',
    'guest_scope',
    'guests_on_cluster',
    'guests_on_device',
    'guests_without_applications',
    'hosting_stack_for_application',
    'hosting_view_enabled',
    'impact_for_nodes',
    'infra_impact',
    'load_infra_graph',
    'parse_node_id',
    'resolve_placement',
    'vm_failover_mode',
)

# Object statuses (Device and VirtualMachine) that count as "host is down".
DOWN_STATUSES = frozenset({'offline', 'failed', 'decommissioning'})
# Deployment roles that only take over when the primaries are gone.
FAILOVER_ROLES = frozenset({'standby', 'replica'})

PLACEMENT_PINNED = 'pinned'
PLACEMENT_CLUSTER = 'cluster'
PLACEMENT_CLOUD = 'cloud'
PLACEMENT_UNPLACED = 'unplaced'

CLUSTER_FAILURE_HA = 'ha'
CLUSTER_FAILURE_STRICT = 'strict'
CLUSTER_FAILURE_MODES = (CLUSTER_FAILURE_HA, CLUSTER_FAILURE_STRICT)

FAILOVER_HA = 'ha'
FAILOVER_MANUAL = 'manual'
FAILOVER_PINNED = 'pinned'
FAILOVER_MODES = (FAILOVER_HA, FAILOVER_MANUAL, FAILOVER_PINNED)
FAILOVER_CHOICE_SET_NAME = 'VM failover modes'
FAILOVER_CHOICES = [
    [FAILOVER_HA, 'HA (automatic restart on another host)'],
    [FAILOVER_MANUAL, 'Manual (can be restarted on another host by hand)'],
    [FAILOVER_PINNED, 'Pinned (bound to its host)'],
]

NODE_PREFIXES = ('app', 'vm', 'device', 'cluster')

Placement = namedtuple('Placement', ('kind', 'device_id', 'cluster_id'))
# Device-level infrastructure: network neighbours, power feeds and core devices
InfraGraph = namedtuple('InfraGraph', ('neighbours', 'power_feeds', 'core'))


def _vm_has_type():
    """``VirtualMachine.virtual_machine_type`` exists from NetBox 4.7 on."""
    try:
        VirtualMachine._meta.get_field('virtual_machine_type')
    except FieldDoesNotExist:
        return False
    return True


def _plugin_setting(name, default):
    from netbox.plugins import get_plugin_config

    return get_plugin_config('netbox_map', name, default)


def hosting_view_enabled():
    """UI feature flag (plugin setting ``hosting_view``)."""
    return bool(_plugin_setting('hosting_view', False))


def get_cluster_failure_mode():
    mode = _plugin_setting('cluster_failure_mode', CLUSTER_FAILURE_HA)
    return mode if mode in CLUSTER_FAILURE_MODES else CLUSTER_FAILURE_HA


def get_network_core_roles():
    """Device role slugs that define the network core (empty: largest component wins)."""
    roles = _plugin_setting('network_core_roles', []) or []
    if isinstance(roles, str):
        roles = [roles]
    return [str(r) for r in roles]


def get_failover_field_name():
    return _plugin_setting('vm_failover_field', 'failover_mode') or ''


def ensure_vm_failover_field():
    """
    Create the VM failover mode custom field and its choice set if missing.

    Called from a ``post_migrate`` handler, so no migration file is needed.
    Idempotent: an existing field or choice set (possibly edited by an admin)
    is left untouched; nothing is ever deleted. Skipped when the
    ``manage_vm_failover_field`` setting is False. Returns the field or None.
    """
    if not _plugin_setting('manage_vm_failover_field', True):
        return None
    name = get_failover_field_name()
    if not name:
        return None

    from core.models import ObjectType
    from extras.choices import CustomFieldTypeChoices
    from extras.models import CustomField, CustomFieldChoiceSet

    field = CustomField.objects.filter(name=name).first()
    if field is not None:
        return field
    choice_set, _created = CustomFieldChoiceSet.objects.get_or_create(
        name=FAILOVER_CHOICE_SET_NAME,
        defaults={
            'extra_choices': FAILOVER_CHOICES,
            'description': 'What happens to a VM when its host fails (netbox-map)',
        },
    )
    field, created = CustomField.objects.get_or_create(
        name=name,
        defaults={
            'label': 'Failover mode',
            'group_name': 'Hosting',
            'type': CustomFieldTypeChoices.TYPE_SELECT,
            'choice_set': choice_set,
            'required': False,
            'description': 'What happens to this VM when its host fails (used by netbox-map impact analysis)',
        },
    )
    if created:
        field.object_types.set([ObjectType.objects.get_for_model(VirtualMachine)])
    return field


def vm_failover_mode(vm, field_name=None):
    """Explicit failover mode of a VM, or None when unset, invalid or the field does not exist."""
    if field_name is None:
        field_name = get_failover_field_name()
    value = (vm.custom_field_data or {}).get(field_name) if field_name else None
    return value if value in FAILOVER_MODES else None


def effective_failover_mode(explicit, placement_kind, cluster_failure_mode=CLUSTER_FAILURE_HA):
    """
    Failover behaviour after inference: ``ha``, ``manual``, ``pinned``,
    ``cloud`` or ``unplaced``. Cloud and unplaced VMs keep that kind whatever
    the explicit mode (no physical host to fail). Unset mode: a VM with a
    device is pinned; a VM floating in a cluster is ``ha`` or, with
    ``cluster_failure_mode="strict"``, ``pinned`` (down when any member is down).
    """
    if placement_kind in (PLACEMENT_CLOUD, PLACEMENT_UNPLACED):
        return placement_kind
    if explicit in FAILOVER_MODES:
        return explicit
    if placement_kind == PLACEMENT_PINNED:
        return FAILOVER_PINNED
    return FAILOVER_HA if cluster_failure_mode == CLUSTER_FAILURE_HA else FAILOVER_PINNED


def parse_node_id(node_id):
    """Split ``'vm-12'`` into ``('vm', 12)``; return None when malformed."""
    prefix, sep, pk = str(node_id).rpartition('-')
    if not sep or prefix not in NODE_PREFIXES or not pk.isdigit():
        return None
    return prefix, int(pk)


#
# Shared role / cascade rules
#

def classify_by_roles(host_roles, down_hosts):
    """
    Classify one application from the state of the hosts it is deployed on.

    ``host_roles`` is a list of ``(host_key, role)``; ``down_hosts`` maps the
    host keys that are down to a display name. Returns ``(status, reasons)``
    where status is ``'down'``, ``'degraded'`` or None (no host down):

    - all primaries and all failovers (replica/standby) down -> down
    - anything less -> degraded
    """
    primaries = [key for key, role in host_roles if role not in FAILOVER_ROLES]
    failovers = [key for key, role in host_roles if role in FAILOVER_ROLES]
    down_primary_names = [down_hosts[key] for key in primaries if key in down_hosts]
    down_failover_names = [down_hosts[key] for key in failovers if key in down_hosts]

    if not down_primary_names and not down_failover_names:
        return None, []

    all_primaries_down = len(down_primary_names) == len(primaries) if primaries else True
    all_failovers_down = len(down_failover_names) == len(failovers) if failovers else True
    status = 'down' if all_primaries_down and all_failovers_down else 'degraded'
    return status, down_primary_names + down_failover_names


def cascade_dependencies(app_nodes, dependencies):
    """
    Propagate ``host_status`` over app->app dependencies (BFS, cycle-safe).

    ``app_nodes`` maps a key to a mutable node dict with ``name`` and an
    optional ``host_status`` ('down' / 'degraded'). ``dependencies`` is an
    iterable of ``(source_key, target_key, dependency_type)`` where source
    DEPENDS ON target. A hard dependency on a down app makes the dependent
    down; anything else makes it degraded. Status only escalates. Reasons are
    collected in ``dep_down_reasons``; ``host_down`` is never touched.
    """
    reverse_deps = {}
    for source_key, target_key, dep_type in dependencies:
        reverse_deps.setdefault(target_key, []).append((source_key, dep_type))

    queue = deque()
    for key_seed, node_seed in app_nodes.items():
        if node_seed.get('host_status') in ('down', 'degraded'):
            queue.append(key_seed)

    max_iterations = len(app_nodes) * 3  # cycle safety
    iterations = 0
    while queue and iterations < max_iterations:
        iterations += 1
        current_key = queue.popleft()
        current_node = app_nodes.get(current_key)
        if not current_node:
            continue
        current_status = current_node.get('host_status', 'healthy')
        if current_status == 'healthy':
            continue
        reason = current_node['name']

        for dependent_key, dep_type in reverse_deps.get(current_key, []):
            dep_node = app_nodes.get(dependent_key)
            if not dep_node:
                continue

            new_status = 'down' if (current_status == 'down' and dep_type == 'hard') else 'degraded'

            existing = dep_node.get('host_status', 'healthy')
            escalated = False
            if existing == 'down':
                pass  # already worst
            elif new_status == 'down':
                dep_node['host_status'] = 'down'
                escalated = True
            elif existing == 'healthy':
                dep_node['host_status'] = 'degraded'
                escalated = True

            if 'dep_down_reasons' not in dep_node:
                dep_node['dep_down_reasons'] = []
            if reason not in dep_node['dep_down_reasons']:
                dep_node['dep_down_reasons'].append(reason)

            # Re-enqueue on escalation (handles cycles correctly)
            if escalated:
                queue.append(dependent_key)


#
# Placement and graph building
#

def resolve_placement(vm, cluster_members=None):
    """
    Return the ``Placement`` (where the VM runs now) of a VirtualMachine.

    - ``pinned``: ``vm.device`` is set (runs on that host; whether it can
      move elsewhere is the failover mode, see ``effective_failover_mode``)
    - ``cluster``: ``vm.cluster`` is set, no device, and the cluster has member devices
    - ``cloud``: ``vm.cluster`` is set, no device, and the cluster has no member devices
    - ``unplaced``: neither device nor cluster

    ``cluster_members`` (cluster pk -> iterable of device pks) avoids a query
    per VM when resolving many VMs.
    """
    if vm.device_id:
        return Placement(PLACEMENT_PINNED, vm.device_id, vm.cluster_id)
    if vm.cluster_id:
        if cluster_members is not None:
            has_members = bool(cluster_members.get(vm.cluster_id))
        else:
            has_members = Device.objects.filter(cluster_id=vm.cluster_id).exists()
        kind = PLACEMENT_CLUSTER if has_members else PLACEMENT_CLOUD
        return Placement(kind, None, vm.cluster_id)
    return Placement(PLACEMENT_UNPLACED, None, None)


def device_node(device):
    """Device node dict as emitted by the application topology view."""
    return {
        'id': f'device-{device.pk}',
        'device_id': device.pk,
        'node_type': 'device',
        'name': device.name or str(device),
        'role': device.role.name if device.role else '',
        'role_slug': device.role.slug if device.role else '',
        'role_color': f'#{device.role.color}' if device.role and device.role.color else '#6c757d',
        'device_type': str(device.device_type) if device.device_type else '',
        'status': device.get_status_display(),
        'status_value': device.status,
        'site': device.site.name if device.site else '',
        'rack': device.rack.name if device.rack else '',
        'url': device.get_absolute_url(),
        'ports': [],
        'interface_count': 0,
    }


def _vm_node(vm, placement, failover_mode, failover_effective):
    vm_type = getattr(vm, 'virtual_machine_type', None) if _vm_has_type() else None
    return {
        'id': f'vm-{vm.pk}',
        'vm_id': vm.pk,
        'node_type': 'vm',
        'name': vm.name,
        'status': vm.get_status_display(),
        'status_value': vm.status,
        'url': vm.get_absolute_url(),
        'vm_type': str(vm_type) if vm_type else '',
        'role': vm.role.name if vm.role else '',
        'role_color': f'#{vm.role.color}' if vm.role and vm.role.color else '#6c757d',
        'cluster': vm.cluster.name if vm.cluster else '',
        'cluster_id': vm.cluster_id,
        'placement': placement.kind,
        'host_device_id': placement.device_id,
        'host_device': (vm.device.name or str(vm.device)) if vm.device_id else '',
        'failover_mode': failover_mode,
        'failover_mode_effective': failover_effective,
        'site': vm.site.name if vm.site else '',
        'ports': [],
    }


def _cluster_node(cluster, member_count):
    return {
        'id': f'cluster-{cluster.pk}',
        'cluster_id': cluster.pk,
        'node_type': 'cluster',
        'name': cluster.name,
        'status': cluster.get_status_display(),
        'status_value': cluster.status,
        'url': cluster.get_absolute_url(),
        'cluster_type': cluster.type.name if cluster.type else '',
        'member_count': member_count,
        'cloud': member_count == 0,
        'ports': [],
    }


def _hosting_edge(edge_id, edge_type, source, target, color, label):
    return {
        'id': edge_id,
        'edge_type': edge_type,
        'source': source,
        'target': target,
        'source_port': None,
        'target_port': None,
        'directed': True,
        'color': color,
        'label': label,
        'cable_type': label,
        'cable_id': edge_id,
    }


def build_hosting_graph(deployments, cluster_failure_mode=None, guests=None, guests_on_hosts=False):
    """
    Build hosting nodes and edges for an iterable of ApplicationDeployment.

    Returns ``{'nodes': [...], 'edges': [...]}`` with ``vm``, ``cluster`` and
    ``device`` nodes (every device referenced: direct deployment hosts,
    current VM hosts and cluster members) and these edges:

    - ``deployed_on``: app -> vm, app -> device (carries the raw ``role``)
    - ``runs_on``: vm -> device (current host) or vm -> cluster (no host)
    - ``failover_to``: vm -> cluster for a VM with a host and effective
      failover mode ``ha``
    - ``cluster_member``: cluster -> device

    A VM's cluster (and its members) is included when the VM has no host or
    its effective failover mode is ``ha`` / ``manual``.

    Guests (VMs / LXCs) with no deployment are added when asked:

    - ``guests``: a ``Q`` on VirtualMachine selecting extra VMs to include
    - ``guests_on_hosts``: also include every VM whose device or cluster is
      already in the graph built from the deployments (its direct hosts,
      VM hosts, clusters and their member devices)

    Extra VMs get the same node fields and hosting edges as the others and
    bring in their own hosts / clusters. Without either option the output is
    exactly the deployment-only graph.

    Uses a fixed number of queries regardless of the number of objects
    (one more with ``guests_on_hosts``).
    Application nodes are not included (the caller owns them).
    """
    deployments = list(deployments)
    device_ct = ContentType.objects.get_for_model(Device)
    vm_ct = ContentType.objects.get_for_model(VirtualMachine)

    direct_device_ids = {d.host_id for d in deployments if d.host_type_id == device_ct.pk}
    vm_ids = {d.host_id for d in deployments if d.host_type_id == vm_ct.pk}

    vm_related = ['cluster', 'role', 'site', 'device__device_type__manufacturer']
    if _vm_has_type():
        vm_related.append('virtual_machine_type')
    vm_q = Q(pk__in=vm_ids)
    if guests is not None and not guests_on_hosts:
        vm_q |= guests  # one query for deployed VMs and extra guests
    vms = {vm.pk: vm for vm in VirtualMachine.objects.filter(vm_q).select_related(*vm_related)}

    if cluster_failure_mode is None:
        cluster_failure_mode = get_cluster_failure_mode()
    field_name = get_failover_field_name()

    def hosts_of(vm_map, modes):
        pinned = {vm.device_id for vm in vm_map.values() if vm.device_id}
        clusters = {
            vm.cluster_id for pk, vm in vm_map.items()
            if vm.cluster_id and (not vm.device_id or modes[pk] in (FAILOVER_HA, FAILOVER_MANUAL))
        }
        return pinned, clusters

    explicit_modes = {pk: vm_failover_mode(vm, field_name) for pk, vm in vms.items()}
    pinned_device_ids, cluster_ids = hosts_of(vms, explicit_modes)

    if guests_on_hosts:
        # Guests on the hosts / clusters the deployments already brought in
        extra_q = Q(device_id__in=direct_device_ids | pinned_device_ids)
        extra_q |= Q(cluster_id__in=cluster_ids) | Q(device__cluster_id__in=cluster_ids)
        if guests is not None:
            extra_q |= guests
        vms.update(
            (vm.pk, vm)
            for vm in VirtualMachine.objects.filter(extra_q).exclude(pk__in=list(vms)).select_related(*vm_related)
        )
        explicit_modes = {pk: vm_failover_mode(vm, field_name) for pk, vm in vms.items()}
        pinned_device_ids, cluster_ids = hosts_of(vms, explicit_modes)

    devices = {}
    if direct_device_ids or pinned_device_ids or cluster_ids:
        devices = {
            dev.pk: dev
            for dev in Device.objects.filter(
                Q(pk__in=direct_device_ids | pinned_device_ids) | Q(cluster_id__in=cluster_ids)
            ).select_related('device_type__manufacturer', 'role', 'site', 'rack').order_by('pk')
        }
    cluster_members = {cid: [] for cid in cluster_ids}
    for dev in devices.values():
        if dev.cluster_id in cluster_members:
            cluster_members[dev.cluster_id].append(dev.pk)
    clusters = {
        c.pk: c for c in Cluster.objects.filter(pk__in=cluster_ids).select_related('type')
    } if cluster_ids else {}

    nodes = []
    edges = []

    for pk in sorted(devices):
        nodes.append(device_node(devices[pk]))

    for cid in sorted(clusters):
        nodes.append(_cluster_node(clusters[cid], len(cluster_members[cid])))
        for dev_pk in cluster_members[cid]:
            edges.append(_hosting_edge(
                f'member-{cid}-{dev_pk}', 'cluster_member', f'cluster-{cid}', f'device-{dev_pk}',
                '#a78bfa', 'Member',
            ))

    for pk in sorted(vms):
        vm = vms[pk]
        placement = resolve_placement(vm, cluster_members)
        effective = effective_failover_mode(explicit_modes[pk], placement.kind, cluster_failure_mode)
        nodes.append(_vm_node(vm, placement, explicit_modes[pk], effective))
        if placement.kind == PLACEMENT_PINNED and placement.device_id in devices:
            edges.append(_hosting_edge(
                f'runs-vm-{pk}-device-{placement.device_id}', 'runs_on', f'vm-{pk}',
                f'device-{placement.device_id}', '#94a3b8', 'Runs on',
            ))
            if effective == FAILOVER_HA and placement.cluster_id in clusters:
                edges.append(_hosting_edge(
                    f'failover-vm-{pk}-cluster-{placement.cluster_id}', 'failover_to', f'vm-{pk}',
                    f'cluster-{placement.cluster_id}', '#94a3b8', 'Fails over to',
                ))
        elif placement.kind in (PLACEMENT_CLUSTER, PLACEMENT_CLOUD) and placement.cluster_id in clusters:
            edges.append(_hosting_edge(
                f'runs-vm-{pk}-cluster-{placement.cluster_id}', 'runs_on', f'vm-{pk}',
                f'cluster-{placement.cluster_id}', '#94a3b8', 'Runs on',
            ))

    for dep in deployments:
        if dep.host_type_id == vm_ct.pk and dep.host_id in vms:
            target = f'vm-{dep.host_id}'
        elif dep.host_type_id == device_ct.pk and dep.host_id in devices:
            target = f'device-{dep.host_id}'
        else:
            continue
        app_name = dep.application.name
        role_display = dep.get_role_display()
        edges.append({
            'id': f'deploy-{dep.pk}',
            'edge_type': 'deployed_on',
            'source': f'app-{dep.application_id}',
            'target': target,
            'source_port': None,
            'target_port': f'app-deploy-{dep.pk}',
            'source_port_name': app_name,
            'target_port_name': app_name,
            'directed': False,
            'color': '#22d3ee',
            'label': role_display,
            'role': dep.role,
            'cable_type': f'{role_display} :{dep.port}' if dep.port else role_display,
            'cable_id': f'dp{dep.pk}',
        })

    return {'nodes': nodes, 'edges': edges}


#
# Impact computation
#

def _escalate(state, node_id, status):
    """Set node status if worse than the current one. Returns True if changed."""
    current = state.get(node_id)
    if current == 'down' or current == status:
        return False
    if current == 'degraded' and status != 'down':
        return False
    state[node_id] = status
    return True


def _vm_impact(vm_node, host_target, members, state, failed, cluster_failure_mode):
    """
    Status of one VM given the device / cluster ``state``.

    Returns ``(status, reason_node_ids, recoverable)``; status None means unaffected.
    """
    host = host_target if host_target and host_target.startswith('device-') else None
    cluster = host_target if host_target and host_target.startswith('cluster-') else None
    if cluster is None and vm_node.get('cluster_id'):
        cluster = f'cluster-{vm_node["cluster_id"]}'
    member_ids = members.get(cluster, []) if cluster else []

    # A cluster failed explicitly takes down the VMs placed on it (cloud included)
    if host is None and cluster and cluster in failed:
        return 'down', [cluster], False

    placement = vm_node.get('placement')
    if placement is None:
        placement = PLACEMENT_PINNED if host else (
            (PLACEMENT_CLUSTER if member_ids else PLACEMENT_CLOUD) if cluster else PLACEMENT_UNPLACED
        )
    mode = effective_failover_mode(vm_node.get('failover_mode'), placement, cluster_failure_mode)
    if mode not in FAILOVER_MODES:
        return None, [], False  # cloud / unplaced: no physical host to fail

    if host:
        if state.get(host) != 'down':
            return None, [], False
        causes = [host]
        others_up = [m for m in member_ids if m != host and state.get(m) != 'down']
    else:
        causes = [m for m in member_ids if state.get(m) == 'down']
        if not causes:
            return None, [], False
        others_up = [m for m in member_ids if state.get(m) != 'down']

    if mode == FAILOVER_HA:
        return ('degraded' if others_up else 'down'), causes, False
    if mode == FAILOVER_MANUAL:
        return 'down', causes, bool(others_up)
    return 'down', causes, False


def compute_impact(failed_node_ids, graph, cluster_failure_mode=CLUSTER_FAILURE_HA, infra=None):
    """
    Propagate failures through the hosting chain and app dependencies.

    ``graph`` is ``{'nodes': [...], 'edges': [...]}`` in the topology format
    (application nodes, ``dependency`` edges and the hosting graph). Returns
    ``{'down': set, 'degraded': set, 'recoverable': set, 'isolated': set,
    'reasons': {node_id: [names]}}``. Failed nodes are themselves down.

    ``infra`` (from ``infra_impact``) is ``{'power_down': {node_id:
    [reasons]}, 'isolated': {node_id: [reasons]}}``: devices that lost power
    or network reach because of the failure. Both behave exactly like a down
    host for everything below; power-down devices are reported in ``down``,
    isolated ones in ``isolated`` (not in ``down``).

    VM rules, by effective failover mode (``effective_failover_mode``), where
    "host" is the VM's device and "members" the devices of its cluster:

    - ``ha``: host down -> degraded while another member is up, down when
      none is; no host -> degraded when some members are down, down when all are
    - ``manual``: host down (or, with no host, any member down) -> down,
      recoverable while another member is up
    - ``pinned``: host down (or, with no host, any member down) -> down
    - ``cloud`` / ``unplaced``: not affected by device failures
    - a VM placed on a failed cluster is down

    Clusters get a display state: ``ha`` mode degraded when some members are
    down and down when all are; ``strict`` mode down when any member is down.

    Applications follow the primary / replica / standby rules over their hosts
    (``classify_by_roles``), then the app->app cascade
    (``cascade_dependencies``). ``recoverable`` holds the VMs that can be
    restarted elsewhere by hand and the apps that are down only because of them.
    """
    if cluster_failure_mode not in CLUSTER_FAILURE_MODES:
        cluster_failure_mode = CLUSTER_FAILURE_HA
    failed = set(failed_node_ids)
    node_by_id = {n['id']: n for n in graph.get('nodes', [])}

    def name(node_id):
        node = node_by_id.get(node_id)
        return node['name'] if node else node_id

    state = {}
    reasons = {}

    def add_reason(node_id, reason):
        lst = reasons.setdefault(node_id, [])
        if reason not in lst:
            lst.append(reason)

    for node_id in failed:
        state[node_id] = 'down'

    infra = infra or {}
    isolated = set()
    for kind in ('power_down', 'isolated'):
        for node_id, infra_reasons in (infra.get(kind) or {}).items():
            if node_id in failed:
                continue
            state[node_id] = 'down'
            if kind == 'isolated':
                isolated.add(node_id)
            for r in infra_reasons:
                add_reason(node_id, r)

    members = {}  # cluster id -> [device ids]
    vm_host = {}  # vm id -> current device id, or cluster id when it has no host
    app_hosts = {}  # app id -> [(host id, role)]
    dependencies = []
    for edge in graph.get('edges', []):
        etype = edge.get('edge_type')
        if etype == 'cluster_member':
            members.setdefault(edge['source'], []).append(edge['target'])
        elif etype == 'runs_on':
            vm_host[edge['source']] = edge['target']
        elif etype == 'deployed_on':
            app_hosts.setdefault(edge['source'], []).append((edge['target'], edge.get('role') or 'primary'))
        elif etype == 'dependency':
            dependencies.append((edge['source'], edge['target'], edge.get('dependency_type')))

    # Clusters (display state)
    for cluster_id, member_ids in members.items():
        if cluster_id in failed or not member_ids:
            continue
        down_members = [m for m in member_ids if state.get(m) == 'down']
        if not down_members:
            continue
        if cluster_failure_mode == CLUSTER_FAILURE_STRICT or len(down_members) == len(member_ids):
            state[cluster_id] = 'down'
        else:
            state[cluster_id] = 'degraded'
        for m in down_members:
            add_reason(cluster_id, name(m))

    # VMs
    recoverable_vms = set()
    vm_nodes = {n['id']: n for n in graph.get('nodes', []) if n.get('node_type') == 'vm'}
    for vm_id in set(vm_nodes) | set(vm_host):
        if vm_id in failed:
            continue
        status, causes, recoverable = _vm_impact(
            vm_nodes.get(vm_id, {}), vm_host.get(vm_id), members, state, failed, cluster_failure_mode,
        )
        if status:
            _escalate(state, vm_id, status)
            for cause in causes:
                add_reason(vm_id, name(cause))
            if recoverable:
                recoverable_vms.add(vm_id)

    # Applications
    apps = _app_impact(graph, failed, state, app_hosts, dependencies, name)
    for app_id, app_node in apps['nodes'].items():
        status = app_node.get('host_status')
        if status in ('down', 'degraded'):
            _escalate(state, app_id, status)
        for r in apps['host_reasons'].get(app_id, []) + app_node.get('dep_down_reasons', []):
            add_reason(app_id, r)

    # Apps that are down only because of recoverable VMs: not down when those VMs are up
    recoverable = set(recoverable_vms)
    if recoverable_vms:
        state_without = {k: v for k, v in state.items() if k not in recoverable_vms}
        without = _app_impact(graph, failed, state_without, app_hosts, dependencies, name)
        recoverable |= {
            app_id for app_id, app_node in apps['nodes'].items()
            if app_node.get('host_status') == 'down' and without['nodes'][app_id].get('host_status') != 'down'
        }

    return {
        'down': {k for k, v in state.items() if v == 'down' and k not in isolated},
        'degraded': {k for k, v in state.items() if v == 'degraded'},
        'recoverable': recoverable,
        'isolated': isolated,
        'reasons': reasons,
        # Application detail, mirroring AppTopologyDataView's node keys
        'host_down': apps['host_down'],
        'host_reasons': apps['host_reasons'],
        'dep_reasons': {k: n['dep_down_reasons'] for k, n in apps['nodes'].items() if n.get('dep_down_reasons')},
    }


def _app_impact(graph, failed, state, app_hosts, dependencies, name):
    """Role-aware host classification of every app, then the dependency cascade."""
    app_nodes = {}
    for node in graph.get('nodes', []):
        if node.get('node_type') == 'application':
            app_nodes[node['id']] = {'name': node['name']}
    for app_id in failed:
        if app_id.startswith('app-'):
            app_nodes.setdefault(app_id, {'name': name(app_id)})['host_status'] = 'down'

    host_down_apps = set()
    host_reasons = {}
    for app_id, host_list in app_hosts.items():
        app_node = app_nodes.setdefault(app_id, {'name': name(app_id)})
        if app_id in failed:
            continue
        down_hosts = {h: name(h) for h, _role in host_list if state.get(h) == 'down'}
        status, app_reasons = classify_by_roles(host_list, down_hosts)
        # A degraded host (e.g. an HA VM restarting on another cluster member)
        # makes the app degraded, never down: the VM is expected to come back.
        degraded_hosts = [name(h) for h, _role in host_list if state.get(h) == 'degraded']
        if status is None and degraded_hosts:
            status = 'degraded'
        if status:
            app_node['host_status'] = status
            if status == 'down':
                host_down_apps.add(app_id)
            host_reasons[app_id] = app_reasons + [r for r in degraded_hosts if r not in app_reasons]

    cascade_dependencies(app_nodes, dependencies)
    return {'nodes': app_nodes, 'host_down': host_down_apps, 'host_reasons': host_reasons}


#
# Infrastructure reach (network and power)
#

def _path_destinations(path, ct_id):
    """Pks of the objects of content type ``ct_id`` at the far end (last hop) of a CablePath ``path``."""
    if not path:
        return []
    prefix = f'{ct_id}:'
    return [
        int(node[len(prefix):]) for node in path[-1]
        if isinstance(node, str) and node.startswith(prefix) and node[len(prefix):].isdigit()
    ]


def _traced_interfaces(**filters):
    """Cabled interfaces whose traced CablePath is complete and fully connected (infra graph, first hops)."""
    from dcim.models import Interface

    return Interface.objects.filter(
        cable__isnull=False, _path__is_complete=True, _path__is_active=True, **filters,
    )


def load_infra_graph(core_roles=None):
    """
    Load the device-level infrastructure graph with a fixed number of queries.

    - ``neighbours``: device pk -> set of device pks it reaches over a cabled
      network interface. Built from NetBox's own traced CablePaths (origin
      interface -> far-end interfaces), so patch panels, front / rear ports
      and circuits are passed through. Only complete paths whose cables are
      all connected count; power and console ports are ignored.
    - ``power_feeds``: device pk -> one entry per cabled power port: a
      frozenset of the device pks whose power outlets feed it, or None when
      the source is not a device (power feed) or the trace is incomplete
      (unknown, treated as alive). Ports whose cables are not all connected
      (e.g. planned) are skipped.
    - ``core``: device pks whose role slug is in ``core_roles`` (setting
      ``network_core_roles``), or None when no core roles are configured.
    """
    from dcim.models import Interface, PowerOutlet, PowerPort

    if core_roles is None:
        core_roles = get_network_core_roles()
    interface_ct = ContentType.objects.get_for_model(Interface)
    outlet_ct = ContentType.objects.get_for_model(PowerOutlet)

    rows = list(_traced_interfaces().values_list('pk', 'device_id', '_path__path'))
    interface_device = {pk: device_id for pk, device_id, _path in rows}
    far_ends = [(device_id, _path_destinations(path, interface_ct.pk)) for _pk, device_id, path in rows]
    missing = {pk for _dev, pks in far_ends for pk in pks if pk not in interface_device}
    if missing:
        interface_device.update(Interface.objects.filter(pk__in=missing).values_list('pk', 'device_id'))
    neighbours = {}
    for device_id, pks in far_ends:
        for pk in pks:
            other = interface_device.get(pk)
            if other is None or other == device_id:
                continue
            neighbours.setdefault(device_id, set()).add(other)
            neighbours.setdefault(other, set()).add(device_id)

    port_rows = list(PowerPort.objects.filter(cable__isnull=False).values_list(
        'device_id', '_path__path', '_path__is_complete', '_path__is_active',
    ))
    outlet_pks = set()
    ports = []
    for device_id, path, complete, active in port_rows:
        if path is not None and not active:
            continue  # planned / decommissioning cable: not a real feed
        pks = _path_destinations(path, outlet_ct.pk) if complete else []
        outlet_pks.update(pks)
        ports.append((device_id, pks))
    outlet_device = dict(
        PowerOutlet.objects.filter(pk__in=outlet_pks).values_list('pk', 'device_id')
    ) if outlet_pks else {}
    power_feeds = {}
    for device_id, pks in ports:
        sources = frozenset(outlet_device[pk] for pk in pks if pk in outlet_device) - {device_id}
        power_feeds.setdefault(device_id, []).append(sources or None)

    core = None
    if core_roles:
        core = set(Device.objects.filter(role__slug__in=core_roles).values_list('pk', flat=True))
    return InfraGraph(neighbours, power_feeds, core)


def _components(nodes, neighbours, removed=frozenset()):
    """Connected components (list of sets) of ``nodes`` minus ``removed``."""
    seen = set(removed)
    components = []
    for start in nodes:
        if start in seen:
            continue
        seen.add(start)
        component = {start}
        queue = deque([start])
        while queue:
            for other in neighbours.get(queue.popleft(), ()):
                if other not in seen:
                    seen.add(other)
                    component.add(other)
                    queue.append(other)
        components.append(component)
    return components


def compute_infra_reach(failed_device_ids, infra):
    """
    Devices brought down by ``failed_device_ids`` through power or network.

    Pure function over an ``InfraGraph``. Returns ``{'power_down': {pk:
    [source pks]}, 'isolated': {pk: [removed neighbour pks]}}`` (failed
    devices themselves are never listed).

    Power: a device with at least one cabled power port is down when every
    port's sources are all down (failed or power down themselves); a port
    with an unknown source keeps it up. Resolved to a fixed point, so
    UPS -> PDU -> server chains cascade.

    Network: devices that are failed or power down are removed from the
    graph. A device that reached the core before and cannot now is
    isolated. With core devices configured, a device reaches the core when
    its component holds a live core device. Without, each original
    component keeps its largest remaining part(s) (ties: all of them) and
    the smaller parts are isolated. Devices with no cabled network neighbour
    are never isolated (unknown is not isolated).
    """
    failed = set(failed_device_ids)
    down = set(failed)
    power_down = {}
    changed = True
    while changed:
        changed = False
        for device_id, feeds in infra.power_feeds.items():
            if device_id in down or not feeds:
                continue
            if all(sources is not None and sources <= down for sources in feeds):
                down.add(device_id)
                power_down[device_id] = sorted(set().union(*feeds))
                changed = True

    neighbours = infra.neighbours
    nodes = sorted(neighbours)
    isolated = {}

    def mark(component):
        boundary = sorted({o for d in component for o in neighbours.get(d, ()) if o in down})
        for device_id in component:
            isolated[device_id] = boundary

    if infra.core is not None:
        before = set().union(*[c for c in _components(nodes, neighbours) if c & infra.core] or [set()])
        for component in _components(nodes, neighbours, down):
            if component & before and not (component & infra.core):
                mark(component & before)
    else:
        for original in _components(nodes, neighbours):
            if not original & down:
                continue
            remaining = _components(sorted(original), neighbours, down)
            if not remaining:
                continue
            largest = max(len(c) for c in remaining)
            for component in remaining:
                if len(component) < largest:
                    mark(component)
    return {'power_down': power_down, 'isolated': isolated}


def infra_impact(failed_device_ids, infra=None):
    """
    ``compute_infra_reach`` with node ids and readable reasons, ready for
    ``compute_impact(..., infra=...)``: ``{'power_down': {'device-<pk>':
    ['power: <name>', ...]}, 'isolated': {'device-<pk>': ['network:
    <name>', ...]}, 'names': {'device-<pk>': name}}`` (names of the failed,
    affected and blamed devices). Loads the graph unless ``infra`` is given.
    """
    failed = set(failed_device_ids)
    if not failed:
        return {'power_down': {}, 'isolated': {}, 'names': {}}
    if infra is None:
        infra = load_infra_graph()
    reach = compute_infra_reach(failed, infra)
    referenced = set(failed) | set(reach['power_down']) | set(reach['isolated'])
    referenced |= {pk for pks in reach['power_down'].values() for pk in pks}
    referenced |= {pk for pks in reach['isolated'].values() for pk in pks}
    names = {}
    if referenced:
        names = {
            d.pk: d.name or str(d)
            for d in Device.objects.filter(pk__in=referenced).select_related('device_type__manufacturer')
        }

    def label(kind, pks):
        return [f'{kind}: {names.get(pk, f"device {pk}")}' for pk in pks]

    return {
        'power_down': {f'device-{pk}': label('power', pks) for pk, pks in sorted(reach['power_down'].items())},
        'isolated': {f'device-{pk}': label('network', pks) for pk, pks in sorted(reach['isolated'].items())},
        'names': {f'device-{pk}': name for pk, name in names.items()},
    }


#
# View hooks
#

def _real_failed_node_ids(graph):
    """Device and VM nodes whose NetBox status counts as down."""
    return {
        n['id'] for n in graph['nodes']
        if n.get('node_type') in ('device', 'vm') and n.get('status_value') in DOWN_STATUSES
    }


def guest_scope(site_ids=(), tenant_id=None, device_ids=(), filtered=True):
    """
    ``build_hosting_graph`` options for ``all_guests=1``: returns ``(guests,
    guests_on_hosts)``. Unfiltered requests get every VM that has a cluster
    or a device. Filtered ones get the guests on hosts / clusters already in
    the graph, plus those on the requested devices or matching the site /
    tenant filter.
    """
    if not filtered:
        return Q(device__isnull=False) | Q(cluster__isnull=False), False
    guests = Q(pk__in=[])
    if site_ids:
        guests |= Q(site_id__in=site_ids) | Q(device__site_id__in=site_ids)
    if tenant_id:
        guests |= Q(tenant_id=tenant_id)
    if device_ids:
        guests |= Q(device_id__in=device_ids)
    return guests, True


def apply_hosting_to_app_topology(nodes, edges, deployments, guests=None, guests_on_hosts=False):
    """
    ``AppTopologyDataView`` with ``include_hosting=1``: append the hosting
    graph to ``nodes`` / ``edges`` and annotate health from the real status
    of devices and VMs. Returns the response payload. ``guests`` /
    ``guests_on_hosts`` (see ``guest_scope``) add VMs without deployments.
    """
    cluster_failure_mode = get_cluster_failure_mode()
    hosting = build_hosting_graph(
        deployments, cluster_failure_mode, guests=guests, guests_on_hosts=guests_on_hosts,
    )
    nodes.extend(hosting['nodes'])
    edges.extend(hosting['edges'])

    failed = _real_failed_node_ids(hosting)
    # Any device that is really down (switch, UPS, ...) can cut hosts off
    down_device_ids = set(Device.objects.filter(status__in=DOWN_STATUSES).values_list('pk', flat=True))
    infra = infra_impact(down_device_ids) if down_device_ids else None
    if infra and not (infra['power_down'] or infra['isolated']):
        infra = None
    if failed or infra:
        impact = compute_impact(failed, {'nodes': nodes, 'edges': edges}, cluster_failure_mode, infra=infra)
        for node in nodes:
            node_id = node['id']
            if node_id in impact['down']:
                status = 'down'
            elif node_id in impact['isolated']:
                status = 'isolated'
            elif node_id in impact['degraded']:
                status = 'degraded'
            else:
                continue
            node['host_status'] = status
            if node.get('node_type') != 'application':
                node['host_down_reasons'] = impact['reasons'].get(node_id, [])
                continue
            if node_id in impact['host_reasons']:
                node['host_down'] = node_id in impact['host_down']
                node['host_down_reasons'] = impact['host_reasons'][node_id]
            if node_id in impact['dep_reasons']:
                node['dep_down_reasons'] = impact['dep_reasons'][node_id]

    app_nodes = [n for n in nodes if n.get('node_type') == 'application']
    return {
        'nodes': nodes,
        'edges': edges,
        'stats': {
            'node_count': len(nodes),
            'edge_count': len(edges),
            'down_count': len([n for n in app_nodes if n.get('host_status') == 'down']),
            'degraded_count': len([n for n in app_nodes if n.get('host_status') == 'degraded']),
        },
    }


def app_ids_on_devices(device_ids):
    """
    Application pks deployed on the given devices, directly or through a VM
    running on one of them (``vm.device``) or floating in a cluster they
    belong to (VM with a cluster and no device).
    """
    device_ids = set(device_ids)
    if not device_ids:
        return set()
    cluster_ids = Device.objects.filter(pk__in=device_ids, cluster__isnull=False).values('cluster_id')
    vm_ids = VirtualMachine.objects.filter(
        Q(device_id__in=device_ids) | Q(device__isnull=True, cluster_id__in=cluster_ids)
    ).values('pk')
    device_ct = ContentType.objects.get_for_model(Device)
    vm_ct = ContentType.objects.get_for_model(VirtualMachine)
    return set(ApplicationDeployment.objects.filter(
        Q(host_type=device_ct, host_id__in=device_ids) | Q(host_type=vm_ct, host_id__in=vm_ids)
    ).values_list('application_id', flat=True))


def _expand_dependents(app_ids):
    """Add every app that (transitively) depends on one of ``app_ids``."""
    result = set(app_ids)
    frontier = set(app_ids)
    while frontier:
        sources = set(ApplicationDependency.objects.filter(
            target_application_id__in=frontier,
        ).values_list('source_application_id', flat=True))
        frontier = sources - result
        result |= frontier
    return result


def impact_for_nodes(failed_node_ids, cluster_failure_mode=None):
    """
    Impact of failing the given node ids (``app-``, ``vm-``, ``device-``,
    ``cluster-``), computed over the hosting graph of every application
    reachable from them (apps hosted on them, plus their transitive
    dependents) and of every VM placed on an affected device or cluster,
    whether or not an application is deployed on it. Failed devices first
    cascade over the infrastructure (``infra_impact``): hosts they isolate
    or unpower count as down hosts.

    VMs of the graph whose own NetBox status is already down (offline,
    failed, ...) are treated as failed, never recoverable, and reported in
    ``already_down`` rather than ``down``.
    Returns lists suitable for JSON.
    """
    if cluster_failure_mode is None:
        cluster_failure_mode = get_cluster_failure_mode()
    parsed = [p for p in (parse_node_id(n) for n in failed_node_ids) if p]
    by_type = {prefix: set() for prefix in NODE_PREFIXES}
    for prefix, pk in parsed:
        by_type[prefix].add(pk)

    # Devices cut off (network) or unpowered by the failed devices
    infra = infra_impact(by_type['device']) if by_type['device'] else None

    # VMs and devices whose failure can reach an application
    device_ids = set(by_type['device'])
    if infra:
        device_ids |= {parse_node_id(n)[1] for kind in ('power_down', 'isolated') for n in infra[kind]}
    cluster_ids = set(by_type['cluster'])
    if device_ids:
        cluster_ids |= set(
            Device.objects.filter(pk__in=device_ids, cluster__isnull=False).values_list('cluster_id', flat=True)
        )
    vm_q = Q(pk__in=by_type['vm'])
    if device_ids:
        vm_q |= Q(device_id__in=device_ids)
    if cluster_ids:
        vm_q |= Q(cluster_id__in=cluster_ids, device__isnull=True)
    vm_ids = set(VirtualMachine.objects.filter(vm_q).values_list('pk', flat=True))

    device_ct = ContentType.objects.get_for_model(Device)
    vm_ct = ContentType.objects.get_for_model(VirtualMachine)
    host_q = Q(pk__in=[])
    if device_ids:
        host_q |= Q(host_type=device_ct, host_id__in=device_ids)
    if vm_ids:
        host_q |= Q(host_type=vm_ct, host_id__in=vm_ids)
    app_ids = set(by_type['app'])
    app_ids |= set(ApplicationDeployment.objects.filter(host_q).values_list('application_id', flat=True))
    app_ids = _expand_dependents(app_ids)

    nodes = [
        {'id': f'app-{pk}', 'node_type': 'application', 'name': app_name}
        for pk, app_name in Application.objects.filter(pk__in=app_ids).values_list('pk', 'name')
    ]
    edges = [
        {
            'id': f'dep-{pk}',
            'edge_type': 'dependency',
            'source': f'app-{src}',
            'target': f'app-{tgt}',
            'dependency_type': dep_type,
        }
        for pk, src, tgt, dep_type in ApplicationDependency.objects.filter(
            source_application_id__in=app_ids, target_application_id__in=app_ids,
        ).values_list('pk', 'source_application_id', 'target_application_id', 'dependency_type')
    ]
    hosting = build_hosting_graph(
        ApplicationDeployment.objects.filter(application_id__in=app_ids).select_related('application'),
        cluster_failure_mode,
        guests=Q(pk__in=vm_ids),  # every VM on an affected host, apps or not
    )
    graph = {'nodes': nodes + hosting['nodes'], 'edges': edges + hosting['edges']}

    failed = [f'{prefix}-{pk}' for prefix, pk in parsed]
    # VMs already down in NetBox: down for real, not because of this failure
    already_down = {
        n['id']: n['status'] for n in hosting['nodes']
        if n['node_type'] == 'vm' and n.get('status_value') in DOWN_STATUSES
    }
    for node_id in failed:
        already_down.pop(node_id, None)
    impact = compute_impact(set(failed) | set(already_down), graph, cluster_failure_mode, infra=infra)
    for node_id in already_down:
        impact['down'].discard(node_id)
        impact['recoverable'].discard(node_id)
    reasons = dict(impact['reasons'])
    reasons.update((node_id, [f'status: {status}']) for node_id, status in already_down.items())
    names = {n['id']: n['name'] for n in graph['nodes']}
    names.update((infra or {}).get('names', {}))
    listed = set(failed) | impact['down'] | impact['degraded'] | impact['isolated'] | set(already_down)
    return {
        'names': {k: names[k] for k in _sorted_ids(listed) if k in names},
        'failed': _sorted_ids(set(failed)),
        'down': _sorted_ids(impact['down']),
        'degraded': _sorted_ids(impact['degraded']),
        'recoverable': _sorted_ids(impact['recoverable']),
        'isolated': _sorted_ids(impact['isolated']),
        'already_down': _sorted_ids(already_down),
        'reasons': {k: reasons[k] for k in _sorted_ids(reasons)},
        'cluster_failure_mode': cluster_failure_mode,
    }


def _sorted_ids(ids):
    def key(node_id):
        parsed = parse_node_id(node_id)
        return (NODE_PREFIXES.index(parsed[0]), parsed[1]) if parsed else (len(NODE_PREFIXES), 0)
    return sorted(ids, key=key)


#
# Object tabs and hosting stack (device / cluster / VM tabs, application page)
#

FAILOVER_LABELS = {
    FAILOVER_HA: 'HA',
    FAILOVER_MANUAL: 'Manual',
    FAILOVER_PINNED: 'Pinned',
    PLACEMENT_CLOUD: 'Cloud',
    PLACEMENT_UNPLACED: 'Unplaced',
}
# NetBox badge colour names (``text-bg-<color>``), as in ChoiceFieldColumn
FAILOVER_COLORS = {
    FAILOVER_HA: 'green',
    FAILOVER_MANUAL: 'yellow',
    FAILOVER_PINNED: 'gray',
    PLACEMENT_CLOUD: 'cyan',
    PLACEMENT_UNPLACED: 'red',
}
VIA_DIRECT = 'direct'
VIA_GUEST = 'guest'


def _guest_related():
    related = ['device__site', 'device__cluster', 'device__device_type__manufacturer', 'cluster', 'site']
    if _vm_has_type():
        related.append('virtual_machine_type')
    return related


def _guest_vm_q(device=None, cluster=None):
    if device is not None:
        return Q(device=device)
    return Q(cluster=cluster) | Q(device__cluster=cluster)


def guests_on_device(device):
    """VMs / LXCs currently running on ``device`` (``vm.device``)."""
    return VirtualMachine.objects.filter(_guest_vm_q(device=device))


def guests_on_cluster(cluster):
    """VMs / LXCs of ``cluster``: assigned to it, or running on one of its member devices."""
    return VirtualMachine.objects.filter(_guest_vm_q(cluster=cluster))


def guests_without_applications(guests):
    """Narrow a VirtualMachine queryset to the VMs no application is deployed on."""
    vm_ct = ContentType.objects.get_for_model(VirtualMachine)
    deployed = ApplicationDeployment.objects.filter(host_type=vm_ct).values('host_id')
    return guests.exclude(pk__in=deployed)


def deployments_on_device(device):
    """
    Deployments on ``device`` directly or on a VM running on it (``vm.device``):
    one queryset (the guests are a subquery), so it can be filtered,
    paginated and counted like any other.
    """
    device_ct = ContentType.objects.get_for_model(Device)
    vm_ct = ContentType.objects.get_for_model(VirtualMachine)
    guest_ids = VirtualMachine.objects.filter(_guest_vm_q(device=device)).values('pk')
    return ApplicationDeployment.objects.filter(
        Q(host_type=device_ct, host_id=device.pk) | Q(host_type=vm_ct, host_id__in=guest_ids)
    )


def deployments_on_cluster(cluster):
    """Deployments on the guests of ``cluster`` (see ``guests_on_cluster``), as one queryset."""
    vm_ct = ContentType.objects.get_for_model(VirtualMachine)
    guest_ids = VirtualMachine.objects.filter(_guest_vm_q(cluster=cluster)).values('pk')
    return ApplicationDeployment.objects.filter(host_type=vm_ct, host_id__in=guest_ids)


def _failover_fields(explicit, effective):
    return {
        'failover_mode': explicit,
        'failover_mode_label': FAILOVER_LABELS.get(explicit, '') if explicit else '',
        'failover_effective': effective,
        'failover_label': FAILOVER_LABELS.get(effective, effective or ''),
        'failover_color': FAILOVER_COLORS.get(effective, 'gray'),
        'failover_inferred': explicit is None and effective in FAILOVER_MODES,
    }


def guest_entries(guests):
    """
    Placement of each VM of the queryset ``guests``: ``{pk: entry}`` in name
    order, with ``object`` (the VM), ``type`` (VM type name, NetBox 4.7+, or
    "Virtual machine"), ``placement`` (kind), ``host`` (current host device
    or None), ``cluster``, ``site`` and the failover fields (explicit,
    effective, label, badge colour, inferred). Two queries at most.
    """
    vms = list(guests.select_related(*_guest_related()).order_by('name', 'pk'))
    floating = {vm.cluster_id for vm in vms if vm.cluster_id and not vm.device_id}
    members = {cid: [] for cid in floating}
    if floating:
        for cid, pk in Device.objects.filter(cluster_id__in=floating).values_list('cluster_id', 'pk'):
            members[cid].append(pk)
    cluster_failure_mode = get_cluster_failure_mode()
    field_name = get_failover_field_name()
    entries = {}
    for vm in vms:
        placement = resolve_placement(vm, members)
        explicit = vm_failover_mode(vm, field_name)
        effective = effective_failover_mode(explicit, placement.kind, cluster_failure_mode)
        vm_type = getattr(vm, 'virtual_machine_type', None) if _vm_has_type() else None
        host = vm.device if vm.device_id else None
        cluster = vm.cluster if vm.cluster_id else (host.cluster if host and host.cluster_id else None)
        entries[vm.pk] = {
            'object': vm,
            'type': str(vm_type) if vm_type else 'Virtual machine',
            'placement': placement.kind,
            'host': host,
            'cluster': cluster,
            'site': host.site if host else (vm.site if vm.site_id else None),
            **_failover_fields(explicit, effective),
        }
    return entries


def first_hop_devices(device_ids):
    """
    Devices each of ``device_ids`` is cabled to over a network interface,
    from NetBox's traced CablePaths like ``load_infra_graph`` (patch panels,
    front / rear ports and circuits pass through; incomplete or planned
    paths are ignored).

    Returns ``{device pk: [{'device': Device, 'interfaces': [names]}]}``,
    neighbours by name; ``interfaces`` are the local interface names, a LAG
    member shown as its LAG. Four queries at most, whatever the number of
    devices.
    """
    from dcim.models import Interface

    device_ids = set(device_ids)
    if not device_ids:
        return {}
    interface_ct = ContentType.objects.get_for_model(Interface)
    rows = list(
        _traced_interfaces(device_id__in=device_ids).values_list('device_id', 'name', 'lag__name', '_path__path')
    )
    far_pks = {pk for *_rest, path in rows for pk in _path_destinations(path, interface_ct.pk)}
    if not far_pks:
        return {}
    far_device = dict(Interface.objects.filter(pk__in=far_pks).values_list('pk', 'device_id'))
    links = {}  # local device -> far device -> local interface names
    for device_id, name, lag_name, path in rows:
        for pk in _path_destinations(path, interface_ct.pk):
            other = far_device.get(pk)
            if other is None or other == device_id:
                continue
            links.setdefault(device_id, {}).setdefault(other, set()).add(lag_name or name)
    others = {pk for far in links.values() for pk in far}
    devices = {
        d.pk: d for d in Device.objects.filter(pk__in=others).select_related('device_type__manufacturer', 'role')
    }
    return {
        device_id: sorted(
            ({'device': devices[pk], 'interfaces': sorted(names)} for pk, names in far.items() if pk in devices),
            key=lambda hop: ((hop['device'].name or '').lower(), hop['device'].pk),
        )
        for device_id, far in links.items()
    }


def deployment_rows(deployments, uplinks=False):
    """
    Resolve each ApplicationDeployment through the hosting chain, with a
    fixed number of queries. Returns ``{deployment pk: row}``, in the order
    of ``deployments``; each row has:

    - ``deployment``, ``via`` (``direct`` on a device / ``guest`` on a VM)
    - ``guest``: the VM, or the device for a direct deployment (None when the
      host object is gone), ``guest_type``, ``placement``
    - failover fields of the VM (``failover_effective`` None for a device)
    - ``host`` (current host device, None when floating / cloud / unplaced),
      ``cluster``, ``site``
    - ``uplinks``: ``first_hop_devices`` of the host (only with ``uplinks``)
    """
    deployments = list(deployments)
    device_ct = ContentType.objects.get_for_model(Device)
    vm_ct = ContentType.objects.get_for_model(VirtualMachine)
    vm_ids = {d.host_id for d in deployments if d.host_type_id == vm_ct.pk}
    device_ids = {d.host_id for d in deployments if d.host_type_id == device_ct.pk}
    guests = guest_entries(VirtualMachine.objects.filter(pk__in=vm_ids)) if vm_ids else {}
    devices = {
        d.pk: d for d in Device.objects.filter(pk__in=device_ids).select_related(
            'site', 'cluster', 'device_type__manufacturer', 'role',
        )
    } if device_ids else {}

    rows = {}
    for dep in deployments:
        row = {'deployment': dep, 'role_color': DeploymentRoleChoices.colors.get(dep.role, 'gray'),
               'via': None, 'guest': None, 'guest_type': '', 'placement': None,
               'host': None, 'cluster': None, 'site': None, 'uplinks': [], **_failover_fields(None, None)}
        if dep.host_type_id == vm_ct.pk:
            row['via'] = VIA_GUEST
            entry = guests.get(dep.host_id)
            if entry:
                row.update({k: v for k, v in entry.items() if k not in ('object', 'type')})
                row['guest'] = entry['object']
                row['guest_type'] = entry['type']
        elif dep.host_type_id == device_ct.pk:
            row['via'] = VIA_DIRECT
            device = devices.get(dep.host_id)
            if device:
                row.update({
                    'guest': device, 'guest_type': 'Device', 'host': device,
                    'cluster': device.cluster if device.cluster_id else None,
                    'site': device.site,
                })
        rows[dep.pk] = row

    if uplinks:
        hops = first_hop_devices({row['host'].pk for row in rows.values() if row['host']})
        for row in rows.values():
            if row['host']:
                row['uplinks'] = hops.get(row['host'].pk, [])
    return rows


def hosting_stack_for_application(application):
    """
    Hosting stack of an application, one row per deployment (see
    ``deployment_rows``, with first-hop network devices): role -> guest or
    device -> failover mode -> current host -> cluster -> first hops -> site.
    Primaries first, then by host name.
    """
    deployments = ApplicationDeployment.objects.filter(application=application).select_related('host_type')
    rows = list(deployment_rows(deployments, uplinks=True).values())

    def key(row):
        guest_name = getattr(row['guest'], 'name', '') or ''
        return (row['deployment'].role in FAILOVER_ROLES, guest_name.lower(), row['deployment'].pk)
    return sorted(rows, key=key)
