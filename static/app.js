(() => {
    'use strict';

    const MAX_ROWS = 400;        // stream view
    const MAX_PANE_ROWS = 200;   // per window
    const ACTIVE_MS = 1500;
    const DEFAULT_AGENT = 'System';

    const PALETTE = [
        '#d0bcff', '#7fd6c9', '#ffd08a', '#9ecaff',
        '#ffb1c8', '#c3e88d', '#f6a889', '#b4c5ff',
    ];

    const $ = (id) => document.getElementById(id);
    const log = $('log'), grid = $('grid'), agentsEl = $('agents'), emptyEl = $('empty');
    const statusEl = $('status'), statusTx = $('status-text');
    const gridSel = $('grid-size');
    const modeBtns = { stream: $('mode-stream'), windows: $('mode-windows') };

    // ---------- persistence (layout survives reloads on the wall) ----------
    const store = {
        get(k, d) { try { const v = localStorage.getItem('pw.' + k); return v == null ? d : JSON.parse(v); } catch { return d; } },
        set(k, v) { try { localStorage.setItem('pw.' + k, JSON.stringify(v)); } catch { /* ignore */ } },
    };

    let mode = store.get('mode', 'stream');
    let preset = store.get('grid', [3, 2]);        // [cols, rows]
    const pos = store.get('pos', {});              // agent -> { col, row }

    const agents = new Map();   // name -> { color, chip, timer, pane, body, cur }
    let cur = null;             // open stream card in the stream view
    let lastAgent = null;

    // ---------- helpers ----------
    const el = (tag, cls) => { const e = document.createElement(tag); if (cls) e.className = cls; return e; };

    function setStatus(state, text) { statusEl.dataset.state = state; statusTx.textContent = text; }

    function getAgent(name) {
        let a = agents.get(name);
        if (a) return a;

        const color = PALETTE[agents.size % PALETTE.length];

        const chip = el('li', 'chip');
        chip.textContent = name;
        chip.style.setProperty('--agent', color);
        agentsEl.appendChild(chip);

        const pane = el('section', 'pane');
        pane.style.setProperty('--agent', color);
        pane.innerHTML =
            '<header class="pane__head">' +
            '<svg class="pane__grip" viewBox="0 0 24 24" aria-hidden="true"><path d="M9 4h2v2H9zM13 4h2v2h-2zM9 9h2v2H9zM13 9h2v2h-2zM9 14h2v2H9zM13 14h2v2h-2zM9 19h2v2H9zM13 19h2v2h-2z"/></svg>' +
            '<span class="pane__name"></span><span class="pane__dot"></span></header>' +
            '<div class="pane__body"></div>';
        pane.querySelector('.pane__name').textContent = name;

        a = { name, color, chip, timer: null, pane, body: pane.querySelector('.pane__body'), cur: null };
        agents.set(name, a);
        grid.appendChild(pane);
        enableDrag(a, pane.querySelector('.pane__head'));
        layout();
        return a;
    }

    function markActive(a) {
        a.chip.classList.add('is-active');
        a.pane.classList.add('is-active');
        clearTimeout(a.timer);
        a.timer = setTimeout(() => {
            a.chip.classList.remove('is-active');
            a.pane.classList.remove('is-active');
        }, ACTIVE_MS);
    }

    // ---------- stream view ----------
    function createRow(a, extraClass) {
        const row = el('div', 'row' + (extraClass ? ' ' + extraClass : ''));
        row.style.setProperty('--agent', a.color);
        if (a.name === lastAgent) row.classList.add('is-continued');
        lastAgent = a.name;

        const label = el('div', 'row__agent');
        label.textContent = a.name;
        const body = el('div', 'card');
        row.append(label, body);
        log.appendChild(row);
        if (emptyEl) emptyEl.remove();
        return { row, body };
    }

    function closeStream() {
        if (cur) cur.row.classList.remove('is-streaming');
        cur = null;
    }

    function streamAppend(a, m) {
        const atBottom = innerHeight + scrollY >= document.body.scrollHeight - 80;
        if (m.delta) {
            if (!cur || cur.agent !== a.name) {
                closeStream();
                const { row, body } = createRow(a, 'is-streaming');
                cur = { agent: a.name, row, body };
            }
            cur.body.textContent += m.text;
        } else {
            closeStream();
            const { body } = createRow(a, 'row--event' + (m.kind === 'error' ? ' row--error' : ''));
            body.textContent = m.text;
        }
        while (log.children.length > MAX_ROWS) log.firstElementChild.remove();
        if (atBottom) scrollTo(0, document.body.scrollHeight);
    }

    // ---------- window view ----------
    function closePane(a) {
        if (a.cur) a.cur.classList.remove('is-streaming');
        a.cur = null;
    }

    function paneAppend(a, m) {
        const b = a.body;
        const near = b.scrollHeight - b.scrollTop - b.clientHeight < 80;
        if (m.delta) {
            if (!a.cur) { a.cur = el('div', 'card is-streaming'); b.appendChild(a.cur); }
            a.cur.textContent += m.text;
        } else {
            closePane(a);
            const c = el('div', 'card card--event' + (m.kind === 'error' ? ' card--error' : ''));
            c.textContent = m.text;
            b.appendChild(c);
        }
        while (b.children.length > MAX_PANE_ROWS) b.firstElementChild.remove();
        if (near) b.scrollTop = b.scrollHeight;
    }

    // ---------- grid layout + snapping ----------
    function dims() {
        const [cols, rows] = preset;
        return { cols, rows: Math.max(rows, Math.ceil(agents.size / cols)) };  // grow if more agents than cells
    }

    function layout() {
        const { cols, rows } = dims();
        grid.style.gridTemplateColumns = `repeat(${cols}, minmax(0, 1fr))`;
        grid.style.gridTemplateRows = `repeat(${rows}, minmax(0, 1fr))`;

        grid.querySelectorAll('.slot').forEach((s) => s.remove());
        const slots = [];
        for (let r = 0; r < rows; r++) {
            for (let c = 0; c < cols; c++) {
                const s = el('div', 'slot');
                s.style.gridArea = `${r + 1} / ${c + 1}`;
                s.dataset.col = c; s.dataset.row = r;
                slots.push(s);
            }
        }
        grid.prepend(...slots);

        // Keep saved positions that are still valid; give everyone else the first free cell.
        const taken = new Set();
        const homeless = [];
        for (const a of agents.values()) {
            const p = pos[a.name];
            const key = p && `${p.col},${p.row}`;
            if (p && p.col < cols && p.row < rows && !taken.has(key)) taken.add(key);
            else homeless.push(a);
        }
        for (const a of homeless) {
            outer: for (let r = 0; r < rows; r++) {
                for (let c = 0; c < cols; c++) {
                    if (!taken.has(`${c},${r}`)) { pos[a.name] = { col: c, row: r }; taken.add(`${c},${r}`); break outer; }
                }
            }
        }
        for (const a of agents.values()) {
            a.pane.style.gridColumn = pos[a.name].col + 1;
            a.pane.style.gridRow = pos[a.name].row + 1;
        }
        store.set('pos', pos);
    }

    function nearestSlot(x, y) {
        let best = null, bestD = Infinity;
        for (const s of grid.querySelectorAll('.slot')) {
            const r = s.getBoundingClientRect();
            const d = Math.hypot(Math.max(r.left - x, 0, x - r.right), Math.max(r.top - y, 0, y - r.bottom));
            if (d < bestD) { bestD = d; best = s; }
        }
        return best;
    }

    function enableDrag(a, head) {
        let start = null, target = null;

        const setTarget = (s) => {
            if (s === target) return;
            if (target) target.classList.remove('is-target');
            target = s;
            if (target) target.classList.add('is-target');
        };

        head.addEventListener('pointerdown', (e) => {
            if (e.pointerType === 'mouse' && e.button !== 0) return;
            head.setPointerCapture(e.pointerId);
            start = { x: e.clientX, y: e.clientY };
            a.pane.classList.add('is-dragging');
        });

        head.addEventListener('pointermove', (e) => {
            if (!start) return;
            a.pane.style.transform = `translate(${e.clientX - start.x}px, ${e.clientY - start.y}px)`;
            setTarget(nearestSlot(e.clientX, e.clientY));
        });

        const finish = (e) => {
            if (!start) return;
            const dest = target;
            start = null;
            setTarget(null);
            a.pane.style.transform = '';
            a.pane.classList.remove('is-dragging');
            if (e.type === 'pointercancel' || !dest) return;

            const to = { col: +dest.dataset.col, row: +dest.dataset.row };
            const from = pos[a.name];
            for (const other of agents.values()) {
                if (other !== a && pos[other.name].col === to.col && pos[other.name].row === to.row) {
                    pos[other.name] = { ...from };   // swap with whoever is there
                }
            }
            pos[a.name] = to;
            layout();
        };
        head.addEventListener('pointerup', finish);
        head.addEventListener('pointercancel', finish);
    }

    // ---------- mode switch ----------
    function setMode(m) {
        mode = m;
        document.body.dataset.mode = m;
        for (const [k, b] of Object.entries(modeBtns)) b.setAttribute('aria-pressed', String(k === m));
        store.set('mode', m);
        if (m === 'windows') {
            layout();
            for (const a of agents.values()) a.body.scrollTop = a.body.scrollHeight;
        } else {
            scrollTo(0, document.body.scrollHeight);
        }
    }

    modeBtns.stream.addEventListener('click', () => setMode('stream'));
    modeBtns.windows.addEventListener('click', () => setMode('windows'));

    gridSel.value = preset.join('x');
    if (gridSel.value !== preset.join('x')) { preset = [3, 2]; gridSel.value = '3x2'; }
    gridSel.addEventListener('change', () => {
        preset = gridSel.value.split('x').map(Number);
        store.set('grid', preset);
        layout();
    });

    // ---------- interface scale ----------
    // Auto follows the viewport width (good for the powerwall). A fixed
    // percentage sets the root font size to 16px x scale, so everything
    // sized in rem scales with it.
    const scaleSel = $('ui-scale');
    let scale = store.get('scale', 'auto');
    scaleSel.value = scale;
    if (scaleSel.value !== scale) { scale = 'auto'; scaleSel.value = 'auto'; }

    function applyScale(v) {
        document.documentElement.style.fontSize = v === 'auto' ? '' : `${16 * parseFloat(v)}px`;
    }
    applyScale(scale);
    scaleSel.addEventListener('change', () => {
        scale = scaleSel.value;
        store.set('scale', scale);
        applyScale(scale);
    });

    // ---------- messages ----------
    //   { delta: bool, text: string, agent?: string, kind?: 'error' }
    function handle(m) {
        const a = getAgent(m.agent || DEFAULT_AGENT);
        streamAppend(a, m);
        paneAppend(a, m);
        markActive(a);
    }

    function connect() {
        const proto = location.protocol === 'https:' ? 'wss' : 'ws';
        const ws = new WebSocket(`${proto}://${location.host}/ws`);

        ws.onopen = () => setStatus('connected', 'Connected');
        ws.onclose = () => {
            setStatus('disconnected', 'Disconnected, retrying…');
            closeStream();
            agents.forEach(closePane);
            setTimeout(connect, 1000);
        };
        ws.onmessage = (e) => {
            let m;
            try { m = JSON.parse(e.data); } catch { return; }
            handle(m);
        };
    }

    layout();
    setMode(mode);
    connect();
})();