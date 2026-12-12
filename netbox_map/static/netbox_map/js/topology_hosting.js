/* NetBox Map — Hosting chain (fork addition) */
/* Application -> VM / LXC -> cluster / host device, server-side impact simulation.
 *
 * Loaded only when the plugin setting `hosting_view` is True (the template
 * omits this script otherwise, so App.Hosting is undefined and every hook in
 * the existing files is a no-op). Hooks live in topology_main.js,
 * topology_app_renderer.js, topology_renderer.js, topology_sidebar.js,
 * topology_detail.js and topology_pdf.js and are marked "[fork: hosting]".
 */

(function(App) {
    'use strict';

    var container = document.getElementById('topology-container');
    if (!container || container.getAttribute('data-hosting-view') !== '1') return;

    var CARD_W = 200;          // VM / cluster card width (= device width used by edge routing)
    var CARD_H = 44;
    var CARD_R = 5;
    var HOSTING_NODE_TYPES = { vm: true, cluster: true };
    var HOSTING_EDGE_TYPES = { runs_on: true, failover_to: true, cluster_member: true };
    var FAILOVER_LABELS = {
        ha: 'HA', manual: 'Manual', pinned: 'Pinned', cloud: 'Cloud', unplaced: 'Unplaced',
    };
    var FAILOVER_HELP = {
        ha: 'restarts automatically on another cluster member',
        manual: 'can be restarted by hand on another cluster member',
        pinned: 'bound to its host',
        cloud: 'cloud cluster without known hosts',
        unplaced: 'no host or cluster in NetBox',
    };
    var PLACEMENT_LABELS = {
        pinned: 'On a host', cluster: 'Floating in cluster', cloud: 'Cloud', unplaced: 'Unplaced',
    };
    var SIM_LABELS = {
        failed: 'FAILED', down: 'DOWN', recoverable: 'RECOVERABLE', degraded: 'DEGRADED', isolated: 'ISOLATED',
        offline: 'ALREADY DOWN',
    };
    var SIM_COLORS = {
        failed: '#f85149', down: '#e74c3c', recoverable: '#58a6ff', degraded: '#e3b341', isolated: '#a371f7',
        offline: '#8b949e',
    };
    // Saved-view key of the "Guests without apps" toggle (stored only when off)
    var HIDE_GUESTS_KEY = '_hosting_hide_app_less_guests';
    var CARD_SELECTOR = '#topology-svg .topo-stencil-node, #topology-svg .acard, '
        + '#topology-svg .dcard, #topology-svg .hcard';

    var H = {
        impactUrl: container.getAttribute('data-impact-url') || '',
        state: null,
        events: null,
        renderer: null,
        appRenderer: null,
        api: null,
        result: null,
        showGuests: true,   // "Guests without apps" toolbar toggle
        reload: null,       // set by topology_main.js: reloads the current app / mixed view
    };

    function idOf(v) { return typeof v === 'object' && v !== null ? v.id : v; }
    function esc(s) { return App.escapeHtml(s == null ? '' : String(s)); }
    function trunc(s, n) { s = s || ''; return s.length > n ? s.substring(0, n - 1) + '…' : s; }

    H.isHostingNode = function(n) { return !!(n && HOSTING_NODE_TYPES[n.node_type]); };
    H.isHostingEdge = function(e) { return !!(e && HOSTING_EDGE_TYPES[e.edge_type]); };

    H.attach = function(state, events, renderer, appRenderer) {
        H.state = state;
        H.events = events;
        H.renderer = renderer;
        H.appRenderer = appRenderer;
        H.api = new App.API(state);
        H.showGuests = !(state.savedLayout && state.savedLayout[HIDE_GUESTS_KEY]);
        syncGuestsButton();
        events.on('data:loaded', updateStats);
    };

    /* ── "Guests without apps" toggle ── */

    function syncGuestsButton() {
        var btn = document.getElementById('hosting-guests-toggle');
        if (!btn) return;
        btn.classList.toggle('active', H.showGuests);
        btn.setAttribute('aria-pressed', H.showGuests ? 'true' : 'false');
    }

    function onGuestsToggle() {
        H.showGuests = !H.showGuests;
        syncGuestsButton();
        if (H.result) H.clear();
        if (H.state) {
            H.state.selectedNode = null;
            H.events.emit('node:deselect');
        }
        if (H.reload) H.reload();
    }

    // The toolbar precedes #topology-container, so the button exists already
    var guestsToggle = document.getElementById('hosting-guests-toggle');
    if (guestsToggle) guestsToggle.addEventListener('click', onGuestsToggle);

    // Saved views remember the toggle like "Hide unconnected ports" (#61)
    H.saveLayout = function(layout) {
        if (H.showGuests) delete layout[HIDE_GUESTS_KEY];
        else layout[HIDE_GUESTS_KEY] = true;
    };

    /* ── Toolbar counter (Hosting mode) ── */

    function plural(n, one, many) { return n + ' ' + (n === 1 ? one : many); }

    function appsOn(vmId) {
        return (H.state.edges || []).filter(function(e) {
            return e.edge_type === 'deployed_on' && idOf(e.target) === vmId;
        }).length;
    }

    function updateStats() {
        var el = document.getElementById('hosting-stats');
        if (!el || !H.state || H.state.topologyMode !== 'hosting') return;
        var count = { device: 0, cluster: 0, vm: 0, application: 0 };
        var appLess = 0;
        (H.state.nodes || []).forEach(function(n) {
            if (count[n.node_type] === undefined) return;
            count[n.node_type]++;
            if (n.node_type === 'vm' && !appsOn(n.id)) appLess++;
        });
        var parts = [plural(count.device, 'host', 'hosts')];
        if (count.cluster) parts.push(plural(count.cluster, 'cluster', 'clusters'));
        parts.push(plural(count.vm, 'guest', 'guests') + (appLess ? ' (' + appLess + ' without apps)' : ''));
        parts.push(plural(count.application, 'app', 'apps'));
        el.textContent = parts.join(' · ');
        el.title = 'Host devices · clusters · VMs / LXCs · applications shown';
    }

    /* ── Data loading ── */

    // Hosting and mixed modes ask the app endpoint for the hosting graph
    H.appDataParams = function(state, params) {
        if (state.topologyMode === 'hosting' || state.topologyMode === 'mixed') {
            params.set('include_hosting', '1');
            // VMs / LXCs with no application too, unless the toolbar toggle is off
            if (H.showGuests) params.set('all_guests', '1');
        }
    };

    // Mixed mode: VM / cluster nodes and hosting edges go to the app overlay,
    // device nodes stay with the network renderer.
    H.splitMixed = function(nodes, edges) {
        var overlay = function(n) { return n.node_type === 'application' || H.isHostingNode(n); };
        var overlayEdge = function(e) {
            return e.edge_type === 'dependency' || e.edge_type === 'deployed_on' || H.isHostingEdge(e);
        };
        return {
            netNodes: nodes.filter(function(n) { return !overlay(n); }),
            netEdges: edges.filter(function(e) { return !overlayEdge(e); }),
            overlayNodes: nodes.filter(overlay),
            overlayEdges: edges.filter(overlayEdge),
        };
    };

    // Hosting mode in AppRenderer.render(): keep VM / cluster / device nodes
    // and the hosting edges (render() keeps only apps and dependencies).
    H.extendRender = function(state, rawNodes, rawEdges, nodes, edges) {
        if (state.topologyMode !== 'hosting') return;
        rawNodes.forEach(function(n) {
            if (H.isHostingNode(n) || n.node_type === 'device') {
                nodes.push(Object.assign({}, n, { ports: (n.ports || []).slice() }));
            }
        });
        rawEdges.forEach(function(e) {
            if (e.edge_type === 'deployed_on' || H.isHostingEdge(e)) edges.push(Object.assign({}, e));
        });
    };

    /* ── Mode UI ── */

    H.applyModeUI = function(mode) {
        var hostingBtn = document.getElementById('mode-hosting');
        var legendHosting = document.getElementById('legend-hosting');
        if (legendHosting) legendHosting.classList.toggle('d-none', mode !== 'hosting' && mode !== 'mixed');
        var guestsBtn = document.getElementById('hosting-guests-toggle');
        if (guestsBtn) guestsBtn.classList.toggle('d-none', mode !== 'hosting' && mode !== 'mixed');
        // Hosting mode: "N hosts · N guests · N apps" instead of "N devices · N cables"
        var stats = document.getElementById('topology-stats');
        var hostingStats = document.getElementById('hosting-stats');
        if (stats && hostingStats) {
            stats.classList.toggle('d-none', mode === 'hosting');
            hostingStats.classList.toggle('d-none', mode !== 'hosting');
            if (mode === 'hosting') hostingStats.textContent = '';
        }
        if (!hostingBtn) return;
        hostingBtn.classList.toggle('active', mode === 'hosting');
        if (mode !== 'hosting') return;

        // Same toolbar / legend as the Apps mode
        ['mode-network', 'mode-apps', 'mode-mixed'].forEach(function(id) {
            var el = document.getElementById(id);
            if (el) el.classList.remove('active');
        });
        var legendNetwork = document.getElementById('legend-network');
        var legendApps = document.getElementById('legend-apps');
        if (legendNetwork) legendNetwork.classList.add('d-none');
        if (legendApps) legendApps.classList.remove('d-none');
        ['topo-add-devices', 'topo-edit-hierarchy', 'topo-auto-sort', 'topo-collapse-pp',
            'topo-toggle-labels', 'view-stencil', 'view-node', 'cable-color-physical',
            'cable-color-speed'].forEach(function(id) {
            var el = document.getElementById(id);
            if (el) el.style.display = 'none';
        });
    };

    /* ── Cards ── */

    function vmTypeLabel(n) {
        var t = (n.vm_type || '').trim();
        if (!t) return 'VM';
        if (/lxc|container/i.test(t)) return 'LXC';
        if (/vps/i.test(t)) return 'VPS';
        if (/\bvm\b|virtual machine|qemu|kvm/i.test(t)) return 'VM';
        return trunc(t, 10);
    }

    H.subtitle = function(n) {
        if (n.node_type === 'vm') {
            var parts = [vmTypeLabel(n), FAILOVER_LABELS[n.failover_mode_effective] || ''];
            if (n.host_device) parts.push(n.host_device);
            else if (n.cluster) parts.push(n.cluster);
            return parts.filter(Boolean).join(' · ');
        }
        if (n.node_type === 'cluster') {
            var hosts = n.member_count === 1 ? '1 host' : (n.member_count || 0) + ' hosts';
            return [n.cluster_type, n.cloud ? 'cloud, no hosts' : hosts].filter(Boolean).join(' · ');
        }
        return n.device_type || n.role || '';
    };

    function pill(g, x, y, text, cls) {
        var w = text.length * 5.2 + 8;
        var grp = g.append('g').attr('class', 'hcard-badge ' + cls);
        grp.append('rect').attr('x', x).attr('y', y).attr('width', w).attr('height', 12).attr('rx', 3);
        grp.append('text').attr('x', x + w / 2).attr('y', y + 9).attr('text-anchor', 'middle').text(text);
        return w;
    }

    H.paintCards = function(ar, nodes, layer) {
        var hostNodes = nodes.filter(H.isHostingNode);
        if (hostNodes.length === 0 && ar.state.topologyMode !== 'hosting') return;

        var cards = layer.selectAll('.hcard')
            .data(hostNodes, function(d) { return d.id; })
            .enter().append('g')
            .attr('class', function(d) { return 'hcard hcard-' + d.node_type; })
            .attr('transform', function(d) { return 'translate(' + d.x + ',' + d.y + ')'; });

        cards.each(function(d) {
            var g = d3.select(this);
            var h = d._h || CARD_H;
            g.append('rect').attr('class', 'hcard-bg')
                .attr('width', CARD_W).attr('height', h).attr('rx', CARD_R);
            var clipId = 'hclip-' + String(d.id).replace(/[^a-z0-9]/gi, '');
            g.append('clipPath').attr('id', clipId)
                .append('rect').attr('width', CARD_W).attr('height', h).attr('rx', CARD_R);
            g.append('rect').attr('class', 'hcard-accent')
                .attr('width', 3).attr('height', h)
                .attr('fill', d.node_type === 'cluster' ? '#a78bfa' : (d.role_color || '#64748b'))
                .attr('clip-path', 'url(#' + clipId + ')');

            g.append('text').attr('class', 'hcard-icon')
                .attr('x', 10).attr('y', 17)
                .text(d.node_type === 'cluster' ? '▦' : '▣');
            g.append('text').attr('class', 'hcard-name')
                .attr('x', 24).attr('y', 17).text(trunc(d.name, 22));
            g.append('circle').attr('class', 'hcard-status')
                .attr('cx', CARD_W - 10).attr('cy', 13).attr('r', 3.5)
                .attr('fill', App.statusColor(d.status_value));

            var hs = d.host_status;
            if (hs === 'down' || hs === 'degraded' || hs === 'isolated') {
                g.append('text').attr('class', 'hcard-health hcard-health-' + hs)
                    .attr('x', CARD_W - 18).attr('y', 17).attr('text-anchor', 'end')
                    .text(hs.toUpperCase());
            }

            if (d.node_type === 'vm') {
                var x = 10;
                x += pill(g, x, 25, vmTypeLabel(d), 'hcard-badge-type') + 4;
                var mode = d.failover_mode_effective || 'unplaced';
                x += pill(g, x, 25, FAILOVER_LABELS[mode] || mode, 'hcard-badge-' + mode) + 6;
                var where = d.host_device || d.cluster || '';
                if (where) {
                    g.append('text').attr('class', 'hcard-sub')
                        .attr('x', x).attr('y', 34).text(trunc(where, Math.max(4, Math.floor((CARD_W - x - 8) / 5))));
                }
            } else {
                g.append('text').attr('class', 'hcard-sub')
                    .attr('x', 10).attr('y', 34).text(trunc(H.subtitle(d), 34));
            }

            var tip = [d.name];
            if (d.node_type === 'vm') {
                tip.push((d.vm_type || 'VM') + ', ' + (PLACEMENT_LABELS[d.placement] || d.placement));
                if (d.host_device) tip.push('Host: ' + d.host_device);
                if (d.cluster) tip.push('Cluster: ' + d.cluster);
                tip.push('Failover: ' + (FAILOVER_LABELS[d.failover_mode_effective] || '?')
                    + (d.failover_mode ? '' : ' (inferred)'));
            } else {
                tip.push(H.subtitle(d));
            }
            if (d.host_down_reasons && d.host_down_reasons.length) tip.push('Cause: ' + d.host_down_reasons.join(', '));
            g.append('title').attr('class', 'hcard-tip').text(tip.join('\n'));
        });

        // Hosting mode: device cards as wide as the edge routing assumes
        if (ar.state.topologyMode === 'hosting') {
            layer.selectAll('.dcard .dcard-bg').attr('width', CARD_W);
            layer.selectAll('.dcard .dcard-status').attr('cx', CARD_W - 10);
        }

        H.styleEdges(ar);
        ar._cards = layer.selectAll('.acard, .dcard, .hcard');
    };

    H.styleEdges = function(ar) {
        if (!ar._lines) return;
        ar._lines.filter(H.isHostingEdge)
            .attr('class', function(d) { return 'aedge aedge-host aedge-' + d.edge_type.replace(/_/g, '-'); })
            .attr('marker-end', null);
        ar._lines.filter(H.isHostingEdge).select('title')
            .text(function(d) { return d.label || d.edge_type; });
    };

    /* ── Mixed mode layout: hosts | clusters | VMs | apps ── */

    H.layoutOverlay = function(ar, nodes, edges, deviceNodes) {
        var hostNodes = nodes.filter(H.isHostingNode);
        if (hostNodes.length === 0) return;
        var saved = ar.state.savedLayout || {};
        var GAP_X = 90, GAP_Y = 12;

        var devById = {};
        var maxX = -Infinity, maxX220 = -Infinity, minY = Infinity;
        (deviceNodes || []).forEach(function(n) {
            if (n.x === undefined || isNaN(n.x)) return;
            devById[n.id] = n;
            maxX = Math.max(maxX, n.x + 200);
            maxX220 = Math.max(maxX220, n.x + 220);
            minY = Math.min(minY, n.y);
        });
        if (maxX === -Infinity) { maxX = 0; maxX220 = 0; minY = 0; }
        var byId = {};
        nodes.forEach(function(n) { byId[n.id] = n; });

        var members = {}, vmTarget = {}, appVms = {}, appOnDevice = {};
        edges.forEach(function(e) {
            var s = idOf(e.source), t = idOf(e.target);
            if (e.edge_type === 'cluster_member') (members[s] = members[s] || []).push(t);
            else if (e.edge_type === 'runs_on') vmTarget[s] = t;
            else if (e.edge_type === 'deployed_on') {
                if (byId[t] && byId[t].node_type === 'vm') (appVms[s] = appVms[s] || []).push(t);
                else if (devById[t]) appOnDevice[s] = true;
            }
        });

        function h(n) { return n._h || CARD_H; }
        function center(n) { return n.y + (n._cardH || n._h || CARD_H) / 2; }
        function mean(list) {
            return list.length ? list.reduce(function(a, b) { return a + b; }, 0) / list.length : undefined;
        }
        function stack(list, x, anchorOf) {
            list.forEach(function(n) { n._anchor = anchorOf(n); });
            list.sort(function(a, b) {
                var aa = a._anchor === undefined ? Infinity : a._anchor;
                var bb = b._anchor === undefined ? Infinity : b._anchor;
                return aa !== bb ? aa - bb : (a.name || '').localeCompare(b.name || '');
            });
            var cursor = minY - GAP_Y;
            list.forEach(function(n) {
                var key = String(n.id);
                if (saved[key] && saved[key].x !== undefined) {
                    n.x = saved[key].x; n.y = saved[key].y;
                    return;
                }
                var want = n._anchor !== undefined ? n._anchor - h(n) / 2 : cursor + GAP_Y;
                n.x = x;
                n.y = Math.max(want, cursor + GAP_Y);
                cursor = n.y + h(n);
            });
        }

        var colCluster = maxX + GAP_X;
        var colVm = colCluster + CARD_W + GAP_X;
        var colApp = colVm + CARD_W + GAP_X;

        stack(hostNodes.filter(function(n) { return n.node_type === 'cluster'; }), colCluster, function(n) {
            return mean((members[n.id] || []).filter(function(id) { return devById[id]; })
                .map(function(id) { return center(devById[id]); }));
        });
        stack(hostNodes.filter(function(n) { return n.node_type === 'vm'; }), colVm, function(n) {
            var t = vmTarget[n.id];
            if (devById[t]) return center(devById[t]);
            if (byId[t] && byId[t].y !== undefined) return center(byId[t]);
            return undefined;
        });
        var vmApps = nodes.filter(function(n) {
            return n.node_type === 'application' && appVms[n.id] && !appOnDevice[n.id];
        });
        stack(vmApps, colApp, function(n) {
            return mean(appVms[n.id].filter(function(id) { return byId[id]; }).map(function(id) { return center(byId[id]); }));
        });

        // Apps with no visible host: keep them right of the new columns
        var shift = (colApp + 220 + GAP_X) - (maxX220 + 30 + 220 + 80);
        nodes.forEach(function(n) {
            if (n.node_type !== 'application' || appVms[n.id] || appOnDevice[n.id]) return;
            if (saved[String(n.id)] && saved[String(n.id)].x !== undefined) return;
            if (n.x !== undefined && shift > 0) n.x += shift;
        });
    };

    /* ── Sidebar ── */

    H.sidebarItems = function(state, query) {
        var mode = state.topologyMode;
        var types = mode === 'hosting' ? ['vm', 'cluster', 'device'] : ['vm', 'cluster'];
        var titles = { vm: 'Virtual machines', cluster: 'Clusters', device: 'Host devices' };
        var html = '';
        types.forEach(function(type) {
            var items = state.nodes.filter(function(n) {
                if (n.node_type !== type) return false;
                if (!query) return true;
                return (n.name + ' ' + H.subtitle(n) + ' ' + (n.cluster || '')).toLowerCase().indexOf(query) !== -1;
            }).sort(function(a, b) { return (a.name || '').localeCompare(b.name || ''); });
            if (!items.length) return;
            html += '<div class="hside-section">' + esc(titles[type]) + ' <span>' + items.length + '</span></div>';
            items.forEach(function(n) {
                var selected = state.selectedNode && state.selectedNode.id === n.id ? ' selected' : '';
                var isHidden = state.hiddenNodes.has(n.id);
                var hs = n.host_status;
                var dot = hs === 'down' ? '#e74c3c' : hs === 'degraded' ? '#e67e22'
                    : hs === 'isolated' ? '#a371f7' : App.statusColor(n.status_value);
                html += '<div class="topo-device-item' + selected + (isHidden ? ' hidden-node' : '')
                    + '" data-node-id="' + esc(n.id) + '">'
                    + '<span class="role-dot" style="background:' + esc(dot) + ';' + (isHidden ? 'opacity:0.3;' : '') + '"></span>'
                    + '<div class="device-info">'
                    + '<div class="device-name">' + esc(n.name) + '</div>'
                    + '<div class="device-meta">' + esc(H.subtitle(n)) + '</div>'
                    + '</div>'
                    + '<button class="topo-hide-btn" data-hide-id="' + esc(n.id) + '" title="' + (isHidden ? 'Show' : 'Hide') + '">'
                    + '<i class="mdi mdi-eye' + (isHidden ? '-off' : '') + '"></i></button>'
                    + '</div>';
            });
        });
        return html;
    };

    /* ── Detail panel ── */

    function nodeById(id) {
        return (H.state.nodes || []).find(function(n) { return n.id === id; });
    }

    function nameOf(id) {
        var n = nodeById(id);
        if (n) return n.name;
        if (H.result && H.result.names && H.result.names[id]) return H.result.names[id];
        return id;
    }

    function linkedEdges(type, side, id) {
        return (H.state.edges || []).filter(function(e) {
            return e.edge_type === type && idOf(e[side]) === id;
        });
    }

    function nodeRow(id, extra) {
        var n = nodeById(id);
        var label = esc(nameOf(id));
        var dot = n ? App.statusColor(n.status_value) : '#6c757d';
        var inner = '<span class="adp-host-dot" style="background:' + dot + ';"></span>'
            + '<span class="adp-host-name">' + label + '</span>'
            + (extra ? '<span class="adp-host-role">' + esc(extra) + '</span>' : '');
        if (n) return '<a href="#" class="adp-host-row" data-hosting-goto="' + esc(id) + '">' + inner + '</a>';
        return '<div class="adp-host-row">' + inner + '</div>';
    }

    // Every guest (VM / LXC) placed on a host device or a cluster, apps or not
    function guestsOf(node) {
        var parsed = /^(device|cluster)-(\d+)$/.exec(node.id || '');
        if (!parsed) return [];
        var pk = +parsed[2];
        var key = parsed[1] === 'device' ? 'host_device_id' : 'cluster_id';
        return (H.state.nodes || []).filter(function(n) {
            return n.node_type === 'vm' && n[key] === pk;
        }).sort(function(a, b) { return (a.name || '').localeCompare(b.name || ''); });
    }

    function guestRows(node, title) {
        var guests = guestsOf(node);
        var html = '<div class="adp-section-hdr">' + esc(title) + ' <span>' + guests.length + '</span></div>';
        guests.forEach(function(vm) {
            var mode = vm.failover_mode_effective || 'unplaced';
            var extra = [vmTypeLabel(vm), FAILOVER_LABELS[mode] || mode];
            if (node.node_type === 'cluster') extra.push(vm.host_device || 'floating');
            if (!appsOn(vm.id)) extra.push('no apps');
            html += nodeRow(vm.id, extra.join(' · '));
        });
        if (!guests.length) html += '<div class="adp-empty">No guests in this view</div>';
        if (!H.showGuests) {
            html += '<div class="adp-empty hside-guests-hidden">Guests without apps are hidden (toolbar toggle)</div>';
        }
        return html;
    }

    function simStatus(id) {
        var r = H.result;
        if (!r) return null;
        if (r.failed.indexOf(id) !== -1) return 'failed';
        if ((r.already_down || []).indexOf(id) !== -1) return 'offline';
        if (r.recoverable.indexOf(id) !== -1) return 'recoverable';
        if (r.down.indexOf(id) !== -1) return 'down';
        if ((r.isolated || []).indexOf(id) !== -1) return 'isolated';
        if (r.degraded.indexOf(id) !== -1) return 'degraded';
        return null;
    }

    function simBlock(node) {
        var st = simStatus(node.id);
        if (!st) return '';
        var reasons = (H.result.reasons || {})[node.id] || [];
        var html = '<div class="hsim-alert hsim-alert-' + st + '">'
            + '<span class="adp-alert-label">Simulation: ' + esc(SIM_LABELS[st]) + '</span>';
        if (st === 'failed') html += '<div class="adp-alert-detail">Simulated failure</div>';
        if (st === 'recoverable') {
            html += '<div class="adp-alert-detail">Down, but can be restarted by hand on another host</div>';
        }
        if (st === 'offline') {
            html += '<div class="adp-alert-detail">Already down in NetBox, not counted as an effect of this failure</div>';
        }
        if (reasons.length) {
            html += '<div class="adp-alert-detail">Because of: <strong>' + esc(reasons.join(', ')) + '</strong></div>';
        }
        return html + '</div>';
    }

    function wireDetail(detail) {
        var el = detail.contentEl;
        if (!el) return;
        el.querySelectorAll('[data-hosting-goto]').forEach(function(a) {
            a.addEventListener('click', function(ev) {
                ev.preventDefault();
                var n = nodeById(this.getAttribute('data-hosting-goto'));
                if (!n) return;
                H.state.selectedNode = n;
                H.events.emit('node:select', n);
                H.events.emit('renderer:highlight', n.id);
            });
        });
        el.querySelectorAll('[data-hosting-simulate]').forEach(function(btn) {
            btn.addEventListener('click', function() {
                if (H.result) H.clear();
                else H.simulate(this.getAttribute('data-hosting-simulate'));
            });
        });
    }

    function simButton(node) {
        return '<button class="adp-sim-btn" data-hosting-simulate="' + esc(node.id) + '">'
            + (H.result ? 'Clear simulation' : 'Simulate failure') + '</button>';
    }

    // Full panel for VM and cluster nodes; returns true when handled.
    H.renderDetail = function(detail, node) {
        if (!H.isHostingNode(node) || !detail.contentEl) return false;
        var html = '<div class="adp-header">'
            + '<div class="adp-name-row">'
            + '<span class="adp-status-dot" style="background:' + App.statusColor(node.status_value) + ';"></span>'
            + '<a href="' + esc(node.url) + '" class="adp-name" target="_blank">' + esc(node.name) + '</a>'
            + '</div><div class="adp-tags">';
        if (node.node_type === 'vm') {
            html += '<span class="adp-tag">' + esc(node.vm_type || 'Virtual machine') + '</span>';
            var mode = node.failover_mode_effective || 'unplaced';
            html += '<span class="adp-tag hside-mode-' + esc(mode) + '">' + esc(FAILOVER_LABELS[mode] || mode) + '</span>';
            if (node.role) html += '<span class="adp-tag">' + esc(node.role) + '</span>';
        } else {
            html += '<span class="adp-tag">Cluster</span>';
            if (node.cluster_type) html += '<span class="adp-tag">' + esc(node.cluster_type) + '</span>';
        }
        html += '<span class="adp-tag">' + esc(node.status) + '</span>';
        html += '</div></div>';

        var hs = node.host_status;
        if (hs === 'down' || hs === 'degraded') {
            html += '<div class="adp-alert adp-alert-' + hs + '"><span class="adp-alert-label">' + esc(hs) + '</span>'
                + '<div class="adp-alert-detail">Cause: <strong>' + esc((node.host_down_reasons || []).join(', ')) + '</strong></div></div>';
        }
        html += simBlock(node);

        html += '<div class="topo-detail-props hside-props">';
        if (node.node_type === 'vm') {
            html += prop('Placement', esc(PLACEMENT_LABELS[node.placement] || node.placement));
            html += prop('Current host', node.host_device_id
                ? '<a href="#" data-hosting-goto="device-' + esc(node.host_device_id) + '">' + esc(node.host_device || ('device ' + node.host_device_id)) + '</a>'
                : '—');
            html += prop('Cluster', node.cluster_id
                ? '<a href="#" data-hosting-goto="cluster-' + esc(node.cluster_id) + '">' + esc(node.cluster) + '</a>' : '—');
            var eff = node.failover_mode_effective;
            html += prop('Failover', esc(FAILOVER_LABELS[eff] || eff || '—')
                + (node.failover_mode ? '' : ' <span class="text-muted">(inferred)</span>')
                + '<div class="hside-help">' + esc(FAILOVER_HELP[eff] || '') + '</div>');
            if (node.site) html += prop('Site', esc(node.site));
        } else {
            html += prop('Members', esc(node.cloud ? 'none (cloud)' : String(node.member_count)));
        }
        html += '</div>';

        html += '<div class="adp-actions">'
            + '<a href="' + esc(node.url) + '" target="_blank" class="adp-link">Open in NetBox ↗</a>'
            + simButton(node) + '</div>';

        if (node.node_type === 'vm') {
            var apps = linkedEdges('deployed_on', 'target', node.id);
            html += '<div class="adp-section-hdr">Applications <span>' + apps.length + '</span></div>';
            apps.forEach(function(e) { html += nodeRow(idOf(e.source), e.label); });
            if (!apps.length) html += '<div class="adp-empty">No applications deployed</div>';
        } else {
            var hosts = linkedEdges('cluster_member', 'source', node.id);
            if (hosts.length) {
                html += '<div class="adp-section-hdr">Member hosts <span>' + hosts.length + '</span></div>';
                hosts.forEach(function(e) { html += nodeRow(idOf(e.target)); });
            }
            html += guestRows(node, 'Guests (VMs / LXCs)');
        }
        detail.contentEl.innerHTML = html;
        wireDetail(detail);
        return true;
    };

    function prop(label, valueHtml) {
        return '<div class="topo-detail-prop"><span class="topo-detail-prop-label">' + esc(label) + '</span>'
            + '<span class="topo-detail-prop-value">' + valueHtml + '</span></div>';
    }

    // App and device panels: simulation result, VMs on a host, simulate button for devices
    H.decorateDetail = function(detail, node) {
        var el = detail.contentEl;
        if (!el) return;
        var block = simBlock(node);
        if (node.node_type === 'application') {
            var header = el.querySelector('.adp-header');
            if (block && header) header.insertAdjacentHTML('afterend', block);
            var appSim = el.querySelector('#adp-simulate-btn');
            if (appSim && H.result) appSim.textContent = 'Clear simulation';
            if (appSim && H.result) {
                appSim.addEventListener('click', function(ev) { ev.stopImmediatePropagation(); H.clear(); }, true);
            }
            return;
        }
        if (node.node_type !== 'device') return;
        var section = el.querySelector('.topo-detail-section');
        if (block && section) section.insertAdjacentHTML('afterend', block);
        var actions = el.querySelector('.topo-detail-actions');
        if (actions) {
            actions.insertAdjacentHTML('beforeend', '<button class="topo-btn hside-sim-btn" style="font-size:11px;" data-hosting-simulate="'
                + esc(node.id) + '"><i class="mdi mdi-alert-circle"></i> ' + (H.result ? 'Clear simulation' : 'Simulate failure') + '</button>');
        }
        var guests = guestsOf(node);
        var clusters = linkedEdges('cluster_member', 'target', node.id);
        if ((guests.length || clusters.length) && actions) {
            var html = '';
            if (clusters.length) {
                html += '<div class="adp-section-hdr">Cluster</div>';
                clusters.forEach(function(e) { html += nodeRow(idOf(e.source)); });
            }
            html += guestRows(node, 'Guests on this host');
            actions.insertAdjacentHTML('afterend', '<div class="hside-host-vms">' + html + '</div>');
        }
        wireDetail(detail);
    };

    /* ── Failure simulation (server side, topology/impact/) ── */

    H.simulate = function(nodeId) {
        if (!H.api || !H.impactUrl) return;
        H.clearPaint();
        H.api.get(H.impactUrl + '?node=' + encodeURIComponent(nodeId)).then(function(result) {
            H.result = result;
            H.result.source = nodeId;
            [H.renderer, H.appRenderer].forEach(function(r) { if (r) r._simulationActive = true; });
            H.state.simulationActive = true;
            paint();
            showSummary();
            refreshDetail();
        }).catch(function(err) {
            console.error('Impact simulation failed:', err);
            showSummaryError(nodeId);
        });
    };

    H.clear = function() {
        // Each renderer's clearSimulation() calls clearPaint() first
        if (H.renderer) H.renderer.clearSimulation();
        if (H.appRenderer) H.appRenderer.clearSimulation();
        H.clearPaint();
    };

    H.clearPaint = function() {
        var had = !!H.result;
        H.result = null;
        [H.renderer, H.appRenderer].forEach(function(r) { if (r) r._simulationActive = false; });
        if (H.state) H.state.simulationActive = false;
        d3.selectAll('.hsim-border, .hsim-label, .hsim-tip').remove();
        d3.selectAll(CARD_SELECTOR).attr('class', function() {
            return (this.getAttribute('class') || '').split(/\s+/).filter(function(c) {
                return c.indexOf('hsim-') !== 0;
            }).join(' ');
        });
        d3.selectAll('#topology-svg .hsim-dim-edge').classed('hsim-dim-edge', false);
        d3.selectAll('.sim-impact-summary, .sim-clear-btn').remove();
        if (had) refreshDetail();
    };

    function refreshDetail() {
        if (H.state && H.state.selectedNode && H.events) H.events.emit('node:select', H.state.selectedNode);
    }

    function paint() {
        var colors = SIM_COLORS;
        d3.selectAll(CARD_SELECTOR).each(function(d) {
            if (!d || d.id === undefined) return;
            var el = d3.select(this);
            var st = simStatus(d.id);
            el.classed('hsim-dim', !st);
            if (!st) return;
            el.classed('hsim-' + st, true);
            var bg = el.select('rect');
            var w = +bg.attr('width') || CARD_W;
            var h = +bg.attr('height') || CARD_H;
            el.append('rect').attr('class', 'hsim-border hsim-border-' + st)
                .attr('x', -2).attr('y', -2).attr('width', w + 4).attr('height', h + 4)
                .attr('rx', CARD_R + 1).attr('fill', 'none').attr('stroke', colors[st])
                .attr('pointer-events', 'none');
            el.append('text').attr('class', 'hsim-label hsim-label-' + st)
                .attr('x', 0).attr('y', -6).attr('fill', colors[st]).text(SIM_LABELS[st]);
            var reasons = (H.result.reasons || {})[d.id] || [];
            el.append('title').attr('class', 'hsim-tip')
                .text(SIM_LABELS[st] + (reasons.length ? ': ' + reasons.join(', ') : ''));
        });
        d3.selectAll('#topology-svg .edge-layer > *').each(function(e) {
            if (!e || e.source === undefined) return;
            var on = simStatus(idOf(e.source)) && simStatus(idOf(e.target));
            d3.select(this).classed('hsim-dim-edge', !on);
        });
    }

    function countBy(ids, prefix) {
        return (ids || []).filter(function(id) { return id.indexOf(prefix + '-') === 0; }).length;
    }

    function showSummary() {
        d3.selectAll('.sim-impact-summary, .sim-clear-btn').remove();
        var r = H.result;
        var recoverable = new Set(r.recoverable);
        var downNotRec = r.down.filter(function(id) { return !recoverable.has(id) && r.failed.indexOf(id) === -1; });
        var panel = d3.select('body').append('div').attr('class', 'sim-impact-summary hsim-summary');
        panel.append('div').attr('class', 'sim-title').text('Failure: ' + r.failed.map(nameOf).join(', '));
        var lines = [
            ['Apps', countBy(downNotRec, 'app'), countBy(r.recoverable, 'app'), countBy(r.degraded, 'app'), 0],
            ['VMs', countBy(downNotRec, 'vm'), countBy(r.recoverable, 'vm'), countBy(r.degraded, 'vm'),
                countBy(r.already_down, 'vm')],
        ];
        lines.forEach(function(l) {
            var parts = [];
            if (l[1]) parts.push(l[1] + ' down');
            if (l[2]) parts.push(l[2] + ' recoverable');
            if (l[3]) parts.push(l[3] + ' degraded');
            if (l[4]) parts.push(l[4] + ' already down');
            panel.append('div').attr('class', 'sim-body').text(l[0] + ': ' + (parts.join(' · ') || 'none affected'));
        });
        var infra = [];
        downNotRec.forEach(function(id) {
            if (id.indexOf('device-') === 0) infra.push([id, 'down']);
        });
        (r.isolated || []).forEach(function(id) { infra.push([id, 'isolated']); });
        if (infra.length) {
            var list = panel.append('div').attr('class', 'sim-detail hsim-infra');
            infra.slice(0, 8).forEach(function(item) {
                var reasons = (r.reasons || {})[item[0]] || [];
                list.append('div').text(nameOf(item[0]) + ' ' + item[1] + (reasons.length ? ' (' + reasons.join(', ') + ')' : ''));
            });
            if (infra.length > 8) list.append('div').text('+' + (infra.length - 8) + ' more devices');
        }
        if (r.cluster_failure_mode) {
            panel.append('div').attr('class', 'sim-detail').text('Cluster mode: ' + r.cluster_failure_mode);
        }
        addClearButton();
    }

    function showSummaryError(nodeId) {
        d3.selectAll('.sim-impact-summary').remove();
        var panel = d3.select('body').append('div').attr('class', 'sim-impact-summary hsim-summary');
        panel.append('div').attr('class', 'sim-title').text('Simulation failed for ' + nameOf(nodeId));
        panel.append('div').attr('class', 'sim-detail').text('See the browser console for details.');
        addClearButton();
    }

    function addClearButton() {
        d3.selectAll('.sim-clear-btn').remove();
        d3.select('body').append('button').attr('class', 'sim-clear-btn')
            .text('Clear Simulation').on('click', function() { H.clear(); });
    }

    // Escape clears a simulation in every mode (the app renderer only does it in app modes)
    document.addEventListener('keydown', function(e) {
        if (e.key === 'Escape' && H.result) H.clear();
    });

    /* ── PDF export (hosting mode) ── */

    H.pdfScope = function(state, nodeData) {
        if (state.topologyMode !== 'hosting') return null;
        var nodes = (nodeData || []).filter(function(n) {
            return (n.node_type === 'application' || n.node_type === 'device' || H.isHostingNode(n))
                && !state.hiddenNodes.has(n.id) && n.x !== undefined;
        });
        var nodeIds = new Set(nodes.map(function(n) { return n.id; }));
        var edges = (state.edges || []).filter(function(e) {
            var ok = e.edge_type === 'dependency' || e.edge_type === 'deployed_on' || H.isHostingEdge(e);
            return ok && nodeIds.has(idOf(e.source)) && nodeIds.has(idOf(e.target));
        });
        return { nodes: nodes, nodeIds: nodeIds, edges: edges };
    };

    App.Hosting = H;

})(TopologyApp);
