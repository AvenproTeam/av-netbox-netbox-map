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
        events.on('device:drag', refitFrames);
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
        // A cluster frame follows its hosts: its saved place is not a user position
        var L = H.appRenderer && H.appRenderer._hostingLayout;
        var modePos = H.state && layout['_pos_' + H.state.topologyMode];
        Object.keys((L && L.frames) || {}).forEach(function(id) {
            if (layout[id]) layout[id].hosting_frame = true;
            if (modePos && modePos[id]) modePos[id].hosting_frame = true;
        });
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
        var frames = hostNodes.filter(function(n) { return n._frame; });

        var cards = layer.selectAll('.hcard')
            .data(hostNodes.filter(function(n) { return !n._frame; }), function(d) { return d.id; })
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
        if (ar._hostingLayout) relabelGutterPorts(layer);
        var all = layer.selectAll('.acard, .dcard, .hcard').nodes();
        if (frames.length) all = paintFrames(ar, frames).nodes().concat(all);
        ar._cards = d3.selectAll(all);
    };

    H.styleEdges = function(ar) {
        if (!ar._lines) return;
        ar._lines.filter(H.isHostingEdge)
            .attr('class', function(d) { return 'aedge aedge-host aedge-' + d.edge_type.replace(/_/g, '-'); })
            .attr('marker-end', null);
        ar._lines.filter(H.isHostingEdge).select('title')
            .text(function(d) { return d.label || d.edge_type; });
    };

    /* ── Column layout (Hosting and Mixed modes) ──
     *
     * Columns, left to right: [network] cluster | hosts | guests | applications | gutter.
     * Hosting mode places every column; Mixed mode keeps the network layout and
     * draws a cluster as a frame around its member hosts instead of a card.
     *
     * Each column is an ordered list; vertical positions come from a weighted
     * isotonic regression (pool adjacent violators): every card gets as close as
     * possible to the centre it wants (the cards it links to in the next column)
     * while keeping the column order and a fixed gap between real card heights.
     * Same data → same positions: no randomness, ties broken by name.
     */

    var APP_W = 220;           // application card width (topology_app_renderer.js)
    var NODE_W = 200;          // device / guest / cluster card width
    var COL_GAP = 100;         // horizontal gap between columns
    var ROW_GAP = 14;          // vertical gap between cards in a column
    var FRAME_PAD = 10;        // cluster frame padding around member hosts
    var FRAME_HEAD = 26;       // cluster frame header (label) height
    var COMP_GAP = 40;         // vertical gap between unrelated groups
    var LANE_GAP = 9;          // dependency gutter lane spacing
    var LANE_START = 16;       // first gutter lane distance from the app column
    // Port rows (mirror topology_app_renderer.js: HEADER_H + SECTION_HDR_H + PORT_PAD, PORT_H + PORT_GAP)
    var PORT_TOP = 56, PORT_STEP = 17, PORT_HALF = 8;

    function nameCmp(a, b) {
        return (a.name || '').localeCompare(b.name || '') || String(a.id).localeCompare(String(b.id));
    }
    function hOf(n) { return n._cardH || n._h || CARD_H; }
    function wOf(n) { return n.node_type === 'application' ? APP_W : NODE_W; }
    function centerOf(n) {
        if (n._frame) return n._frame.y + n._frame.h / 2;
        return n.y + hOf(n) / 2;
    }
    function mean(list) {
        return list.length ? list.reduce(function(a, b) { return a + b; }, 0) / list.length : undefined;
    }
    function finite(v) { return typeof v === 'number' && isFinite(v); }

    // Saved position of a node, ignoring cluster frames (their place follows the hosts)
    function savedPos(ar, n) {
        var s = (ar.state.savedLayout || {})[String(n.id)];
        if (!s || s.x === undefined || s.hosting_frame) return null;
        return s;
    }

    /* Place an ordered column. items: [{n, want (centre y or undefined), w (weight)}].
     * Minimises sum w * (centre - want)^2 subject to order + gap (weighted PAV). */
    function placeColumn(items, x, base) {
        if (!items.length) return;
        var offsets = [], acc = 0;
        items.forEach(function(it) { offsets.push(acc); acc += hOf(it.n) + ROW_GAP; });
        // Desired top relative to the stacked offset; cards with no wish follow their neighbours
        var z = items.map(function(it, i) {
            return finite(it.want) ? it.want - hOf(it.n) / 2 - offsets[i] : undefined;
        });
        var last;
        for (var i = 0; i < z.length; i++) { if (z[i] !== undefined) last = z[i]; else if (last !== undefined) z[i] = last; }
        last = undefined;
        for (i = z.length - 1; i >= 0; i--) { if (z[i] !== undefined) last = z[i]; else z[i] = last !== undefined ? last : base; }
        var blocks = [];
        items.forEach(function(it, i) {
            var w = finite(it.want) ? (it.w || 1) : 1e-3;
            blocks.push({ sw: w, swz: w * z[i], n: 1 });
            while (blocks.length > 1) {
                var b = blocks[blocks.length - 1], a = blocks[blocks.length - 2];
                if (a.swz / a.sw <= b.swz / b.sw) break;
                a.sw += b.sw; a.swz += b.swz; a.n += b.n;
                blocks.pop();
            }
        });
        var k = 0;
        blocks.forEach(function(b) {
            var zz = b.swz / b.sw;
            for (var j = 0; j < b.n; j++, k++) {
                items[k].n.x = x;
                items[k].n.y = Math.round((zz + offsets[k]) * 10) / 10;
            }
        });
    }

    // Relations between the nodes on the map
    function relations(nodes, edges, byId) {
        var r = { members: {}, clusterOf: {}, vmTarget: {}, appAnchors: {}, vmApps: {}, deviceApps: {} };
        edges.forEach(function(e) {
            var s = idOf(e.source), t = idOf(e.target);
            if (!byId[s] || !byId[t]) return;
            if (e.edge_type === 'cluster_member') {
                (r.members[s] = r.members[s] || []).push(t);
                if (!r.clusterOf[t]) r.clusterOf[t] = s;
            } else if (e.edge_type === 'runs_on') {
                r.vmTarget[s] = t;
            } else if (e.edge_type === 'deployed_on' && byId[s].node_type === 'application') {
                (r.appAnchors[s] = r.appAnchors[s] || []).push(t);
                if (byId[t].node_type === 'vm') (r.vmApps[t] = r.vmApps[t] || []).push(s);
                else (r.deviceApps[t] = r.deviceApps[t] || []).push(s);
            }
        });
        return r;
    }

    /* Cluster frame around its member hosts (Mixed mode). Null when a member is
     * missing or the frame would cut through a card that is not a member. */
    function clusterFrame(cluster, memberIds, devById, devices) {
        var hosts = memberIds.map(function(id) { return devById[id]; }).filter(Boolean);
        if (!hosts.length || hosts.length !== memberIds.length) return null;
        var x0 = Infinity, y0 = Infinity, x1 = -Infinity, y1 = -Infinity;
        hosts.forEach(function(h) {
            x0 = Math.min(x0, h.x); y0 = Math.min(y0, h.y);
            x1 = Math.max(x1, h.x + NODE_W); y1 = Math.max(y1, h.y + hOf(h));
        });
        var f = { x: x0 - FRAME_PAD, y: y0 - FRAME_HEAD, w: x1 - x0 + 2 * FRAME_PAD, h: y1 - y0 + FRAME_HEAD + FRAME_PAD };
        var member = {};
        memberIds.forEach(function(id) { member[id] = true; });
        var blocked = devices.some(function(d) {
            if (member[d.id]) return false;
            return d.x < f.x + f.w && d.x + NODE_W > f.x && d.y < f.y + f.h && d.y + hOf(d) > f.y;
        });
        return blocked ? null : f;
    }

    function columnLayout(ar, nodes, edges, devices) {
        var mixed = ar.state.topologyMode === 'mixed';
        var byId = {}, devById = {};
        nodes.forEach(function(n) { byId[n.id] = n; });
        devices.forEach(function(n) { byId[n.id] = n; devById[n.id] = n; });
        var rel = relations(nodes, edges, byId);
        var L = { appX: null, frames: {}, portRank: null };
        ar._hostingLayout = L;

        var clusters = nodes.filter(function(n) { return n.node_type === 'cluster'; }).sort(nameCmp);
        var vms = nodes.filter(function(n) { return n.node_type === 'vm'; });
        var apps = nodes.filter(function(n) { return n.node_type === 'application'; });
        var free = function(n) { return !savedPos(ar, n); };
        function restoreSaved(list) {
            list.forEach(function(n) { var s = savedPos(ar, n); if (s) { n.x = s.x; n.y = s.y; } });
        }

        /* Host order: Mixed keeps the network layout (top to bottom); Hosting
         * groups hosts by cluster (clusters by name), then the rest by name. */
        var hostRank = {};
        var hostList = devices.slice();
        if (mixed) {
            hostList.sort(function(a, b) { return centerOf(a) - centerOf(b) || nameCmp(a, b); });
        } else {
            var seen = {}, ordered = [];
            clusters.forEach(function(c) {
                (rel.members[c.id] || []).map(function(id) { return byId[id]; }).filter(Boolean).sort(nameCmp)
                    .forEach(function(h) { if (!seen[h.id]) { seen[h.id] = true; ordered.push(h); } });
            });
            hostList.slice().sort(nameCmp).forEach(function(h) { if (!seen[h.id]) ordered.push(h); });
            hostList = ordered;
        }
        hostList.forEach(function(h, i) { hostRank[h.id] = i; });

        // Mixed: clusters with all member hosts on the map become frames
        var cardClusters = [];
        clusters.forEach(function(c) {
            delete c._frame;
            var f = mixed && free(c) ? clusterFrame(c, rel.members[c.id] || [], devById, devices) : null;
            if (f) {
                c._frame = f;
                c.x = f.x; c.y = f.y;
                L.frames[c.id] = true;
            } else {
                cardClusters.push(c);
            }
        });
        function clusterKey(c) {
            var ranks = (rel.members[c.id] || []).map(function(id) { return hostRank[id]; }).filter(finite);
            return ranks.length ? Math.max.apply(null, ranks) + 0.5 : 1e6 + clusters.indexOf(c);
        }
        cardClusters.sort(function(a, b) { return clusterKey(a) - clusterKey(b) || nameCmp(a, b); });

        // Guests grouped by host in host order, cluster-floating guests after the cluster's hosts
        function guestKey(vm) {
            var t = byId[rel.vmTarget[vm.id]];
            if (t && hostRank[t.id] !== undefined) return hostRank[t.id];
            if (t && t.node_type === 'cluster') return clusterKey(t);
            return 2e6;
        }
        vms.sort(function(a, b) { return guestKey(a) - guestKey(b) || nameCmp(a, b); });

        // Columns
        var x0 = 50, maxX = -Infinity, minY = Infinity;
        devices.forEach(function(d) { maxX = Math.max(maxX, d.x + NODE_W); minY = Math.min(minY, d.y); });
        if (!finite(maxX)) { maxX = 0; minY = 40; }
        var colCluster, colHost, colGuest;
        if (mixed) {
            colCluster = maxX + COL_GAP;
            colGuest = cardClusters.length ? colCluster + NODE_W + COL_GAP : maxX + COL_GAP;
        } else {
            colCluster = x0;
            colHost = cardClusters.length ? x0 + NODE_W + COL_GAP : x0;
            colGuest = colHost + NODE_W + COL_GAP;
            minY = 40;
        }
        var colApp = colGuest + NODE_W + COL_GAP;
        L.appX = colApp;

        // Apps in the column: deployed on a guest or a host on the map; Hosting mode also the rest
        var anchored = apps.filter(function(a) { return (rel.appAnchors[a.id] || []).length; });
        var columnApps = mixed ? anchored : apps;
        var orphanApps = apps.filter(function(a) { return columnApps.indexOf(a) === -1; });

        // Real card heights: port sides depend on x only, so set x first and let the renderer size the cards
        columnApps.forEach(function(a) { if (free(a)) a.x = colApp; });
        vms.forEach(function(v) { if (free(v)) v.x = colGuest; });
        ar._assignPortSides(edges);

        function items(list, wantOf) {
            return list.filter(free).map(function(n) {
                var w = wantOf(n);
                return { n: n, want: w ? w[0] : undefined, w: w ? w[1] : 0 };
            });
        }
        function anchorCenter(id) {
            var n = byId[id];
            if (!n || (n.y === undefined && !n._frame)) return undefined;
            return centerOf(n);
        }
        function meanOf(ids) {
            return mean(ids.map(anchorCenter).filter(finite));
        }
        var inAppColumn = {};
        columnApps.forEach(function(a) { inAppColumn[a.id] = true; });

        function placeHosts() {
            if (mixed) return;
            placeColumn(items(hostList, function(h) {
                var ids = [];
                vms.forEach(function(v) { if (rel.vmTarget[v.id] === h.id) ids.push(v.id); });
                (rel.deviceApps[h.id] || []).forEach(function(a) { ids.push(a); });
                var m = meanOf(ids);
                return finite(m) ? [m, 1] : (h.y !== undefined ? [centerOf(h), 0.05] : null);
            }), colHost, minY);
        }
        function placeClusters() {
            placeColumn(items(cardClusters, function(c) {
                var m = meanOf(rel.members[c.id] || []);
                if (finite(m)) return [m, 1];
                m = meanOf(vms.filter(function(v) { return rel.vmTarget[v.id] === c.id; }).map(function(v) { return v.id; }));
                return finite(m) ? [m, 1] : null;
            }), colCluster, minY);
        }
        function placeGuests(first) {
            placeColumn(items(vms, function(v) {
                var appIds = (rel.vmApps[v.id] || []).filter(function(id) { return inAppColumn[id]; });
                var m = first ? undefined : meanOf(appIds);
                if (finite(m)) return [m, 1];
                var a = anchorCenter(rel.vmTarget[v.id]);
                return finite(a) ? [a, first ? 1 : 0.2] : null;
            }), colGuest, minY);
        }
        function placeApps() {
            var list = columnApps.filter(free);
            var col = items(list, function(a) {
                var m = meanOf(rel.appAnchors[a.id] || []);
                return finite(m) ? [m, 1] : null;
            });
            // Apps with no anchor on the map go below the others
            var anchoredItems = col.filter(function(it) { return finite(it.want); });
            var loose = col.filter(function(it) { return !finite(it.want); });
            placeColumn(anchoredItems, colApp, minY);
            var bottom = minY;
            anchoredItems.forEach(function(it) { bottom = Math.max(bottom, it.n.y + hOf(it.n) + ROW_GAP); });
            loose.forEach(function(it) { it.n.x = colApp; it.n.y = bottom; bottom += hOf(it.n) + ROW_GAP; });
        }

        // Start: hosts stacked in order, guests next to their hosts
        if (!mixed) placeColumn(items(hostList, function() { return null; }), colHost, minY);
        placeClusters();
        placeGuests(true);
        // Applications ordered by the barycentre of the guests / hosts they are deployed on
        var bary = {};
        columnApps.forEach(function(a) { bary[a.id] = meanOf(rel.appAnchors[a.id] || []); });
        columnApps.sort(function(a, b) {
            var ba = finite(bary[a.id]) ? bary[a.id] : Infinity;
            var bb = finite(bary[b.id]) ? bary[b.id] : Infinity;
            if (Math.abs(ba - bb) > 0.01 && ba !== bb) return ba - bb;
            return nameCmp(a, b);
        });
        placeApps();
        for (var it = 0; it < 4; it++) {
            placeGuests(false);
            placeApps();
            placeHosts();
            placeClusters();
        }
        placeGuests(false);
        placeApps();
        closeGaps(mixed, nodes, devices, edges, free);
        restoreSaved(nodes);

        // Mixed: apps with nothing to anchor to stay where the upstream layout put them,
        // moved right of the dependency gutter
        if (mixed && orphanApps.length) {
            var gutterW = LANE_START + LANE_GAP * edges.filter(function(e) { return e.edge_type === 'dependency'; }).length;
            var minOrphan = Infinity;
            orphanApps.forEach(function(a) { if (free(a) && finite(a.x)) minOrphan = Math.min(minOrphan, a.x); });
            var shift = colApp + APP_W + Math.min(gutterW, 240) + COL_GAP - minOrphan;
            if (finite(shift)) {
                orphanApps.forEach(function(a) { if (free(a) && finite(a.x)) a.x += shift; });
            }
        }
    }

    /* Groups that do not share a host (e.g. a cloud cluster) settle wherever their
     * own cards agree: move each group up to just below the groups above it.
     * Groups holding a network device (Mixed mode) stay where they are. */
    function closeGaps(mixed, nodes, devices, edges, free) {
        var parent = {};
        function find(id) { while (parent[id] !== id) { parent[id] = parent[parent[id]]; id = parent[id]; } return id; }
        var all = nodes.concat(devices);
        all.forEach(function(n) { parent[n.id] = n.id; });
        edges.forEach(function(e) {
            if (e.edge_type === 'dependency' || e.edge_type === 'cable') return;
            var s = idOf(e.source), t = idOf(e.target);
            if (parent[s] === undefined || parent[t] === undefined) return;
            parent[find(s)] = find(t);
        });
        var groups = {};
        all.forEach(function(n) {
            var fixed = mixed ? devices.indexOf(n) !== -1 : false;
            if (!fixed && (!free(n) || !finite(n.y) || n._frame)) return;
            var k = find(n.id);
            var g = groups[k] = groups[k] || { nodes: [], top: Infinity, bottom: -Infinity, fixed: false };
            g.fixed = g.fixed || fixed;
            if (!fixed) g.nodes.push(n);
            g.top = Math.min(g.top, n.y);
            g.bottom = Math.max(g.bottom, n.y + hOf(n));
        });
        var list = Object.keys(groups).map(function(k) { return groups[k]; })
            .sort(function(a, b) { return a.top - b.top || a.bottom - b.bottom; });
        var floor = -Infinity;
        list.forEach(function(g) {
            var limit = floor + COMP_GAP;
            if (!g.fixed && finite(floor) && g.top > limit) {
                var dy = g.top - limit;
                g.nodes.forEach(function(n) { n.y -= dy; });
                g.bottom -= dy;
            }
            floor = Math.max(floor, g.bottom);
        });
    }

    // Mixed mode (AppRenderer.renderOverlay): network devices are already placed
    H.layoutOverlay = function(ar, nodes, edges, deviceNodes) {
        ar._hostingLayout = null;
        if (!nodes.some(H.isHostingNode)) return;
        var devices = (deviceNodes || []).filter(function(n) { return finite(n.x) && finite(n.y); });
        columnLayout(ar, nodes, edges, devices);
    };

    // Hosting mode (AppRenderer.render, after the dagre layout)
    H.layoutHosting = function(ar, nodes, edges) {
        ar._hostingLayout = null;
        if (ar.state.topologyMode !== 'hosting') return;
        var devices = nodes.filter(function(n) { return n.node_type === 'device'; });
        var rest = nodes.filter(function(n) { return n.node_type !== 'device'; });
        columnLayout(ar, rest, edges, devices);
    };

    /* ── Dependency gutter: app → app lines run right of the application column ── */

    // Both ends in the application column (not moved away by a drag)
    H.inGutter = function(ar, sn, tn, e) {
        var L = ar._hostingLayout;
        if (!L || L.appX === null || e.edge_type !== 'dependency') return false;
        if (sn.node_type !== 'application' || tn.node_type !== 'application') return false;
        return Math.abs(sn.x - L.appX) < 0.5 && Math.abs(tn.x - L.appX) < 0.5;
    };

    // After AppRenderer._assignPortSides: gutter ports ordered by the other end, lanes assigned
    H.afterPortSides = function(ar, edges) {
        var L = ar._hostingLayout;
        if (!L) return;
        var gutter = [], other = {};
        edges.forEach(function(e) {
            var sn = ar._byId[idOf(e.source)], tn = ar._byId[idOf(e.target)];
            if (!sn || !tn || !H.inGutter(ar, sn, tn, e)) return;
            gutter.push(e);
            if (e.source_port) other[e.source_port] = tn;
            if (e.target_port) other[e.target_port] = sn;
        });
        var ready = gutter.every(function(e) {
            return finite(ar._byId[idOf(e.source)].y) && finite(ar._byId[idOf(e.target)].y);
        });
        // Port order fixed once, when the cards have their final place (labels are painted once)
        if (!L.portRank && ready && gutter.length) {
            L.portRank = {};
            ar._nodes.forEach(function(n) {
                if (n.node_type !== 'application') return;
                n._portsR.slice().sort(function(a, b) {
                    var ya = other[a.id] ? centerOf(other[a.id]) : -Infinity;
                    var yb = other[b.id] ? centerOf(other[b.id]) : -Infinity;
                    return ya - yb || String(a.id).localeCompare(String(b.id));
                }).forEach(function(p, i) { L.portRank[p.id] = i; });
            });
        }
        ar._nodes.forEach(function(n) {
            if (n.node_type !== 'application') return;
            n._portsR.forEach(function(p) { p._gutter = !!other[p.id]; });
            if (!L.portRank || !n._portsR.some(function(p) { return p._gutter; })) return;
            n._portsR.sort(function(a, b) {
                var ra = L.portRank[a.id], rb = L.portRank[b.id];
                return (ra === undefined ? 1e6 : ra) - (rb === undefined ? 1e6 : rb);
            });
            n._portsR.forEach(function(p, i) { p._y = PORT_TOP + i * PORT_STEP + PORT_HALF; });
        });
        if (!ready) return;

        // Lanes: shortest spans nearest the cards, a lane holds spans that do not overlap
        var spans = gutter.map(function(e) {
            var a = endY(ar, e, 'source'), b = endY(ar, e, 'target');
            return { e: e, lo: Math.min(a, b), hi: Math.max(a, b) };
        }).sort(function(a, b) {
            return (a.hi - a.lo) - (b.hi - b.lo) || a.lo - b.lo || String(a.e.id).localeCompare(String(b.e.id));
        });
        var lanes = [];
        spans.forEach(function(s) {
            for (var i = 0; ; i++) {
                lanes[i] = lanes[i] || [];
                var clash = lanes[i].some(function(o) { return s.lo < o.hi + 6 && o.lo < s.hi + 6; });
                if (!clash) { lanes[i].push(s); s.e._lane = i; break; }
            }
        });
        L.lanes = lanes.length;
    };

    function endY(ar, e, side) {
        var n = ar._byId[idOf(e[side])];
        var py = ar._portY(e[side + '_port']);
        return n.y + (py !== null ? py : hOf(n) / 2);
    }

    function gutterPath(ar, e) {
        var L = ar._hostingLayout;
        var x0 = L.appX + APP_W;
        var gx = x0 + LANE_START + (e._lane || 0) * LANE_GAP;
        var sy = endY(ar, e, 'source'), ty = endY(ar, e, 'target');
        var dy = ty - sy, sign = dy > 0 ? 1 : -1;
        var r = Math.min(5, Math.abs(dy) / 2);
        if (r < 1) return 'M' + x0 + ',' + sy + ' L' + gx + ',' + sy + ' L' + gx + ',' + ty + ' L' + x0 + ',' + ty;
        return 'M' + x0 + ',' + sy
            + ' L' + (gx - r) + ',' + sy
            + ' Q' + gx + ',' + sy + ' ' + gx + ',' + (sy + r * sign)
            + ' L' + gx + ',' + (ty - r * sign)
            + ' Q' + gx + ',' + ty + ' ' + (gx - r) + ',' + ty
            + ' L' + x0 + ',' + ty;
    }

    /* AppRenderer._edgePath hook: gutter routes and lines to cluster frames.
     * Returns null to keep the renderer's own routing. */
    H.edgePath = function(ar, e) {
        if (!ar._hostingLayout) return null;
        var sn = ar._byId[idOf(e.source)], tn = ar._byId[idOf(e.target)];
        if (!sn || !tn || !finite(sn.x) || !finite(tn.x)) return null;
        if (H.inGutter(ar, sn, tn, e)) return gutterPath(ar, e);
        if (!H.isHostingEdge(e)) return null;
        // A frame already shows which hosts belong to the cluster
        if (e.edge_type === 'cluster_member' && sn._frame) return '';
        var f = tn._frame;
        if (!f) return null;
        // Guest → cluster frame: short line into the frame's right edge
        var right = sn.x > f.x + f.w / 2;
        var sx = right ? sn.x : sn.x + wOf(sn);
        var sy = sn.y + hOf(sn) / 2;
        var tx = right ? f.x + f.w : f.x;
        var ty = Math.max(f.y + FRAME_HEAD / 2, Math.min(f.y + f.h - 12, sy));
        var cp = Math.max(Math.abs(sx - tx) * 0.45, 30) * (right ? -1 : 1);
        return 'M' + sx + ',' + sy + ' C' + (sx + cp) + ',' + sy + ' ' + (tx - cp) + ',' + ty + ' ' + tx + ',' + ty;
    };

    // Connector dots follow the drawn path (gutter and frame routes end elsewhere)
    H.redrawDots = function(ar) {
        if (!ar._hostingLayout || !ar._lines) return;
        var layer = ar.base.g.select('.edge-layer');
        layer.selectAll('.aedge-dot').remove();
        ar._lines.each(function(e) {
            var len = this.getTotalLength ? this.getTotalLength() : 0;
            if (!len) return;
            var a = this.getPointAtLength(0), b = this.getPointAtLength(len);
            var color = e.color || '#22d3ee';
            [a, b].forEach(function(p) {
                layer.append('circle').attr('class', 'aedge-dot')
                    .attr('cx', p.x).attr('cy', p.y).attr('r', 3)
                    .attr('fill', color).attr('opacity', 0.85);
            });
        });
    };

    // Gutter ports sit on the right edge: mark direction on each row
    function relabelGutterPorts(layer) {
        layer.selectAll('.acard').each(function(d) {
            if (!d || !d._portsR || !d._portsR.some(function(p) { return p._gutter; })) return;
            var g = d3.select(this);
            var outs = 0, ins = 0;
            g.selectAll('text.aport-out').each(function(_, i) {
                var p = d._portsR[i];
                if (!p || !p._gutter) return;
                var out = p.port_class === 'dep-outgoing';
                if (out) outs++; else ins++;
                d3.select(this).text((out ? '→ ' : '← ') + trunc(p.name, 13))
                    .classed('aport-gutter-out', out).classed('aport-gutter-in', !out);
            });
            var hdr = outs && ins ? '→ USES · ← USED BY' : outs ? 'DEPENDS ON →' : '← NEEDED BY';
            g.selectAll('text.aport-section-hdr').filter(function() {
                return d3.select(this).attr('text-anchor') === 'end';
            }).text(hdr);
        });
    }

    /* ── Cluster frames (Mixed mode) ── */

    function paintFrames(ar, frames) {
        var edgeLayer = ar.base.g.select('.edge-layer');
        var fl = edgeLayer.insert('g', ':first-child').attr('class', 'hosting-frame-layer');
        var cards = fl.selectAll('.hcard')
            .data(frames, function(d) { return d.id; })
            .enter().append('g')
            .attr('class', 'hcard hcard-cluster hcard-frame')
            .attr('transform', function(d) { return 'translate(' + d._frame.x + ',' + d._frame.y + ')'; });
        cards.each(function(d) {
            var g = d3.select(this);
            var f = d._frame;
            g.append('rect').attr('class', 'hcard-bg')
                .attr('width', f.w).attr('height', f.h).attr('rx', 8);
            g.append('rect').attr('class', 'hframe-head')
                .attr('width', f.w).attr('height', FRAME_HEAD - 4).attr('rx', 8);
            g.append('text').attr('class', 'hcard-icon').attr('x', 8).attr('y', 15).text('▦');
            var name = g.append('text').attr('class', 'hcard-name').attr('x', 22).attr('y', 15)
                .text(trunc(d.name, 20));
            var nameW = name.node().getComputedTextLength ? name.node().getComputedTextLength() : 0;
            var sub = [d.cluster_type, d.member_count === 1 ? '1 host' : (d.member_count || 0) + ' hosts']
                .filter(Boolean).join(' · ');
            var room = Math.floor((f.w - 22 - nameW - 24) / 5);
            if (room > 4) {
                g.append('text').attr('class', 'hcard-sub').attr('x', 22 + nameW + 6).attr('y', 15)
                    .text(trunc(sub, room));
            }
            g.append('circle').attr('class', 'hcard-status')
                .attr('cx', f.w - 10).attr('cy', 11).attr('r', 3.5)
                .attr('fill', App.statusColor(d.status_value));
            var hs = d.host_status;
            if (hs === 'down' || hs === 'degraded' || hs === 'isolated') {
                g.append('text').attr('class', 'hcard-health hcard-health-' + hs)
                    .attr('x', f.w - 18).attr('y', 14).attr('text-anchor', 'end').text(hs.toUpperCase());
            }
            g.append('title').attr('class', 'hcard-tip')
                .text(d.name + '\n' + H.subtitle(d) + '\nCluster: frame around its member hosts');
        });
        // The frame follows its hosts: no dragging it away
        cards.on('mousedown.hframe touchstart.hframe', function(ev) { ev.stopImmediatePropagation(); });
        return cards;
    }

    // Mixed mode: a host dragged by the network renderer takes its cluster frame along
    function refitFrames(data) {
        var ar = H.appRenderer;
        if (!ar || !ar._hostingLayout || !ar._nodes) return;
        ar._nodes.forEach(function(c) {
            if (!c._frame) return;
            var ids = (H.state.edges || []).filter(function(e) {
                return e.edge_type === 'cluster_member' && idOf(e.source) === c.id;
            }).map(function(e) { return idOf(e.target); });
            if (ids.indexOf(data.id) === -1) return;
            var x0 = Infinity, y0 = Infinity, x1 = -Infinity, y1 = -Infinity;
            ids.forEach(function(id) {
                var h = ar._byId[id];
                if (!h) return;
                var hx = id === data.id ? data.x : h.x, hy = id === data.id ? data.y : h.y;
                x0 = Math.min(x0, hx); y0 = Math.min(y0, hy);
                x1 = Math.max(x1, hx + NODE_W); y1 = Math.max(y1, hy + hOf(h));
            });
            if (!finite(x0)) return;
            var f = c._frame;
            f.x = x0 - FRAME_PAD; f.y = y0 - FRAME_HEAD;
            f.w = x1 - x0 + 2 * FRAME_PAD; f.h = y1 - y0 + FRAME_HEAD + FRAME_PAD;
            c.x = f.x; c.y = f.y;
            var g = d3.selectAll('#topology-svg .hcard-frame').filter(function(d) { return d && d.id === c.id; });
            g.attr('transform', 'translate(' + f.x + ',' + f.y + ')');
            g.select('.hcard-bg').attr('width', f.w).attr('height', f.h);
            g.select('.hframe-head').attr('width', f.w);
            g.select('.hcard-status').attr('cx', f.w - 10);
        });
    }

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
