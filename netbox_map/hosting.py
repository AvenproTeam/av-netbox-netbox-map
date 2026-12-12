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
    'apply_hosting_to_app_topology',
    'build_hosting_graph',
    'cascade_dependencies',
    'classify_by_roles',
    'compute_impact',
    'device_node',
    'get_cluster_failure_mode',
    'impact_for_nodes',
    'parse_node_id',
    'resolve_placement',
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

NODE_PREFIXES = ('app', 'vm', 'device', 'cluster')

Placement = namedtuple('Placement', ('kind', 'device_id', 'cluster_id'))


def _vm_has_type():
    """``VirtualMachine.virtual_machine_type`` exists from NetBox 4.7 on."""
    try:
        VirtualMachine._meta.get_field('virtual_machine_type')
    except FieldDoesNotExist:
        return False
    return True


def get_cluster_failure_mode():
    from netbox.plugins import get_plugin_config

    mode = get_plugin_config('netbox_map', 'cluster_failure_mode', CLUSTER_FAILURE_HA)
    return mode if mode in CLUSTER_FAILURE_MODES else CLUSTER_FAILURE_HA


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
    Return the ``Placement`` of a VirtualMachine.

    - ``pinned``: ``vm.device`` is set (runs on that host only)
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


def _vm_node(vm, placement):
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
        'placement': placement.kind,
        'host_device_id': placement.device_id,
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


def build_hosting_graph(deployments):
    """
    Build hosting nodes and edges for an iterable of ApplicationDeployment.

    Returns ``{'nodes': [...], 'edges': [...]}`` with ``vm``, ``cluster`` and
    ``device`` nodes (every device referenced: direct deployment hosts,
    pinned VM hosts and cluster members) and these edges:

    - ``deployed_on``: app -> vm, app -> device (carries the raw ``role``)
    - ``runs_on``: vm -> device (pinned) and vm -> cluster (cluster / cloud)
    - ``cluster_member``: cluster -> device

    Uses a fixed number of queries regardless of the number of objects.
    Application nodes are not included (the caller owns them).
    """
    deployments = list(deployments)
    device_ct = ContentType.objects.get_for_model(Device)
    vm_ct = ContentType.objects.get_for_model(VirtualMachine)

    direct_device_ids = {d.host_id for d in deployments if d.host_type_id == device_ct.pk}
    vm_ids = {d.host_id for d in deployments if d.host_type_id == vm_ct.pk}

    vm_related = ['cluster', 'role', 'site']
    if _vm_has_type():
        vm_related.append('virtual_machine_type')
    vms = {vm.pk: vm for vm in VirtualMachine.objects.filter(pk__in=vm_ids).select_related(*vm_related)}

    pinned_device_ids = {vm.device_id for vm in vms.values() if vm.device_id}
    cluster_ids = {vm.cluster_id for vm in vms.values() if vm.cluster_id and not vm.device_id}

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
    names = {}

    for pk in sorted(devices):
        nodes.append(device_node(devices[pk]))
        names[f'device-{pk}'] = nodes[-1]['name']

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
        nodes.append(_vm_node(vm, placement))
        if placement.kind == PLACEMENT_PINNED and placement.device_id in devices:
            edges.append(_hosting_edge(
                f'runs-vm-{pk}-device-{placement.device_id}', 'runs_on', f'vm-{pk}',
                f'device-{placement.device_id}', '#94a3b8', 'Runs on',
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


def compute_impact(failed_node_ids, graph, cluster_failure_mode=CLUSTER_FAILURE_HA):
    """
    Propagate failures through the hosting chain and app dependencies.

    ``graph`` is ``{'nodes': [...], 'edges': [...]}`` in the topology format
    (application nodes, ``dependency`` edges and the hosting graph). Returns
    ``{'down': set, 'degraded': set, 'reasons': {node_id: [names]}}``. Failed
    nodes are themselves down.

    Rules:
    - device down -> VMs pinned to it are down
    - cluster: in ``ha`` mode degraded when some member devices are down and
      down when all are; in ``strict`` mode down when any member is down.
      Cluster-placed VMs take the cluster state. A cluster without member
      devices (cloud) is not affected by device failures.
    - unplaced VMs are only affected when they fail themselves
    - apps follow the primary / replica / standby rules over their hosts
      (``classify_by_roles``); an app whose hosts are only degraded is degraded
    - then the app->app cascade (``cascade_dependencies``)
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

    members = {}  # cluster id -> [device ids]
    vm_host = {}  # vm id -> device id or cluster id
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

    # Clusters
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
    for vm_id, host_id in vm_host.items():
        if vm_id in failed:
            continue
        host_state = state.get(host_id)
        if host_state:
            _escalate(state, vm_id, host_state)
            add_reason(vm_id, name(host_id))

    # Applications: role-aware host classification, then the dependency cascade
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
        degraded_hosts = [name(h) for h, _role in host_list if state.get(h) == 'degraded']
        if status is None and degraded_hosts:
            status = 'degraded'
        if status:
            app_node['host_status'] = status
            if status == 'down':
                host_down_apps.add(app_id)
            host_reasons[app_id] = app_reasons + [r for r in degraded_hosts if r not in app_reasons]
            for r in host_reasons[app_id]:
                add_reason(app_id, r)

    cascade_dependencies(app_nodes, dependencies)
    dep_reasons = {}
    for app_id, app_node in app_nodes.items():
        status = app_node.get('host_status')
        if status in ('down', 'degraded'):
            _escalate(state, app_id, status)
        if app_node.get('dep_down_reasons'):
            dep_reasons[app_id] = app_node['dep_down_reasons']
            for r in dep_reasons[app_id]:
                add_reason(app_id, r)

    return {
        'down': {k for k, v in state.items() if v == 'down'},
        'degraded': {k for k, v in state.items() if v == 'degraded'},
        'reasons': reasons,
        # Application detail, mirroring AppTopologyDataView's node keys
        'host_down': host_down_apps,
        'host_reasons': host_reasons,
        'dep_reasons': dep_reasons,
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


def apply_hosting_to_app_topology(nodes, edges, deployments):
    """
    ``AppTopologyDataView`` with ``include_hosting=1``: append the hosting
    graph to ``nodes`` / ``edges`` and annotate health from the real status
    of devices and VMs. Returns the response payload.
    """
    hosting = build_hosting_graph(deployments)
    nodes.extend(hosting['nodes'])
    edges.extend(hosting['edges'])

    failed = _real_failed_node_ids(hosting)
    if failed:
        impact = compute_impact(failed, {'nodes': nodes, 'edges': edges}, get_cluster_failure_mode())
        for node in nodes:
            node_id = node['id']
            if node_id in impact['down']:
                status = 'down'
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
    dependents). Returns lists suitable for JSON.
    """
    if cluster_failure_mode is None:
        cluster_failure_mode = get_cluster_failure_mode()
    parsed = [p for p in (parse_node_id(n) for n in failed_node_ids) if p]
    by_type = {prefix: set() for prefix in NODE_PREFIXES}
    for prefix, pk in parsed:
        by_type[prefix].add(pk)

    # VMs and devices whose failure can reach an application
    device_ids = by_type['device']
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
        ApplicationDeployment.objects.filter(application_id__in=app_ids).select_related('application')
    )
    graph = {'nodes': nodes + hosting['nodes'], 'edges': edges + hosting['edges']}

    failed = [f'{prefix}-{pk}' for prefix, pk in parsed]
    impact = compute_impact(failed, graph, cluster_failure_mode)
    return {
        'failed': _sorted_ids(set(failed)),
        'down': _sorted_ids(impact['down']),
        'degraded': _sorted_ids(impact['degraded']),
        'reasons': {k: impact['reasons'][k] for k in _sorted_ids(impact['reasons'])},
        'cluster_failure_mode': cluster_failure_mode,
    }


def _sorted_ids(ids):
    def key(node_id):
        parsed = parse_node_id(node_id)
        return (NODE_PREFIXES.index(parsed[0]), parsed[1]) if parsed else (len(NODE_PREFIXES), 0)
    return sorted(ids, key=key)
