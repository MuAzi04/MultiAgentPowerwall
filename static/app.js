(() => {
    'use strict';

    // Events are the backend's own format (proxy/docs/EVENTS.md), passed through
    // unchanged by the Rust server. They are applied to a small model (agents,
    // turns, blocks) and turns are drawn as cards, re-rendered at most every
    // RENDER_MS while they stream.

    const MAX_ENTRIES = 300;     // stream view
    const MAX_PANE_ENTRIES = 60; // per window
    const RENDER_MS = 80;

    const PALETTE = [
        '#d0bcff', '#7fd6c9', '#ffd08a', '#9ecaff',
        '#ffb1c8', '#c3e88d', '#f6a889', '#b4c5ff',
    ];
    const KINDS = [
        ['text', 'Answers'], ['reasoning', 'Thinking'], ['tool', 'Tool calls'], ['result', 'Tool results'],
        ['input', 'Inputs'], ['link', 'Agent messages'], ['error', 'Errors'],
    ];
    const STATUS_LABEL = {
        idle: 'idle', requesting: 'waiting for model', streaming: 'writing',
        waiting_tool: 'running tools', error: 'error', done: 'done',
    };
    const FINISH_LABEL = {
        stop: 'finished', tool_calls: 'called tools', length: 'hit length limit',
        content_filter: 'filtered', error: 'failed', cancelled: 'cancelled',
    };
    const LINK_LABEL = { spawn: 'started', message: 'messaged', handoff: 'handed off to' };
    const TOOL_ICON = { regular: '⚙', communication: '✉', spawn: '✚' };

    const $ = (id) => document.getElementById(id);
    const log = $('log'), grid = $('grid'), agentsEl = $('agents'), emptyEl = $('empty');
    const statusEl = $('status'), statusTx = $('status-text');
    const gridSel = $('grid-size'), searchEl = $('search'), followBtn = $('follow'), jumpBtn = $('jump');
    const modeBtns = { stream: $('mode-stream'), windows: $('mode-windows'), graph: $('mode-graph') };

    const h = (tag, cls, text) => {
        const e = document.createElement(tag);
        if (cls) e.className = cls;
        if (text != null) e.textContent = text;
        return e;
    };

    // ---------- persistence (layout and filters survive reloads on the wall) ----------
    const store = {
        get(k, d) { try { const v = localStorage.getItem('pw.' + k); return v == null ? d : JSON.parse(v); } catch { return d; } },
        set(k, v) { try { localStorage.setItem('pw.' + k, JSON.stringify(v)); } catch { /* ignore */ } },
    };

    let mode = store.get('mode', 'stream');
    let preset = store.get('grid', [3, 2]);          // [cols, rows]
    const pos = store.get('pos', {});                // agent id -> { col, row }
    const hiddenKinds = new Set(store.get('hiddenKinds', []));
    const hiddenAgents = new Set();                  // agent ids change between runs: not persisted
    let query = '';
    let follow = true;

    // ---------- model ----------
    const agents = new Map();   // id -> agent
    const turns = new Map();    // turn_id -> turn entry
    const blocks = new Map();   // block_id -> block
    let entries = [];           // stream entries, oldest first: turn | link | note
    const openKeys = new Set(); // expanded sections, survive re-renders
    const dirty = new Set();

    // =====================================================================
    // Markdown (small, safe subset: everything is escaped before formatting)
    // =====================================================================
    const ESC = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };
    const esc = (s) => String(s).replace(/[&<>"']/g, (c) => ESC[c]);

    function inline(src) {
        const codes = [];
        const s = esc(src.replace(/`([^`\n]+)`/g, (_, c) => `\u0001${codes.push(c) - 1}\u0001`))
            .replace(/\[([^\]\n]+)\]\((https?:\/\/[^\s)]+)\)/g, '<a href="$2" target="_blank" rel="noopener noreferrer">$1</a>')
            .replace(/\*\*(?=\S)([^*\n]*?\S)\*\*/g, '<strong>$1</strong>')
            .replace(/(^|[^\w*])\*(?=\S)([^*\n]*?\S)\*(?![\w*])/g, '$1<em>$2</em>')
            .replace(/(^|[^\w])_(?=\S)([^_\n]*?\S)_(?!\w)/g, '$1<em>$2</em>');
        return s.replace(/\u0001(\d+)\u0001/g, (_, i) => `<code>${esc(codes[+i])}</code>`);
    }

    const LIST_ITEM = /^(\s*)([-*+]|\d{1,3}[.)])\s+(.*)$/;

    function md(src) {
        const lines = String(src).replace(/\u0001/g, '').replace(/\r\n?/g, '\n').split('\n');
        const out = [];
        let para = [];
        const flush = () => {
            if (para.length) out.push(`<p>${para.map(inline).join('<br>')}</p>`);
            para = [];
        };

        for (let i = 0; i < lines.length; i++) {
            const line = lines[i];
            let m;
            if ((m = line.match(/^\s*(`{3,}|~{3,})\s*([\w+#.-]*)/))) {           // fenced code (may be unclosed while streaming)
                flush();
                const fence = m[1], code = [];
                while (++i < lines.length && !lines[i].trim().startsWith(fence)) code.push(lines[i]);
                const lang = m[2] ? `<span class="md-lang">${esc(m[2])}</span>` : '';
                out.push(`<pre class="md-code">${lang}<code>${esc(code.join('\n'))}</code></pre>`);
                continue;
            }
            if (!line.trim()) { flush(); continue; }
            if ((m = line.match(/^\s{0,3}(#{1,6})\s+(.*?)\s*#*\s*$/))) {
                flush();
                out.push(`<div class="md-h md-h${Math.min(m[1].length, 4)}">${inline(m[2])}</div>`);
                continue;
            }
            if (/^\s{0,3}([-*_])(\s*\1){2,}\s*$/.test(line)) { flush(); out.push('<hr>'); continue; }
            if (/^\s*>/.test(line)) {
                flush();
                const quote = [];
                while (i < lines.length && /^\s*>/.test(lines[i])) quote.push(lines[i++].replace(/^\s*>\s?/, ''));
                i--;
                out.push(`<blockquote>${md(quote.join('\n'))}</blockquote>`);
                continue;
            }
            if (/^\s*\|.*\|\s*$/.test(line) && /^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?\s*$/.test(lines[i + 1] || '')) {
                flush();
                const cells = (l) => l.trim().replace(/^\||\|$/g, '').split('|').map((c) => inline(c.trim()));
                let html = '<div class="md-table"><table><thead><tr>' + cells(line).map((c) => `<th>${c}</th>`).join('') + '</tr></thead><tbody>';
                i += 2;
                while (i < lines.length && /^\s*\|/.test(lines[i])) {
                    html += '<tr>' + cells(lines[i++]).map((c) => `<td>${c}</td>`).join('') + '</tr>';
                }
                i--;
                out.push(html + '</tbody></table></div>');
                continue;
            }
            if ((m = line.match(LIST_ITEM))) {
                flush();
                const ordered = /\d/.test(m[2]);
                const items = [];
                while (i < lines.length) {
                    const lm = lines[i].match(LIST_ITEM);
                    if (lm) {
                        const depth = Math.min(Math.floor(lm[1].replace(/\t/g, '    ').length / 2), 4);
                        items.push({ depth, lines: [lm[3]] });
                    } else if (items.length && /^\s{2,}\S/.test(lines[i])) {
                        items[items.length - 1].lines.push(lines[i].trim());
                    } else break;
                    i++;
                }
                i--;
                const tag = ordered ? 'ol' : 'ul';
                const start = ordered ? ` start="${parseInt(m[2], 10)}"` : '';
                out.push(`<${tag} class="md-list"${start}>` + items.map((it) =>
                    `<li class="${it.depth ? 'sub' : ''}" style="margin-left:${it.depth * 1.25}em">${it.lines.map(inline).join('<br>')}</li>`
                ).join('') + `</${tag}>`);
                continue;
            }
            para.push(line);
        }
        flush();
        return out.join('');
    }

    // =====================================================================
    // Agents
    // =====================================================================
    function colorFor(id) {
        let x = 0;
        for (const c of id) x = (x * 31 + c.charCodeAt(0)) | 0;
        return PALETTE[Math.abs(x) % PALETTE.length];
    }

    function ensureAgent(id) {
        let a = agents.get(id);
        if (a) return a;
        a = { id, name: id, role: 'worker', model: null, status: 'idle', color: colorFor(id) };

        a.chip = h('li', 'chip');
        a.chip.dataset.agent = id;
        a.chip.title = 'Click: hide / show · Alt- or Shift-click: show only this agent';
        a.chip.style.setProperty('--agent', a.color);
        a.chipName = h('span', 'chip__name', id);
        a.chip.append(a.chipName);
        agentsEl.appendChild(a.chip);

        a.pane = h('section', 'pane');
        a.pane.style.setProperty('--agent', a.color);
        const head = h('header', 'pane__head');
        head.innerHTML = '<svg class="pane__grip" viewBox="0 0 24 24" aria-hidden="true"><path d="M9 4h2v2H9zM13 4h2v2h-2zM9 9h2v2H9zM13 9h2v2h-2zM9 14h2v2H9zM13 14h2v2h-2zM9 19h2v2H9zM13 19h2v2h-2z"/></svg>';
        a.paneName = h('span', 'pane__name', id);
        a.paneRole = h('span', 'badge badge--orch', 'orchestrator');
        a.paneRole.hidden = true;
        a.paneStatus = h('span', 'pane__status');
        head.append(a.paneName, a.paneRole, a.paneStatus, h('span', 'pane__dot'));
        a.body = h('div', 'pane__body');
        a.pane.append(head, a.body);

        agents.set(id, a);
        grid.appendChild(a.pane);
        enableDrag(a, head);
        setAgentStatus(a, 'idle');
        refreshChip(a);
        layout();
        return a;
    }

    function upsertAgent(id, d) {
        const a = ensureAgent(id);
        a.name = d.name || id;
        a.role = d.role || 'worker';
        a.parent = d.parent_id || null;
        if (a.parent) edgeFor(a.parent, id).spawn = true;
        graphChanged();
        a.model = d.model || null;
        a.chipName.textContent = a.name;
        a.paneName.textContent = a.name;
        a.paneRole.hidden = a.role !== 'orchestrator';
        a.chip.classList.toggle('chip--orch', a.role === 'orchestrator');
        // names show up in cards drawn before the upsert, e.g. during catch-up
        for (const e of entries) if (e.agent === id || e.target === id) mark(e);
    }

    function setAgentStatus(a, status) {
        a.status = status;
        a.chip.dataset.status = status;
        a.pane.dataset.status = status;
        a.paneStatus.textContent = STATUS_LABEL[status] || status;
    }

    function removeAgent(id) {
        const a = agents.get(id);
        if (!a) return;
        a.chip.remove();
        a.pane.remove();
        agents.delete(id);
        delete pos[id];
        hiddenAgents.delete(id);
        for (const e of entries) e.els.delete(id);
        for (const [key, edge] of edges) if (edge.from === id || edge.to === id) edges.delete(key);
        layout();
        graphChanged();
    }

    const nameOf = (id) => (id && agents.get(id)?.name) || id || 'System';
    const colorOf = (id) => (id && agents.get(id)?.color) || 'var(--md-outline-variant)';

    // =====================================================================
    // Events -> model
    // =====================================================================
    let eventTs = 0;

    function onEvent(ev) {
        const d = ev.data || {};
        const id = ev.agent_id;
        eventTs = ev.ts || Date.now() / 1000;
        switch (ev.type) {
            case 'replay.end':
                sortByTime();
                break;
            case 'hello':
                resetAll();
                break;
            case 'world.reset':
                resetAll();
                addEntry({ type: 'note', agent: null, text: d.reason ? `New run: ${d.reason}` : 'New run' });
                break;
            case 'agent.upsert':
                upsertAgent(id, d);
                break;
            case 'agent.status':
                if (agents.has(id)) { setAgentStatus(agents.get(id), d.status); graphChanged(); }
                break;
            case 'agent.remove':
                removeAgent(id);
                break;
            case 'agent.link':
                addEntry({ type: 'link', agent: d.source_agent, target: d.target_agent, kind: d.kind, text: d.text || '' });
                onLink(d, ev.replay);
                break;
            case 'session.reset': {
                // an agent's first conversation is not news; later ones mean its context was replaced
                const a = ensureAgent(id);
                a.sessions = (a.sessions || 0) + 1;
                if (a.sessions > 1) addEntry({ type: 'note', agent: id, text: `${nameOf(id)}: new conversation${d.reason ? ` (${d.reason})` : ''}` });
                break;
            }
            case 'turn.start': {
                const t = addEntry({ type: 'turn', id: d.turn_id, agent: id, model: d.model, ts: ev.ts, items: [], end: null });
                turns.set(d.turn_id, t);
                break;
            }
            case 'context.message':
                pushItem(d.turn_id, { t: 'input', role: d.role, from: d.name, parts: d.parts || [] });
                break;
            case 'tool.result':
                pushItem(d.turn_id, { t: 'result', name: d.tool_name, error: d.is_error, parts: d.parts || [] });
                break;
            case 'block.start': {
                const b = { id: d.block_id, kind: d.kind, tool: d.tool_call || null, text: '', done: false, args: undefined, parts: [] };
                blocks.set(b.id, b);
                pushItem(d.turn_id, { t: 'block', b });
                break;
            }
            case 'block.delta': {
                const b = blocks.get(d.block_id);
                if (b) { b.text += d.text; mark(turns.get(d.turn_id)); }
                break;
            }
            case 'block.end': {
                const b = blocks.get(d.block_id);
                if (b) {
                    Object.assign(b, { text: d.content, args: d.arguments, parts: d.parts || [], done: true });
                    mark(turns.get(d.turn_id));
                }
                break;
            }
            case 'turn.end': {
                const t = turns.get(d.turn_id);
                if (t) { t.end = d; mark(t); }
                break;
            }
            case 'error':
                if (d.turn_id && turns.has(d.turn_id)) pushItem(d.turn_id, { t: 'error', code: d.code, message: d.message, retry: d.retry_in_ms });
                else addEntry({ type: 'note', agent: id, error: true, text: `${nameOf(id)}: ${d.code} — ${d.message}` });
                break;
            default:
                break; // replay.end and future event types
        }
    }

    function pushItem(turnId, item) {
        const t = turns.get(turnId);
        if (!t) return;
        t.items.push(item);
        mark(t);
    }

    // =====================================================================
    // Entries: one model object, drawn in the stream and in related windows
    // =====================================================================
    const related = (e) => (e.type === 'link' ? [e.agent, e.target] : e.agent ? [e.agent] : []);

    let entrySeq = 0;

    function addEntry(e) {
        e.uid = ++entrySeq;
        e.ts = e.ts || eventTs;
        e.els = new Map(); // 'stream' | agent id -> element
        attach(e, 'stream', log);
        for (const id of related(e)) {
            if (!id) continue;
            const a = ensureAgent(id);
            if (!e.els.has(id)) attach(e, id, a.body);
        }
        entries.push(e);
        emptyEl.remove();
        mark(e);
        return e;
    }

    function attach(e, key, parent) {
        const el = h('div', 'entry entry--' + e.type);
        parent.appendChild(el);
        e.els.set(key, el);
    }

    // The catch-up sends all links before all turns; put everything back in time order.
    function sortByTime() {
        entries.sort((a, b) => a.ts - b.ts || a.uid - b.uid);
        for (const e of entries) for (const el of e.els.values()) el.parentNode?.appendChild(el);
        if (follow) scrollToEnd();
    }

    function forget(e) {
        for (const el of e.els.values()) el.remove();
        e.els.clear();
        dirty.delete(e);
        if (e.type === 'turn') {
            turns.delete(e.id);
            for (const it of e.items) if (it.t === 'block') blocks.delete(it.b.id);
        }
    }

    function resetAll() {
        entries.forEach(forget);
        entries = [];
        turns.clear();
        blocks.clear();
        dirty.clear();
        for (const a of agents.values()) { a.chip.remove(); a.pane.remove(); }
        agents.clear();
        hiddenAgents.clear();
        log.replaceChildren(emptyEl);
        edges.clear();
        feed.length = 0;
        pulses.length = 0;
        layout();
        graphChanged();
    }

    // =====================================================================
    // Rendering
    // =====================================================================
    let scheduled = false, lastFlush = 0;

    function schedule() {
        if (scheduled) return;
        scheduled = true;
        setTimeout(() => requestAnimationFrame(flush), Math.max(0, RENDER_MS - (performance.now() - lastFlush)));
    }

    function mark(e) {
        if (!e) return;
        dirty.add(e);
        schedule();
    }

    function flush() {
        scheduled = false;
        lastFlush = performance.now();

        // remember which windows were scrolled to the bottom before content changes
        const stick = new Map();
        for (const a of agents.values()) {
            const b = a.body;
            stick.set(a, b.scrollHeight - b.scrollTop - b.clientHeight < 80);
        }

        const touched = [];
        for (const e of dirty) {
            for (const [key, el] of e.els) { render(e, el, key !== 'stream'); touched.push(el); }
        }
        dirty.clear();
        markClipped(touched);

        while (entries.length > MAX_ENTRIES) forget(entries.shift());
        for (const a of agents.values()) {
            while (a.body.childElementCount > MAX_PANE_ENTRIES) {
                const first = a.body.firstElementChild;
                for (const e of entries) if (e.els.get(a.id) === first) e.els.delete(a.id);
                first.remove();
            }
            if (stick.get(a)) a.body.scrollTop = a.body.scrollHeight;
        }

        if (follow && mode === 'stream') scrollToEnd();
        if (query) highlight();
        if (mode === 'graph') {
            if (graphDirty) renderGraph();
            pulses.splice(0).forEach(runPulse);
        } else {
            pulses.length = 0;
        }
    }

    function render(e, el, inPane) {
        el.style.setProperty('--agent', colorOf(e.agent));
        if (e.type === 'turn') {
            el.className = 'entry entry--turn' + (e.end ? '' : ' is-live') + (e.end?.finish_reason === 'error' ? ' is-failed' : '');
            el.replaceChildren(...turnCard(e, inPane));
        } else if (e.type === 'link') {
            el.replaceChildren(linkRow(e));
        } else {
            el.className = 'entry entry--note' + (e.error ? ' is-error' : '');
            el.textContent = e.text;
        }
        applyVisibility(e, el, inPane);
    }

    function turnCard(t, inPane) {
        const a = agents.get(t.agent);
        const head = h('header', 'turn__head');
        if (!inPane) head.append(h('span', 'turn__agent', nameOf(t.agent)));
        if (!inPane && a?.role === 'orchestrator') head.append(h('span', 'badge badge--orch', 'orchestrator'));
        const model = t.model || a?.model;
        if (model) head.append(h('span', 'turn__model', model.split('/').pop()));
        head.append(h('span', 'turn__time', new Date((t.ts || Date.now() / 1000) * 1000).toLocaleTimeString()));

        const body = h('div', 'turn__body');
        t.items.forEach((it, i) => body.appendChild(renderItem(t, it, i)));
        if (!t.end && !t.items.some((it) => it.t === 'block')) body.appendChild(h('div', 'turn__waiting', 'waiting for the model…'));

        const out = [head, body];
        if (t.end) out.push(turnFooter(t.end));
        return out;
    }

    function turnFooter(end) {
        const f = h('footer', 'turn__foot');
        const reason = end.finish_reason;
        f.append(h('span', `pill pill--${reason}`, FINISH_LABEL[reason] || reason));
        const u = end.usage || {}, tm = end.timing || {};
        const stats = [];
        if (u.completion_tokens) stats.push(`${u.completion_tokens} tokens`);
        if (tm.tokens_per_s) stats.push(`${Math.round(tm.tokens_per_s)} tok/s`);
        if (tm.duration_ms) stats.push(`${(tm.duration_ms / 1000).toFixed(1)} s`);
        if (u.cost_usd) stats.push(`$${u.cost_usd.toFixed(4)}`);
        if (stats.length) f.append(h('span', 'turn__stats', stats.join(' · ')));
        return f;
    }

    // Every item gets a filter kind (_k) and lowercase searchable text (_q).
    function renderItem(t, it, i) {
        let el;
        if (it.t === 'block') el = renderBlock(it.b);
        else if (it.t === 'input') el = renderInput(t, it, i);
        else if (it.t === 'result') el = renderResult(t, it, i);
        else {
            el = h('div', 'item item--error');
            el.textContent = `⚠ ${it.code}: ${it.message}` + (it.retry ? ` · retrying in ${(it.retry / 1000).toFixed(0)} s` : '');
            el._k = 'error';
            el._q = `${it.code} ${it.message}`.toLowerCase();
        }
        return el;
    }

    function renderBlock(b) {
        const live = !b.done;
        let el;
        if (b.kind === 'text') {
            el = h('div', 'item item--text md' + (live ? ' is-live' : ''));
            el.innerHTML = md(b.text);
            el._k = 'text';
        } else if (b.kind === 'reasoning') {
            el = h('div', 'item item--reasoning');
            el.append(h('div', 'item__label', live ? 'Thinking…' : 'Thought'));
            if (live) {
                // show the tail while it streams, the whole thing (collapsed) once done
                el.append(h('div', 'reasoning__tail', b.text.length > 400 ? '…' + b.text.slice(-400) : b.text));
            } else {
                el.append(expandable('r:' + b.id, [h('div', 'reasoning__text', b.text)]));
            }
            el._k = 'reasoning';
        } else if (b.kind === 'tool_call') {
            el = renderToolCall(b);
            el._k = 'tool';
        } else {
            el = h('div', 'item item--text');
            el.append(...renderParts(b.parts));
            if (!b.done) el.append(h('div', 'turn__waiting', 'generating image…'));
            el._k = 'text';
        }
        el._q = b.text.toLowerCase();
        return el;
    }

    function renderToolCall(b) {
        const tool = b.tool || { name: 'tool', kind: 'regular' };
        const el = h('div', `item item--tool tool--${tool.kind}`);
        const head = h('div', 'tool__head');
        head.append(h('span', 'tool__icon', TOOL_ICON[tool.kind] || TOOL_ICON.regular), h('span', 'tool__name', tool.name));
        if (tool.kind !== 'regular') head.append(h('span', 'badge', tool.kind === 'spawn' ? 'starts agent' : 'talks to agent'));
        el.append(head);

        if (b.done && b.args && typeof b.args === 'object' && !Array.isArray(b.args)) {
            const dl = h('dl', 'tool__args');
            for (const [k, v] of Object.entries(b.args)) {
                dl.append(h('dt', null, k), h('dd', null, typeof v === 'string' ? v : JSON.stringify(v)));
            }
            el.append(expandable('a:' + b.id, [dl], 'xp--short'));
        } else if (b.text) {
            el.append(h('pre', 'tool__raw', b.text.length > 600 ? '…' + b.text.slice(-600) : b.text));
        }
        return el;
    }

    function renderInput(t, it, i) {
        const el = h('div', 'item item--input');
        let label = 'Input';
        if (it.role === 'system') label = 'System prompt';
        else if (it.role === 'assistant') label = 'Earlier answer';
        else if (it.from) label = `Message from ${nameOf(it.from)}`;
        else label = 'Task';
        el.append(h('div', 'item__label', label));
        el.append(expandable(`i:${t.id}:${i}`, renderParts(it.parts, true)));
        el._k = 'input';
        el._q = partsText(it.parts);
        return el;
    }

    function renderResult(t, it, i) {
        const el = h('div', 'item item--result' + (it.error ? ' is-error' : ''));
        el.append(h('div', 'item__label', `↳ ${it.name} ${it.error ? 'failed' : 'result'}`));
        el.append(expandable(`o:${t.id}:${i}`, renderParts(it.parts, false, true)));
        el._k = 'result';
        el._q = partsText(it.parts);
        return el;
    }

    const partsText = (parts) => parts.map((p) => p.text || p.filename || '').join(' ').toLowerCase();

    function renderParts(parts, markdown = true, mono = false) {
        const out = [];
        for (const p of parts) {
            if (p.type === 'text') {
                if (markdown) { const d = h('div', 'md'); d.innerHTML = md(p.text); out.push(d); }
                else out.push(h('div', mono ? 'plain plain--mono' : 'plain', p.text));
            } else if (p.type === 'image' && p.blob) {
                const link = h('a', 'thumb');
                link.href = p.blob.url;
                link.target = '_blank';
                link.rel = 'noopener';
                const img = h('img');
                img.src = p.blob.url;
                img.loading = 'lazy';
                img.alt = 'image';
                link.append(img);
                out.push(link);
            } else if (p.type === 'audio' && p.blob) {
                const au = h('audio');
                au.controls = true;
                au.src = p.blob.url;
                out.push(au);
            } else if (p.blob) {
                const link = h('a', 'file', `📎 ${p.filename || p.blob.mime}`);
                link.href = p.blob.url;
                link.target = '_blank';
                out.push(link);
            }
        }
        return out;
    }

    // Collapsed to a few lines; click to expand. State is kept across re-renders.
    function expandable(key, children, extra = '') {
        const x = h('div', 'xp ' + extra + (openKeys.has(key) ? ' is-open' : ''));
        x.dataset.key = key;
        x.title = 'Click to expand / collapse';
        x.append(...children);
        return x;
    }

    // Fade the bottom only of sections that are actually cut off (all reads, then all writes).
    function markClipped(els) {
        const xs = els.flatMap((el) => [...el.querySelectorAll('.xp:not(.is-open)')]);
        const clipped = xs.map((x) => x.scrollHeight > x.clientHeight + 2);
        xs.forEach((x, i) => x.classList.toggle('is-clipped', clipped[i]));
    }

    document.addEventListener('click', (ev) => {
        const x = ev.target.closest('.xp');
        if (!x || ev.target.closest('a, audio') || String(getSelection())) return;
        const key = x.dataset.key;
        if (openKeys.has(key)) openKeys.delete(key); else openKeys.add(key);
        x.classList.toggle('is-open', openKeys.has(key));
    });

    function linkRow(e) {
        const row = h('div', 'link link--' + e.kind);
        const from = h('span', 'link__agent', nameOf(e.agent));
        from.style.setProperty('--c', colorOf(e.agent));
        const to = h('span', 'link__agent', nameOf(e.target));
        to.style.setProperty('--c', colorOf(e.target));
        const head = h('div', 'link__head');
        head.append(from, h('span', 'link__verb', LINK_LABEL[e.kind] || e.kind), to);
        row.append(head);
        if (e.text) row.append(expandable('l:' + e.uid,[h('div', 'link__text', e.text)], 'xp--short'));
        return row;
    }

    // =====================================================================
    // Filters
    // =====================================================================
    function applyVisibility(e, el, inPane) {
        const agentHidden = (id) => !inPane && id && hiddenAgents.has(id);
        let show;
        if (e.type === 'turn') {
            if (agentHidden(e.agent)) {
                show = false;
            } else {
                const agentName = nameOf(e.agent).toLowerCase();
                let any = false;
                for (const it of el.querySelectorAll(':scope > .turn__body > .item')) {
                    const v = !hiddenKinds.has(it._k) && (!query || it._q.includes(query) || agentName.includes(query));
                    it.hidden = !v;
                    any = any || v;
                }
                show = any || (!query && e.items.length === 0);
            }
        } else if (e.type === 'link') {
            const text = `${nameOf(e.agent)} ${nameOf(e.target)} ${e.text}`.toLowerCase();
            show = !hiddenKinds.has('link') && !(agentHidden(e.agent) && agentHidden(e.target)) && (!query || text.includes(query));
        } else {
            show = !agentHidden(e.agent) && !query && !(e.error && hiddenKinds.has('error'));
        }
        el.hidden = !show;
    }

    function refilter() {
        for (const e of entries) for (const [key, el] of e.els) applyVisibility(e, el, key !== 'stream');
        for (const a of agents.values()) refreshChip(a);
        for (const [kind, btn] of kindBtns) btn.setAttribute('aria-pressed', String(!hiddenKinds.has(kind)));
        store.set('hiddenKinds', [...hiddenKinds]);
        graphChanged();
        highlight();
        if (follow) scrollToEnd();
    }

    function refreshChip(a) {
        a.chip.classList.toggle('is-hidden', hiddenAgents.has(a.id));
    }

    // Search matches are highlighted with the CSS Custom Highlight API where available.
    function highlight() {
        if (!window.CSS?.highlights || typeof Highlight === 'undefined') return;
        CSS.highlights.delete('pw-search');
        if (!query) return;
        const root = mode === 'stream' ? log : grid;
        const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
        const ranges = [];
        while (walker.nextNode() && ranges.length < 2000) {
            const node = walker.currentNode;
            if (node.parentElement?.closest('[hidden]')) continue;
            const text = node.data.toLowerCase();
            for (let i = text.indexOf(query); i >= 0 && ranges.length < 2000; i = text.indexOf(query, i + query.length)) {
                const r = new Range();
                r.setStart(node, i);
                r.setEnd(node, i + query.length);
                ranges.push(r);
            }
        }
        CSS.highlights.set('pw-search', new Highlight(...ranges));
    }

    const kindBtns = new Map();
    for (const [kind, label] of KINDS) {
        const b = h('button', 'kind kind--' + kind, label);
        b.type = 'button';
        b.addEventListener('click', () => {
            if (hiddenKinds.has(kind)) hiddenKinds.delete(kind); else hiddenKinds.add(kind);
            refilter();
        });
        kindBtns.set(kind, b);
        $('kinds').append(b);
    }

    agentsEl.addEventListener('click', (ev) => {
        const chip = ev.target.closest('.chip');
        if (!chip) return;
        const id = chip.dataset.agent;
        if (ev.altKey || ev.shiftKey) {
            const only = hiddenAgents.size === agents.size - 1 && !hiddenAgents.has(id);
            hiddenAgents.clear();
            if (!only) for (const other of agents.keys()) if (other !== id) hiddenAgents.add(other);
        } else if (hiddenAgents.has(id)) hiddenAgents.delete(id);
        else hiddenAgents.add(id);
        refilter();
    });

    let searchTimer = null;
    searchEl.addEventListener('input', () => {
        clearTimeout(searchTimer);
        searchTimer = setTimeout(() => { query = searchEl.value.trim().toLowerCase(); refilter(); }, 150);
    });

    $('reset-filters').addEventListener('click', () => {
        hiddenKinds.clear();
        hiddenAgents.clear();
        searchEl.value = '';
        query = '';
        refilter();
    });

    // ---------- follow / pause auto-scroll ----------
    function setFollow(on) {
        follow = on;
        followBtn.setAttribute('aria-pressed', String(on));
        followBtn.textContent = on ? 'Following' : 'Paused';
        jumpBtn.hidden = on || mode !== 'stream';
        if (on) scrollToEnd();
    }

    function scrollToEnd() {
        if (mode === 'stream') scrollTo(0, document.documentElement.scrollHeight);
    }

    followBtn.addEventListener('click', () => setFollow(!follow));
    jumpBtn.addEventListener('click', () => setFollow(true));
    // Scrolling up pauses; scrolling back to the bottom resumes.
    addEventListener('wheel', (ev) => { if (mode === 'stream' && ev.deltaY < 0 && follow) setFollow(false); }, { passive: true });
    addEventListener('keydown', (ev) => {
        if (mode === 'stream' && follow && ['ArrowUp', 'PageUp', 'Home'].includes(ev.key) && ev.target === document.body) setFollow(false);
    });
    addEventListener('scroll', () => {
        if (mode !== 'stream' || follow) return;
        if (innerHeight + scrollY >= document.documentElement.scrollHeight - 30) setFollow(true);
    }, { passive: true });

    // =====================================================================
    // Window grid layout + drag to swap
    // =====================================================================
    function dims() {
        const [cols, rows] = preset;
        return { cols, rows: Math.max(rows, Math.ceil(agents.size / cols)) }; // grow if more agents than cells
    }

    function layout() {
        const { cols, rows } = dims();
        grid.style.gridTemplateColumns = `repeat(${cols}, minmax(0, 1fr))`;
        grid.style.gridTemplateRows = `repeat(${rows}, minmax(0, 1fr))`;

        grid.querySelectorAll('.slot').forEach((s) => s.remove());
        const slots = [];
        for (let r = 0; r < rows; r++) {
            for (let c = 0; c < cols; c++) {
                const s = h('div', 'slot');
                s.style.gridArea = `${r + 1} / ${c + 1}`;
                s.dataset.col = c;
                s.dataset.row = r;
                slots.push(s);
            }
        }
        grid.prepend(...slots);

        // Keep saved positions that are still valid; give everyone else the first free cell.
        const taken = new Set();
        const homeless = [];
        for (const a of agents.values()) {
            const p = pos[a.id];
            const key = p && `${p.col},${p.row}`;
            if (p && p.col < cols && p.row < rows && !taken.has(key)) taken.add(key);
            else homeless.push(a);
        }
        for (const a of homeless) {
            outer: for (let r = 0; r < rows; r++) {
                for (let c = 0; c < cols; c++) {
                    if (!taken.has(`${c},${r}`)) { pos[a.id] = { col: c, row: r }; taken.add(`${c},${r}`); break outer; }
                }
            }
        }
        for (const a of agents.values()) {
            a.pane.style.gridColumn = pos[a.id].col + 1;
            a.pane.style.gridRow = pos[a.id].row + 1;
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
            const from = pos[a.id];
            for (const other of agents.values()) {
                if (other !== a && pos[other.id].col === to.col && pos[other.id].row === to.row) {
                    pos[other.id] = { ...from };   // swap with whoever is there
                }
            }
            pos[a.id] = to;
            layout();
        };
        head.addEventListener('pointerup', finish);
        head.addEventListener('pointercancel', finish);
    }

    // =====================================================================
    // Graph view: agents as boxes in a tree (who started whom), arrows for
    // spawn / message / hand-off links, and a list of recent messages.
    // Plain SVG, redrawn whenever agents or links change.
    // =====================================================================
    const NODE_W = 230, NODE_H = 86, GAP_X = 50, GAP_Y = 120, PAD = 30, FEED_MAX = 14;
    const SVG_NS = 'http://www.w3.org/2000/svg';
    const graphSvg = $('graph-svg'), edgesLayer = $('graph-edges'), nodesLayer = $('graph-nodes');
    const flowsLayer = $('graph-flows'), feedEl = $('graph-feed'), graphEmpty = $('graph-empty');

    const edges = new Map(); // 'from->to' -> { from, to, spawn, message, handoff, count, text }
    const feed = [];         // recent message / hand-off / spawn links, oldest first
    const pulses = [];       // live links to animate after the next redraw
    let graphDirty = true;
    let nodePos = new Map(); // agent id -> { x, y } centre

    const svg = (tag, attrs = {}) => {
        const e = document.createElementNS(SVG_NS, tag);
        for (const [k, v] of Object.entries(attrs)) e.setAttribute(k, v);
        return e;
    };

    function graphChanged() {
        graphDirty = true;
        if (mode === 'graph') schedule();
    }

    function edgeFor(from, to) {
        const key = `${from}->${to}`;
        let e = edges.get(key);
        if (!e) {
            e = { from, to, spawn: false, message: false, handoff: false, count: 0, text: '' };
            edges.set(key, e);
        }
        return e;
    }

    function onLink(d, isReplay) {
        const e = edgeFor(d.source_agent, d.target_agent);
        e[d.kind] = true;
        if (d.kind !== 'spawn') e.count++;
        if (d.text) e.text = d.text;
        feed.push({ from: d.source_agent, to: d.target_agent, kind: d.kind, text: d.text || '' });
        if (feed.length > FEED_MAX) feed.shift();
        if (!isReplay) pulses.push({ edge: e, kind: d.kind });
        graphChanged();
    }

    // Tree from parent ids: each agent sits centred above its children; agents
    // without a (known) parent are roots in the top row.
    function layoutGraph() {
        const kids = new Map([...agents.keys()].map((id) => [id, []]));
        const roots = [];
        const createsCycle = (id, parent) => {
            for (let cur = parent, i = 0; cur && i < 50; cur = agents.get(cur)?.parent, i++) if (cur === id) return true;
            return false;
        };
        for (const a of agents.values()) {
            if (a.parent && agents.has(a.parent) && !createsCycle(a.id, a.parent)) kids.get(a.parent).push(a.id);
            else roots.push(a.id);
        }
        const pos = new Map();
        let leaves = 0, depthMax = 0;
        const place = (id, depth) => {
            depthMax = Math.max(depthMax, depth);
            const children = kids.get(id);
            let slot;
            if (!children.length) slot = leaves++;
            else {
                const xs = children.map((c) => place(c, depth + 1));
                slot = (xs[0] + xs[xs.length - 1]) / 2;
            }
            pos.set(id, { x: PAD + NODE_W / 2 + slot * (NODE_W + GAP_X), y: PAD + NODE_H / 2 + depth * (NODE_H + GAP_Y) });
            return slot;
        };
        roots.forEach((r) => place(r, 0));
        return {
            pos,
            width: PAD * 2 + Math.max(1, leaves) * (NODE_W + GAP_X) - GAP_X,
            height: PAD * 2 + (depthMax + 1) * (NODE_H + GAP_Y) - GAP_Y,
        };
    }

    // Point where the line from a box's centre towards `t` leaves the box.
    function boxEdge(n, t) {
        const dx = t.x - n.x, dy = t.y - n.y;
        if (!dx && !dy) return { x: n.x, y: n.y };
        const s = Math.min((NODE_W / 2 + 6) / Math.abs(dx || 1e-9), (NODE_H / 2 + 6) / Math.abs(dy || 1e-9));
        return { x: n.x + dx * s, y: n.y + dy * s };
    }

    // Spawn arrows are straight; messages curve, so A->B and B->A don't overlap.
    function edgeGeom(e, curved) {
        const a = nodePos.get(e.from), b = nodePos.get(e.to);
        if (!a || !b) return null;
        const dx = b.x - a.x, dy = b.y - a.y, len = Math.hypot(dx, dy) || 1;
        const off = curved ? Math.min(70, len * 0.3) : 0;
        const c = { x: (a.x + b.x) / 2 - (dy / len) * off, y: (a.y + b.y) / 2 + (dx / len) * off };
        const p0 = boxEdge(a, c), p1 = boxEdge(b, c);
        return { p0, c, p1, d: `M${p0.x},${p0.y} Q${c.x},${c.y} ${p1.x},${p1.y}` };
    }

    function drawEdge(e, kind) {
        const g = edgeGeom(e, kind !== 'spawn');
        if (!g) return;
        const path = svg('path', { d: g.d, class: `edge edge--${kind}`, 'marker-end': `url(#arrow-${kind})` });
        if (e.text) path.append(Object.assign(svg('title'), { textContent: e.text }));
        edgesLayer.append(path);
        if (kind !== 'spawn' && e.count > 1) {
            // label at the middle of the curve
            const x = 0.25 * g.p0.x + 0.5 * g.c.x + 0.25 * g.p1.x, y = 0.25 * g.p0.y + 0.5 * g.c.y + 0.25 * g.p1.y;
            edgesLayer.append(svg('circle', { cx: x, cy: y, r: 15, class: 'edge__badge' }));
            edgesLayer.append(Object.assign(svg('text', { x, y: y + 5, class: 'edge__count' }), { textContent: `${e.count}` }));
        }
    }

    const clip = (s, n) => (s.length > n ? s.slice(0, n - 1) + '…' : s);

    function drawNode(a) {
        const p = nodePos.get(a.id);
        const g = svg('g', {
            class: `node node--${a.status}${a.role === 'orchestrator' ? ' node--orch' : ''}${hiddenAgents.has(a.id) ? ' is-hidden' : ''}`,
            transform: `translate(${p.x - NODE_W / 2},${p.y - NODE_H / 2})`,
            tabindex: 0,
        });
        g.dataset.agent = a.id;
        g.style.setProperty('--agent', a.color);
        g.append(svg('rect', { width: NODE_W, height: NODE_H, rx: 16, class: 'node__box' }));
        g.append(Object.assign(svg('text', { x: 18, y: 32, class: 'node__name' }), { textContent: clip(a.name, 18) }));
        const sub = [a.role === 'orchestrator' ? 'orchestrator' : null, a.model ? a.model.split('/').pop() : null].filter(Boolean).join(' · ');
        g.append(Object.assign(svg('text', { x: 18, y: 55, class: 'node__sub' }), { textContent: clip(sub, 28) }));
        g.append(Object.assign(svg('text', { x: 18, y: 75, class: 'node__status' }), { textContent: STATUS_LABEL[a.status] || a.status }));
        g.append(svg('circle', { cx: NODE_W - 22, cy: 24, r: 8, class: 'node__dot' }));
        g.append(Object.assign(svg('title'), { textContent: `${a.name} — click to see only this agent in Stream` }));
        nodesLayer.append(g);
    }

    function renderGraph() {
        graphDirty = false;
        const { pos, width, height } = layoutGraph();
        nodePos = pos;
        graphSvg.setAttribute('viewBox', `0 0 ${width} ${height}`);
        graphEmpty.hidden = agents.size > 0;

        edgesLayer.replaceChildren();
        nodesLayer.replaceChildren();
        for (const e of edges.values()) {
            if (e.spawn) drawEdge(e, 'spawn');
            if (e.handoff) drawEdge(e, 'handoff');
            else if (e.message) drawEdge(e, 'message');
        }
        for (const a of agents.values()) drawNode(a);

        feedEl.replaceChildren(...feed.slice().reverse().map((f) => {
            const li = h('li', 'feed__item feed__item--' + f.kind);
            const head = h('div', 'link__head');
            const from = h('span', 'link__agent', nameOf(f.from));
            from.style.setProperty('--c', colorOf(f.from));
            const to = h('span', 'link__agent', nameOf(f.to));
            to.style.setProperty('--c', colorOf(f.to));
            head.append(from, h('span', 'link__verb', LINK_LABEL[f.kind] || f.kind), to);
            li.append(head);
            if (f.text) li.append(h('div', 'feed__text', f.text));
            return li;
        }));
        if (!feed.length) feedEl.append(h('li', 'feed__none', 'No messages yet'));
    }

    // A dot travels along the arrow when a live link happens.
    function runPulse({ edge, kind }) {
        const g = edgeGeom(edge, kind !== 'spawn');
        if (!g || matchMedia('(prefers-reduced-motion: reduce)').matches) return;
        const dot = svg('circle', { r: 10, class: `flow flow--${kind}` });
        const anim = svg('animateMotion', { dur: '1.2s', path: g.d, begin: 'indefinite', fill: 'freeze' });
        dot.append(anim);
        flowsLayer.append(dot);
        anim.beginElement();
        setTimeout(() => dot.remove(), 1400);
    }

    // Clicking an agent shows only that agent in the Stream view.
    nodesLayer.addEventListener('click', (ev) => {
        const node = ev.target.closest('.node');
        if (!node) return;
        hiddenAgents.clear();
        for (const id of agents.keys()) if (id !== node.dataset.agent) hiddenAgents.add(id);
        refilter();
        setMode('stream');
        setFollow(true);
    });

    // =====================================================================
    // Mode, grid size, scale
    // =====================================================================
    function setMode(m) {
        mode = m;
        document.body.dataset.mode = m;
        for (const [k, b] of Object.entries(modeBtns)) b.setAttribute('aria-pressed', String(k === m));
        store.set('mode', m);
        jumpBtn.hidden = follow || m !== 'stream';
        if (m === 'windows') {
            layout();
            for (const a of agents.values()) a.body.scrollTop = a.body.scrollHeight;
        } else if (m === 'graph') {
            graphChanged();
        } else if (follow) {
            scrollToEnd();
        }
        highlight();
    }

    modeBtns.stream.addEventListener('click', () => setMode('stream'));
    modeBtns.windows.addEventListener('click', () => setMode('windows'));
    modeBtns.graph.addEventListener('click', () => setMode('graph'));
    if (!modeBtns[mode]) mode = 'stream';

    gridSel.value = preset.join('x');
    if (gridSel.value !== preset.join('x')) { preset = [3, 2]; gridSel.value = '3x2'; }
    gridSel.addEventListener('change', () => {
        preset = gridSel.value.split('x').map(Number);
        store.set('grid', preset);
        layout();
    });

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

    // =====================================================================
    // Connection
    // =====================================================================
    function setConn(state, text) { statusEl.dataset.state = state; statusTx.textContent = text; }

    function connect() {
        const proto = location.protocol === 'https:' ? 'wss' : 'ws';
        const ws = new WebSocket(`${proto}://${location.host}/ws`);
        let gotHello = false;

        ws.onmessage = (e) => {
            let ev;
            try { ev = JSON.parse(e.data); } catch { return; }
            if (ev.type === 'hello') { gotHello = true; setConn('connected', 'Connected'); }
            try { onEvent(ev); } catch (err) { console.error('bad event', ev, err); }
        };
        ws.onclose = () => {
            setConn('disconnected', gotHello ? 'Disconnected, retrying…' : 'Backend unreachable, retrying…');
            setTimeout(connect, 1500);
        };
    }

    refilter();
    layout();
    setMode(mode);
    setFollow(true);
    connect();
})();
