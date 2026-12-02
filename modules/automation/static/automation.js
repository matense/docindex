/* Automation editor — Drawflow canvas + palette + per-node config inspector.
   Vanilla IIFE mounted on demand (SPA-safe: the inline bootstrap in
   editor.html appends this script once and caches the API on window). */
(function () {
    'use strict';

    let editor = null;        // Drawflow instance
    let root = null;          // #automation-editor-root
    let specByType = {};      // node type -> spec
    let stagger = 0;          // placement offset for palette clicks
    let nodeOutputs = {};     // dfId -> {port: text} from the last preview run
    let nodeRich = {};        // dfId -> {port: rich} table/JSON structs
    let currentUnmount = null; // teardown of the live mount (SPA-safe re-mount)
    let versionPollTimer = null;
    let liveRunTimer = null;  // 1.5 s status poll during full runs
    let resizeRO = null;

    // ------------------------------------------------------------------
    // Helpers
    // ------------------------------------------------------------------
    function esc(s) {
        const d = document.createElement('div');
        d.textContent = s == null ? '' : String(s);
        return d.innerHTML;
    }

    function truncate(s, n) {
        s = String(s == null ? '' : s).replace(/\s+/g, ' ').trim();
        return s.length > n ? s.slice(0, n - 1) + '…' : s;
    }

    function nodeHtml(type, spec) {
        return `<div class="wf-node-card wf-cat-${spec.category || 'Input'}" data-type="${esc(type)}">` +
            `<span class="wf-node-status" aria-hidden="true"></span>` +
            `<span class="wf-node-ico"><i class="fas ${spec.icon || 'fa-cube'}"></i></span>` +
            `<span class="min-w-0 flex-1">` +
            `<span class="wf-node-label block">${esc(spec.label || type)}</span>` +
            `<span class="wf-node-summary block"></span>` +
            `<code class="wf-node-id"></code>` +
            `</span>` +
            `<span class="wf-node-kind"></span>` +
            `<i class="fas fa-pen wf-node-edit" title="Double-click to configure"></i>` +
            `</div>`;
    }

    function portIndex(ports, name) {
        const idx = ports.findIndex(p => p.name === name);
        return idx >= 0 ? idx + 1 : 1;  // drawflow ports are 1-based
    }

    // Label every socket with "port: kind" (tooltips + tiny tags) so
    // wiring mistakes are visible before validation complains.
    function decoratePorts(dfId, spec) {
        const el = document.getElementById(`node-${dfId}`);
        if (!el || !spec) return;
        (spec.inputs || []).forEach((p, i) => {
            el.querySelectorAll(`.input_${i + 1}`).forEach(s => {
                s.title = `${p.name}: ${p.kind || 'any'}${p.multiple ? ' (many wires)' : ''}`;
                s.dataset.kind = p.kind || 'any';
                s.dataset.multiple = p.multiple ? '1' : '0';
            });
        });
        (spec.outputs || []).forEach((p, i) => {
            el.querySelectorAll(`.output_${i + 1}`).forEach(s => {
                s.title = `${p.name}: ${p.kind || 'any'}`;
                s.dataset.kind = p.kind || 'any';
                s.dataset.multiple = p.multiple ? '1' : '0';
            });
        });
    }

    function typeClass(type) {
        return 'wf-node wf-type-' + type.replace(/[^a-z0-9]+/g, '-');
    }

    // ------------------------------------------------------------------
    // {{ nX }} reference wires (dashed): template references create real
    // execution dependencies but Drawflow draws no wire for them, so the
    // node looks orphaned. This overlay draws dashed amber curves for
    // every {{ ref }} between nodes on the canvas.
    // ------------------------------------------------------------------
    let refSvg = null;
    let refRaf = 0;

    function ensureRefLayer() {
        if (refSvg || !editor || !editor.precanvas) return refSvg;
        refSvg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
        refSvg.setAttribute('class', 'wf-ref-layer');
        refSvg.style.cssText =
            'position:absolute;left:0;top:0;overflow:visible;' +
            'pointer-events:none;';
        editor.precanvas.insertBefore(refSvg, editor.precanvas.firstChild);
        return refSvg;
    }

    function scanRefs(value, into) {
        if (typeof value === 'string') {
            const re = /\{\{\s*([A-Za-z0-9_]+)/g;
            let m;
            while ((m = re.exec(value))) into.add(m[1]);
        } else if (Array.isArray(value)) {
            value.forEach(v => scanRefs(v, into));
        } else if (value && typeof value === 'object') {
            Object.values(value).forEach(v => scanRefs(v, into));
        }
    }

    function refDfId(graphId) {
        // Saved-graph id -> canvas id: exact match first (custom ids like
        // 'nd' survive round-trips now), then the 'nX' convention.
        for (const [dfId, gid] of Object.entries(exportIds)) {
            if (gid === graphId) return parseInt(dfId, 10);
        }
        const m = /^n(\d+)$/.exec(graphId);
        return m ? parseInt(m[1], 10) : null;
    }

    function graphRefs() {
        // dfId -> [graph ids it references], self-refs excluded.
        const out = {};
        let data = {};
        try {
            data = editor.drawflow.drawflow[editor.module].data || {};
        } catch { return out; }
        Object.keys(data).forEach(dfId => {
            const node = nodeData(dfId);
            if (!node) return;
            const refs = new Set();
            scanRefs(node.config || {}, refs);
            // Self-reference (custom graph id or the 'nX' convention).
            refs.delete(exportIds[dfId] || ('n' + dfId));
            refs.delete('n' + dfId);
            if (refs.size) out[dfId] = [...refs];
        });
        return out;
    }

    function scheduleRefRender() {
        if (refRaf) return;
        refRaf = requestAnimationFrame(() => {
            refRaf = 0;
            renderRefWires();
            renderMinimap();
        });
    }

    function renderRefWires() {
        const svg = ensureRefLayer();
        if (!svg) return;
        svg.innerHTML = '';
        const refs = graphRefs();
        const dfIds = Object.keys(refs);
        if (!dfIds.length) {
            svg.setAttribute('width', 1);
            svg.setAttribute('height', 1);
            return;
        }
        const NS = 'http://www.w3.org/2000/svg';
        let maxX = 0, maxY = 0;
        dfIds.forEach(dfId => {
            const dstEl = document.getElementById(`node-${dfId}`);
            if (!dstEl) return;
            refs[dfId].forEach(gid => {
                const srcDf = refDfId(gid);
                if (srcDf == null) return;
                const srcEl = document.getElementById(`node-${srcDf}`);
                if (!srcEl || srcEl === dstEl) return;
                const x1 = srcEl.offsetLeft + srcEl.offsetWidth;
                const y1 = srcEl.offsetTop + srcEl.offsetHeight / 2;
                const x2 = dstEl.offsetLeft;
                const y2 = dstEl.offsetTop + dstEl.offsetHeight / 2;
                const dx = Math.max(40, Math.abs(x2 - x1) / 2);
                const path = document.createElementNS(NS, 'path');
                path.setAttribute('d',
                    `M ${x1} ${y1} C ${x1 + dx} ${y1}, ${x2 - dx} ${y2}, ${x2} ${y2}`);
                path.setAttribute('class', 'wf-ref-wire');
                const title = document.createElementNS(NS, 'title');
                title.textContent = `{{ ${gid} }} reference — data flows here at run time`;
                path.appendChild(title);
                svg.appendChild(path);
                maxX = Math.max(maxX, x1, x2);
                maxY = Math.max(maxY, y1, y2);
            });
        });
        svg.setAttribute('width', Math.max(1, maxX + 60));
        svg.setAttribute('height', Math.max(1, maxY + 60));
    }

    // ------------------------------------------------------------------
    // Node card summary line (what the node is configured to do)
    // ------------------------------------------------------------------
    function configSummary(type, config) {
        const c = config || {};
        switch (type) {
            case 'input.text':
                return c.content ? truncate(c.content, 26) : 'empty text';
            case 'input.trigger':
                return 'the file the run is started from';
            case 'input.param': {
                const name = c.param || 'unnamed';
                const mode = String(c.ask || 'yes') !== 'no'
                    ? 'asks' : 'static';
                return `${mode} · ${truncate(name, 18)}`;
            }
            case 'input.drive': {
                const name = c.param || 'unnamed';
                const mode = String(c.ask || 'yes') !== 'no'
                    ? 'asks' : 'static';
                const drive = (window.automationEditorData.drives || [])
                    .find(d => String(d.id) === String(c.drive_id));
                const where = drive ? ` · ${truncate(drive.name, 14)}`
                    : (String(c.ask || 'yes') === 'no' ? ' · no drive' : '');
                return `${mode} · ${truncate(name, 14)}${where}`;
            }
            case 'transform.read_files':
                return 'reads up to ' + (c.max_chars || 6000) + ' chars/file';
            case 'notebook.input': {
                const nb = (window.automationEditorData.notebooks || [])
                    .find(n => String(n.id) === String(c.notebook_id));
                const base = nb ? truncate(nb.name, 26) : 'no notebook selected';
                return c.cell_id ? `one cell in ${base}` : base;
            }
            case 'notebook.output': {
                if (c.notebook_id) {
                    const nb = (window.automationEditorData.notebooks || [])
                        .find(n => String(n.id) === String(c.notebook_id));
                    const name = nb ? truncate(nb.name, 18)
                        : '#' + c.notebook_id;
                    if (c.cell_id) return 'one cell in ' + name;
                    return (c.mode === 'replace' ? 'replace in '
                            : 'append to ') + name;
                }
                return 'new: ' + truncate(c.name || 'notebook', 20);
            }
            case 'input.file':
                return c.file_name ? truncate(c.file_name, 26)
                    : (c.file_id ? 'file #' + c.file_id : 'no file selected');
            case 'docindex.search_files':
                return c.query ? `"${truncate(c.query, 22)}"` : 'no query';
            case 'transform.template':
                return truncate(c.template, 26) || 'empty template';
            case 'transform.json_path':
                return c.path || 'whole document';
            case 'transform.table_filter': {
                const conds = Array.isArray(c.conditions) && c.conditions.length
                    ? c.conditions
                    : (c.column ? [c] : []);
                if (!conds.length) return 'not configured';
                const joined = conds
                    .map(x => [x.column, x.op, x.value]
                        .filter(Boolean).join(' '))
                    .join(c.match === 'any' ? ' OR ' : ' AND ');
                return truncate(joined, 30) || 'not configured';
            }
            case 'transform.table_select': {
                const picks = Array.isArray(c.picks) && c.picks.length
                    ? c.picks : null;
                if (picks) {
                    return truncate(picks
                        .map(p => [p.column, p.alias].filter(Boolean)
                            .join(' as '))
                        .filter(Boolean).join(', '), 30) || 'no columns';
                }
                return truncate(c.columns, 26) || 'no columns';
            }
            case 'ai.prompt':
            case 'ai.extract_json':
            case 'ai.agent':
                return c.prompt ? truncate(c.prompt, 26) : 'no prompt';
            case 'logic.condition': {
                const OPS = {
                    equals: '=', not_equals: '≠', contains: 'contains',
                    not_contains: '¬contains', gt: '>', lt: '<', gte: '≥',
                    lte: '≤', empty: 'is empty', not_empty: 'not empty',
                    in: 'in', not_in: 'not in',
                };
                const conds = Array.isArray(c.conditions) && c.conditions.length
                    ? c.conditions : null;
                if (conds) {
                    const joined = conds
                        .map(x => [x.column || '—', OPS[x.op] || x.op || '?', x.value || '']
                            .filter(Boolean).join(' '))
                        .join(c.match === 'any' ? ' OR ' : ' AND ');
                    return truncate(joined, 34) || 'not configured';
                }
                const op = OPS[c.op] || c.op || '?';
                const right = ['empty', 'not_empty'].includes(c.op)
                    ? '' : (c.right || '');
                return [c.left, op, right].filter(Boolean).join(' ')
                    || 'not configured';
            }
            case 'output.save_file': {
                const drive = (window.automationEditorData.drives || [])
                    .find(d => String(d.id) === String(c.drive_id));
                const where = drive ? ` → ${drive.name}` : '';
                return (c.name || 'output') + where;
            }
            case 'transform.table_aggregate': {
                const aggs = Array.isArray(c.aggs) ? c.aggs : [];
                if (!aggs.length) return 'no calculations';
                const first = aggs[0];
                const label = `${first.func || 'sum'}(${first.column || '?'})`;
                const more = aggs.length > 1 ? ` +${aggs.length - 1}` : '';
                const by = (c.groups || []).filter(Boolean);
                return truncate(label + more
                    + (by.length ? ` by ${by.join(', ')}` : ''), 30);
            }
            case 'transform.table_join': {
                const keys = Array.isArray(c.keys) ? c.keys.filter(k => k.left || k.right) : [];
                if (keys.length) {
                    const joined = keys.map(k => `${k.left || '—'} = ${k.right || '—'}`).join(', ');
                    return truncate(`${joined} (${c.how || 'inner'})`, 34);
                }
                return [c.left_on, '=', c.right_on].every(Boolean)
                    ? truncate(`${c.left_on} = ${c.right_on} (${c.how || 'inner'})`, 30)
                    : 'not configured';
            }
        case 'transform.table_union':
            return c.mode === 'all' ? 'keep everything' : 'no repeats';
        case 'transform.table_except': {
            const cols = (c.columns || []).filter(Boolean);
            return cols.length ? truncate(`minus on ${cols.join(', ')}`, 26) : 'minus whole rows';
        }
            case 'transform.table_sort':
                return c.column
                    ? truncate(`${c.column} ${c.direction === 'desc' ? '↓' : '↑'}`, 26)
                    : 'no column';
            case 'transform.table_pivot': {
                const idx = (c.index || []).filter(Boolean);
                if (!c.pivot_column || !c.value_column) return 'not configured';
                return truncate(`[${idx.join(', ') || '…'}] ${c.pivot_column} → ${c.value_column} (${c.agg || 'sum'})`, 34);
            }
            case 'transform.table_dedupe': {
                const cols = (c.columns || []).filter(Boolean);
                return cols.length ? truncate(`on ${cols.join(', ')}`, 26)
                    : 'whole rows';
            }
            case 'transform.table_compute':
                return c.new_column
                    ? truncate(`${c.new_column} = ${c.formula || '?'}`, 30)
                    : 'not configured';
            case 'output.save_table': {
                const drive = (window.automationEditorData.drives || [])
                    .find(d => String(d.id) === String(c.drive_id));
                const where = drive ? ` → ${drive.name}` : '';
                return (c.name || 'table') + where;
            }
            case 'transform.text_split':
                return `${c.mode === 'lines' ? 'lines' : 'chars'} / ${c.size || 4000}`;
            case 'input.folder_list': {
                const drive = (window.automationEditorData.drives || [])
                    .find(d => String(d.id) === String(c.drive_id));
                const where = drive ? drive.name : 'no drive';
                const ext = c.extension ? ` · .${c.extension}` : '';
                return truncate(`${where}${ext}`, 26);
            }
            case 'output.copy_file': {
                const drive = (window.automationEditorData.drives || [])
                    .find(d => String(d.id) === String(c.drive_id));
                return drive ? `copy → ${drive.name}` : 'no target drive';
            }
            case 'input.http':
                return c.url ? truncate(c.url.replace(/^https?:\/\//, ''), 26)
                    : 'no URL';
            default:
                return '';
        }
    }

    // Drawflow's getNodeFromId returns a deep COPY (JSON round-trip) —
    // writing to it loses the edit. This returns the live data object.
    function nodeData(dfId) {
        const entry = editor.drawflow.drawflow[editor.module].data[dfId];
        return entry ? entry.data : null;
    }

    // Missing-required detection from the spec (not string-matching the
    // summary): which required fields are still empty. Special cases
    // mirror the backend diagnose rules.
    function configIssues(type, config) {
        const c = config || {};
        const spec = specByType[type] || {};
        const missing = [];
        (spec.fields || []).forEach(f => {
            if (!f.required) return;
            const v = c[f.name];
            const empty = (typeof v === 'string' && !v.trim()) ||
                v === null || v === undefined || v === '' ||
                (Array.isArray(v) && !v.length);
            if (empty) missing.push(f.label || f.name);
        });
        if (type === 'notebook.output' &&
                !(String(c.notebook_id || '').trim() || String(c.name || '').trim()) &&
                !missing.includes('Notebook')) {
            missing.push('Notebook or new name');
        }
        if (type === 'logic.condition' &&
                !(c.conditions || []).length && !String(c.left || '').trim()) {
            missing.push('Conditions');
        }
        if (type === 'input.param' && (c.kind || 'text') === 'select' &&
                !String(c.options || '').trim()) {
            missing.push('Dropdown options');
        }
        if (type === 'input.param' && (c.kind || 'text') === 'file' &&
                !String(c.file_id || '').trim()) {
            missing.push('Static file');
        }
        return missing;
    }

    function refreshCard(dfId) {
        const el = document.getElementById(`node-${dfId}`);
        if (!el) return;
        const data = nodeData(dfId);
        if (!data) return;
        const summary = el.querySelector('.wf-node-summary');
        const text = configSummary(data.type, data.config);
        if (summary) {
            summary.textContent = text;
        }
        const card = el.querySelector('.wf-node-card');
        if (card) {
            const missing = configIssues(data.type, data.config);
            card.classList.toggle('is-missing', missing.length > 0);
            card.title = missing.length ? 'Missing: ' + missing.join(', ') : '';
            const kind = ((specByType[data.type] || {}).outputs || [])[0];
            const kindEl = el.querySelector('.wf-node-kind');
            if (kindEl) kindEl.textContent = kind ? kind.kind || '' : '';
            const badge = el.querySelector('.wf-node-id');
            if (badge) badge.textContent = exportIds[dfId] || ('n' + dfId);
            decoratePorts(dfId, specByType[data.type]);
        }
    }

    // ------------------------------------------------------------------
    // Graph conversion: our JSON <-> drawflow
    // ------------------------------------------------------------------
    // Drawflow ids are session-local (1, 2, 3…): the graph's own node
    // ids ('n3', 'filter1', …) — which {{ refs }} point at — live here so
    // exportGraph writes them back unchanged instead of renumbering
    // nodes and silently breaking every {{ ref }} on autosave.
    let exportIds = {};

    function loadGraph(graph) {
        editor.clear();
        exportIds = {};
        const idMap = {};  // our id -> drawflow id
        (graph.nodes || []).forEach(node => {
            const spec = specByType[node.type];
            if (!spec) return;  // type no longer available (module off)
            const dfId = editor.addNode(
                node.type,
                (spec.inputs || []).length,
                (spec.outputs || []).length,
                node.x || 60, node.y || 60,
                typeClass(node.type),
                { type: node.type, config: Object.assign({}, node.config) },
                nodeHtml(node.type, spec));
            idMap[node.id] = dfId;
            exportIds[dfId] = node.id;
            refreshCard(dfId);
        });
        (graph.edges || []).forEach(edge => {
            const from = idMap[edge.from], to = idMap[edge.to];
            if (!from || !to) return;
            const fromData = nodeData(from), toData = nodeData(to);
            if (!fromData || !toData) return;
            const fromSpec = specByType[fromData.type];
            const toSpec = specByType[toData.type];
            editor.addConnection(
                from, to,
                'output_' + portIndex(fromSpec.outputs || [], edge.from_port),
                'input_' + portIndex(toSpec.inputs || [], edge.to_port));
        });
        // Drawflow positions the SVG wires from getBoundingClientRect();
        // on a fresh page load the layout is NOT settled yet when nodes are
        // added (Tailwind CDN compiles styles async, webfonts pop in late),
        // so a single early redraw leaves wires detached. Redraw repeatedly
        // until everything has settled.
        scheduleRedraws();
        scheduleRefRender();
    }

    // 6.2: 30-step canvas undo/redo over serialized graph states.
    // Commits happen after each settled mutation (add/delete/move/wire,
    // inspector session); undo/redo restore via loadGraph + autosave.
    const UNDO_DEPTH = 30;
    let undoStack = [];
    let redoStack = [];
    let suppressUndoCommit = false;  // true while loadGraph rebuilds
    let moveCommitTimer = null;
    function snapshotGraph() {
        try { return JSON.stringify(exportGraph()); }
        catch { return null; }
    }
    function commitUndo() {
        if (suppressUndoCommit) return;
        const s = snapshotGraph();
        if (!s) return;
        if (undoStack[undoStack.length - 1] === s) return;
        undoStack.push(s);
        if (undoStack.length > UNDO_DEPTH) undoStack.shift();
        redoStack = [];
    }
    function restoreSnapshot(s) {
        let graph;
        try { graph = JSON.parse(s); } catch { return false; }
        suppressUndoCommit = true;
        try {
            closeInspectorDrawer();
            loadGraph(graph);
        } finally { suppressUndoCommit = false; }
        markDirty();
        return true;
    }
    function undo() {
        const cur = snapshotGraph();
        if (!cur) return false;
        while (undoStack.length && undoStack[undoStack.length - 1] === cur) undoStack.pop();
        const prev = undoStack.pop();
        if (prev == null) { window.uiToast('Nothing to undo.', 'info'); return false; }
        redoStack.push(cur);
        if (redoStack.length > UNDO_DEPTH) redoStack.shift();
        return restoreSnapshot(prev);
    }
    function redo() {
        const cur = snapshotGraph();
        if (!cur) return false;
        while (redoStack.length && redoStack[redoStack.length - 1] === cur) redoStack.pop();
        const next = redoStack.pop();
        if (next == null) { window.uiToast('Nothing to redo.', 'info'); return false; }
        undoStack.push(cur);
        if (undoStack.length > UNDO_DEPTH) undoStack.shift();
        return restoreSnapshot(next);
    }

    let _redrawTimers = [];

    function redrawAllConnections() {
        try {
            if (!editor || !editor.drawflow) return;
            const dd = editor.drawflow.drawflow || {};
            const mod = dd[editor.module || 'Home'] || {};
            const data = mod.data || {};
            Object.keys(data).forEach(dfId => {
                try { editor.updateConnectionNodes('node-' + dfId); } catch { /* gone */ }
            });
        } catch { /* editor not ready */ }
    }

    function scheduleRedraws() {
        _redrawTimers.forEach(clearTimeout);
        _redrawTimers = [];
        const run = () => redrawAllConnections();
        requestAnimationFrame(() => requestAnimationFrame(run));
        // Spread over ~2.5s: covers Tailwind CDN compile + font swap.
        [150, 500, 1200, 2500].forEach(ms => _redrawTimers.push(setTimeout(run, ms)));
        if (document.fonts && document.fonts.ready) {
            document.fonts.ready.then(run).catch(() => {});
        }
    }

    // ------------------------------------------------------------------
    // Canvas HUD: zoom / fit-to-view / auto-layout / minimap
    // ------------------------------------------------------------------
    function applyView() {
        if (!editor || !editor.precanvas) return;
        editor.precanvas.style.transform =
            'translate(' + editor.canvas_x + 'px, ' +
            editor.canvas_y + 'px) scale(' + editor.zoom + ')';
        editor.zoom_last_value = editor.zoom;
        scheduleRefRender();
    }

    // Scale + center the canvas so every node is visible. Named for
    // reuse: the `F` keyboard shortcut calls this exact helper.
    function fitView() {
        if (!editor) return;
        let data = {};
        try {
            data = editor.drawflow.drawflow[editor.module].data || {};
        } catch { return; }
        const ids = Object.keys(data);
        if (!ids.length) return;
        let minX = Infinity, minY = Infinity,
            maxX = -Infinity, maxY = -Infinity;
        ids.forEach(dfId => {
            const n = data[dfId];
            const el = document.getElementById('node-' + dfId);
            const w = el && el.offsetWidth ? el.offsetWidth : 200;
            const h = el && el.offsetHeight ? el.offsetHeight : 90;
            minX = Math.min(minX, n.pos_x);
            minY = Math.min(minY, n.pos_y);
            maxX = Math.max(maxX, n.pos_x + w);
            maxY = Math.max(maxY, n.pos_y + h);
        });
        const canvas = document.getElementById('drawflow');
        const rect = canvas ? canvas.getBoundingClientRect()
            : { width: 800, height: 600 };
        if (!rect.width || !rect.height) return;
        const pad = 60;
        const bw = Math.max(1, maxX - minX);
        const bh = Math.max(1, maxY - minY);
        const zMin = editor.zoom_min || 0.5;
        const zMax = editor.zoom_max || 1.6;
        editor.zoom = Math.min(zMax, Math.max(zMin, Math.min(
            (rect.width - pad * 2) / bw,
            (rect.height - pad * 2) / bh)));
        editor.canvas_x = rect.width / 2 - (minX + maxX) / 2 * editor.zoom;
        editor.canvas_y = rect.height / 2 - (minY + maxY) / 2 * editor.zoom;
        applyView();
        redrawAllConnections();
    }

    // Arrange nodes in topological columns, left to right (Kahn
    // layers), then redraw the wires for their new positions.
    function autoLayout() {
        if (!editor) return;
        let data = {};
        try {
            data = editor.drawflow.drawflow[editor.module].data || {};
        } catch { return; }
        const ids = Object.keys(data);
        if (!ids.length) return;
        const succ = {}, indeg = {};
        ids.forEach(id => { succ[id] = []; indeg[id] = 0; });
        ids.forEach(id => {
            Object.values((data[id] || {}).outputs || {}).forEach(out => {
                (out.connections || []).forEach(c => {
                    const to = String(c.node);
                    if ((to in succ) && !succ[id].includes(to)) {
                        succ[id].push(to);
                        indeg[to] += 1;
                    }
                });
            });
        });
        const layer = {};
        let frontier = ids.filter(id => indeg[id] === 0).sort();
        let depth = 0;
        while (frontier.length) {
            const next = [];
            frontier.forEach(id => { layer[id] = depth; });
            frontier.forEach(id => {
                succ[id].forEach(to => {
                    indeg[to] -= 1;
                    if (indeg[to] === 0) next.push(to);
                });
            });
            frontier = [...new Set(next)].sort();
            depth += 1;
        }
        // Leftover nodes are on a cycle: park them in a final column.
        ids.forEach(id => { if (!(id in layer)) layer[id] = depth; });
        const cols = {};
        ids.forEach(id => {
            (cols[layer[id]] = cols[layer[id]] || []).push(id);
        });
        Object.values(cols).forEach(col => col.sort(
            (a, b) => data[a].pos_y - data[b].pos_y));
        const X0 = 80, Y0 = 80, DX = 320, DY = 200;
        Object.keys(cols).map(Number).sort((a, b) => a - b)
            .forEach(col => {
                cols[col].forEach((id, row) => {
                    const x = X0 + col * DX, y = Y0 + row * DY;
                    data[id].pos_x = x;
                    data[id].pos_y = y;
                    const el = document.getElementById('node-' + id);
                    if (el) {
                        el.style.left = x + 'px';
                        el.style.top = y + 'px';
                    }
                });
            });
        markDirty();
        redrawAllConnections();
        scheduleRefRender();
    }

    // Compact 160x100px SVG minimap (bottom-right): one dot per node,
    // one line per wire, plus the current viewport outline. Refreshed
    // from scheduleRefRender() so it tracks every canvas change.
    function renderMinimap() {
        const svg = document.getElementById('wf-minimap');
        if (!svg || !editor) return;
        let data = {};
        try {
            data = editor.drawflow.drawflow[editor.module].data || {};
        } catch { return; }
        const W = 160, H = 100, NS = 'http://www.w3.org/2000/svg';
        svg.innerHTML = '';
        const ids = Object.keys(data);
        if (!ids.length) return;
        const size = dfId => {
            const el = document.getElementById('node-' + dfId);
            return {
                w: el && el.offsetWidth ? el.offsetWidth : 200,
                h: el && el.offsetHeight ? el.offsetHeight : 90,
            };
        };
        let minX = Infinity, minY = Infinity,
            maxX = -Infinity, maxY = -Infinity;
        ids.forEach(dfId => {
            const n = data[dfId], s = size(dfId);
            minX = Math.min(minX, n.pos_x);
            minY = Math.min(minY, n.pos_y);
            maxX = Math.max(maxX, n.pos_x + s.w);
            maxY = Math.max(maxY, n.pos_y + s.h);
        });
        const bw = Math.max(1, maxX - minX);
        const bh = Math.max(1, maxY - minY);
        const s = Math.min((W - 16) / bw, (H - 16) / bh);
        const ox = (W - bw * s) / 2 - minX * s;
        const oy = (H - bh * s) / 2 - minY * s;
        const X = x => ox + x * s, Y = y => oy + y * s;
        // Wires first (under the nodes).
        ids.forEach(dfId => {
            const n = data[dfId];
            const s0 = size(dfId);
            const x1 = X(n.pos_x + s0.w / 2), y1 = Y(n.pos_y + s0.h / 2);
            Object.values(n.outputs || {}).forEach(out => {
                (out.connections || []).forEach(c => {
                    const t = data[String(c.node)];
                    if (!t) return;
                    const st = size(String(c.node));
                    const line = document.createElementNS(NS, 'line');
                    line.setAttribute('x1', x1);
                    line.setAttribute('y1', y1);
                    line.setAttribute('x2', X(t.pos_x + st.w / 2));
                    line.setAttribute('y2', Y(t.pos_y + st.h / 2));
                    line.setAttribute('stroke', 'currentColor');
                    line.setAttribute('stroke-opacity', '0.35');
                    line.setAttribute('stroke-width', '1');
                    svg.appendChild(line);
                });
            });
        });
        ids.forEach(dfId => {
            const n = data[dfId], sn = size(dfId);
            const r = document.createElementNS(NS, 'rect');
            r.setAttribute('x', X(n.pos_x));
            r.setAttribute('y', Y(n.pos_y));
            r.setAttribute('width', Math.max(2, sn.w * s));
            r.setAttribute('height', Math.max(2, sn.h * s));
            r.setAttribute('rx', 2);
            r.setAttribute('fill', 'currentColor');
            r.setAttribute('fill-opacity', '0.55');
            svg.appendChild(r);
        });
        // Viewport outline.
        const canvas = document.getElementById('drawflow');
        if (canvas && editor.zoom) {
            const rect = canvas.getBoundingClientRect();
            const v = document.createElementNS(NS, 'rect');
            v.setAttribute('x', X(-editor.canvas_x / editor.zoom));
            v.setAttribute('y', Y(-editor.canvas_y / editor.zoom));
            v.setAttribute('width', rect.width / editor.zoom * s);
            v.setAttribute('height', rect.height / editor.zoom * s);
            v.setAttribute('fill', 'none');
            v.setAttribute('stroke', 'currentColor');
            v.setAttribute('stroke-width', '1');
            svg.appendChild(v);
        }
    }

    function exportGraph() {
        const data = editor.export().drawflow.Home.data;
        const gid = dfId => exportIds[dfId] || ('n' + dfId);
        const nodes = [], edges = [];
        Object.values(data).forEach(dfNode => {
            const type = dfNode.data.type;
            const spec = specByType[type] || {};
            nodes.push({
                id: gid(dfNode.id),
                type,
                x: Math.round(dfNode.pos_x),
                y: Math.round(dfNode.pos_y),
                config: dfNode.data.config || {},
            });
            Object.entries(dfNode.outputs || {}).forEach(([outClass, conn]) => {
                const outIdx = parseInt(outClass.replace('output_', ''), 10) - 1;
                const outPort = (spec.outputs || [])[outIdx];
                (conn.connections || []).forEach(c => {
                    const target = data[c.node];
                    if (!target) return;
                    const tSpec = specByType[target.data.type] || {};
                    const inIdx = parseInt(c.output.replace('input_', ''), 10) - 1;
                    const inPort = (tSpec.inputs || [])[inIdx];
                    if (outPort && inPort) {
                        edges.push({
                            from: gid(dfNode.id),
                            from_port: outPort.name,
                            to: gid(c.node),
                            to_port: inPort.name,
                        });
                    }
                });
            });
        });
        return { nodes, edges };
    }

    // ------------------------------------------------------------------
    // File browser modal (field kind "file")
    // ------------------------------------------------------------------
    const fileBrowser = {
        cb: null,
        driveId: null,
        folderId: null,
        crumbs: [],
    };

    async function browseFetch(params) {
        // Silent: callers translate failure into their own UI (throw caught
        // by resolveFileInfo/list rendering), so no toast here.
        const data = await apiFetch(root.dataset.browseUrl + '?' +
                                    new URLSearchParams(params),
                                    null, { silent: true });
        if (!data) throw new Error('browse failed');
        return data;
    }

    // Font Awesome icon per file extension — makes the picker scannable.
    function fileIcon(ext) {
        const map = {
            pdf: 'fa-file-pdf', txt: 'fa-file-lines', md: 'fa-file-lines',
            csv: 'fa-file-csv', xlsx: 'fa-file-excel', xlsm: 'fa-file-excel',
            xls: 'fa-file-excel', json: 'fa-file-code',
            doc: 'fa-file-word', docx: 'fa-file-word',
            png: 'fa-file-image', jpg: 'fa-file-image',
            jpeg: 'fa-file-image', gif: 'fa-file-image',
            pdocnb: 'fa-book-open',
        };
        return map[String(ext || '').toLowerCase()] || 'fa-file';
    }

    async function resolveFileInfo(fileId) {
        try {
            return await browseFetch({ file_id: fileId });
        } catch {
            return null;
        }
    }

    function renderCrumbs() {
        const el = document.getElementById('wf-file-crumbs');
        const parts = [{ id: null, name: 'root' }].concat(fileBrowser.crumbs);
        el.innerHTML = parts.map((c, i) => {
            const sep = i ? '<i class="fas fa-chevron-right text-[8px]"></i>' : '';
            return sep + `<button type="button" data-idx="${i}"
                class="hover:text-primary ${i === parts.length - 1 ? 'font-bold opacity-100' : ''}">
                ${esc(c.name)}</button>`;
        }).join(' ');
        el.querySelectorAll('button').forEach(btn => {
            btn.addEventListener('click', () => {
                const idx = parseInt(btn.dataset.idx, 10);
                fileBrowser.crumbs = fileBrowser.crumbs.slice(0, idx);
                const target = fileBrowser.crumbs[idx - 1];
                loadFolder(target ? target.id : null,
                           idx ? fileBrowser.crumbs.slice(0, idx) : []);
            });
        });
    }

    async function loadFolder(folderId, crumbs) {
        const list = document.getElementById('wf-file-list');
        list.innerHTML = '<div class="text-xs opacity-40 p-4 text-center">loading…</div>';
        try {
            const data = await browseFetch({
                drive_id: fileBrowser.driveId,
                folder_id: folderId || '',
            });
            fileBrowser.folderId = folderId || null;
            fileBrowser.crumbs = crumbs || data.crumbs || [];
            renderCrumbs();
            list.innerHTML = '';
            if (!data.folders.length && !data.files.length) {
                list.innerHTML = '<div class="text-xs opacity-40 p-4 text-center">empty folder</div>';
                return;
            }
            data.folders.forEach(f => {
                const b = document.createElement('button');
                b.type = 'button';
                b.className = 'wf-browse-row';
                b.innerHTML = `<i class="fas fa-folder text-warning/70"></i> ${esc(f.name)}`;
                b.addEventListener('click', () => {
                    loadFolder(f.id, fileBrowser.crumbs.concat([
                        { id: f.id, name: f.name }]));
                });
                list.appendChild(b);
            });
            data.files.forEach(f => {
                const b = document.createElement('button');
                b.type = 'button';
                b.className = 'wf-browse-row';
                b.innerHTML = `<i class="fas ${fileIcon(f.extension)} text-primary/60"></i> ${esc(f.name)}` +
                    `<span class="ml-auto text-[10px] opacity-30">${esc(f.extension || '')}</span>`;
                b.addEventListener('click', () => {
                    document.getElementById('wf-file-modal').close();
                    if (fileBrowser.cb) fileBrowser.cb(f);
                });
                list.appendChild(b);
            });
        } catch {
            list.innerHTML = '<div class="text-xs opacity-40 p-4 text-center">could not load this folder</div>';
        }
    }

    function openFileBrowser(onPick) {
        fileBrowser.cb = onPick;
        fileBrowser.crumbs = [];
        fileBrowser.folderId = null;
        const select = document.getElementById('wf-file-drive');
        const drives = window.automationEditorData.drives || [];
        select.innerHTML = '';
        drives.forEach(d => {
            const o = document.createElement('option');
            o.value = d.id;
            o.textContent = d.name + (d.is_synced ? ' (read-only)' : '');
            select.appendChild(o);
        });
        if (!drives.length) {
            window.uiAlert('You have no drives yet — create one first.',
                           { title: 'Pick a file' });
            return;
        }
        fileBrowser.driveId = select.value;
        select.onchange = () => {
            fileBrowser.driveId = select.value;
            fileBrowser.crumbs = [];
            loadFolder(null, []);
        };
        document.getElementById('wf-file-up').onclick = () => {
            const crumbs = fileBrowser.crumbs.slice(0, -1);
            const parent = crumbs[crumbs.length - 1];
            loadFolder(parent ? parent.id : null, crumbs);
        };
        document.getElementById('wf-file-modal').showModal();
        loadFolder(null, []);
    }

    // ------------------------------------------------------------------
    // Config inspector (slide-over drawer)
    // ------------------------------------------------------------------
    // Friendly names for payload kinds, used in the per-node help chips.
    const KIND_LABELS = {
        text: 'text', json: 'JSON data', table: 'a table (rows & columns)',
        files: 'a list of files', folders: 'a folder',
        drive: 'a drive', any: 'anything',
    };

    function kindLabel(kind) {
        return KIND_LABELS[kind] || kind;
    }

    // The file selected in the input.file node feeding this node, if any —
    // used to show live column/key hints on table and JSON nodes. With
    // `port`, only the edge arriving on that input port is considered
    // (the Join node needs the columns of in1 and in2 separately).
    function upstreamFileId(dfId, port) {
        const gid = exportIds[dfId] || ('n' + dfId);
        const edge = exportGraph().edges.find(e =>
            e.to === gid && (!port || e.to_port === port));
        if (!edge) return null;
        // edge.from is a graph id (custom or 'nX') — map it back to the
        // canvas id before reading the node.
        const srcDf = refDfId(edge.from);
        if (srcDf == null) return null;
        const srcData = nodeData(srcDf);
        if (!srcData || srcData.type !== 'input.file') return null;
        const fid = (srcData.config || {}).file_id;
        return fid ? parseInt(fid, 10) : null;
    }

    // Fetch the connected file's real columns (CSV/Excel) — used by the
    // Filter rows and Select columns widgets for their dropdowns. Falls
    // back to the server-side trace (saved graph) when no file is wired
    // directly, e.g. filter -> select chains.
    function fetchUpstreamColumns(nodeId, cb, port) {
        const fileId = upstreamFileId(nodeId, port);
        if (fileId) {
            apiFetch(root.dataset.shapeUrl + '?file_id=' + fileId, null, { silent: true })
                .then(shape => {
                    if (shape && shape.kind === 'table'
                            && shape.columns.length) {
                        cb(shape.columns.map(String));
                    }
                })
                .catch(() => {});
            return;
        }
        if (port || !root.dataset.workflowId || !root.dataset.upstreamShapeUrl) return;
        apiFetch(root.dataset.upstreamShapeUrl + '?workflow_id=' +
              encodeURIComponent(root.dataset.workflowId) +
              '&node=' + encodeURIComponent(
                  exportIds[nodeId] || ('n' + nodeId)), null, { silent: true })
            .then(shape => {
                if (shape && shape.certain && (shape.columns || []).length) {
                    cb(shape.columns.map(String));
                }
            })
            .catch(() => {});
    }

    // Attach a native suggestion dropdown (datalist) to an input.
    function attachDatalist(input, values, id) {
        let list = document.getElementById(id);
        if (!list) {
            list = document.createElement('datalist');
            list.id = id;
            document.getElementById('wf-config-form').appendChild(list);
        }
        list.innerHTML = '';
        values.forEach(v => {
            const o = document.createElement('option');
            o.value = v;
            list.appendChild(o);
        });
        input.setAttribute('list', id);
    }

    function detectedNote(text) {
        const div = document.createElement('div');
        div.className = 'wf-detected';
        const icon = document.createElement('i');
        icon.className = 'fas fa-wand-magic-sparkles';
        div.appendChild(icon);
        div.appendChild(document.createTextNode(text));
        return div;
    }

    // Show the real keys of a connected JSON file next to the path field
    // of the "Pick a value from JSON" node.
    async function applyShapeHints(dfId, type) {
        const wanted = {
            'transform.json_path': 'path',
        };
        const fieldName = wanted[type];
        if (!fieldName) return;
        const fileId = upstreamFileId(dfId);
        if (!fileId) return;
        let shape;
        shape = await apiFetch(root.dataset.shapeUrl +
                               '?file_id=' + fileId, null, { silent: true });
        if (!shape) return;
        const input = document.querySelector(
            `#wf-config-form [data-field="${fieldName}"]`);
        if (!input) return;
        if (shape.kind === 'table' && shape.columns.length) {
            const cols = shape.columns.map(String);
            if (fieldName === 'column') {
                attachDatalist(input, cols, 'wf-cols-' + dfId);
            }
            input.parentElement.insertBefore(
                detectedNote('Columns in this file: ' + cols.join(', ')),
                input.nextSibling);
        } else if (shape.kind === 'json' && shape.keys.length) {
            const keys = shape.keys.map(String);
            attachDatalist(input, keys, 'wf-keys-' + dfId);
            input.parentElement.insertBefore(
                detectedNote('Top-level keys in this file: ' +
                             keys.join(', ')),
                input.nextSibling);
        }
    }

    // "Examples…" dropdown shown next to a field label — picking one fills
    // the field, so the user learns by example instead of a blank box.
    function presetSelect(presets, apply) {
        const sel = document.createElement('select');
        sel.className = 'wf-preset-select';
        sel.title = 'Fill this field with an example';
        const first = document.createElement('option');
        first.value = '';
        first.textContent = 'Examples…';
        sel.appendChild(first);
        presets.forEach(p => {
            const o = document.createElement('option');
            o.value = p.label;
            o.textContent = p.label;
            sel.appendChild(o);
        });
        sel.addEventListener('change', () => {
            const picked = presets.find(p => p.label === sel.value);
            // behavior:/persona: values belong to attachBehaviorPresets —
            // leave sel.value alone so its listener can still read it.
            if (picked) {
                apply(picked.value);
                sel.value = '';
            }
        });
        return sel;
    }

    // Fields with presets_source: 'behaviors' get the user's behavior
    // library AND the bundled Agency persona library appended to their
    // examples dropdown (each fetched once, cached). Persona content is
    // fetched on demand — the library is far too big to inline.
    let behaviorsCache = null;
    let personasCache = null;

    function attachBehaviorPresets(sel, apply) {
        const fill = items => {
            if (!items.length) return;
            const sep = document.createElement('option');
            sep.disabled = true;
            sep.textContent = '— Your behaviors —';
            sel.appendChild(sep);
            items.forEach(p => {
                const o = document.createElement('option');
                o.value = 'behavior:' + p.label;
                o.textContent = p.label;
                sel.appendChild(o);
            });
        };
        const fillPersonas = items => {
            if (!items.length) return;
            const sep = document.createElement('option');
            sep.disabled = true;
            sep.textContent = '— Persona library (Agency) —';
            sel.appendChild(sep);
            items.forEach(p => {
                const o = document.createElement('option');
                o.value = 'persona:' + p.key;
                o.textContent = (p.emoji ? p.emoji + ' ' : '')
                    + p.name + ' · ' + p.division;
                sel.appendChild(o);
            });
        };
        sel.addEventListener('change', () => {
            if (sel.value.startsWith('behavior:')) {
                const items = behaviorsCache || [];
                const picked = items.find(
                    p => 'behavior:' + p.label === sel.value);
                if (picked) apply(picked.value);
                sel.value = '';
            } else if (sel.value.startsWith('persona:')) {
                const key = sel.value.slice('persona:'.length);
                sel.value = '';
                apiFetch(root.dataset.personasUrl + '/' + encodeURIComponent(key), null, { silent: true })
                    .then(p => { if (p) apply(p.content); })
                    .catch(() => {});
            } else {
                sel.value = '';
            }
        });
        apiFetch(root.dataset.behaviorsUrl, null, { silent: true })
            .then(data => {
                behaviorsCache = (data && data.behaviors) || [];
                fill(behaviorsCache);
            })
            .catch(() => {});
        apiFetch(root.dataset.personasUrl, null, { silent: true })
            .then(data => {
                personasCache = (data && data.personas) || [];
                fillPersonas(personasCache);
            })
            .catch(() => {});
    }

    // Filter rows: a list of column/operator/value rows with an AND/OR
    // selector. When a CSV/Excel file is connected upstream, the column
    // becomes a proper dropdown with the file's real columns.
    // Filter rows: sentence-style — "Where [column] [op] [value], AND/OR".
    function conditionsWidget(field, nodeId) {
        const wrap = document.createElement('div');
        wrap.className = 'wf-field';
        wrap.dataset.fieldName = field.name;
        if (field.required) wrap.dataset.required = '1';

        const head = document.createElement('div');
        head.className = 'wf-field-head';
        const lbl = document.createElement('span');
        lbl.className = 'wf-field-label';
        lbl.textContent = field.label || 'Conditions';
        head.appendChild(lbl);
        if (field.required) {
            const req = document.createElement('span');
            req.className = 'wf-field-required';
            req.textContent = 'Required';
            head.appendChild(req);
        }
        const matchSel = document.createElement('select');
        matchSel.className = 'wf-preset-select';
        matchSel.title = 'How the conditions combine';
        [['all', 'match ALL'], ['any', 'match ANY']].forEach(([v, label]) => {
            const o = document.createElement('option');
            o.value = v;
            o.textContent = label;
            matchSel.appendChild(o);
        });
        matchSel.value = (nodeData(nodeId).config || {}).match || 'all';
        matchSel.addEventListener('change', () =>
            updateConfig(nodeId, 'match', matchSel.value));
        head.appendChild(matchSel);
        wrap.appendChild(head);

        const rowsEl = document.createElement('div');
        rowsEl.className = 'wf-cond-rows';
        wrap.appendChild(rowsEl);
        const addBtn = document.createElement('button');
        addBtn.type = 'button';
        addBtn.className = 'btn btn-ghost btn-xs gap-1 self-start';
        addBtn.innerHTML = '<i class="fas fa-plus"></i> Add condition';
        wrap.appendChild(addBtn);
        if (field.help) wrap.appendChild(helpSpan(field.help));

        let columns = null;  // null = no connected file: free-text columns

        function current() {
            const config = nodeData(nodeId).config || {};
            let conds = config.conditions;
            if (!Array.isArray(conds) || !conds.length) {
                // Prefill from the legacy single-condition fields.
                conds = [{ column: config.column || '',
                           op: config.op || 'equals',
                           value: config.value || '' }];
            }
            return conds;
        }

        function render() {
            const conds = current();
            rowsEl.innerHTML = '';
            conds.forEach((cond, i) => {
                const row = document.createElement('div');
                row.className = 'wf-cond-row';
                let colInput;
                if (columns && columns.length) {
                    colInput = document.createElement('select');
                    colInput.className = 'select select-bordered select-xs wf-cond-col';
                    const blank = document.createElement('option');
                    blank.value = '';
                    blank.textContent = '— column —';
                    colInput.appendChild(blank);
                    columns.forEach(c => {
                        const o = document.createElement('option');
                        o.value = c;
                        o.textContent = c;
                        colInput.appendChild(o);
                    });
                } else {
                    colInput = document.createElement('input');
                    colInput.type = 'text';
                    colInput.placeholder = field.column_placeholder || 'column';
                    colInput.className = 'input input-bordered input-xs wf-cond-col';
                }
                colInput.value = cond.column || '';
                colInput.addEventListener('change', () => {
                    conds[i].column = colInput.value;
                    updateConfig(nodeId, field.name, conds);
                });
                const opSel = document.createElement('select');
                opSel.className = 'select select-bordered select-xs wf-cond-op';
                (field.options || []).forEach(opt => {
                    const o = document.createElement('option');
                    o.value = (opt && typeof opt === 'object') ? opt.value : opt;
                    o.textContent = (opt && typeof opt === 'object') ? opt.label : opt;
                    opSel.appendChild(o);
                });
                opSel.value = cond.op || 'equals';
                opSel.addEventListener('change', () => {
                    conds[i].op = opSel.value;
                    updateConfig(nodeId, field.name, conds);
                });
                const valInput = document.createElement('input');
                valInput.type = 'text';
                valInput.placeholder = 'value';
                valInput.className = 'input input-bordered input-xs wf-cond-val';
                valInput.value = cond.value || '';
                valInput.addEventListener('input', () => {
                    conds[i].value = valInput.value;
                    updateConfig(nodeId, field.name, conds);
                });
                const rm = document.createElement('button');
                rm.type = 'button';
                rm.className = 'wf-cond-rm';
                rm.title = 'Remove condition';
                rm.innerHTML = '<i class="fas fa-xmark"></i>';
                rm.addEventListener('click', () => {
                    conds.splice(i, 1);
                    updateConfig(nodeId, field.name, conds);
                    render();
                });
                row.append(colInput, opSel, valInput, rm);
                rowsEl.appendChild(row);
            });
        }

        addBtn.addEventListener('click', () => {
            const conds = current();
            conds.push({ column: '', op: 'equals', value: '' });
            updateConfig(nodeId, field.name, conds);
            render();
        });

        render();
        // Fetch the connected file's columns and switch to dropdowns.
        fetchUpstreamColumns(nodeId, cols => {
            columns = cols;
            render();
        });
        return wrap;
    }

    // Select columns: one row per picked column (dropdown when a CSV/Excel
    // file is connected) with an optional rename — output order = row order.
    function columnsWidget(field, nodeId) {
        const wrap = document.createElement('div');
        wrap.className = 'wf-field';
        wrap.dataset.fieldName = field.name;

        const head = document.createElement('div');
        head.className = 'wf-field-head';
        const lbl = document.createElement('span');
        lbl.className = 'wf-field-label';
        lbl.textContent = field.label || 'Columns';
        head.appendChild(lbl);
        if (field.required) {
            const req = document.createElement('span');
            req.className = 'wf-field-required';
            req.textContent = 'Required';
            head.appendChild(req);
        }
        wrap.appendChild(head);

        const rowsEl = document.createElement('div');
        rowsEl.className = 'wf-cond-rows';
        wrap.appendChild(rowsEl);
        const addBtn = document.createElement('button');
        addBtn.type = 'button';
        addBtn.className = 'btn btn-ghost btn-xs gap-1 self-start';
        addBtn.innerHTML = '<i class="fas fa-plus"></i> Add column';
        wrap.appendChild(addBtn);
        if (field.help) wrap.appendChild(helpSpan(field.help));

        let columns = null;  // null = no connected file: free-text columns

        function current() {
            const config = nodeData(nodeId).config || {};
            let picks = config.picks;
            if (!Array.isArray(picks) || !picks.length) {
                // Prefill from the legacy "a, b as C" string.
                picks = String(config.columns || '').split(',')
                    .map(s => s.trim()).filter(Boolean)
                    .map(item => {
                        const m = item.split(/\s+as\s+/i);
                        return { column: (m[0] || '').trim(),
                                 alias: (m[1] || '').trim() };
                    });
                if (!picks.length) picks = [{ column: '', alias: '' }];
            }
            return picks;
        }

        function render() {
            const picks = current();
            rowsEl.innerHTML = '';
            picks.forEach((pick, i) => {
                const row = document.createElement('div');
                row.className = 'wf-cond-row';
                let colInput;
                if (columns && columns.length) {
                    colInput = document.createElement('select');
                    colInput.className = 'select select-bordered select-xs wf-cond-col';
                    const blank = document.createElement('option');
                    blank.value = '';
                    blank.textContent = '— column —';
                    colInput.appendChild(blank);
                    columns.forEach(c => {
                        const o = document.createElement('option');
                        o.value = c;
                        o.textContent = c;
                        colInput.appendChild(o);
                    });
                } else {
                    colInput = document.createElement('input');
                    colInput.type = 'text';
                    colInput.placeholder = field.column_placeholder || 'column';
                    colInput.className = 'input input-bordered input-xs wf-cond-col';
                }
                colInput.value = pick.column || '';
                colInput.addEventListener('change', () => {
                    picks[i].column = colInput.value;
                    updateConfig(nodeId, field.name, picks);
                });
                const aliasInput = document.createElement('input');
                aliasInput.type = 'text';
                aliasInput.placeholder = 'rename as… (optional)';
                aliasInput.className = 'input input-bordered input-xs wf-cond-val';
                aliasInput.value = pick.alias || '';
                aliasInput.addEventListener('input', () => {
                    picks[i].alias = aliasInput.value;
                    updateConfig(nodeId, field.name, picks);
                });
                const rm = document.createElement('button');
                rm.type = 'button';
                rm.className = 'wf-cond-rm';
                rm.title = 'Remove column';
                rm.innerHTML = '<i class="fas fa-xmark"></i>';
                rm.addEventListener('click', () => {
                    picks.splice(i, 1);
                    updateConfig(nodeId, field.name, picks);
                    render();
                });
                row.append(colInput, aliasInput, rm);
                rowsEl.appendChild(row);
            });
        }

        addBtn.addEventListener('click', () => {
            const picks = current();
            picks.push({ column: '', alias: '' });
            updateConfig(nodeId, field.name, picks);
            render();
        });

        render();
        fetchUpstreamColumns(nodeId, cols => {
            columns = cols;
            // First time a table source is connected: preload every column
            // so the node passes all of them through by default. Only when
            // the field was never touched (no saved picks, no legacy
            // string) — never resurrect rows the user deleted.
            const config = nodeData(nodeId).config || {};
            const untouched = !Array.isArray(config.picks)
                && !String(config.columns || '').trim();
            if (untouched && cols && cols.length) {
                updateConfig(nodeId, field.name,
                             cols.map(c => ({ column: c, alias: '' })));
            }
            render();
        });
        return wrap;
    }

    // Column control shared by the table widgets: a dropdown when the
    // connected file's columns are known, free text otherwise.
    function columnControl(columns, value, onChange, placeholder) {
        let el;
        if (columns && columns.length) {
            el = document.createElement('select');
            el.className = 'select select-bordered select-xs wf-cond-col';
            const blank = document.createElement('option');
            blank.value = '';
            blank.textContent = '— column —';
            el.appendChild(blank);
            columns.forEach(c => {
                const o = document.createElement('option');
                o.value = c;
                o.textContent = c;
                el.appendChild(o);
            });
        } else {
            el = document.createElement('input');
            el.type = 'text';
            el.placeholder = placeholder || 'column';
            el.className = 'input input-bordered input-xs wf-cond-col';
        }
        el.value = value || '';
        el.addEventListener('change', () => onChange(el.value));
        return el;
    }

    // A plain list of columns (group-by keys, dedupe keys): rows with a
    // column control and a remove button, plus an add button.
    function columnListWidget(field, nodeId) {
        const wrap = document.createElement('div');
        wrap.className = 'wf-field';
        wrap.dataset.fieldName = field.name;
        const head = document.createElement('div');
        head.className = 'wf-field-head';
        const lbl = document.createElement('span');
        lbl.className = 'wf-field-label';
        lbl.textContent = field.label || 'Columns';
        head.appendChild(lbl);
        if (field.required) {
            const req = document.createElement('span');
            req.className = 'wf-field-required';
            req.textContent = 'Required';
            head.appendChild(req);
        }
        wrap.appendChild(head);
        const rowsEl = document.createElement('div');
        rowsEl.className = 'wf-cond-rows';
        wrap.appendChild(rowsEl);
        const addBtn = document.createElement('button');
        addBtn.type = 'button';
        addBtn.className = 'btn btn-ghost btn-xs gap-1 self-start';
        addBtn.innerHTML = '<i class="fas fa-plus"></i> Add column';
        wrap.appendChild(addBtn);
        if (field.help) wrap.appendChild(helpSpan(field.help));

        let columns = null;

        function current() {
            const picks = (nodeData(nodeId).config || {})[field.name];
            return Array.isArray(picks) && picks.length ? picks : [''];
        }

        function render() {
            const picks = current();
            rowsEl.innerHTML = '';
            picks.forEach((pick, i) => {
                const row = document.createElement('div');
                row.className = 'wf-cond-row';
                const colInput = columnControl(columns, pick, v => {
                    picks[i] = v;
                    updateConfig(nodeId, field.name,
                                 picks.filter(p => p));
                });
                const rm = document.createElement('button');
                rm.type = 'button';
                rm.className = 'wf-cond-rm';
                rm.title = 'Remove column';
                rm.innerHTML = '<i class="fas fa-xmark"></i>';
                rm.addEventListener('click', () => {
                    picks.splice(i, 1);
                    updateConfig(nodeId, field.name,
                                 picks.filter(p => p));
                    render();
                });
                row.append(colInput, rm);
                rowsEl.appendChild(row);
            });
        }

        addBtn.addEventListener('click', () => {
            const picks = current();
            picks.push('');
            render();
        });

        render();
        fetchUpstreamColumns(nodeId, cols => {
            columns = cols;
            render();
        }, field.port);
        return wrap;
    }

    // Aggregation rows for the Aggregate node: column + function + optional
    // result name per row.
    function aggRowsWidget(field, nodeId) {
        const FUNCS = [
            ['sum', 'sum'], ['count', 'count'], ['avg', 'average'],
            ['min', 'minimum'], ['max', 'maximum'],
        ];
        const wrap = document.createElement('div');
        wrap.className = 'wf-field';
        wrap.dataset.fieldName = field.name;
        const head = document.createElement('div');
        head.className = 'wf-field-head';
        const lbl = document.createElement('span');
        lbl.className = 'wf-field-label';
        lbl.textContent = field.label || 'Calculations';
        head.appendChild(lbl);
        if (field.required) {
            const req = document.createElement('span');
            req.className = 'wf-field-required';
            req.textContent = 'Required';
            head.appendChild(req);
        }
        wrap.appendChild(head);
        const rowsEl = document.createElement('div');
        rowsEl.className = 'wf-cond-rows';
        wrap.appendChild(rowsEl);
        const addBtn = document.createElement('button');
        addBtn.type = 'button';
        addBtn.className = 'btn btn-ghost btn-xs gap-1 self-start';
        addBtn.innerHTML = '<i class="fas fa-plus"></i> Add calculation';
        wrap.appendChild(addBtn);
        if (field.help) wrap.appendChild(helpSpan(field.help));

        let columns = null;

        function current() {
            const aggs = (nodeData(nodeId).config || {})[field.name];
            return Array.isArray(aggs) && aggs.length
                ? aggs : [{ column: '', func: 'sum', as: '' }];
        }

        function render() {
            const aggs = current();
            rowsEl.innerHTML = '';
            aggs.forEach((agg, i) => {
                const row = document.createElement('div');
                row.className = 'wf-cond-row';
                const colInput = columnControl(columns, agg.column, v => {
                    aggs[i].column = v;
                    updateConfig(nodeId, field.name, aggs);
                });
                const funcSel = document.createElement('select');
                funcSel.className = 'select select-bordered select-xs';
                FUNCS.forEach(([v, label]) => {
                    const o = document.createElement('option');
                    o.value = v;
                    o.textContent = label;
                    funcSel.appendChild(o);
                });
                funcSel.value = agg.func || 'sum';
                funcSel.addEventListener('change', () => {
                    aggs[i].func = funcSel.value;
                    updateConfig(nodeId, field.name, aggs);
                });
                const aliasInput = document.createElement('input');
                aliasInput.type = 'text';
                aliasInput.placeholder = 'name as… (optional)';
                aliasInput.className = 'input input-bordered input-xs wf-cond-val';
                aliasInput.value = agg.as || '';
                aliasInput.addEventListener('input', () => {
                    aggs[i].as = aliasInput.value;
                    updateConfig(nodeId, field.name, aggs);
                });
                const rm = document.createElement('button');
                rm.type = 'button';
                rm.className = 'wf-cond-rm';
                rm.title = 'Remove calculation';
                rm.innerHTML = '<i class="fas fa-xmark"></i>';
                rm.addEventListener('click', () => {
                    aggs.splice(i, 1);
                    updateConfig(nodeId, field.name, aggs);
                    render();
                });
                row.append(colInput, funcSel, aliasInput, rm);
                rowsEl.appendChild(row);
            });
        }

        addBtn.addEventListener('click', () => {
            const aggs = current();
            aggs.push({ column: '', func: 'sum', as: '' });
            updateConfig(nodeId, field.name, aggs);
            render();
        });

        render();
        fetchUpstreamColumns(nodeId, cols => {
            columns = cols;
            render();
        });
        return wrap;
    }

    // Join key pairs: one row per (left column, right column). Left column
    // offers in1's columns, right offers in2's; both degrade to text inputs
    // when the connected table is not known yet.
    function joinKeysWidget(field, nodeId) {
        const wrap = document.createElement('div');
        wrap.className = 'wf-field';
        wrap.dataset.fieldName = field.name;
        const head = document.createElement('div');
        head.className = 'wf-field-head';
        const lbl = document.createElement('span');
        lbl.className = 'wf-field-label';
        lbl.textContent = field.label || 'Match on';
        head.appendChild(lbl);
        if (field.required) {
            const req = document.createElement('span');
            req.className = 'wf-field-required';
            req.textContent = 'Required';
            head.appendChild(req);
        }
        wrap.appendChild(head);
        const rowsEl = document.createElement('div');
        rowsEl.className = 'wf-cond-rows';
        wrap.appendChild(rowsEl);
        const addBtn = document.createElement('button');
        addBtn.type = 'button';
        addBtn.className = 'btn btn-ghost btn-xs gap-1 self-start';
        addBtn.innerHTML = '<i class="fas fa-plus"></i> Add key pair';
        wrap.appendChild(addBtn);
        if (field.help) wrap.appendChild(helpSpan(field.help));

        let leftCols = null, rightCols = null;

        function current() {
            const pairs = (nodeData(nodeId).config || {})[field.name];
            return Array.isArray(pairs) && pairs.length
                ? pairs : [{ left: '', right: '' }];
        }

        function render() {
            const pairs = current();
            rowsEl.innerHTML = '';
            pairs.forEach((pair, i) => {
                const row = document.createElement('div');
                row.className = 'wf-cond-row';
                const eq = document.createElement('span');
                eq.className = 'wf-join-eq';
                eq.textContent = '=';
                const leftInput = columnControl(leftCols, pair.left, v => {
                    pairs[i].left = v;
                    updateConfig(nodeId, field.name, pairs);
                }, 'left column');
                const rightInput = columnControl(rightCols, pair.right, v => {
                    pairs[i].right = v;
                    updateConfig(nodeId, field.name, pairs);
                }, 'right column');
                const rm = document.createElement('button');
                rm.type = 'button';
                rm.className = 'wf-cond-rm';
                rm.title = 'Remove key pair';
                rm.innerHTML = '<i class="fas fa-xmark"></i>';
                rm.addEventListener('click', () => {
                    pairs.splice(i, 1);
                    updateConfig(nodeId, field.name, pairs);
                    render();
                });
                row.append(leftInput, eq, rightInput, rm);
                rowsEl.appendChild(row);
            });
        }

        addBtn.addEventListener('click', () => {
            const pairs = current();
            pairs.push({ left: '', right: '' });
            updateConfig(nodeId, field.name, pairs);
            render();
        });

        render();
        fetchUpstreamColumns(nodeId, cols => {
            leftCols = cols;
            render();
        }, 'in1');
        fetchUpstreamColumns(nodeId, cols => {
            rightCols = cols;
            render();
        }, 'in2');
        return wrap;
    }

    // Clickable upstream {{ nX }} reference chips above prompt/template
    // textareas — clicking one inserts the reference at the cursor
    // position in the textarea (other nodes' ids, self excluded).
    function refChipsRow(nodeId, input, fieldName) {
        const row = document.createElement('div');
        row.className = 'wf-ref-chips flex flex-wrap gap-1';
        const self = exportIds[nodeId] || ('n' + nodeId);
        const refs = exportGraph().nodes
            .map(n => n.id)
            .filter(id => id !== self);
        if (!refs.length) {
            row.classList.add('hidden');
            return row;
        }
        const label = document.createElement('span');
        label.className = 'text-[10px] opacity-50 self-center mr-1';
        label.textContent = 'Insert ref:';
        row.appendChild(label);
        refs.forEach(id => {
            const b = document.createElement('button');
            b.type = 'button';
            b.className = 'wf-ref-chip btn btn-ghost btn-xs font-mono';
            b.textContent = '{{ ' + id + ' }}';
            b.title = 'Insert reference to node ' + id + ' at the cursor';
            b.addEventListener('click', () => {
                const token = '{{ ' + id + ' }}';
                const start = input.selectionStart != null
                    ? input.selectionStart : input.value.length;
                const end = input.selectionEnd != null
                    ? input.selectionEnd : input.value.length;
                input.value = input.value.slice(0, start) +
                    token + input.value.slice(end);
                updateConfig(nodeId, fieldName, input.value);
                input.focus();
                const pos = start + token.length;
                try { input.setSelectionRange(pos, pos); } catch {}
            });
            row.appendChild(b);
        });
        return row;
    }

    function fieldWidget(field, value, nodeId) {
        if (field.kind === 'conditions') {
            return conditionsWidget(field, nodeId);
        }
        if (field.kind === 'columns') {
            return columnsWidget(field, nodeId);
        }
        if (field.kind === 'column_list') {
            return columnListWidget(field, nodeId);
        }
        if (field.kind === 'agg_rows') {
            return aggRowsWidget(field, nodeId);
        }
        if (field.kind === 'join_keys') {
            return joinKeysWidget(field, nodeId);
        }
        const wrap = document.createElement('div');
        wrap.className = 'wf-field';
        wrap.dataset.fieldName = field.name;
        let input;
        // apply() is how the presets dropdown writes into the field; it
        // must trigger the same change path as typing.
        let apply = null;
        if (field.kind === 'textarea') {
            input = document.createElement('textarea');
            input.className = 'textarea textarea-bordered textarea-sm w-full font-mono';
            input.rows = 4;
        } else if (field.kind === 'select') {
            input = document.createElement('select');
            input.className = 'select select-bordered select-sm w-full';
            (field.options || []).forEach(opt => {
                const o = document.createElement('option');
                if (opt && typeof opt === 'object') {
                    o.value = opt.value;
                    o.textContent = opt.label;
                } else {
                    o.value = opt;
                    o.textContent = opt;
                }
                input.appendChild(o);
            });
        } else if (field.kind === 'number') {
            input = document.createElement('input');
            input.type = 'number';
            input.className = 'input input-bordered input-sm w-full';
        } else if (field.kind === 'drive') {
            // Drive picker with a "Custom…" escape hatch: type {{ nX }} to
            // use the drive answered by a Drive picker node at run time.
            const buildSelect = () => {
                const sel = document.createElement('select');
                sel.className = 'select select-bordered select-sm w-full';
                const blank = document.createElement('option');
                blank.value = ''; blank.textContent = '— pick a drive —';
                sel.appendChild(blank);
                (window.automationEditorData.drives || []).forEach(d => {
                    const o = document.createElement('option');
                    o.value = d.id;
                    o.textContent = d.name + (d.is_synced ? ' (read-only)' : '');
                    sel.appendChild(o);
                });
                const custom = document.createElement('option');
                custom.value = '__custom__';
                custom.textContent = 'Custom value / {{ ref }}…';
                sel.appendChild(custom);
                return sel;
            };
            const toCustom = currentVal => {
                const t = document.createElement('input');
                t.type = 'text';
                t.className = 'input input-bordered input-sm w-full font-mono';
                t.placeholder = '{{ n1 }} or drive id';
                t.value = (currentVal && currentVal !== '__custom__')
                    ? currentVal : '';
                const refs = exportGraph().nodes
                    .filter(n => n.id !== (exportIds[nodeId] ||
                                           ('n' + nodeId)))
                    .map(n => '{{ ' + n.id + ' }}');
                if (refs.length) attachDatalist(
                    t, refs, `wf-refs-${nodeId}-${field.name}`);
                t.addEventListener('input', () => {
                    t.dataset.field = field.name;
                    updateConfig(nodeId, field.name, t.value);
                });
                t.dataset.field = field.name;
                input = t;
                wrap.dataset.fieldInput = 'custom';
                return t;
            };
            input = buildSelect();
            input.addEventListener('change', () => {
                if (input.value === '__custom__') {
                    const t = toCustom('');
                    input.replaceWith(t);
                    input = t;
                    t.focus();
                    return;
                }
                updateConfig(nodeId, field.name, input.value);
            });
            wrap.appendChild(fieldHead(field));
            {
                const known = new Set(
                    (window.automationEditorData.drives || [])
                        .map(d => String(d.id)));
                const cur = value != null ? String(value) : '';
                if (cur !== '' && !known.has(cur)) {
                    // Previously saved {{ ref }} or unknown id: custom input.
                    const t = toCustom(cur);
                    wrap.appendChild(t);
                    input = t;
                } else {
                    input.value = value != null ? value : '';
                    wrap.appendChild(input);
                }
            }
            if (field.help) wrap.appendChild(helpSpan(field.help));
            return wrap;
        } else if (field.kind === 'notebook') {
            input = document.createElement('select');
            input.className = 'select select-bordered select-sm w-full';
            const blank = document.createElement('option');
            blank.value = ''; blank.textContent = '— none —';
            input.appendChild(blank);
            // Group by the organized location (drive / folder) so the
            // "DocIndex Notebooks" folders read as sections.
            const byLoc = new Map();
            (window.automationEditorData.notebooks || []).forEach(n => {
                const loc = n.location || 'No drive';
                if (!byLoc.has(loc)) byLoc.set(loc, []);
                byLoc.get(loc).push(n);
            });
            [...byLoc.entries()].sort((a, b) => a[0].localeCompare(b[0])).forEach(([loc, items]) => {
                const group = document.createElement('optgroup');
                group.label = loc;
                items.forEach(n => {
                    const o = document.createElement('option');
                    o.value = n.id;
                    o.textContent = n.name;
                    group.appendChild(o);
                });
                input.appendChild(group);
            });
        } else if (field.kind === 'notebook_cell') {
            // Cell picker for the "Save to notebook" node — options are
            // the cells of the currently selected notebook, reloaded
            // whenever the notebook selection changes.
            input = document.createElement('select');
            input.className = 'select select-bordered select-sm w-full';
            const reload = async wanted => {
                const keep = wanted !== undefined ? wanted : input.value;
                const nbId = (nodeData(nodeId).config || {}).notebook_id;
                input.innerHTML = '';
                const blank = document.createElement('option');
                blank.value = '';
                blank.textContent = nbId
                    ? '— no specific cell (use the mode above) —'
                    : '— pick a notebook first —';
                input.appendChild(blank);
                if (!nbId) return;
                try {
                    const data = await apiFetch(
                        root.dataset.cellsUrl + '?notebook_id=' + nbId, null, { silent: true });
                    if (!data) return;
                    (data.cells || []).forEach(c => {
                        const o = document.createElement('option');
                        o.value = c.id;
                        o.textContent = `#${c.index} · ${c.type}` +
                            (c.preview ? ` — ${c.preview}` : '');
                        input.appendChild(o);
                    });
                    input.value = keep || '';
                } catch { /* leave the blank option only */ }
            };
            cellWidgetReloaders.push(() => reload());
            reload(value);
        } else if (field.kind === 'folder') {
            // Folder picker: existing folders of the node's drive as a
            // dropdown (drive root = empty). `field.return: "id"` stores
            // the folder id (folder listing); otherwise stores the path
            // (save nodes). Reloads when the drive selection changes.
            input = document.createElement('select');
            input.className = 'select select-bordered select-sm w-full';
            const wantId = (field.return || 'path') === 'id';
            const reloadFolders = async (keep) => {
                const cfg = (nodeData(nodeId) || {}).config || {};
                const driveId = cfg.drive_id;
                input.innerHTML = '';
                const blank = document.createElement('option');
                blank.value = '';
                blank.textContent = driveId
                    ? '— drive root —'
                    : '— pick a drive first —';
                input.appendChild(blank);
                if (!driveId) { input.value = ''; return; }
                try {
                    const data = await apiFetch(
                        root.dataset.foldersUrl + '?drive_id=' + driveId, null, { silent: true });
                    if (!data) return;
                    (data.folders || []).forEach(f => {
                        const o = document.createElement('option');
                        o.value = wantId ? String(f.id) : f.path;
                        o.textContent = f.path;
                        input.appendChild(o);
                    });
                    if (keep !== undefined && keep !== null && String(keep) !== '') {
                        const has = [...input.options].some(o => o.value === String(keep));
                        if (has) input.value = String(keep);
                    }
                } catch { /* keep the blank option only */ }
            };
            folderWidgetReloaders.push(() => reloadFolders(input.value));
            reloadFolders(value);
        } else if (field.kind === 'file') {            input = document.createElement('input');
            input.type = 'hidden';
            const shown = document.createElement('div');
            shown.className = 'wf-file-current';
            const browse = document.createElement('button');
            browse.type = 'button';
            browse.className = 'btn btn-outline btn-sm w-full gap-2';
            browse.innerHTML = '<i class="fas fa-folder-open"></i> Browse drives…';
            const setFile = (id, name, ext) => {
                input.value = id;
                shown.innerHTML = name
                    ? `<i class="fas ${fileIcon(ext)} text-primary/60"></i> ${esc(name)}`
                    : '<span class="opacity-40">no file selected</span>';
                updateConfig(nodeId, field.name, id);
                if (name) updateConfig(nodeId, 'file_name', name);
                updateConfig(nodeId, 'file_ext', (ext || '').toLowerCase());
            };
            browse.addEventListener('click', () => {
                openFileBrowser(f => setFile(f.file_id, f.name, f.extension));
            });
            const head = fieldHead(field);
            wrap.appendChild(head);
            wrap.appendChild(shown);
            wrap.appendChild(input);
            wrap.appendChild(browse);
            if (field.help) wrap.appendChild(helpSpan(field.help));
            input.value = value || '';
            if (value) {
                const live = nodeData(nodeId);
                const cached = live && live.config
                    ? live.config.file_name : null;
                if (cached) {
                    setFile(value, cached, live.config.file_ext);
                } else {
                    shown.innerHTML = `<span class="opacity-40">file #${esc(value)}</span>`;
                    resolveFileInfo(value).then(info => {
                        if (info && input.value === String(value)) {
                            setFile(value, info.name, info.extension);
                        }
                    });
                }
            } else {
                shown.innerHTML = '<span class="opacity-40">no file selected</span>';
            }
            return wrap;
        } else if (field.kind === 'ref_or_text') {
            // A value or a {{ node }} reference — text input with a
            // datalist of the other nodes' refs for quick picking.
            input = document.createElement('input');
            input.type = 'text';
            input.className = 'input input-bordered input-sm w-full font-mono';
            const refs = exportGraph().nodes
                .filter(n => n.id !== (exportIds[nodeId] ||
                                       ('n' + nodeId)))
                .map(n => '{{ ' + n.id + ' }}');
            if (refs.length) {
                attachDatalist(input, refs,
                               `wf-refs-${nodeId}-${field.name}`);
            }
        } else if (field.kind === 'column') {
            // Single column picker: free text until the connected file's
            // columns load, then swapped for a dropdown. field.port picks
            // which input port's columns to show (join: in1 vs in2).
            input = document.createElement('input');
            input.type = 'text';
            input.className = 'input input-bordered input-sm w-full';
            input.placeholder = 'column name (or pick after connecting a file)';
            const host = input;
            fetchUpstreamColumns(nodeId, cols => {
                if (!cols || !cols.length || !host.isConnected) return;
                const sel = columnControl(cols, host.value, v =>
                    updateConfig(nodeId, field.name, v));
                sel.className = 'select select-bordered select-sm w-full';
                host.replaceWith(sel);
            }, field.port);
        } else {
            input = document.createElement('input');
            input.type = 'text';
            input.className = 'input input-bordered input-sm w-full';
        }
        if (field.placeholder) input.placeholder = field.placeholder;
        input.dataset.field = field.name;
        input.value = value != null ? value
            : (field.default != null ? field.default : '');
        input.addEventListener('input', () =>
            updateConfig(nodeId, field.name, input.value));
        apply = v => {
            input.value = v;
            input.dispatchEvent(new Event('input'));
            input.focus();
        };
        wrap.appendChild(fieldHead(field));
        if (field.kind === 'textarea') {
            wrap.appendChild(refChipsRow(nodeId, input, field.name));
        }
        wrap.appendChild(input);
        if (field.presets && field.presets.length && apply) {
            wrap.appendChild(presetPills(field.presets, apply));
        } else if (field.presets_source === 'behaviors' && apply) {
            const sel = presetSelect(field.presets || [], apply);
            attachBehaviorPresets(sel, apply);
            const behaviorsRow = document.createElement('div');
            behaviorsRow.className = 'wf-preset-pills';
            const tag = document.createElement('span');
            tag.className = 'wf-preset-tag';
            tag.textContent = 'Styles:';
            behaviorsRow.appendChild(tag);
            behaviorsRow.appendChild(sel);
            wrap.appendChild(behaviorsRow);
        }
        if (field.help) wrap.appendChild(helpSpan(field.help));
        return wrap;
    }

    // Label row: field name (+ Required badge) on the left.
    function fieldHead(field) {
        const head = document.createElement('div');
        head.className = 'wf-field-head';
        const span = document.createElement('span');
        span.className = 'wf-field-label';
        span.textContent = field.label;
        head.appendChild(span);
        if (field.required) {
            const req = document.createElement('span');
            req.className = 'wf-field-required';
            req.textContent = 'Required';
            head.appendChild(req);
        }
        return head;
    }

    // "Try:" pills under the control — visible one-click examples instead
    // of the old tiny dropdown. Behaviors/personas (async) keep a select.
    function presetPills(presets, apply) {
        const row = document.createElement('div');
        row.className = 'wf-preset-pills';
        const tag = document.createElement('span');
        tag.className = 'wf-preset-tag';
        tag.textContent = 'Try:';
        row.appendChild(tag);
        presets.slice(0, 3).forEach(p => {
            const b = document.createElement('button');
            b.type = 'button';
            b.className = 'wf-preset-pill';
            b.textContent = p.label;
            b.title = p.value;
            b.addEventListener('click', () => apply(p.value));
            row.appendChild(b);
        });
        return row;
    }

    function helpSpan(text) {
        const span = document.createElement('div');
        span.className = 'wf-field-help';
        const icon = document.createElement('i');
        icon.className = 'fas fa-circle-info';
        span.appendChild(icon);
        span.appendChild(document.createTextNode(text));
        return span;
    }

    let configChangeHook = null;  // active while the config modal is open
    // 6.2: true Cancel revert — config snapshot taken when the inspector
    // opens; Cancel restores it, Done/close commit the session to undo.
    let inspectorState = null;  // {dfId, initialConfig}
    function closeInspectorDrawer() {
        const drawer = document.getElementById('wf-inspector');
        if (drawer) drawer.classList.add('hidden');
        configChangeHook = null;
        window.currentWorkflowNode = null;
        inspectorState = null;
    }
    function commitInspectorSession(dfId) {
        if (!inspectorState || inspectorState.dfId !== dfId) return;
        const data = nodeData(dfId);
        const cur = data ? JSON.stringify(data.config || {}) : null;
        const before = JSON.stringify(inspectorState.initialConfig || {});
        inspectorState = null;
        if (cur !== null && cur !== before) commitUndo();
    }
    let cellWidgetReloaders = [];  // notebook_cell selects to refresh
    let folderWidgetReloaders = [];  // folder selects to refresh on drive change

    function updateConfig(nodeId, field, value) {
        const data = nodeData(nodeId);
        if (!data) return;
        data.config = data.config || {};
        data.config[field] = value;
        refreshCard(nodeId);
        scheduleRefRender();  // a {{ ref }} may have been added/removed
        markDirty();
        if (configChangeHook) configChangeHook(nodeId, field, value);
    }

    // show_when rule: {"field": "x"} = visible when x is set;
    // {"field": "x", "empty": true} = visible while x is empty;
    // {"field": "x", "equals": "y"} / {"in": [...]} / {"not_in": [...]}
    // compare the value.
    function fieldVisible(f, config) {
        const rule = f.show_when;
        if (!rule) return true;
        const val = config[rule.field];
        const has = val !== undefined && val !== null && String(val) !== '';
        if (rule.equals !== undefined) return String(val) === String(rule.equals);
        if (rule.in) return rule.in.map(String).includes(String(val));
        if (rule.not_in) return !rule.not_in.map(String).includes(String(val));
        return rule.empty ? !has : has;
    }

    function applyFieldVisibility(spec, dfId) {
        const config = (nodeData(dfId) || {}).config || {};
        (spec.fields || []).forEach(f => {
            const el = document.querySelector(
                `#wf-config-form > [data-field-name="${f.name}"]`);
            if (el) el.classList.toggle('hidden', !fieldVisible(f, config));
        });
    }

    function openConfig(dfId) {
        const data = nodeData(dfId);
        if (!data) return;
        // Switching nodes mid-session keeps the previous node's edits and
        // makes them a single undo step.
        if (inspectorState) commitInspectorSession(inspectorState.dfId);
        inspectorState = {
            dfId,
            initialConfig: JSON.parse(JSON.stringify(data.config || {})),
        };
        const type = data.type;
        const spec = specByType[type] || { fields: [] };

        // The AI chat includes this when it asks about the open node.
        window.currentWorkflowNode = {
            id: exportIds[dfId] || ('n' + dfId), type,
            label: spec.label || type,
        };

        const head = document.getElementById('wf-config-head');
        head.innerHTML =
            `<span class="wf-node-ico wf-cat-${spec.category || 'Input'}"><i class="fas ${spec.icon || 'fa-cube'}"></i></span>` +
            `<div class="flex-1 min-w-0"><div class="font-bold text-sm truncate">${esc(spec.label || type)}</div>` +
            `<div class="text-[10px] opacity-40 font-mono">${esc(exportIds[dfId] || ('n' + dfId))} · ${esc(type)}</div></div>`;

        const desc = document.getElementById('wf-config-desc');
        if (spec.description) {
            desc.textContent = spec.description;
            desc.classList.remove('hidden');
        } else {
            desc.classList.add('hidden');
        }

        // Per-node help: what it accepts, what it produces, one example.
        const meta = document.getElementById('wf-config-meta');
        meta.innerHTML = '';
        const chips = document.createElement('div');
        chips.className = 'wf-config-chips';
        const inKinds = (spec.inputs || []).map(p => kindLabel(p.kind));
        const outKinds = (spec.outputs || []).map(p => kindLabel(p.kind));
        const gets = document.createElement('span');
        gets.className = 'wf-chip';
        gets.innerHTML = '<i class="fas fa-arrow-right-to-bracket"></i> ';
        gets.appendChild(document.createTextNode(
            inKinds.length ? 'Needs: ' + inKinds.join(' + ')
                           : 'Starting point — needs no input'));
        chips.appendChild(gets);
        const returns = document.createElement('span');
        returns.className = 'wf-chip';
        returns.innerHTML = '<i class="fas fa-arrow-right-from-bracket"></i> ';
        returns.appendChild(document.createTextNode(
            outKinds.length ? 'Gives: ' + outKinds.join(' + ')
                            : 'Ends the flow here'));
        chips.appendChild(returns);
        meta.appendChild(chips);
        if (spec.example) {
            const ex = document.createElement('div');
            ex.className = 'wf-config-example';
            ex.innerHTML = '<i class="fas fa-lightbulb"></i> ';
            ex.appendChild(document.createTextNode(spec.example));
            meta.appendChild(ex);
        }
        // Run-contract preview for the two run-input nodes: what the run
        // form will do with the current settings (updates while editing).
        let refreshContractPreview = null;
        if (type === 'input.param' || type === 'input.drive') {
            const pv = document.createElement('div');
            pv.className = 'wf-config-example';
            pv.innerHTML = '<i class="fas fa-circle-question"></i> ';
            const pvt = document.createElement('span');
            pv.appendChild(pvt);
            meta.appendChild(pv);
            refreshContractPreview = () => {
                const c = ((nodeData(dfId) || {}).config) || {};
                const ask = String(c.ask || 'yes') !== 'no';
                const kind = c.kind || (type === 'input.drive' ? 'drive' : 'text');
                const hasStatic = type === 'input.drive'
                    ? !!String(c.drive_id || '').trim()
                    : kind === 'file'
                        ? !!String(c.file_id || '').trim()
                        : !!String(c.default || '').trim();
                const req = String(c.required || 'auto');
                const required = req === 'yes' ||
                    (req !== 'no' && ask && !hasStatic);
                pvt.textContent = !ask
                    ? 'Never asked — scheduled and triggered runs use the static value.'
                    : required
                        ? 'The run form will ASK this every run (required).'
                        : hasStatic
                            ? 'The run form asks it; empty answers fall back to the static value.'
                            : 'The run form asks it (optional).';
            };
            refreshContractPreview();
        }

        const form = document.getElementById('wf-config-form');
        form.innerHTML = '';
        cellWidgetReloaders = [];
        folderWidgetReloaders = [];
        const essential = (spec.fields || []).filter(f => !f.advanced);
        const advanced = (spec.fields || []).filter(f => f.advanced);
        essential.forEach(field => {
            form.appendChild(fieldWidget(
                field, (data.config || {})[field.name], dfId));
        });
        if (advanced.length) {
            const det = document.createElement('details');
            det.className = 'wf-advanced';
            const sum = document.createElement('summary');
            sum.textContent = `Show advanced (${advanced.length})`;
            det.appendChild(sum);
            advanced.forEach(field => {
                det.appendChild(fieldWidget(
                    field, (data.config || {})[field.name], dfId));
            });
            form.appendChild(det);
        }
        if (!(spec.fields || []).length) {
            const none = document.createElement('div');
            none.className = 'text-xs opacity-50 text-center py-4 ' +
                'border border-dashed border-base-content/15 rounded-xl';
            none.innerHTML = '<i class="fas fa-circle-check mr-1"></i>' +
                'Nothing to configure — this node is ready as it is.';
            form.appendChild(none);
        }
        const hint = document.createElement('div');
        hint.className = 'wf-ref-tip';
        hint.innerHTML = `<i class="fas fa-link"></i> Use <code>{{ ${esc(exportIds[dfId] || ('n' + dfId))} }}</code>` +
            ` in other nodes to insert this node's output.`;
        form.appendChild(hint);

        // Conditional fields (show_when) + cell pickers that follow the
        // notebook selection — active while this inspector is open.
        configChangeHook = (changedId, fieldName) => {
            if (changedId !== dfId) return;
            applyFieldVisibility(spec, dfId);
            if (refreshContractPreview) refreshContractPreview();
            if (fieldName === 'notebook_id') {
                cellWidgetReloaders.forEach(fn => fn());
            }
            if (fieldName === 'drive_id') {
                folderWidgetReloaders.forEach(fn => fn());
            }
        };
        applyFieldVisibility(spec, dfId);
        // Right-hand slide-over inspector (not a blocking modal): the
        // canvas stays readable beside the drawer while editing.
        const drawer = document.getElementById('wf-inspector');
        const closeInspector = () => {
            closeInspectorDrawer();
        };

        // Done validates this node's required fields first: empty required
        // fields are highlighted and the popup stays open.
        const doneBtn = document.getElementById('wf-config-done');
        if (doneBtn) {
            doneBtn.onclick = () => {
                const missing = (spec.fields || []).filter(f =>
                    f.required && !String(
                        ((nodeData(dfId) || {}).config || {})[f.name] ?? ''
                    ).trim());
                form.querySelectorAll('.wf-field-error').forEach(
                    elm => elm.classList.remove('wf-field-error'));
                if (missing.length) {
                    missing.forEach(f => {
                        const elm = form.querySelector(
                            `[data-field-name="${f.name}"]`);
                        if (elm) {
                            elm.classList.add('wf-field-error');
                            elm.scrollIntoView({ block: 'nearest' });
                        }
                    });
                    window.uiToast(
                        `Fill in: ${missing.map(f => f.label).join(', ')}`, 'error');
                    return;
                }
                commitInspectorSession(dfId);
                closeInspector();
            };
        }
        const closeBtn = document.getElementById('wf-config-close');
        if (closeBtn) closeBtn.onclick = () => {
            commitInspectorSession(dfId);
            closeInspector();
        };
        const cancelBtn = document.getElementById('wf-config-cancel');
        if (cancelBtn) cancelBtn.onclick = () => {
            // True revert: restore the config snapshot taken on open,
            // refresh the card summary, and autosave the restoration.
            if (inspectorState && inspectorState.dfId === dfId) {
                const live = nodeData(dfId);
                if (live) {
                    live.config = JSON.parse(
                        JSON.stringify(inspectorState.initialConfig));
                    refreshCard(dfId);
                    scheduleRefRender();
                    markDirty();
                    window.uiToast('Inspector edits reverted.', 'info');
                }
                inspectorState = null;
            }
            closeInspector();
        };

        drawer.classList.remove('hidden');
        applyShapeHints(dfId, type);
    }

    // ------------------------------------------------------------------
    // Palette + canvas
    // ------------------------------------------------------------------
    function addNodeOfType(type, x, y) {
        const spec = specByType[type];
        if (!spec) return;
        commitUndo();
        const dfId = editor.addNode(
            type, (spec.inputs || []).length, (spec.outputs || []).length,
            x, y, typeClass(type), { type, config: {} },
            nodeHtml(type, spec));
        exportIds[dfId] = 'n' + dfId;
        refreshCard(dfId);
        scheduleRefRender();
        openConfig(dfId);
    }

    function canvasCenter() {
        const rect = document.getElementById('drawflow').getBoundingClientRect();
        stagger = (stagger + 1) % 8;
        const x = (rect.width / 2 - editor.canvas_x * editor.zoom) / editor.zoom - 95 + stagger * 30;
        const y = (rect.height / 2 - editor.canvas_y * editor.zoom) / editor.zoom - 60 + stagger * 30;
        return { x: Math.max(20, x), y: Math.max(20, y) };
    }

    // ------------------------------------------------------------------
    // Node context menu (right-click) + single-node preview run
    // ------------------------------------------------------------------
    let ctxNodeId = null;  // drawflow id the menu is open for

    function openContextMenu(dfId, x, y) {
        ctxNodeId = dfId;
        const menu = document.getElementById('wf-context-menu');
        // "View output" only makes sense once the node has produced one.
        menu.querySelector('button[data-action="view-output"]')
            .classList.toggle('hidden', !nodeOutputs[dfId]);
        menu.classList.remove('hidden');
        // keep it inside the viewport
        const w = menu.offsetWidth, h = menu.offsetHeight;
        menu.style.left = Math.max(4, Math.min(x, window.innerWidth - w - 8)) + 'px';
        menu.style.top = Math.max(4, Math.min(y, window.innerHeight - h - 8)) + 'px';
    }

    function closeContextMenu() {
        const menu = document.getElementById('wf-context-menu');
        if (menu) menu.classList.add('hidden');
        ctxNodeId = null;
    }

    // Document/window-level handlers, named so unmount() can remove them.
    function onDocClick(e) {
        if (!e.target.closest('#wf-context-menu')) closeContextMenu();
    }
    function onDocKeydown(e) {
        if (e.key === 'Escape') closeContextMenu();
        // Keyboard shortcuts (Ctrl+S save, Ctrl+Enter run, Ctrl+D
        // duplicate node) — preventDefault first so the browser never
        // hijacks them (save dialog, bookmark, address bar).
        if ((e.ctrlKey || e.metaKey) && !e.altKey) {
            const k = (e.key || '').toLowerCase();
            if (k === 's') {
                e.preventDefault();
                document.getElementById('wf-save').click();
            } else if (k === 'enter') {
                e.preventDefault();
                document.getElementById('wf-run').click();
            } else if (k === 'd') {
                e.preventDefault();
                const sel = selectedDfId();
                if (sel != null) duplicateNode(sel);
            } else if (k === 'z' || k === 'y') {
                // 6.2: canvas undo/redo — never while typing in a field,
                // where Ctrl+Z/Ctrl+Y belong to the native text undo.
                const t = e.target;
                if (t && t.closest && t.closest(
                    'input, textarea, select, [contenteditable="true"]')) return;
                e.preventDefault();
                if (k === 'z' && !e.shiftKey) undo();
                else redo();
            }
            return;
        }
        // Single-key canvas shortcuts (F fit to view, L toggle console) —
        // never while typing in a field.
        if (e.target && e.target.closest &&
            e.target.closest('input, textarea, select, [contenteditable="true"]')) return;
        if (e.ctrlKey || e.metaKey || e.altKey) return;
        if (e.key === 'F' || e.key === 'f') fitView();
        else if (e.key === 'L' || e.key === 'l') {
            document.getElementById('wf-console').classList.toggle('hidden');
        }
    }

    // The canvas-selected node (Drawflow `.selected`), for Ctrl+D.
    function selectedDfId() {
        const canvas = document.getElementById('drawflow');
        const sel = canvas ? canvas.querySelector('.drawflow-node.selected') : null;
        if (!sel) return null;
        const id = parseInt(String(sel.id).replace('node-', ''), 10);
        return Number.isNaN(id) ? null : id;
    }

    function duplicateNode(dfId) {
        const data = nodeData(dfId);
        if (!data) return;
        const type = data.type;
        const spec = specByType[type];
        if (!spec) return;
        const copy = editor.getNodeFromId(dfId);  // read-only copy: position only
        commitUndo();
        const newId = editor.addNode(
            type, (spec.inputs || []).length, (spec.outputs || []).length,
            (copy.pos_x || 60) + 40, (copy.pos_y || 60) + 40,
            typeClass(type), { type, config: Object.assign({}, data.config) },
            nodeHtml(type, spec));
        exportIds[newId] = 'n' + newId;
        refreshCard(newId);
        scheduleRefRender();
    }

    function deleteNode(dfId) {
        delete nodeOutputs[dfId];
        delete exportIds[dfId];
        commitUndo();
        editor.removeNodeId('node-' + dfId);
        scheduleRefRender();
    }

    // Rich port rendering: `table` outputs become scrollable HTML tables
    // (with row/column counts), `json` becomes formatted JSON, everything
    // else stays a plain <pre> text block. `rich` is the matching
    // preview_rich entry — undefined for old runs and plain kinds.
    function renderPortOutput(container, text, rich) {
        if (rich && rich.kind === 'table') {
            const cols = rich.columns || [];
            const rows = rich.rows || [];
            const meta = document.createElement('div');
            meta.className = 'text-[10px] uppercase tracking-wide opacity-50';
            meta.textContent = `${rich.total_rows} row(s) × ` +
                `${rich.total_columns} column(s)` +
                (rich.truncated ? ` — showing first ${rows.length}` : '');
            container.appendChild(meta);
            const wrap = document.createElement('div');
            wrap.className = 'overflow-auto max-h-80 rounded-lg border border-base-content/10';
            const table = document.createElement('table');
            table.className = 'wf-rich-table table-auto w-full text-xs';
            const thead = document.createElement('thead');
            const hr = document.createElement('tr');
            cols.forEach(c => {
                const th = document.createElement('th');
                th.className = 'text-left font-semibold px-2 py-1 border-b border-base-content/10 opacity-70';
                th.textContent = c;
                hr.appendChild(th);
            });
            thead.appendChild(hr);
            table.appendChild(thead);
            const tbody = document.createElement('tbody');
            rows.forEach(r => {
                const tr = document.createElement('tr');
                (r || []).forEach(cell => {
                    const td = document.createElement('td');
                    td.className = 'px-2 py-1 border-b border-base-content/5';
                    td.textContent = cell == null ? '' : String(cell);
                    tr.appendChild(td);
                });
                tbody.appendChild(tr);
            });
            table.appendChild(tbody);
            wrap.appendChild(table);
            container.appendChild(wrap);
            return;
        }
        const pre = document.createElement('pre');
        pre.className = 'wf-preview-output';
        if (rich && rich.kind === 'json' && rich.data !== undefined) {
            pre.textContent = typeof rich.data === 'string'
                ? rich.data : JSON.stringify(rich.data, null, 2);
        } else {
            pre.textContent = text;
        }
        container.appendChild(pre);
    }

    // Show the output the node produced in the last preview run.
    function viewOutput(dfId) {
        const ports = nodeOutputs[dfId];
        if (!ports) return;
        const richPorts = nodeRich[dfId] || {};
        const data = nodeData(dfId);
        const spec = data ? specByType[data.type] : null;
        document.getElementById('wf-output-title').innerHTML =
            `<i class="fas fa-eye text-primary"></i> Output — ${esc(spec ? spec.label : 'node')}` +
            ` <span class="text-xs opacity-40 font-mono">n${dfId}</span>`;
        const body = document.getElementById('wf-output-body');
        body.innerHTML = '';
        const names = Object.keys(ports);
        names.forEach(port => {
            if (names.length > 1) {
                const lbl = document.createElement('div');
                lbl.className = 'text-[10px] uppercase tracking-wide opacity-50';
                lbl.textContent = 'port: ' + port;
                body.appendChild(lbl);
            }
            renderPortOutput(body, ports[port], richPorts[port]);
        });
        document.getElementById('wf-output-modal').showModal();
    }

    // Sub-graph = the node plus every ancestor feeding it (BFS backwards
    // over wires AND {{ ref }} template references — a template-only
    // dependency carries data at run time even with no wire drawn).
    function ancestorsOf(dfId, graph) {
        const want = exportIds[dfId] || ('n' + dfId);
        const incoming = {};
        graph.edges.forEach(e => {
            (incoming[e.to] = incoming[e.to] || []).push(e);
        });
        const byId = {};
        graph.nodes.forEach(n => { byId[n.id] = n; });
        const refDeps = {};
        graph.nodes.forEach(n => {
            const refs = new Set();
            scanRefs(n.config || {}, refs);
            refs.delete(n.id);  // self-reference
            refs.delete('in');  // fan-in scope name, not a node
            refDeps[n.id] = [...refs].filter(r => byId[r]);
        });
        const keep = new Set([want]);
        const queue = [want];
        while (queue.length) {
            const cur = queue.shift();
            (incoming[cur] || []).forEach(e => {
                if (!keep.has(e.from)) {
                    keep.add(e.from);
                    queue.push(e.from);
                }
            });
            (refDeps[cur] || []).forEach(r => {
                if (!keep.has(r)) {
                    keep.add(r);
                    queue.push(r);
                }
            });
        }
        return {
            nodes: graph.nodes.filter(n => keep.has(n.id)),
            edges: graph.edges.filter(e => keep.has(e.from) && keep.has(e.to)),
        };
    }

    function statusIcon(status) {
        if (status === 'done') return '<i class="fas fa-check text-success"></i>';
        if (status === 'error') return '<i class="fas fa-xmark text-error"></i>';
        return '<i class="fas fa-minus opacity-30"></i>';
    }

    // ------------------------------------------------------------------
    // Run console (toggleable drawer at the bottom of the canvas)
    // ------------------------------------------------------------------
    function wfConsoleOpen() {
        document.getElementById('wf-console').classList.remove('hidden');
    }

    function wfConsoleLog(message, kind) {
        const body = document.getElementById('wf-console-body');
        if (!body) return;
        const row = document.createElement('div');
        row.className = 'wf-console-row wf-console-' + (kind || 'info');
        const time = document.createElement('span');
        time.className = 'wf-console-time';
        time.textContent = new Date().toLocaleTimeString();
        const msg = document.createElement('span');
        msg.className = 'wf-console-msg';
        msg.textContent = message;
        row.appendChild(time);
        row.appendChild(msg);
        body.appendChild(row);
        body.scrollTop = body.scrollHeight;
    }

    function renderPreview(container, data, ok) {
        container.innerHTML = '';
        if (!ok) {
            const err = document.createElement('div');
            err.className = 'alert alert-error text-sm py-2';
            err.innerHTML = `<i class="fas fa-triangle-exclamation"></i> ` +
                esc(data.error || 'Execution failed.');
            container.appendChild(err);
        }
        (data.log || []).forEach((entry, i) => {
            const row = document.createElement('div');
            row.className = 'wf-preview-log-row';
            row.style.animationDelay = Math.min(i * 45, 450) + 'ms';
            row.innerHTML = statusIcon(entry.status) +
                `<span class="flex-1 min-w-0 truncate">${esc(entry.label || entry.node)}</span>` +
                `<span class="text-[10px] opacity-40 whitespace-nowrap">${entry.ms || 0} ms</span>`;
            if (entry.summary && entry.summary !== 'ok') {
                const sum = document.createElement('div');
                sum.className = 'text-[10px] opacity-50 pl-6 truncate';
                sum.textContent = entry.summary;
                row.appendChild(sum);
            }
            container.appendChild(row);
        });
        (data.results || []).forEach(r => {
            if (!r.preview) return;
            const block = document.createElement('pre');
            block.className = 'wf-preview-output';
            block.textContent = r.preview;
            container.appendChild(block);
        });
        (data.files || []).forEach(f => {
            const row = document.createElement('div');
            row.className = 'text-xs flex items-center gap-2';
            row.innerHTML = `<i class="fas fa-floppy-disk text-primary"></i> saved: <b>${esc(f.name || f)}</b>`;
            container.appendChild(row);
        });
        if (ok && !(data.log || []).length) {
            container.innerHTML = '<div class="text-xs opacity-40 text-center py-4">Nothing executed.</div>';
        }
    }

    // Live highlight during full runs: poll the run status every 1.5 s so
    // nodes transition running → ok/err live on the canvas (and their
    // outputs land in nodeOutputs/nodeRich for View output).
    function liveRunStatusUrl(runId) {
        // /m/automation/<id>/run -> /m/automation/runs/<runId>/status
        const base = (root.dataset.runUrl || '').replace(/\/\d+\/run\/?$/, '');
        return (base || '/m/automation') + '/runs/' + runId + '/status';
    }

    function pollFullRun(runId) {
        if (liveRunTimer) { clearInterval(liveRunTimer); liveRunTimer = null; }
        clearNodeStates();
        setLive(true);
        const seen = {};  // graphId -> last applied status
        const tick = async () => {
            let data = null;
            try {
                const resp = await fetch(liveRunStatusUrl(runId));
                if (resp.ok) data = await resp.json();
            } catch { /* offline - keep polling */ }
            if (!data) return;
            (data.log || []).forEach(entry => {
                if (seen[entry.node] === entry.status) return;
                seen[entry.node] = entry.status;
                if (entry.status === 'running') {
                    markNode(entry.node, 'running', entry.label);
                } else if (entry.status === 'done') {
                    markNode(entry.node, 'ok', entry.label);
                    wfConsoleLog(
                        `${entry.label || entry.node} — done (${entry.ms || 0} ms)`,
                        'success');
                } else if (entry.status === 'error') {
                    markNode(entry.node, 'err', entry.label);
                    wfConsoleLog(
                        `${entry.label || entry.node} — ERROR: ${entry.summary || ''}`,
                        'error');
                } else if (entry.status === 'skipped') {
                    markNode(entry.node, null);
                }
            });
            if (data.node_outputs) {
                Object.entries(data.node_outputs).forEach(([nid, ports]) => {
                    const canvasId = refDfId(nid);
                    nodeOutputs[canvasId != null ? canvasId : nid] = ports;
                });
            }
            if (data.node_rich) {
                Object.entries(data.node_rich).forEach(([nid, ports]) => {
                    const canvasId = refDfId(nid);
                    nodeRich[canvasId != null ? canvasId : nid] = ports;
                });
            }
            if (data.status && data.status !== 'queued' && data.status !== 'running') {
                if (liveRunTimer) { clearInterval(liveRunTimer); liveRunTimer = null; }
                setTimeout(() => setLive(false), 400);
                setTimeout(fadeOkBadges, 4500);
                wfConsoleLog(`run #${runId} finished: ${data.status}.`,
                             data.status === 'done' ? 'success' : 'error');
            }
        };
        liveRunTimer = setInterval(tick, 1500);
        tick();
    }

    async function runUpToNode(dfId) {
        const graph = ancestorsOf(dfId, exportGraph());
        wfConsoleOpen();
        clearNodeStates();
        setLive(true);
        wfConsoleLog(`run up to node ${exportIds[dfId] || ('n' + dfId)} — ${graph.nodes.length} node(s)…`);
        const body = document.getElementById('wf-preview-body');
        body.innerHTML = '<div class="text-xs opacity-40 text-center py-6">' +
            '<i class="fas fa-circle-notch fa-spin"></i> running…</div>';
        document.getElementById('wf-preview-modal').showModal();
        try {
            // RAW fetch: HTTP status drives the branches below (renderPreview
            // gets resp.ok; apiFetch returns null on any HTTP error).
            const resp = await fetch(root.dataset.previewUrl, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ graph }),
            });
            const data = await resp.json().catch(() => ({}));
            if (resp.ok && data.outputs) {
                Object.entries(data.outputs).forEach(([nid, ports]) => {
                    // Server keys are graph ids (custom or 'nX') — map back
                    // to the canvas id that owns the DOM node.
                    const canvasId = refDfId(nid);
                    nodeOutputs[canvasId != null ? canvasId : nid] = ports;
                });
            }
            if (resp.ok && data.rich) {
                Object.entries(data.rich).forEach(([nid, ports]) => {
                    const canvasId = refDfId(nid);
                    nodeRich[canvasId != null ? canvasId : nid] = ports;
                });
            }
            // Replay the run on the canvas: wires flow while live, then each
            // node lights up in execution order with its final state.
            const replayMs = replayRun((data.log || []).filter(e => e.status === 'done' || e.status === 'error'));
            setTimeout(() => setLive(false), replayMs + 400);
            setTimeout(fadeOkBadges, replayMs + 4500);
            (data.log || []).forEach(entry => {
                const kind = entry.status === 'error' ? 'error'
                    : entry.status === 'skipped' ? 'muted' : 'success';
                wfConsoleLog(
                    `${entry.label || entry.node} — ${entry.summary || entry.status} (${entry.ms || 0} ms)`,
                    kind);
            });
            (data.files || []).forEach(f =>
                wfConsoleLog(`saved: ${f.name || f}`, 'success'));
            if (!resp.ok) {
                wfConsoleLog(data.error || 'Execution failed.', 'error');
            } else {
                wfConsoleLog('preview finished.', 'info');
            }
            renderPreview(body, data, resp.ok);
        } catch {
            setLive(false);
            clearNodeStates();
            wfConsoleLog('Could not reach the server.', 'error');
            renderPreview(body, { error: 'Could not reach the server.' }, false);
        }
    }

    // ------------------------------------------------------------------
    // Live preview animations: flowing wires + per-node status replay.
    // ------------------------------------------------------------------
    function setLive(on) {
        const canvas = document.getElementById('drawflow');
        if (canvas) canvas.classList.toggle('wf-live', !!on);
    }

    function nodeCard(nid) {
        // nid is a graph id (custom or 'nX') — map it back to the canvas
        // id that owns the DOM node.
        let df = refDfId(String(nid == null ? '' : nid));
        if (df == null) df = String(nid || '').replace(/^n/, '');
        const el = document.getElementById('node-' + df);
        return el ? el.querySelector('.wf-node-card') : null;
    }

    function markNode(nid, state, label) {
        const card = nodeCard(nid);
        if (!card) return;
        card.classList.remove('wf-live-running', 'wf-live-ok', 'wf-live-err');
        const old = card.querySelector('.wf-run-badge');
        if (old) old.remove();
        if (!state) return;
        card.classList.add('wf-live-' + state);
        const badge = document.createElement('span');
        badge.className = 'wf-run-badge wf-run-' + state;
        badge.title = label || state;
        badge.innerHTML = state === 'running'
            ? '<i class="fas fa-circle-notch fa-spin"></i>'
            : state === 'ok' ? '<i class="fas fa-check"></i>' : '<i class="fas fa-xmark"></i>';
        card.appendChild(badge);
    }

    function clearNodeStates() {
        document.querySelectorAll('.wf-node-card.wf-live-running, ' +
            '.wf-node-card.wf-live-ok, .wf-node-card.wf-live-err')
            .forEach(card => {
                card.classList.remove('wf-live-running', 'wf-live-ok', 'wf-live-err');
                const badge = card.querySelector('.wf-run-badge');
                if (badge) badge.remove();
            });
    }

    function fadeOkBadges() {
        // Passing states disappear; errors stay pinned until the next run.
        document.querySelectorAll('.wf-node-card.wf-live-ok, .wf-node-card.wf-live-running')
            .forEach(card => {
                card.classList.remove('wf-live-ok', 'wf-live-running');
                const badge = card.querySelector('.wf-run-badge');
                if (badge) badge.remove();
            });
        const canvas = document.getElementById('drawflow');
        if (canvas) canvas.classList.remove('wf-live');
    }

    function replayRun(entries) {
        // Light each node up in execution order, briefly showing "running"
        // first so fast runs still read as a sequence. Returns the total
        // replay time in ms so callers can stop the wire flow afterwards.
        let delay = 0;
        entries.forEach(entry => {
            const nid = entry.node;
            const final = entry.status === 'error' ? 'err' : 'ok';
            const label = entry.label || entry.node;
            setTimeout(() => markNode(nid, 'running', label), delay);
            setTimeout(() => markNode(nid, final, label), delay + 200);
            delay += 300;
        });
        return delay + 200;
    }

    // ------------------------------------------------------------------
    // Save / run
    // ------------------------------------------------------------------
    async function saveGraph(silent) {
        const body = {
            graph: exportGraph(),
            name: document.getElementById('wf-name').value.trim(),
            description: document.getElementById('wf-description').value.trim(),
            enabled: document.getElementById('wf-enabled').checked,
            interval_minutes: document.getElementById('wf-interval').value,
        };
        if (scheduleProfile !== null) {
            body.schedule_params = scheduleProfile.params || {};
            if (scheduleProfile.fileId) body.schedule_file_id = scheduleProfile.fileId;
        }
        if (eventRuleTouched) {
            body.trigger_event = eventRule;
        }
        setSaved('A guardar…');
        // RAW fetch: the error alert shows data.error from the HTTP-error
        // body; apiFetch returns null on any HTTP error.
        const resp = await fetch(root.dataset.saveUrl, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(body),
        });
        const data = await resp.json().catch(() => ({}));
        if (!resp.ok) {
            setSaved('Erro ao guardar');
            if (!silent) {
                window.uiAlert(data.error || 'Could not save the workflow.',
                               { title: 'Save workflow' });
            }
            return false;
        }
        setSaved('Saved ✓ ' + new Date().toLocaleTimeString([], {hour:'2-digit',minute:'2-digit'}));
        lastSaveAt = Date.now();
        setDirty(false);
        return true;
    }

    let _dirtyTimer = null;
    // Schedule profile staging: null = untouched (never sent), otherwise
    // {params, fileId} included in the next save.
    let scheduleProfile = null;
    // 6.1: event trigger rule staging — untouched until the popover
    // Apply/Disable runs (never sent), then the rule dict (or null when
    // cleared) rides the next save.
    let eventRuleTouched = false;
    let eventRule = null;
    function readEventRule() {
        try {
            const raw = root.dataset.triggerEvent;
            return raw ? JSON.parse(raw) : null;
        } catch { return null; }
    }
    function effectiveEventRule() {
        return eventRuleTouched ? eventRule : readEventRule();
    }
    function isEventPopOpen() {
        const pop = document.getElementById('wf-event-pop');
        return !!(pop && !pop.classList.contains('hidden'));
    }
    function refreshEventButton() {
        const btn = document.getElementById('wf-event-trigger');
        if (!btn) return;
        const rule = effectiveEventRule();
        const on = !!(rule && typeof rule === 'object');
        btn.classList.toggle('btn-active', on);
        btn.classList.toggle('text-warning', on);
        btn.setAttribute('aria-expanded', isEventPopOpen() ? 'true' : 'false');
        if (on) {
            const bits = [rule.event === 'file.uploaded' ? 'upload'
                : rule.event === 'file.synced' ? 'sync' : 'any event'];
            if (rule.pattern) bits.push(rule.pattern);
            if (rule.folder) bits.push('in ' + rule.folder);
            btn.title = 'Event trigger: ' + bits.join(' ') + ' — click to edit';
        } else {
            btn.title = 'Run automatically on file events — uploads and drive syncs';
        }
    }
    function fillEventPop() {
        const rule = effectiveEventRule() || {};
        const set = (id, v) => {
            const el = document.getElementById(id);
            if (el) el.value = v == null ? '' : String(v);
        };
        set('wf-evt-type', rule.event || 'any');
        set('wf-evt-drive', rule.drive_id);
        set('wf-evt-folder', rule.folder || '');
        set('wf-evt-pattern', rule.pattern || '');
    }
    function setEventPop(open) {
        const pop = document.getElementById('wf-event-pop');
        if (!pop) return;
        if (open) fillEventPop();
        pop.classList.toggle('hidden', !open);
        refreshEventButton();
    }
    function setSaved(text) {
        const elm = document.getElementById('wf-saved');
        if (elm) elm.textContent = text;
    }
    // 6.2: dirty guard — #wf-saved turns amber with "Unsaved changes •"
    // and a beforeunload listener blocks accidental reload/tab-close
    // until the autosave lands. Removed on save and on unmount.
    let isDirty = false;
    function onBeforeUnload(e) {
        if (!isDirty) return;
        e.preventDefault();
        e.returnValue = '';
    }
    function setDirty(on) {
        isDirty = on;
        const elm = document.getElementById('wf-saved');
        if (elm) {
            elm.classList.toggle('text-warning', on);
            elm.classList.toggle('opacity-50', !on);
        }
        if (on) window.addEventListener('beforeunload', onBeforeUnload);
        else window.removeEventListener('beforeunload', onBeforeUnload);
    }
    let lastSaveAt = 0;
    let lastApplyAt = 0;
    let graphVersion = null;
    function markDirty() {
        setSaved('Unsaved changes •');
        setDirty(true);
        if (_dirtyTimer) clearTimeout(_dirtyTimer);
        _dirtyTimer = setTimeout(async () => {
            await saveGraph(true);
        }, 2000);
    }

    // ------------------------------------------------------------------
    // Mount
    // ------------------------------------------------------------------
    function mount(rootEl) {
        // Re-mount safety (SPA revisits): tear down the live mount first.
        if (currentUnmount) currentUnmount();
        root = rootEl;
        specByType = {};
        stagger = 0;
        nodeOutputs = {};
        nodeRich = {};
        (window.automationEditorData.palette || []).forEach(spec => {
            specByType[spec.type] = spec;
        });

        editor = new Drawflow(document.getElementById('drawflow'));
        editor.reroute = true;
        editor.curvature = 0.35;
        editor.reroute_curvature = 0.25;
        editor.reroute_curvature_start_end = 0.25;
        editor.start();

        // Autosave triggers: structural changes + header fields.
        // 6.2: each settled structural change also commits an undo step.
        // loadGraph/restore rebuilds set suppressUndoCommit so the initial
        // load (and AI-adopted graphs replaying through it) never seed
        // noise — the mount seeds the stack explicitly below.
        ['nodeCreated', 'nodeRemoved', 'connectionCreated',
         'connectionRemoved'].forEach(ev => {
            try { editor.on(ev, () => {
                if (suppressUndoCommit) return;
                commitUndo();
                markDirty();
            }); } catch {}
        });
        // 6.2: one undo step per drag gesture — nodeMoved may fire
        // repeatedly mid-drag, so the commit is debounced to the drop.
        try { editor.on('nodeMoved', () => {
            if (suppressUndoCommit) return;
            if (moveCommitTimer) clearTimeout(moveCommitTimer);
            moveCommitTimer = setTimeout(() => {
                moveCommitTimer = null;
                commitUndo();
                markDirty();
            }, 500);
        }); } catch {}
        // Drawflow fires nodeRemoved for EVERY removal path (context-menu
        // delete, the × badge, keyboard): drop the orphaned id maps here
        // so View-output and ref chips never address a ghost node.
        try {
            editor.on('nodeRemoved', id => {
                const key = String(id == null ? '' : id)
                    .replace(/^node-/, '');
                delete exportIds[key];
                delete nodeOutputs[key];
                delete nodeRich[key];
            });
        } catch {}
        // Reference wires follow nodes, zoom and pan (rAF-throttled).
        ['nodeMoved', 'zoom', 'translate', 'nodeCreated', 'nodeRemoved',
         'connectionCreated', 'connectionRemoved'].forEach(ev => {
            try { editor.on(ev, () => scheduleRefRender()); } catch {}
        });
        try {
            editor.on('mouseMove', () => {
                if (editor.drag) scheduleRefRender();
            });
        } catch {}
        ['wf-name', 'wf-description', 'wf-interval', 'wf-enabled'].forEach(id => {
            const elm = document.getElementById(id);
            if (elm) elm.addEventListener('input', () => markDirty());
        });

        let graph = { nodes: [], edges: [] };
        try {
            graph = JSON.parse(window.automationEditorData.graphRaw || '{}');
        } catch { /* empty canvas */ }
        suppressUndoCommit = true;
        try {
            loadGraph(graph.nodes ? graph : { nodes: [], edges: [] });
        } finally { suppressUndoCommit = false; }
        // 6.2: seed the undo stack with the pristine graph.
        undoStack = [snapshotGraph()].filter(Boolean);
        redoStack = [];
        scheduleRedraws();

        // Layout can still shift after load (async styles, window resize,
        // SPA navigation): recompute wire geometry when it does.
        const canvasEl = document.getElementById('drawflow');
        if (canvasEl && window.ResizeObserver) {
            if (canvasEl._wfRO) canvasEl._wfRO.disconnect();
            let t = null;
            const ro = new ResizeObserver(() => {
                clearTimeout(t);
                t = setTimeout(() => redrawAllConnections(), 150);
            });
            ro.observe(canvasEl);
            canvasEl._wfRO = ro;
            resizeRO = ro;
        }
        if (!window._wfLoadHook) {
            window._wfLoadHook = true;
            window.addEventListener('load', () =>
                setTimeout(() => redrawAllConnections(), 350));
        }

        // Double-click (or the pencil icon) opens the inspector drawer;
        // single click stays free for selecting/dragging.
        const canvas = document.getElementById('drawflow');
        canvas.addEventListener('dblclick', e => {
            const el = e.target.closest('.drawflow-node');
            if (!el) return;
            openConfig(parseInt(el.id.replace('node-', ''), 10));
        });
        canvas.addEventListener('click', e => {
            if (!e.target.closest('.wf-node-edit')) return;
            const el = e.target.closest('.drawflow-node');
            if (!el) return;
            openConfig(parseInt(el.id.replace('node-', ''), 10));
        });

        // Right-click context menu on nodes.
        canvas.addEventListener('contextmenu', e => {
            const el = e.target.closest('.drawflow-node');
            if (!el) return;  // keep the browser menu elsewhere on the canvas
            e.preventDefault();
            openContextMenu(parseInt(el.id.replace('node-', ''), 10),
                            e.clientX, e.clientY);
        });
        document.addEventListener('click', onDocClick);
        document.addEventListener('keydown', onDocKeydown);
        canvas.addEventListener('wheel', closeContextMenu);
        document.querySelectorAll('#wf-context-menu button[data-action]')
            .forEach(btn => {
                btn.addEventListener('click', () => {
                    const id = ctxNodeId;
                    const action = btn.dataset.action;
                    closeContextMenu();
                    if (id == null) return;
                    if (action === 'configure') openConfig(id);
                    else if (action === 'run-up-to') runUpToNode(id);
                    else if (action === 'view-output') viewOutput(id);
                    else if (action === 'duplicate') duplicateNode(id);
                    else if (action === 'delete') deleteNode(id);
                });
            });

        document.querySelectorAll('.wf-palette-node').forEach(btn => {
            btn.addEventListener('click', () => {
                const c = canvasCenter();
                addNodeOfType(btn.dataset.type, c.x, c.y);
            });
            btn.addEventListener('dragstart', e => {
                e.dataTransfer.setData('text/wf-node-type', btn.dataset.type);
            });
        });
        canvas.addEventListener('dragover', e => e.preventDefault());
        canvas.addEventListener('drop', e => {
            const type = e.dataTransfer.getData('text/wf-node-type');
            if (!type) return;
            e.preventDefault();
            const rect = canvas.getBoundingClientRect();
            addNodeOfType(
                type,
                (e.clientX - rect.left - editor.canvas_x * editor.zoom) / editor.zoom - 95,
                (e.clientY - rect.top - editor.canvas_y * editor.zoom) / editor.zoom - 20);
        });

        // Connection rules: only compatible payload kinds may connect, and
        // table inputs (Filter rows, Select columns, JSON to table) only
        // accept CSV/Excel files from a "File from drive" node.
        const KIND_ACCEPTS = {
            json: ['json', 'any', 'text'],
            table: ['table', 'any'],
            files: ['files', 'any'],
        };
        const TABLE_EXTS = ['csv', 'xlsx', 'xlsm', 'xls'];

        function portKind(dfId, cls, isOutput) {
            const data = nodeData(dfId);
            const spec = data ? specByType[data.type] : null;
            if (!spec) return 'any';
            const ports = (isOutput ? spec.outputs : spec.inputs) || [];
            const idx = parseInt(
                cls.replace(isOutput ? 'output_' : 'input_', ''), 10) - 1;
            return ports[idx] ? ports[idx].kind : 'any';
        }

        editor.on('connectionCreated', info => {            const outKind = portKind(info.output_id, info.output_class, true);
            const inKind = portKind(info.input_id, info.input_class, false);
            const reject = message => {
                editor.removeSingleConnection(
                    info.output_id, info.input_id,
                    info.output_class, info.input_class);
                window.uiAlert(message,
                               { title: 'Cannot connect these nodes' });
            };
            const accepts = KIND_ACCEPTS[inKind];
            if (accepts && !accepts.includes(outKind)) {
                reject(`This node needs ${kindLabel(inKind)} as input, ` +
                       `but the one you connected produces ` +
                       `${kindLabel(outKind)}.`);
                return;
            }
            if (inKind === 'table') {
                const srcData = nodeData(info.output_id);
                if (srcData && srcData.type === 'input.file') {
                    const ext = ((srcData.config || {}).file_ext || '')
                        .toLowerCase();
                    if (ext && !TABLE_EXTS.includes(ext)) {
                        const name = (srcData.config || {}).file_name
                            || 'The selected file';
                        reject(`'${name}' is a .${ext} file — this node ` +
                               'works on tables, so connect a CSV or ' +
                               'Excel file.');
                    }
                }
            }
        });

        // Highlight compatible input sockets while dragging a wire out of
        // an output socket (same KIND_ACCEPTS rules as connectionCreated).
        canvas.addEventListener('mousedown', e => {
            const out = e.target.closest('.output');
            if (!out || !canvas.contains(out)) return;
            const outKind = out.dataset.kind || 'any';
            canvas.querySelectorAll('.input').forEach(inp => {
                const inKind = inp.dataset.kind || 'any';
                const accepts = KIND_ACCEPTS[inKind];
                if (!accepts || accepts.includes(outKind)) inp.classList.add('wf-drop-ok');
            });
        });
        document.addEventListener('mouseup', clearDropMarks);
        function clearDropMarks() {
            canvas.querySelectorAll('.input.wf-drop-ok').forEach(
                inp => inp.classList.remove('wf-drop-ok'));
        }

        document.getElementById('wf-console-toggle').addEventListener('click', () => {
            document.getElementById('wf-console').classList.toggle('hidden');
        });
        // Canvas HUD (bottom-left): zoom controls, fit-to-view, auto-layout.
        const hud = (name, fn) => {
            const b = root.querySelector(`[data-hud="${name}"]`);
            if (b) b.addEventListener('click', fn);
        };
        hud('zoom-in', () => { editor.zoom_in(); });
        hud('zoom-out', () => { editor.zoom_out(); });
        hud('reset', () => {
            editor.zoom_reset();
            editor.canvas_x = 0;
            editor.canvas_y = 0;
            applyView();
        });
        hud('fit', () => fitView());
        hud('layout', () => autoLayout());

        document.getElementById('wf-console-close').addEventListener('click', () => {
            document.getElementById('wf-console').classList.add('hidden');
        });
        document.getElementById('wf-console-clear').addEventListener('click', () => {
            document.getElementById('wf-console-body').innerHTML = '';
        });

        // AI access flags (lock edits / hide entirely) — same pattern as
        // the notebook toolbar; persisted via the ai-flags endpoint.
        async function toggleAiFlag(btn, flag, icons) {
            const on = !btn.classList.contains('btn-active');
            // RAW fetch: resp.ok and data.ok are checked separately; network
            // failures currently reject (no toast) — apiFetch would conflate.
            const resp = await fetch(root.dataset.flagsUrl, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ [flag]: on }),
            });
            const data = await resp.json().catch(() => ({}));
            if (!resp.ok || !data.ok) {
                window.uiAlert('Could not update the AI access flags.',
                               { title: 'Automation' });
                return;
            }
            const state = !!data[flag];
            btn.classList.toggle('btn-active', state);
            btn.classList.toggle('text-warning', state);
            btn.querySelector('i').className =
                'fas ' + (state ? icons[0] : icons[1]);
            window.uiToast(state ? 'AI restriction enabled.'
                                 : 'AI restriction removed.', 'success');
        }
        document.getElementById('wf-ai-lock').addEventListener('click', e => {
            toggleAiFlag(e.currentTarget, 'ai_lock', ['fa-lock', 'fa-lock-open']);
        });
        document.getElementById('wf-ai-hide').addEventListener('click', e => {
            toggleAiFlag(e.currentTarget, 'ai_hidden', ['fa-eye-slash', 'fa-eye']);
        });

        document.getElementById('wf-save').addEventListener('click', async () => {
            if (await saveGraph()) {
                wfConsoleLog('workflow saved.', 'success');
                window.uiToast('Workflow saved.', 'success');
            } else {
                wfConsoleLog('could not save the workflow.', 'error');
            }
        });
        // input.param AND input.drive nodes with "ask at run time" — the
        // Run button opens a small form first when the workflow wants
        // answers.
        async function startRun(params, triggerFileId) {
            wfConsoleOpen();
            wfConsoleLog('starting the run…');
            const body = {};
            if (params && Object.keys(params).length) body.params = params;
            if (triggerFileId) body.file_id = triggerFileId;
            // RAW fetch: HTTP-error body (data.error) feeds both the console
            // and the alert; apiFetch returns null on any HTTP error.
            const resp = await fetch(root.dataset.runUrl, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(body),
            });
            const data = await resp.json().catch(() => ({}));
            if (!resp.ok) {
                wfConsoleLog(data.error || 'Could not start the run.', 'error');
                window.uiAlert(data.error || 'Could not start the run.',
                               { title: 'Run workflow' });
                return;
            }
            // Stay in the editor: the background-run widget (bottom-right)
            // shows live progress and links to the run page.
            wfConsoleLog('run #' + data.run_id + ' running in the background — ' +
                         'progress is in the bottom-right card, or open ' + data.url);
            window.uiToast('Workflow running in the background — track it in the bottom-right card.',
                           'info');
            if (window.automationRunsPoll) window.automationRunsPoll();
            // Live canvas highlight for this full run (1.5 s status poll).
            pollFullRun(data.run_id);
        }

        document.getElementById('wf-check').addEventListener('click', async () => {
            if (!(await saveGraph())) return;
            wfConsoleOpen();
            wfConsoleLog('checking…');
            let data = null;
            try {
                // RAW fetch: the response is parsed without an ok-check, so
                // an HTTP-error JSON body still counts as data; apiFetch
                // returns null on any HTTP error.
                const resp = await fetch(root.dataset.diagnoseUrl,
                                         { headers: { Accept: 'application/json' } });
                data = await resp.json();
            } catch { data = null; }
            if (!data) {
                wfConsoleLog('could not check (offline?)', 'error');
                return;
            }
            const issues = data.issues || [];
            if (!issues.length) {
                wfConsoleLog('all clear — no problems found.');
                window.uiToast('Workflow looks good.', 'success');
                return;
            }
            issues.forEach(i => {
                const where = i.node ? `node ${i.node}` : 'workflow';
                wfConsoleLog(`${i.severity === 'error' ? '✕' : '!'} [${where}] ${i.message}`,
                             i.severity === 'error' ? 'error' : undefined);
            });
            const errs = issues.filter(i => i.severity === 'error').length;
            window.uiToast(`${errs} error(s), ${issues.length - errs} warning(s) — see console.`,
                           errs ? 'error' : 'info');
        });

        document.getElementById('wf-schedule-values').addEventListener('click', async () => {
            if (!(await saveGraph())) return;
            let contract = await apiFetch(root.dataset.contractUrl,
                                          { headers: { Accept: 'application/json' } },
                                          { silent: true });
            if (!contract || typeof contract !== 'object') contract = { trigger: false, params: [] };
            let initialParams = {};
            let fixedTrigger = null;
            try { initialParams = JSON.parse(root.dataset.scheduleParams || '{}'); } catch { initialParams = {}; }
            try {
                fixedTrigger = root.dataset.scheduleFile ? JSON.parse(root.dataset.scheduleFile) : null;
            } catch { fixedTrigger = null; }
            if (scheduleProfile !== null) {
                initialParams = scheduleProfile.params || {};
                fixedTrigger = scheduleProfile.file || null;
            }
            window.AutomationRunForm.open({
                title: 'Schedule values',
                subtitle: 'Frozen answers the schedule replays every run. Leave empty to use static defaults.',
                contract,
                drives: contract.drives || [],
                initialParams,
                fixedTrigger,
                allowTriggerPicker: true,
                pickFile: (cur) => new Promise((res) => {
                    let done = false;
                    const finish = (v) => { if (!done) { done = true; res(v); } };
                    const modal = document.getElementById('wf-file-modal');
                    const onClose = () => finish(null);
                    modal.addEventListener('close', onClose, { once: true });
                    openFileBrowser((f) => finish(f || null));
                }),
                submitLabel: 'Save values',
                onSubmit: ({ params, triggerFileId }) => {
                    scheduleProfile = { params,
                                        file: triggerFileId ? { id: triggerFileId } : fixedTrigger,
                                        fileId: triggerFileId || null };
                    // Keep the data attrs in sync so reopening shows them.
                    try {
                        root.dataset.scheduleParams = JSON.stringify(params);
                        if (triggerFileId) {
                            const cur = fixedTrigger && fixedTrigger.id === triggerFileId
                                ? fixedTrigger : { id: triggerFileId, name: 'file #' + triggerFileId };
                            root.dataset.scheduleFile = JSON.stringify(cur);
                            scheduleProfile.file = cur;
                        } else {
                            root.dataset.scheduleFile = '';
                            scheduleProfile.file = null;
                        }
                    } catch { /* ignore */ }
                    markDirty();
                    window.uiToast('Schedule values staged — saving.', 'info');
                },
            });
        });

        // 6.1: event trigger popover — Apply stages the rule, Disable
        // stages a clear; both ride the next autosave via saveGraph.
        refreshEventButton();
        document.getElementById('wf-event-trigger').addEventListener('click', (e) => {
            e.stopPropagation();
            setEventPop(!isEventPopOpen());
        });
        document.getElementById('wf-evt-apply').addEventListener('click', () => {
            const type = document.getElementById('wf-evt-type').value;
            const drive = document.getElementById('wf-evt-drive').value;
            const folder = document.getElementById('wf-evt-folder').value.trim();
            const pattern = document.getElementById('wf-evt-pattern').value.trim();
            const rule = { event: type };
            if (drive) rule.drive_id = parseInt(drive, 10);
            if (folder) rule.folder = folder;
            if (pattern) rule.pattern = pattern;
            eventRule = rule;
            eventRuleTouched = true;
            try { root.dataset.triggerEvent = JSON.stringify(rule); } catch { /* ignore */ }
            setEventPop(false);
            markDirty();
            window.uiToast('Event trigger staged — saving.', 'info');
        });
        document.getElementById('wf-evt-clear').addEventListener('click', () => {
            eventRule = null;
            eventRuleTouched = true;
            try { root.dataset.triggerEvent = ''; } catch { /* ignore */ }
            setEventPop(false);
            markDirty();
        });
        document.addEventListener('pointerdown', (e) => {
            if (!isEventPopOpen()) return;
            if (e.target.closest && e.target.closest('#wf-event-pop, #wf-event-trigger')) return;
            setEventPop(false);
        });
        document.addEventListener('keydown', (e) => {
            if (e.key === 'Escape' && isEventPopOpen()) setEventPop(false);
        });

        document.getElementById('wf-run').addEventListener('click', async () => {
            if (!(await saveGraph())) return;
            let contract = await apiFetch(root.dataset.contractUrl,
                                          { headers: { Accept: 'application/json' } },
                                          { silent: true });
            if (!contract || typeof contract !== 'object') contract = { trigger: false, params: [] };
            if (!contract.trigger && !(contract.params || []).length) {
                startRun(null, null);
                return;
            }
            window.AutomationRunForm.open({
                title: 'Run this workflow',
                subtitle: 'Answer what the run needs — same questions everywhere.',
                contract,
                drives: contract.drives || [],
                pickFile: (cur) => new Promise((res) => {
                    let done = false;
                    const finish = (v) => { if (!done) { done = true; res(v); } };
                    const modal = document.getElementById('wf-file-modal');
                    const onClose = () => finish(null);
                    modal.addEventListener('close', onClose, { once: true });
                    openFileBrowser((f) => finish(f || null));
                }),
                submitLabel: 'Run',
                onSubmit: ({ params, triggerFileId }) =>
                    startRun(params, triggerFileId),
            });
        });

        // AI copilot: the chat can edit this workflow via the
        // automation.edit_workflow tool; the backend then emits a
        // ui_action event so the canvas reloads the saved graph.
        // Fallback: a version poll catches edits made while no chat
        // window was open to forward the event (dock runs, other tabs).
        const applyRemote = async attempt => {
            const configOpen = document.getElementById('wf-inspector');
            if (configOpen && !configOpen.classList.contains('hidden')) {
                if (attempt < 5) setTimeout(() => applyRemote(attempt + 1), 2000);
                return;  // don't clobber a config form the user is editing
            }
            // Don't clobber the user's own unsaved edits: autosave lands
            // within ~2s, so a version newer than the last save by a
            // margin must come from elsewhere (the AI).
            if (Date.now() - lastSaveAt < 8000) {
                if (attempt < 5) setTimeout(() => applyRemote(attempt + 1), 2000);
                return;
            }
            try {
                const data = await apiFetch(root.dataset.graphUrl, null, { silent: true });
                if (!data) return;
                loadGraph(data.graph);
                if (data.version) graphVersion = data.version;
                lastApplyAt = Date.now();
                window.uiToast('Workflow updated by the AI.', 'info');
            } catch { /* offline - user can reload manually */ }
        };
        // Named so unmount() can remove it (uses mount-scoped applyRemote).
        function onUiAction(e) {
            const detail = e.detail || {};
            if (detail.type !== 'workflow_changed') return;
            if (!window.currentWorkflow ||
                detail.workflow_id !== window.currentWorkflow.id) return;
            applyRemote(0);
        }
        window.addEventListener('docindex-ui-action', onUiAction);
        if (versionPollTimer) clearInterval(versionPollTimer);
        versionPollTimer = setInterval(async () => {
            if (document.hidden) return;
            if (Date.now() - lastApplyAt < 10000) return;
            let data = null;
            try {
                data = await apiFetch(root.dataset.graphUrl, null, { silent: true });
            } catch { return; }  // offline - try again on the next tick
            if (!data || !data.version) return;
            if (graphVersion === null) { graphVersion = data.version; return; }
            if (data.version === graphVersion) return;
            applyRemote(0);
        }, 5000);

        // Teardown for SPA navigation (no page unload fires): drop timers,
        // the observer and the document/window handlers. Canvas-bound
        // listeners die with the dropped DOM; Drawflow handlers are scoped
        // to the replaced `editor` instance. Only the live mount acts.
        function unmount() {
            if (currentUnmount !== unmount) return;
            currentUnmount = null;
            _redrawTimers.forEach(clearTimeout);
            _redrawTimers = [];
            clearTimeout(_dirtyTimer);
            if (moveCommitTimer) { clearTimeout(moveCommitTimer); moveCommitTimer = null; }
            setDirty(false);
            if (liveRunTimer) { clearInterval(liveRunTimer); liveRunTimer = null; }
            if (versionPollTimer) { clearInterval(versionPollTimer); versionPollTimer = null; }
            if (resizeRO) { try { resizeRO.disconnect(); } catch {} resizeRO = null; }
            document.removeEventListener('click', onDocClick);
            document.removeEventListener('keydown', onDocKeydown);
            document.removeEventListener('mouseup', clearDropMarks);
            window.removeEventListener('docindex-ui-action', onUiAction);
            editor = null;
            root = null;
        }
        currentUnmount = unmount;
        document.addEventListener('spa:navigate', unmount, { once: true });
    }

    window.AutomationEditor = {
        mount,
        unmount: () => { if (currentUnmount) currentUnmount(); },
        fitView,
    };
})();
