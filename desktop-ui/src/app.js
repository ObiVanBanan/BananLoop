import React from "react";
import * as ReactDOM from "react-dom/client";
import "./style.css";
const h = React.createElement;
const paths = { panel: '<rect x="3" y="4" width="18" height="16" rx="2"/><path d="M9 4v16"/>', search: '<circle cx="10" cy="10" r="6"/><path d="m15 15 5 5"/>', plus: '<path d="M12 5v14M5 12h14"/>', close: '<path d="m6 6 12 12M18 6 6 18"/>', chev: '<path d="m9 6 6 6-6 6"/>', down: '<path d="m6 9 6 6 6-6"/>', folder: '<path d="M3 7h7l2 2h9v11H3z"/>', branch: '<circle cx="6" cy="5" r="2"/><circle cx="6" cy="19" r="2"/><circle cx="18" cy="6" r="2"/><path d="M6 7v10M18 8v1a7 7 0 0 1-7 7H6"/>', graph: '<circle cx="12" cy="4" r="2.5"/><circle cx="5" cy="19" r="2.5"/><circle cx="19" cy="19" r="2.5"/><path d="m11 7-5 9m7-9 5 9M8 19h8"/>', terminal: '<rect x="3" y="4" width="18" height="16" rx="2"/><path d="m7 9 4 3-4 3m7 0h3"/>', chat: '<path d="M20 11a8 8 0 0 1-8 8H5l1-4a8 8 0 1 1 14-4Z"/>', settings: '<circle cx="12" cy="12" r="3"/><path d="M12 2v3m0 14v3M2 12h3m14 0h3M5 5l2 2m10 10 2 2m0-14-2 2M7 17l-2 2"/>', more: '<circle cx="5" cy="12" r="1"/><circle cx="12" cy="12" r="1"/><circle cx="19" cy="12" r="1"/>', copy: '<rect x="8" y="8" width="12" height="12" rx="2"/><path d="M16 8V4H4v12h4"/>', send: '<path d="M12 20V4m-6 6 6-6 6 6"/>', stop: '<rect x="6" y="6" width="12" height="12" rx="1"/>', check: '<path d="m5 12 4 4L19 6"/>', clock: '<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/>', file: '<path d="M5 3h10l4 4v14H5zM14 3v6h5M8 13h8m-8 4h6"/>', fit: '<path d="M9 3H3v6m12-6h6v6M3 15v6h6m12-6v6h-6"/>', minus: '<path d="M5 12h14"/>', list: '<path d="M8 6h13M8 12h13M8 18h13M3 6h1m-1 6h1m-1 6h1"/>', shield: '<path d="M12 3 4 6v6c0 5 8 9 8 9s8-4 8-9V6z"/>', back: '<path d="M19 12H5m7-7-7 7 7 7"/>', refresh: '<path d="M20 9a8 8 0 1 0 0 6M20 3v6h-6"/>', sun: '<circle cx="12" cy="12" r="4"/><path d="M12 2v2m0 16v2M2 12h2m16 0h2M5 5l2 2m10 10 2 2m0-14-2 2M7 17l-2 2"/>' };
function I({ name }) { return React.createElement("svg", { viewBox: "0 0 24 24", className: "ico", "aria-hidden": "true", dangerouslySetInnerHTML: { __html: paths[name] || paths.more } }); }
function Btn({ icon, title, onClick, active = false, children, cls = '', ...props }) { return React.createElement("button", { className: `${cls} ${active ? 'active' : ''} ${!children ? 'icon' : ''}`, title: title, "aria-label": title, onClick: onClick, ...props },
    React.createElement(I, { name: icon }),
    children); }
function copyText(t) { if (navigator.clipboard)
    navigator.clipboard.writeText(t).catch(() => fallback());
else
    fallback(); function fallback() { const a = document.createElement('textarea'); a.value = t; document.body.appendChild(a); a.select(); document.execCommand('copy'); a.remove(); } }
const endpoint = '/api';
class ApiError extends Error {
    constructor(status, code, data) { super(`${status}: ${code}`); this.status = status; this.code = code; this.data = data; }
}
const requestId = () => `ui-${crypto.randomUUID()}`;
async function api(path, token, body, signal, idem) {
    const r = await fetch(endpoint + path, { method: body === undefined ? 'GET' : 'POST', headers: { ...(token ? { Authorization: `Bearer ${token}` } : {}), ...(body === undefined ? {} : { 'Content-Type': 'application/json', 'X-BananLoop-CSRF': '1' }), ...(idem ? { 'Idempotency-Key': idem } : {}) }, body: body === undefined ? undefined : JSON.stringify(body), cache: 'no-store', signal });
    const data = await r.json().catch(() => null);
    if (!r.ok)
        throw new ApiError(r.status, typeof data?.error === 'string' ? data.error : 'api_error', data);
    if (!data || typeof data !== 'object')
        throw new Error('Некорректный ответ API');
    return data;
}
const route = (id) => '/v1/campaigns/' + encodeURIComponent(id);
const errorText = (e) => e instanceof ApiError ? { 401: 'Нужен токен локального API', 503: 'Сервис недоступен', 404: 'Ресурс или Studio недоступен', 409: 'Конфликт или устаревшее состояние', 410: 'История событий больше недоступна' }[e.status] || e.message : 'Связь с локальным API потеряна или ответ некорректен';
const timeText = (s) => { const d = new Date(s); return isNaN(+d) ? String(s ?? '—') : d.toLocaleString('ru-RU'); };
const dot = (status) => status === 'RUNNING' ? 'running' : status === 'GOAL_MET' || status === 'COMPLETED' ? 'completed' : status === 'STOPPED' || status === 'FAILED' ? 'stopped' : '';
const graphColors = { COMPLETED: '#8fb7a5', VERIFIED: '#8fb7a5', FAILED: '#d68989', CANCELLED: '#b8956a', READY: '#a9b5d4', PENDING: '#858597', PAUSED: '#b8956a', UNKNOWN: '#858597' };
function projectGraph(view) {
    if (!view || !Array.isArray(view.nodes) || !Array.isArray(view.edges) || !Array.isArray(view.groups))
        return null;
    const ids = new Map();
    let nodes = [], edges = [];
    for (const n of view.nodes) {
        if (typeof n.id !== 'string' || ids.has(n.id))
            continue;
        let key = 'n' + Array.from(new TextEncoder().encode(n.id), x => x.toString(16).padStart(2, '0')).join('');
        ids.set(n.id, key);
        nodes.push({ id: key, sourceId: n.id, label: n.title || n.id, type: String(n.phase || 'UNKNOWN'), status: String(n.status || 'UNKNOWN'), blockers: Array.isArray(n.blockers) ? n.blockers : [], group: false });
    }
    let missing = 0;
    for (const e of view.edges) {
        let a = ids.get(e.source), b = ids.get(e.target);
        if (a && b && typeof e.type === 'string')
            edges.push({ id: 'e' + edges.length, a, b, type: e.type });
        else
            missing++;
    }
    for (const g of view.groups) {
        let owner = ids.get(g.owner);
        if (!owner || !Array.isArray(g.members) || !['AND', 'OR'].includes(g.kind)) {
            missing++;
            continue;
        }
        let key = 'g' + Array.from(new TextEncoder().encode(String(g.id)), x => x.toString(16).padStart(2, '0')).join('');
        nodes.push({ id: key, sourceId: 'group:' + g.id, label: g.kind, type: 'Group', status: 'UNKNOWN', group: true, blockers: [] });
        for (const m of g.members) {
            let a = ids.get(m);
            if (a)
                edges.push({ id: 'e' + edges.length, a, b: key, type: 'GROUP_MEMBER' });
            else
                missing++;
        }
        edges.push({ id: 'e' + edges.length, a: key, b: owner, type: 'REQUIRES' });
    }
    return { nodes, edges, partial: !!view.partial || missing > 0, missing };
}
class Graph extends React.Component {
    constructor(p) {
        super(p);
        this.nodes = [];
        this.edges = [];
        this.data = null;
        this.frame = 0;
        this.heat = 1;
        this.drag = null;
        this.pan = null;
        this.pos = { x: 0, y: 0, k: 1 };
        this.state = { query: '', list: false, selected: null, physics: true, filter: 'All' };
        this.wake = () => { this.heat = 1; if (!this.frame && this.state.physics && !this.state.list && this.nodes.length <= 250 && !matchMedia('(prefers-reduced-motion: reduce)').matches)
            this.frame = requestAnimationFrame(this.tick); };
        this.update = () => { if (!this.content)
            return; this.content.setAttribute('transform', `translate(${this.pos.x} ${this.pos.y}) translate(300 300) scale(${this.pos.k}) translate(-300 -300)`); const m = new Map(this.nodes.map(n => [n.id, n])); for (const n of this.nodes) {
            const g = this.content.querySelector('[data-node="' + n.id + '"]');
            if (g)
                g.setAttribute('transform', `translate(${n.x} ${n.y})`);
        } for (const e of this.edges) {
            const a = m.get(e.a), b = m.get(e.b), l = this.content.querySelector('[data-edge="' + e.id + '"]');
            if (a && b && l) {
                l.setAttribute('x1', a.x);
                l.setAttribute('y1', a.y);
                l.setAttribute('x2', b.x);
                l.setAttribute('y2', b.y);
            }
        } };
        this.tick = () => { this.frame = 0; if (!this.state.physics || this.state.list || this.nodes.length > 250)
            return; let v = 0, t = Math.max(.08, this.heat); const m = new Map(this.nodes.map(n => [n.id, n])); for (let i = 0; i < this.nodes.length; i++) {
            let a = this.nodes[i];
            for (let j = i + 1; j < this.nodes.length; j++) {
                let b = this.nodes[j], dx = b.x - a.x, dy = b.y - a.y, d = Math.max(.1, Math.hypot(dx, dy)), f = Math.min(3, 3600 / (d * d)) * t;
                a.vx -= dx / d * f;
                a.vy -= dy / d * f;
                b.vx += dx / d * f;
                b.vy += dy / d * f;
            }
        } for (const e of this.edges) {
            let a = m.get(e.a), b = m.get(e.b);
            if (!a || !b)
                continue;
            let dx = b.x - a.x, dy = b.y - a.y, d = Math.max(.1, Math.hypot(dx, dy)), f = (d - 110) * .025 * t;
            a.vx += dx / d * f;
            a.vy += dy / d * f;
            b.vx -= dx / d * f;
            b.vy -= dy / d * f;
        } for (const n of this.nodes) {
            if (this.drag?.id === n.id) {
                n.vx = n.vy = 0;
                continue;
            }
            n.vx = (n.vx + (300 - n.x) * .002 * t) * .81;
            n.vy = (n.vy + (300 - n.y) * .002 * t) * .81;
            n.x += Math.max(-12, Math.min(12, n.vx));
            n.y += Math.max(-12, Math.min(12, n.vy));
            v = Math.max(v, Math.hypot(n.vx, n.vy));
        } this.update(); this.heat *= .97; if (this.drag || this.heat > .03 || v > .07)
            this.frame = requestAnimationFrame(this.tick); };
        this.point = (e, el) => new DOMPoint(e.clientX, e.clientY).matrixTransform(el.getScreenCTM().inverse());
        this.down = (e) => { if (e.button !== 0 || !this.content)
            return; const g = e.target.closest('[data-node]'); if (g) {
            let n = this.nodes.find(n => n.id === g.dataset.node), p = this.point(e, this.content);
            if (!n)
                return;
            this.drag = { id: n.id, dx: n.x - p.x, dy: n.y - p.y, sx: e.clientX, sy: e.clientY, moved: false };
            this.wake();
        }
        else {
            let p = this.point(e, this.svg);
            this.pan = { x: p.x, y: p.y, px: this.pos.x, py: this.pos.y };
        } this.svg.setPointerCapture(e.pointerId); };
        this.move = (e) => { if (this.drag) {
            let n = this.nodes.find(n => n.id === this.drag.id);
            if (!n)
                return;
            let p = this.point(e, this.content);
            if (Math.hypot(e.clientX - this.drag.sx, e.clientY - this.drag.sy) > 3)
                this.drag.moved = true;
            if (this.drag.moved) {
                n.x = p.x + this.drag.dx;
                n.y = p.y + this.drag.dy;
                this.update();
                this.wake();
            }
        }
        else if (this.pan) {
            let p = this.point(e, this.svg);
            this.pos.x = this.pan.px + p.x - this.pan.x;
            this.pos.y = this.pan.py + p.y - this.pan.y;
            this.update();
        } };
        this.up = (e) => { if (this.drag && !this.drag.moved && e.type !== 'pointercancel')
            this.setState({ selected: this.drag.id }); this.drag = this.pan = null; this.wake(); };
        this.zoom = (f) => { this.pos.k = Math.max(.12, Math.min(5, this.pos.k * f)); this.update(); };
        this.fit = () => { if (!this.nodes.length)
            return; let xs = this.nodes.map(n => n.x), ys = this.nodes.map(n => n.y), minX = Math.min(...xs), maxX = Math.max(...xs), minY = Math.min(...ys), maxY = Math.max(...ys), k = Math.min(1.7, 480 / Math.max(1, maxX - minX, maxY - minY)); this.pos = { x: (300 - (minX + maxX) / 2) * k, y: (300 - (minY + maxY) / 2) * k, k }; this.update(); };
        this.loadGraph(p.view);
    }
    loadGraph(v) { this.data = projectGraph(v); if (v?.capabilities?.graph === false && this.data)
        this.data.partial = true; const old = new Map(this.nodes.map(n => [n.sourceId, n])); this.nodes = (this.data?.nodes || []).map((n, i) => { const p = old.get(n.sourceId), a = i * 2.39996323, r = 32 * Math.sqrt(i); return { ...n, x: p?.x ?? 300 + r * Math.cos(a), y: p?.y ?? 300 + r * Math.sin(a), vx: 0, vy: 0, r: n.group ? 5 : 7 }; }); this.edges = this.data?.edges || []; }
    componentDidMount() { this.bindSvg(); this.wake(); }
    componentDidUpdate(prev) { if (prev.view !== this.props.view) {
        this.loadGraph(this.props.view);
        this.forceUpdate();
        this.wake();
    } this.bindSvg(); }
    componentWillUnmount() { cancelAnimationFrame(this.frame); }
    bindSvg() { if (this.svg) {
        this.svg.onpointerdown = this.down;
        this.svg.onpointermove = this.move;
        this.svg.onpointerup = this.up;
        this.svg.onpointercancel = this.up;
    } }
    render() { const { query, selected, physics, filter } = this.state, list = this.state.list || this.nodes.length > 250; const data = this.nodes, lookup = new Map(data.map(n => [n.id, n])), found = (n) => (!query || String(n.label).toLowerCase().includes(query.toLowerCase())) && (filter === 'All' || n.type === filter); const n = data.find(n => n.id === selected); return React.createElement("aside", { className: "graph-pane", style: { width: this.props.width } },
        React.createElement("div", { className: "resize-handle", ref: (el) => { if (el)
                el.onpointerdown = (e) => { let x = e.clientX, w = el.parentElement.offsetWidth; el.setPointerCapture(e.pointerId); el.onpointermove = (v) => this.props.onResize(Math.max(290, Math.min(innerWidth * .67, w + x - v.clientX))); el.onpointerup = el.onpointercancel = () => { el.onpointermove = null; }; }; } }),
        React.createElement("header", { className: "graph-header" },
            React.createElement(I, { name: "graph" }),
            React.createElement("b", null, "Research Map"),
            React.createElement("span", { className: "grow" }),
            React.createElement(Btn, { icon: "list", title: "\u0413\u0440\u0430\u0444 / \u0441\u043F\u0438\u0441\u043E\u043A", active: list, onClick: () => this.setState({ list: !list }, () => { this.update(); this.wake(); }) }),
            React.createElement(Btn, { icon: "close", title: "\u0417\u0430\u043A\u0440\u044B\u0442\u044C \u0433\u0440\u0430\u0444", onClick: this.props.onClose })),
        React.createElement("div", { className: "graph-tools" },
            React.createElement("div", { className: "searchfield" },
                React.createElement(I, { name: "search" }),
                React.createElement("input", { placeholder: "\u041F\u043E\u0438\u0441\u043A \u0443\u0437\u043B\u043E\u0432\u2026", value: query, onChange: (e) => this.setState({ query: e.target.value }) })),
            React.createElement(Btn, { icon: "fit", title: "\u0412\u043F\u0438\u0441\u0430\u0442\u044C \u0433\u0440\u0430\u0444", onClick: this.fit }),
            React.createElement(Btn, { icon: "minus", title: "\u0423\u043C\u0435\u043D\u044C\u0448\u0438\u0442\u044C", onClick: () => this.zoom(.8) }),
            React.createElement(Btn, { icon: "plus", title: "\u0423\u0432\u0435\u043B\u0438\u0447\u0438\u0442\u044C", onClick: () => this.zoom(1.25) })),
        React.createElement("div", { className: "graph-tools secondary" },
            React.createElement("select", { "aria-label": "\u0422\u0438\u043F \u0443\u0437\u043B\u0430", value: filter, onChange: (e) => this.setState({ filter: e.target.value }) }, ['All', ...new Set(data.map(n => n.type))].map(x => React.createElement("option", { key: String(x) }, String(x)))),
            React.createElement("label", null,
                React.createElement("input", { type: "checkbox", checked: physics, onChange: (e) => this.setState({ physics: e.target.checked }, this.wake) }),
                " \u0424\u0438\u0437\u0438\u043A\u0430"),
            React.createElement("span", { className: "grow" }),
            React.createElement("span", null,
                data.length,
                " \u0443\u0437\u043B\u043E\u0432")),
        (this.props.error || this.data?.partial) && React.createElement("div", { className: "graph-warning" }, this.props.error ? 'Граф: последнее доступное состояние / ' + this.props.error : 'Данные графа неполные'),
        !this.data ? React.createElement("div", { className: "empty" }, this.props.loading ? 'Получаем граф…' : 'Граф недоступен или ещё не создан.') : !data.length ? React.createElement("div", { className: "empty" }, "API \u0432\u0435\u0440\u043D\u0443\u043B \u043F\u0443\u0441\u0442\u043E\u0439 \u0433\u0440\u0430\u0444.") : list ? React.createElement("div", { className: "node-list" }, data.filter(found).map(n => React.createElement("button", { key: n.id, onClick: () => this.setState({ selected: n.id }) },
            React.createElement("i", { style: { background: graphColors[n.status] || graphColors.UNKNOWN } }),
            n.label,
            React.createElement("span", { className: "grow" }),
            n.status))) : React.createElement("div", { className: "graph-area" },
            React.createElement("svg", { ref: (x) => this.svg = x, viewBox: "0 0 600 600", onWheel: (e) => this.zoom(e.deltaY < 0 ? 1.12 : .89) },
                React.createElement("g", { ref: (x) => this.content = x, transform: `translate(${this.pos.x} ${this.pos.y}) translate(300 300) scale(${this.pos.k}) translate(-300 -300)` },
                    this.edges.map(e => { const a = lookup.get(e.a), b = lookup.get(e.b); return a && b ? React.createElement("line", { key: e.id, "data-edge": e.id, x1: a.x, y1: a.y, x2: b.x, y2: b.y, opacity: found(a) && found(b) ? .7 : .12 },
                        React.createElement("title", null, e.type)) : null; }),
                    data.map(n => React.createElement("g", { key: n.id, "data-node": n.id, tabIndex: 0, role: "button", "aria-label": `${n.label}, ${n.status}`, onKeyDown: (e) => { if (e.key === 'Enter' || e.key === ' ') {
                            e.preventDefault();
                            this.setState({ selected: n.id });
                        } }, transform: `translate(${n.x} ${n.y})`, opacity: found(n) ? 1 : .12 },
                        React.createElement("circle", { r: Math.max(n.r + 5, 10), fill: "transparent" }),
                        React.createElement("circle", { r: n.r, fill: graphColors[n.status] || graphColors.UNKNOWN, stroke: selected === n.id ? '#fff' : 'none', strokeWidth: "2" }),
                        React.createElement("text", { y: n.r + 15 }, String(n.label).slice(0, 40))))))),
        n && React.createElement("div", { className: "node-detail" },
            React.createElement("b", null, n.label),
            React.createElement(Btn, { icon: "close", title: "\u0417\u0430\u043A\u0440\u044B\u0442\u044C \u0443\u0437\u0435\u043B", onClick: () => this.setState({ selected: null }) }),
            React.createElement("p", null,
                n.type,
                " \u00B7 ",
                n.status),
            React.createElement("p", null, n.sourceId),
            n.blockers.length > 0 && React.createElement("p", null,
                "Blockers: ",
                n.blockers.join(', ')),
            React.createElement("p", null,
                "\u0421\u0432\u044F\u0437\u0438: ",
                this.edges.filter(e => e.a === n.id || e.b === n.id).map(e => `${e.type}: ${lookup.get(e.a === n.id ? e.b : e.a)?.label}`).join('; ') || '—')),
        React.createElement("footer", { className: "graph-foot" }, "\u041F\u043E\u0437\u0438\u0446\u0438\u0438 \u0443\u0437\u043B\u043E\u0432 \u043B\u043E\u043A\u0430\u043B\u044C\u043D\u044B\u0435 \u00B7 \u0434\u0430\u043D\u043D\u044B\u0435 \u0433\u0440\u0430\u0444\u0430 \u0442\u043E\u043B\u044C\u043A\u043E \u0438\u0437 API")); }
}
function EventLine({ event }) { return React.createElement("details", { className: "tool event-row" },
    React.createElement("summary", null,
        React.createElement(I, { name: "clock" }),
        React.createElement("span", null, event.type),
        React.createElement("span", { className: "tool-meta" },
            "#",
            event.seq,
            " \u00B7 ",
            timeText(event.created_at)),
        React.createElement(I, { name: "chev" })),
    React.createElement("pre", null, JSON.stringify(event.payload ?? {}, null, 2))); }
function Message({ turn, notify, onRetry }) { return React.createElement("article", { className: "turn" },
    React.createElement("div", { className: "user-line" },
        React.createElement("div", { className: "bubble" }, turn.prompt),
        React.createElement(Btn, { icon: "copy", title: "\u041A\u043E\u043F\u0438\u0440\u043E\u0432\u0430\u0442\u044C \u0441\u043E\u043E\u0431\u0449\u0435\u043D\u0438\u0435", cls: "user-copy", onClick: () => { copyText(turn.prompt); notify('Скопировано'); } })),
    React.createElement("div", { className: "agent-turn" }, turn.pending ? React.createElement("div", { className: "busy", role: "status" },
        React.createElement("span", { className: "spin" }),
        " \u041E\u0436\u0438\u0434\u0430\u0435\u043C \u043E\u0442\u0432\u0435\u0442 Codex\u2026") : turn.error ? React.createElement("div", { className: "error-box", role: "alert" },
        turn.error,
        React.createElement("button", { className: "outline", disabled: !onRetry, onClick: onRetry }, "\u041F\u043E\u0432\u0442\u043E\u0440\u0438\u0442\u044C \u0441\u043E\u043E\u0431\u0449\u0435\u043D\u0438\u0435")) : React.createElement("div", { className: "fragment" },
        React.createElement("details", { className: "work" },
            React.createElement("summary", null,
                "\u041E\u0442\u0432\u0435\u0442 \u043F\u043E\u043B\u0443\u0447\u0435\u043D \u0437\u0430 ",
                turn.seconds ?? '—',
                " \u0441 ",
                React.createElement(I, { name: "chev" })),
            React.createElement("p", { className: "subtle" },
                turn.modelCalled === true ? 'API подтвердил вызов Codex.' : 'API не подтвердил вызов модели.',
                " \u041F\u043E\u0442\u043E\u043A \u043A\u043E\u043C\u0430\u043D\u0434 \u043F\u043B\u0430\u043D\u0438\u0440\u043E\u0432\u0449\u0438\u043A\u0430 \u043D\u0435\u0434\u043E\u0441\u0442\u0443\u043F\u0435\u043D.")),
        React.createElement("div", { className: "answer" }, turn.answer),
        React.createElement("div", { className: "message-actions" },
            React.createElement(Btn, { icon: "copy", title: "\u041A\u043E\u043F\u0438\u0440\u043E\u0432\u0430\u0442\u044C \u043E\u0442\u0432\u0435\u0442", onClick: () => { copyText(turn.answer); notify('Скопировано'); } }))))); }
const newThread = () => ({ id: 'draft-' + requestId(), name: 'Новая кампания', turns: [], draft: null, mode: 'full_auto', requestId: null, launch: null, launchUnknown: false });
function loadSaved() { try {
    const d = JSON.parse(localStorage.getItem('bl-connected-v1') || 'null');
    if (Array.isArray(d?.threads))
        return { threads: d.threads.map((t) => ({ ...t, turns: t.turns.map((x) => x.pending ? { ...x, pending: false, error: 'Ответ неизвестен: окно было закрыто.' } : x) })), stopReceipts: Object.fromEntries(Object.entries(d.stopReceipts || {}).map(([k, v]) => [k, v?.status === 'SENDING' ? { ...v, status: 'UNKNOWN' } : v])) };
}
catch { } return { threads: [], stopReceipts: {} }; }
class App extends React.Component {
    constructor() {
        super(...arguments);
        this.saved = loadSaved();
        this.state = { threads: this.saved.threads, registry: [], active: null, tabs: [], sidebar: innerWidth > 700, graph: false, graphWidth: Math.min(490, innerWidth * .45), mode: 'home', input: '', menu: null, modal: null, query: '', theme: 'slate', font: 14, toast: '', token: '', tokenInput: '', info: null, provider: null, registryError: null, view: null, snapshot: null, events: [], cursor: 0, eventError: null, eventGap: false, viewError: null, snapshotError: null, updated: null, launchError: null, stopReceipt: null, stopReceipts: this.saved.stopReceipts, busy: false, commandBusy: false };
        this.mounted = false;
        this.generation = 0;
        this.polling = false;
        this.eventCursor = 0;
        this.eventList = [];
        this.pollTarget = '';
        this.lastProviderCheck = 0;
        this.key = (e) => { if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'k') {
            e.preventDefault();
            this.setState({ modal: 'search', query: '' });
        } if (e.key === 'Escape') {
            if (this.state.modal)
                this.setState({ modal: null });
            else if (this.state.menu)
                this.setState({ menu: null });
            else if (this.state.graph)
                this.setState({ graph: false });
        } };
        this.current = () => this.state.threads.find((t) => t.id === this.state.active);
        this.campaignId = () => { const t = this.current(); return t?.launch?.campaign_id || (!t ? this.state.active : null); };
        this.all = () => { const ids = new Set(this.state.threads.map((t) => t.launch?.campaign_id).filter(Boolean)); return [...this.state.threads.map((t) => ({ id: t.id, name: t.name, status: this.state.registry.find((c) => c.campaign_id === t.launch?.campaign_id)?.status || t.launch?.phase || (t.launchUnknown ? 'UNKNOWN' : 'DRAFT'), turns: t.turns.length })), ...this.state.registry.filter((c) => !ids.has(c.campaign_id)).map((c) => ({ id: c.campaign_id, name: c.campaign_id, status: c.status, turns: null }))]; };
        this.change = (id, fn, cb) => this.setState((s) => ({ threads: s.threads.map((t) => t.id === id ? fn(t) : t) }), cb);
        this.resetObservation = () => { this.generation++; this.pollAbort?.abort(); this.polling = false; this.eventCursor = 0; this.eventList = []; this.pollTarget = ''; return { view: null, snapshot: null, events: [], eventError: null, eventGap: false, viewError: null, snapshotError: null, updated: null, stopReceipt: null }; };
        this.open = (id) => { const reset = id !== this.state.active ? this.resetObservation() : {}; this.setState((s) => ({ ...reset, active: id, tabs: s.tabs.includes(id) ? s.tabs : [...s.tabs, id], mode: 'chat', modal: null, menu: null, input: '', sidebar: innerWidth <= 700 ? false : s.sidebar }), () => { this.refresh(); this.scroll(); }); };
        this.closeTab = (id) => { let tabs = this.state.tabs.filter((t) => t !== id); if (id !== this.state.active) {
            this.setState({ tabs });
            return;
        } const target = tabs[tabs.length - 1] || null; this.setState({ ...this.resetObservation(), tabs, active: target, mode: target ? 'chat' : 'home', input: '' }, () => this.refresh()); };
        this.create = () => { const t = newThread(); this.setState((s) => ({ threads: [t, ...s.threads] }), () => { this.open(t.id); this.composer?.focus(); }); };
        this.notify = (s) => { clearTimeout(this.toastTimer); this.setState({ toast: s }); this.toastTimer = setTimeout(() => this.setState({ toast: '' }), 2000); };
        this.scroll = () => { if (this.feed)
            this.feed.scrollTop = this.feed.scrollHeight; };
        this.saveToken = () => { const reset = this.resetObservation(); this.lastProviderCheck = 0; this.setState({ ...reset, token: this.state.tokenInput, tokenInput: '', registry: [], info: null, provider: null, registryError: null }, () => this.refresh()); };
        this.refresh = async () => {
            if (!this.mounted || this.polling)
                return;
            this.polling = true;
            const g = this.generation, token = this.state.token, ctl = new AbortController();
            this.pollAbort = ctl;
            const alive = () => this.mounted && g === this.generation && !ctl.signal.aborted;
            const get = (p) => api(p, token, undefined, ctl.signal);
            const update = (s) => { if (alive())
                this.setState(s); };
            try {
                const indexPromise = (async () => { let registry = [], cursor = null; for (let i = 0; i < 100; i++) {
                    const d = await get('/v1/campaigns?limit=100' + (cursor ? '&cursor=' + encodeURIComponent(cursor) : ''));
                    if (!Array.isArray(d.campaigns))
                        throw Error('invalid list');
                    registry.push(...d.campaigns);
                    if (!d.next_cursor) {
                        update({ registry, registryError: null });
                        return;
                    }
                    if (cursor === d.next_cursor)
                        throw Error('repeated cursor');
                    cursor = d.next_cursor;
                } update({ registry, registryError: 'Список кампаний неполный' }); })().catch(e => update({ registryError: errorText(e) }));
                const infoPromise = get('/v1/studio/info').then(d => update({ info: d })).catch(() => update({ info: null }));
                const providerPromise = Date.now() - this.lastProviderCheck > 30000 ? (this.lastProviderCheck = Date.now(), get('/v1/providers/codex/status').then(d => update({ provider: d })).catch(() => update({ provider: null }))) : Promise.resolve();
                const pending = this.state.threads.filter((t) => t.requestId && (t.launchUnknown || ['PREPARING', 'BOOTSTRAPPING_OR_RUNNING'].includes(t.launch?.phase)));
                await Promise.all(pending.map(async (t) => { try {
                    const d = await get('/v1/studio/launch/status?request_id=' + encodeURIComponent(t.requestId));
                    if (alive() && d.request_id === t.requestId)
                        this.change(t.id, (x) => ({ ...x, launch: d, launchUnknown: false, launchError: null }));
                }
                catch { /* do not retry mutations or invent launch status */ } }));
                const id = this.campaignId();
                if (id && alive()) {
                    if (id !== this.pollTarget) {
                        this.eventCursor = 0;
                        this.eventList = [];
                        this.pollTarget = id;
                        update({ events: [], view: null, snapshot: null, eventError: null, eventGap: false, viewError: null, snapshotError: null, updated: null });
                    }
                    const valid = (d) => { if (d.campaign_id !== id)
                        throw Error('wrong campaign'); return d; };
                    await Promise.all([
                        get(route(id) + '/snapshot').then(d => { valid(d); update({ snapshot: d, snapshotError: null, updated: Date.now() }); }).catch(e => update({ snapshotError: errorText(e) })),
                        get(route(id) + '/view').then(d => { valid(d); if (!projectGraph(d))
                            throw Error('invalid graph'); if (alive())
                            this.setState((s) => ({ view: s.view?.revision === d.revision && JSON.stringify(s.view) === JSON.stringify(d) ? s.view : d, viewError: null })); }).catch(e => update({ viewError: errorText(e) })),
                        (async () => { try {
                            for (let page = 0; page < 10 && alive(); page++) {
                                let d = await get(route(id) + `/events?after=${this.eventCursor}&limit=100`);
                                if (!alive())
                                    return;
                                if (!Array.isArray(d.events) || !Number.isSafeInteger(d.cursor) || d.cursor < this.eventCursor)
                                    throw Error('invalid cursor');
                                for (const e of d.events) {
                                    if (!Number.isSafeInteger(e.seq) || e.seq <= this.eventCursor || typeof e.type !== 'string')
                                        continue;
                                    if (!this.eventList.some(x => x.seq === e.seq))
                                        this.eventList.push(e);
                                }
                                this.eventList.sort((a, b) => a.seq - b.seq);
                                this.eventCursor = d.cursor;
                                update({ events: [...this.eventList], eventError: null });
                                if (!d.has_more)
                                    break;
                            }
                        }
                        catch (e) {
                            if (!alive())
                                return;
                            if (e instanceof ApiError && [409, 410].includes(e.status)) {
                                const next = e.status === 410 ? e.data?.cursor_floor : e.data?.current_cursor;
                                this.eventCursor = Number.isSafeInteger(next) && next >= 0 ? next : 0;
                                this.eventList = [];
                                update({ events: [], eventError: 'Часть истории событий недоступна; курсор восстановлен по API.', eventGap: true });
                            }
                            else
                                update({ eventError: errorText(e) });
                        } })()
                    ]);
                }
                await Promise.all([indexPromise, infoPromise, providerPromise]);
            }
            finally {
                if (g === this.generation)
                    this.polling = false;
            }
        };
        this.send = async (retryId) => { const t = this.current(), prompt = (retryId ? t?.turns.find((x) => x.id === retryId)?.prompt : this.state.input)?.trim(); if (!t || !prompt || t.launch || t.launchUnknown || this.state.busy || !this.state.info?.enabled)
            return; const id = t.id, turnId = retryId || requestId(), history = []; for (const x of t.turns) {
            if (x.id === retryId)
                break;
            if (!x.pending && !x.error && typeof x.answer === 'string') {
                history.push({ role: 'user', content: x.prompt }, { role: 'assistant', content: x.answer });
            }
        } const start = performance.now(), origin = this.composer?.getBoundingClientRect(); const item = { id: turnId, prompt, pending: true, error: null }; this.change(id, (x) => ({ ...x, name: x.turns.length ? x.name : prompt.slice(0, 60), draft: null, turns: retryId ? x.turns.map((a) => a.id === retryId ? item : a) : [...x.turns, item] }), () => { this.scroll(); if (origin && !retryId && !matchMedia('(prefers-reduced-motion: reduce)').matches) {
            const b = this.feed?.querySelector('.turn:last-child .bubble');
            if (b) {
                const r = b.getBoundingClientRect();
                b.animate([{ transform: `translate(${origin.left - r.left}px,${origin.top - r.top}px) scale(.96)`, opacity: .45 }, { transform: 'none', opacity: 1 }], { duration: 240, easing: 'cubic-bezier(.15,.7,.2,1)' });
            }
        } }); this.setState({ busy: true, input: '' }); try {
            const d = await api('/v1/studio/discuss', this.state.token, { message: prompt, history: history.slice(-16) });
            if (typeof d.reply !== 'string')
                throw Error('invalid reply');
            this.change(id, (x) => ({ ...x, draft: d.draft ?? null, turns: x.turns.map((a) => a.id === turnId ? { ...a, pending: false, answer: d.reply, modelCalled: d.model_called, seconds: Math.round((performance.now() - start) / 1000) } : a) }));
        }
        catch (e) {
            this.change(id, (x) => ({ ...x, turns: x.turns.map((a) => a.id === turnId ? { ...a, pending: false, error: errorText(e) } : a) }));
        }
        finally {
            this.setState({ busy: false }, () => { if (this.state.active === id)
                this.scroll(); });
        } };
        this.launch = async (confirm = false) => { const t = this.current(); if (!t || !t.draft || this.state.commandBusy || (!confirm && (t.launch || t.launchUnknown)) || (confirm && t.launch?.phase !== 'AWAITING_CONFIRMATION'))
            return; const id = t.id, rid = t.requestId || requestId(), body = confirm ? { request_id: rid } : { goal: t.draft.goal, budgets: t.draft.budgets, mode: t.mode, request_id: rid }; this.change(id, (x) => ({ ...x, requestId: rid, launchUnknown: true, launchError: null })); this.setState({ modal: null, commandBusy: true, launchError: null }); try {
            const d = await api('/v1/studio/launch' + (confirm ? '/confirm' : ''), this.state.token, body);
            if (d.request_id !== rid)
                throw Error('wrong receipt');
            this.change(id, (x) => ({ ...x, launch: d, launchUnknown: false, launchError: null }), () => this.refresh());
        }
        catch (e) {
            this.change(id, (x) => ({ ...x, launchError: errorText(e) })); /* uncertain POST outcome: reconcile by request_id, never auto-relaunch */
        }
        finally {
            this.setState({ commandBusy: false });
        } };
        this.stop = async () => { const id = this.campaignId(); if (!id || this.state.commandBusy || this.state.stopReceipts[id] || this.state.snapshotError || this.state.snapshot?.campaign_id !== id || this.state.snapshot?.stale || this.state.snapshot?.status !== 'RUNNING' || !this.state.updated || Date.now() - this.state.updated > 15000)
            return; const rid = requestId(); this.setState((s) => ({ modal: null, commandBusy: true, stopReceipts: { ...s.stopReceipts, [id]: { request_id: rid, status: 'SENDING' } } })); try {
            const d = await api(route(id) + '/commands/stop', this.state.token, { request_id: rid }, undefined, rid);
            if (d.request_id !== rid || d.campaign_id && d.campaign_id !== id)
                throw Error('wrong receipt');
            this.setState((s) => ({ stopReceipts: { ...s.stopReceipts, [id]: { ...d, request_id: rid } } }));
        }
        catch (e) {
            this.setState((s) => ({ stopReceipts: { ...s.stopReceipts, [id]: { request_id: rid, status: 'UNKNOWN', error: errorText(e) } } }));
        }
        finally {
            this.setState({ commandBusy: false });
            this.refresh();
        } };
    }
    componentDidMount() { this.mounted = true; window.addEventListener('keydown', this.key); this.refresh(); this.tickTimer = setInterval(() => this.refresh(), 3000); }
    componentDidUpdate(prev, old) { if (old.threads !== this.state.threads || old.stopReceipts !== this.state.stopReceipts) {
        try {
            localStorage.setItem('bl-connected-v1', JSON.stringify({ threads: this.state.threads, stopReceipts: this.state.stopReceipts }));
        }
        catch { /* storage unavailable */ }
    } }
    componentWillUnmount() { this.mounted = false; window.removeEventListener('keydown', this.key); clearInterval(this.tickTimer); clearTimeout(this.toastTimer); this.pollAbort?.abort(); }
    render() { const s = this.state, t = this.current(), cid = this.campaignId(), all = this.all(), current = all.find((x) => x.id === s.active), graph = s.graph && s.mode !== 'home' && s.mode !== 'settings' && s.active; const snap = s.snapshot?.campaign_id === cid ? s.snapshot : null; const canSend = !!t && !t.launch && !t.launchUnknown && !s.busy && s.info?.enabled; const provider = s.provider?.authenticated ? s.provider.auth_mode : s.provider ? 'Не авторизован' : 'Недоступен'; const canStop = !!cid && snap?.status === 'RUNNING' && !s.snapshotError && !snap.stale && !s.commandBusy && !s.stopReceipts[cid] && !!s.updated && Date.now() - s.updated <= 15000; const stopReceipt = s.stopReceipts[cid]; return React.createElement("div", { className: 'app ' + (s.theme === 'graphite' ? 'graphite' : ''), style: { '--chat-font': s.font + 'px' } },
        React.createElement("div", { className: "workbench" },
            React.createElement("aside", { className: 'sidebar ' + (!s.sidebar ? 'collapsed' : '') },
                React.createElement("div", { className: "sidebar-top" },
                    React.createElement("span", { className: "brandmark" }, "\u25D2"),
                    React.createElement(Btn, { icon: "more", title: "\u041C\u0435\u043D\u044E \u043F\u0440\u0438\u043B\u043E\u0436\u0435\u043D\u0438\u044F", onClick: () => this.setState({ menu: s.menu ? '' : 'app' }) }),
                    React.createElement(Btn, { icon: "panel", title: "\u0421\u0432\u0435\u0440\u043D\u0443\u0442\u044C \u043C\u0435\u043D\u044E", onClick: () => this.setState({ sidebar: false }) }),
                    React.createElement("span", { className: "grow" })),
                React.createElement("button", { className: "side-search", onClick: () => this.setState({ modal: 'search', query: '' }) },
                    React.createElement(I, { name: "search" }),
                    " \u041F\u043E\u0438\u0441\u043A ",
                    React.createElement("span", { className: "grow" }),
                    React.createElement("kbd", null, "Ctrl K")),
                React.createElement("button", { className: 'nav ' + (s.mode === 'home' ? 'sel' : ''), onClick: () => this.setState({ mode: 'home', menu: null }) },
                    React.createElement(I, { name: "list" }),
                    " \u041A\u0430\u043C\u043F\u0430\u043D\u0438\u0438"),
                React.createElement("button", { className: 'nav ' + (s.mode === 'settings' ? 'sel' : ''), onClick: () => this.setState({ mode: 'settings', menu: null }) },
                    React.createElement(I, { name: "settings" }),
                    " \u041D\u0430\u0441\u0442\u0440\u043E\u0439\u043A\u0438"),
                React.createElement("div", { className: "side-separator" }),
                React.createElement("div", { className: "side-heading" },
                    React.createElement("b", null, "\u041F\u0440\u043E\u0435\u043A\u0442\u044B"),
                    React.createElement("span", { className: "grow" }),
                    React.createElement(Btn, { icon: "plus", title: "\u041D\u043E\u0432\u0430\u044F \u043A\u0430\u043C\u043F\u0430\u043D\u0438\u044F", onClick: this.create })),
                React.createElement("div", { className: "tree" },
                    React.createElement("div", { className: "project" },
                        React.createElement(I, { name: "folder" }),
                        React.createElement("b", null, "BananLoop")),
                    s.registryError && React.createElement("div", { className: "side-error" }, s.registryError),
                    all.map((x) => React.createElement("div", { key: x.id, className: 'campaign ' + (s.active === x.id && s.mode === 'chat' ? 'sel' : '') },
                        React.createElement("button", { className: "campaign-main", onClick: () => this.open(x.id) },
                            React.createElement("i", { className: 'dot ' + dot(x.status) }),
                            React.createElement("span", null, x.name)),
                        React.createElement("button", { className: "campaign-sub", onClick: () => this.open(x.id) },
                            React.createElement("span", { className: "agent-icon" }, "\u25C9"),
                            React.createElement("span", null, x.status))))),
                React.createElement("div", { className: "side-bottom" },
                    React.createElement(Btn, { icon: "settings", title: "\u041D\u0430\u0441\u0442\u0440\u043E\u0439\u043A\u0438", onClick: () => this.setState({ mode: 'settings' }) }),
                    React.createElement("span", { className: "grow" }),
                    React.createElement(Btn, { icon: "panel", title: "\u0421\u0432\u0435\u0440\u043D\u0443\u0442\u044C \u0431\u043E\u043A\u043E\u0432\u0443\u044E \u043F\u0430\u043D\u0435\u043B\u044C", onClick: () => this.setState({ sidebar: false }) }))),
            React.createElement("main", null,
                React.createElement("div", { className: "tabbar" },
                    !s.sidebar && React.createElement(Btn, { icon: "panel", title: "\u041E\u0442\u043A\u0440\u044B\u0442\u044C \u043C\u0435\u043D\u044E", onClick: () => this.setState({ sidebar: true }) }),
                    React.createElement("div", { className: "tabs" },
                        s.tabs.map((id) => { const x = all.find((c) => c.id === id); if (!x)
                            return null; return React.createElement("div", { key: id, className: 'tab ' + (s.active === id && ['chat', 'terminal'].includes(s.mode) ? 'selected' : '') },
                            React.createElement("button", { onClick: () => this.open(id) },
                                React.createElement("i", { className: 'dot ' + dot(x.status) }),
                                React.createElement("span", { className: "tab-text" }, x.name)),
                            React.createElement(Btn, { icon: "close", title: 'Закрыть ' + x.name, onClick: () => this.closeTab(id) })); }),
                        React.createElement(Btn, { icon: "plus", title: "\u041D\u043E\u0432\u0430\u044F \u0432\u043A\u043B\u0430\u0434\u043A\u0430", onClick: this.create })),
                    React.createElement("div", { className: "top-tools" },
                        React.createElement(Btn, { icon: "graph", title: "Research Map", active: !!graph, disabled: !s.active, onClick: () => this.setState({ graph: !s.graph, mode: 'chat' }) }),
                        React.createElement(Btn, { icon: "terminal", title: "Chat / Events console", active: s.mode === 'terminal', disabled: !s.active, onClick: () => this.setState({ mode: s.mode === 'terminal' ? 'chat' : 'terminal' }) }),
                        React.createElement(Btn, { icon: "more", title: "\u0414\u0435\u0439\u0441\u0442\u0432\u0438\u044F \u043A\u0430\u043C\u043F\u0430\u043D\u0438\u0438", onClick: () => this.setState({ menu: s.menu ? '' : 'campaign' }) }))),
                React.createElement("div", { className: "workspace" },
                    React.createElement("section", { className: "center" }, s.mode === 'settings' ? React.createElement("div", { className: "settings-page" },
                        React.createElement("h2", null, "\u041D\u0430\u0441\u0442\u0440\u043E\u0439\u043A\u0438"),
                        React.createElement("h3", null, "\u041F\u043E\u0434\u043A\u043B\u044E\u0447\u0435\u043D\u0438\u0435"),
                        React.createElement("div", { className: "setting" },
                            React.createElement("span", null, "\u041B\u043E\u043A\u0430\u043B\u044C\u043D\u044B\u0439 BananLoop API"),
                            React.createElement("span", null, s.registryError ? 'Недоступен' : s.info ? 'Доступен' : 'Проверяем…')),
                        React.createElement("div", { className: "setting" },
                            React.createElement("span", null, "Studio"),
                            React.createElement("span", null, s.info?.enabled ? 'Включён' : 'Недоступен / отключён')),
                        React.createElement("div", { className: "setting" },
                            React.createElement("span", null, "Codex"),
                            React.createElement("span", null, provider)),
                        React.createElement("div", { className: "setting" },
                            React.createElement("span", null, "\u0422\u043E\u043A\u0435\u043D API (\u0442\u043E\u043B\u044C\u043A\u043E \u0432 \u043F\u0430\u043C\u044F\u0442\u0438)"),
                            React.createElement("input", { "aria-label": "\u0422\u043E\u043A\u0435\u043D \u043B\u043E\u043A\u0430\u043B\u044C\u043D\u043E\u0433\u043E API", type: "password", autoComplete: "off", value: s.tokenInput, onChange: (e) => this.setState({ tokenInput: e.target.value }) }),
                            React.createElement("button", { className: "outline", onClick: this.saveToken }, "\u041F\u0440\u0438\u043C\u0435\u043D\u0438\u0442\u044C")),
                        React.createElement("p", { className: "subtle" }, "\u0418\u0441\u043F\u043E\u043B\u044C\u0437\u0443\u0435\u0442\u0441\u044F \u0441\u0443\u0449\u0435\u0441\u0442\u0432\u0443\u044E\u0449\u0438\u0439 \u0432\u0445\u043E\u0434 Codex. \u0418\u043D\u0442\u0435\u0440\u0444\u0435\u0439\u0441 \u043D\u0435 \u0437\u0430\u043F\u0443\u0441\u043A\u0430\u0435\u0442 device login \u0438 \u043D\u0435 \u043C\u0435\u043D\u044F\u0435\u0442 credentials."),
                        React.createElement("h3", null, "\u0412\u043D\u0435\u0448\u043D\u0438\u0439 \u0432\u0438\u0434"),
                        React.createElement("div", { className: "setting" },
                            React.createElement("span", null, "\u0422\u0435\u043C\u0430"),
                            React.createElement("select", { value: s.theme, onChange: (e) => this.setState({ theme: e.target.value }) },
                                React.createElement("option", { value: "slate" }, "Orca \u00B7 Slate"),
                                React.createElement("option", { value: "graphite" }, "Graphite"))),
                        React.createElement("div", { className: "setting" },
                            React.createElement("span", null, "\u0420\u0430\u0437\u043C\u0435\u0440 \u0442\u0435\u043A\u0441\u0442\u0430 \u0447\u0430\u0442\u0430"),
                            React.createElement("input", { type: "range", min: "12", max: "18", value: s.font, onChange: (e) => this.setState({ font: +e.target.value }) }),
                            React.createElement("span", null,
                                s.font,
                                "px"))) : s.mode === 'home' || !s.active ? React.createElement("div", { className: "home-page" },
                        React.createElement("h2", null, "\u041A\u0430\u043C\u043F\u0430\u043D\u0438\u0438"),
                        React.createElement("button", { className: "outline", onClick: this.create },
                            React.createElement(I, { name: "plus" }),
                            " \u041D\u043E\u0432\u0430\u044F \u043A\u0430\u043C\u043F\u0430\u043D\u0438\u044F"),
                        s.registryError && React.createElement("p", { role: "alert" },
                            s.registryError,
                            ". \u0417\u0430\u043F\u0443\u0441\u0442\u0438 \u043B\u043E\u043A\u0430\u043B\u044C\u043D\u044B\u0439 API."),
                        all.map((x) => React.createElement("button", { className: "home-row", key: x.id, onClick: () => this.open(x.id) },
                            React.createElement("i", { className: 'dot ' + dot(x.status) }),
                            x.name,
                            React.createElement("span", { className: "grow" }),
                            React.createElement("span", { className: "subtle" }, x.status),
                            React.createElement(I, { name: "chev" }))),
                        !all.length && !s.registryError && React.createElement("p", { className: "subtle" }, "\u041D\u0435\u0442 \u0434\u043E\u0441\u0442\u0443\u043F\u043D\u044B\u0445 \u043A\u0430\u043C\u043F\u0430\u043D\u0438\u0439.")) : s.mode === 'terminal' ? React.createElement("div", { className: "terminal-view" },
                        React.createElement("header", null,
                            React.createElement(I, { name: "terminal" }),
                            " \u0421\u043E\u0431\u044B\u0442\u0438\u044F API \u00B7 \u0442\u043E\u043B\u044C\u043A\u043E \u0447\u0442\u0435\u043D\u0438\u0435 ",
                            React.createElement("span", { className: "grow" }),
                            React.createElement("button", { onClick: () => this.setState({ mode: 'chat' }) }, "\u0412\u0435\u0440\u043D\u0443\u0442\u044C\u0441\u044F \u0432 Chat")),
                        React.createElement("pre", null,
                            s.eventError || '',
                            '\n',
                            s.events.map((e) => `${e.seq} ${e.created_at} ${e.type}\n${JSON.stringify(e.payload)}\n`).join('') || 'Нет полученных событий.')) : React.createElement("div", { className: "fragment" },
                        React.createElement("div", { className: "chat-scroll", ref: (x) => this.feed = x },
                            React.createElement("div", { className: "transcript" },
                                t?.turns.length ? t.turns.map((x, i) => React.createElement(Message, { key: x.id, turn: x, notify: this.notify, onRetry: canSend && i === t.turns.length - 1 ? () => this.send(x.id) : null })) : !cid ? React.createElement("div", { className: "welcome" },
                                    React.createElement("span", { className: "welcome-icon" }, "\u25D2"),
                                    React.createElement("h2", null, "\u0427\u0442\u043E \u0431\u0443\u0434\u0435\u043C \u0438\u0441\u0441\u043B\u0435\u0434\u043E\u0432\u0430\u0442\u044C?"),
                                    React.createElement("p", null, s.info?.enabled ? 'Обсуди задачу с Codex и подготовь план.' : 'Studio недоступен. Запусти bananloop serve --studio.')) : React.createElement("h3", { className: "campaign-title" }, snap?.goal || cid),
                                t?.draft && !t.launch && !t.launchUnknown && React.createElement("div", { className: "plan-actions" },
                                    React.createElement("button", { className: "confirm", disabled: s.commandBusy || s.busy, onClick: () => this.setState({ modal: 'start' }) },
                                        "\u041F\u0440\u043E\u0432\u0435\u0440\u0438\u0442\u044C \u043F\u043B\u0430\u043D \u0438 \u0437\u0430\u043F\u0443\u0441\u0442\u0438\u0442\u044C ",
                                        React.createElement(I, { name: "chev" }))),
                                t?.requestId && React.createElement("div", { className: "receipt-block" },
                                    React.createElement("span", { className: "subtle" },
                                        "\u0417\u0430\u043F\u0440\u043E\u0441 ",
                                        t.requestId),
                                    React.createElement("p", null, t.launchUnknown ? 'Результат запроса неизвестен · сверяем статус' : t.launch?.phase),
                                    t.launch?.note && React.createElement("p", null, t.launch.note),
                                    t.launchError && React.createElement("p", { role: "alert" }, t.launchError),
                                    t.launch?.phase === 'AWAITING_CONFIRMATION' && !t.launchUnknown && React.createElement("button", { className: "confirm", disabled: s.commandBusy, onClick: () => this.setState({ modal: 'confirm' }) }, "\u041F\u043E\u0434\u0442\u0432\u0435\u0440\u0434\u0438\u0442\u044C \u0432\u044B\u043F\u043E\u043B\u043D\u0435\u043D\u0438\u0435")),
                                cid && React.createElement("section", { className: "campaign-stream" },
                                    React.createElement("div", { className: "workline" },
                                        React.createElement("span", null,
                                            snap?.status || 'UNKNOWN',
                                            snap?.display_stage ? ' · ' + snap.display_stage : ''),
                                        React.createElement("span", { className: "grow" }),
                                        canStop && React.createElement("button", { className: "outline", onClick: () => this.setState({ modal: 'stop' }) },
                                            React.createElement(I, { name: "stop" }),
                                            " \u041E\u0441\u0442\u0430\u043D\u043E\u0432\u0438\u0442\u044C")),
                                    s.snapshotError && React.createElement("p", { className: "subtle" },
                                        "\u041F\u043E\u0441\u043B\u0435\u0434\u043D\u0435\u0435 \u0438\u0437\u0432\u0435\u0441\u0442\u043D\u043E\u0435 \u0441\u043E\u0441\u0442\u043E\u044F\u043D\u0438\u0435 \u00B7 ",
                                        s.snapshotError),
                                    snap?.stale && React.createElement("p", { className: "subtle" }, "API \u043E\u0442\u043C\u0435\u0442\u0438\u043B \u0434\u0430\u043D\u043D\u044B\u0435 \u043A\u0430\u043A \u0443\u0441\u0442\u0430\u0440\u0435\u0432\u0448\u0438\u0435"),
                                    snap?.metric && React.createElement("p", { className: "metric-inline" },
                                        snap.metric.name,
                                        ": baseline ",
                                        snap.metric.baseline ?? '—',
                                        " \u00B7 champion ",
                                        snap.metric.champion ?? '—',
                                        " \u00B7 target ",
                                        snap.metric.target ?? '—'),
                                    stopReceipt && React.createElement("p", { className: "subtle" },
                                        "\u041A\u043E\u043C\u0430\u043D\u0434\u0430 \u043E\u0441\u0442\u0430\u043D\u043E\u0432\u043A\u0438: ",
                                        stopReceipt.status,
                                        stopReceipt.error ? ' · ' + stopReceipt.error : '',
                                        ". \u0421\u043E\u0441\u0442\u043E\u044F\u043D\u0438\u0435 \u043A\u0430\u043C\u043F\u0430\u043D\u0438\u0438 \u043F\u043E\u043A\u0430\u0437\u044B\u0432\u0430\u0435\u0442\u0441\u044F \u043E\u0442\u0434\u0435\u043B\u044C\u043D\u043E."),
                                    s.eventGap && React.createElement("p", { className: "subtle" }, "\u0427\u0430\u0441\u0442\u044C \u0438\u0441\u0442\u043E\u0440\u0438\u0438 \u0441\u043E\u0431\u044B\u0442\u0438\u0439 \u043D\u0435\u0434\u043E\u0441\u0442\u0443\u043F\u043D\u0430."),
                                    s.eventError && React.createElement("p", { role: "alert" }, s.eventError),
                                    !s.events.length && React.createElement("p", { className: "subtle" }, "\u041D\u0435\u0442 \u043F\u043E\u043B\u0443\u0447\u0435\u043D\u043D\u044B\u0445 \u0441\u043E\u0431\u044B\u0442\u0438\u0439."),
                                    s.events.map((e) => React.createElement(EventLine, { key: e.seq, event: e }))))),
                        React.createElement("div", { className: "composer-wrap" },
                            React.createElement("div", { className: "composer" },
                                React.createElement("textarea", { ref: (x) => this.composer = x, "aria-label": "\u0421\u043E\u043E\u0431\u0449\u0435\u043D\u0438\u0435 Codex", placeholder: canSend ? 'Задайте вопрос Codex…' : cid ? 'Обсуждение после запуска не поддерживается API' : 'Studio недоступен или ожидает ответ', value: s.input, disabled: !canSend, onChange: (e) => this.setState({ input: e.target.value }), onKeyDown: (e) => { if (e.key === 'Enter' && !e.shiftKey) {
                                        e.preventDefault();
                                        this.send();
                                    } } }),
                                React.createElement("div", { className: "composer-tools" },
                                    React.createElement("button", { className: "access", disabled: true },
                                        React.createElement(I, { name: "shield" }),
                                        " \u0418\u0437\u043E\u043B\u0438\u0440\u043E\u0432\u0430\u043D\u043D\u044B\u0439 Studio"),
                                    React.createElement("span", { className: "grow" }),
                                    t && !t.launch && !t.launchUnknown && React.createElement("select", { "aria-label": "\u0420\u0435\u0436\u0438\u043C \u0437\u0430\u043F\u0443\u0441\u043A\u0430", value: t.mode, onChange: (e) => { const mode = e.target.value; this.change(t.id, (x) => ({ ...x, mode })); } },
                                        React.createElement("option", { value: "full_auto" }, "Full Auto"),
                                        React.createElement("option", { value: "supervised" }, "Supervised")),
                                    React.createElement("span", { className: "model" }, "Codex"),
                                    React.createElement(Btn, { icon: "send", title: "\u041E\u0442\u043F\u0440\u0430\u0432\u0438\u0442\u044C \u0441\u043E\u043E\u0431\u0449\u0435\u043D\u0438\u0435", cls: "send", disabled: !canSend || !s.input.trim(), onClick: () => this.send() }))),
                            React.createElement("div", { className: "composer-context" },
                                React.createElement(I, { name: "folder" }),
                                " BananLoop ",
                                React.createElement("span", null, "\u00B7"),
                                React.createElement("span", null, cid || 'Черновик'),
                                React.createElement("span", { className: "grow" }),
                                s.updated ? 'Снимок получен ' + new Date(s.updated).toLocaleTimeString('ru-RU') : '')))),
                    graph && React.createElement(Graph, { key: s.active, view: s.view, error: s.viewError, loading: !!cid && !s.view && !s.viewError, width: s.graphWidth, onResize: (w) => this.setState({ graphWidth: w }), onClose: () => this.setState({ graph: false }) })))),
        React.createElement("div", { className: "statusbar" },
            React.createElement("span", null,
                "Codex: ",
                provider),
            React.createElement("span", { className: "grow" }),
            React.createElement("span", null, s.registryError ? 'API недоступен' : s.info ? 'Локальный API' : 'API: проверяем'),
            React.createElement(Btn, { icon: "graph", title: "\u041E\u0442\u043A\u0440\u044B\u0442\u044C / \u0437\u0430\u043A\u0440\u044B\u0442\u044C \u0433\u0440\u0430\u0444", active: !!graph, disabled: !s.active, onClick: () => this.setState({ graph: !s.graph, mode: 'chat' }) })),
        s.menu && React.createElement("div", { className: "fragment" },
            React.createElement("div", { className: "menu-shade", onClick: () => this.setState({ menu: null }) }),
            React.createElement("div", { className: 'popup ' + (s.menu === 'app' ? 'left-popup' : 'top-popup') },
                React.createElement("button", { onClick: this.create }, "\u041D\u043E\u0432\u0430\u044F \u043A\u0430\u043C\u043F\u0430\u043D\u0438\u044F"),
                React.createElement("button", { onClick: () => this.setState({ mode: 'settings', menu: null }) }, "\u041D\u0430\u0441\u0442\u0440\u043E\u0439\u043A\u0438"),
                React.createElement("button", { disabled: !canStop, onClick: () => this.setState({ modal: 'stop', menu: null }) }, "\u041E\u0441\u0442\u0430\u043D\u043E\u0432\u0438\u0442\u044C \u043A\u0430\u043C\u043F\u0430\u043D\u0438\u044E"),
                React.createElement("button", { onClick: () => { this.setState({ menu: null }); this.refresh(); } }, "\u041F\u0440\u043E\u0432\u0435\u0440\u0438\u0442\u044C \u0441\u043E\u0435\u0434\u0438\u043D\u0435\u043D\u0438\u0435"))),
        s.modal && React.createElement("div", { className: "modal-backdrop", onClick: () => this.setState({ modal: null }) },
            React.createElement("div", { className: "modal", role: "dialog", "aria-modal": "true", onClick: (e) => e.stopPropagation() },
                React.createElement("div", { className: "modal-title" },
                    React.createElement("b", null, ({ search: 'Поиск кампаний', start: 'Проверить план', confirm: 'Подтвердить выполнение?', stop: 'Остановить кампанию?' })[s.modal]),
                    React.createElement("span", { className: "grow" }),
                    React.createElement(Btn, { icon: "close", title: "\u0417\u0430\u043A\u0440\u044B\u0442\u044C", onClick: () => this.setState({ modal: null }) })),
                s.modal === 'search' ? React.createElement("div", { className: "fragment" },
                    React.createElement("input", { autoFocus: true, value: s.query, placeholder: "\u0412\u0432\u0435\u0434\u0438\u0442\u0435 \u043D\u0430\u0437\u0432\u0430\u043D\u0438\u0435\u2026", onChange: (e) => this.setState({ query: e.target.value }) }),
                    all.filter((x) => x.name.toLowerCase().includes(s.query.toLowerCase())).map((x) => React.createElement("button", { className: "search-result", key: x.id, onClick: () => this.open(x.id) },
                        React.createElement(I, { name: "folder" }),
                        x.name))) : React.createElement("div", { className: "fragment" },
                    s.modal === 'start' && t?.draft && React.createElement("div", { className: "fragment" },
                        React.createElement("p", null, t.draft.goal),
                        React.createElement("dl", { className: "budgets" }, Object.entries(t.draft.budgets || {}).map(([k, v]) => React.createElement("div", { key: k },
                            React.createElement("dt", null, k),
                            React.createElement("dd", null, String(v))))),
                        t.draft.missing?.length > 0 && React.createElement("p", null,
                            "\u041F\u043E\u0442\u0440\u0435\u0431\u0443\u0435\u0442\u0441\u044F: ",
                            t.draft.missing.join('; ')),
                        React.createElement("p", null,
                            "\u0420\u0435\u0436\u0438\u043C: ",
                            t.mode,
                            ". \u0417\u0430\u043F\u0443\u0441\u043A \u043C\u043E\u0436\u0435\u0442 \u0440\u0430\u0441\u0445\u043E\u0434\u043E\u0432\u0430\u0442\u044C \u043B\u0438\u043C\u0438\u0442\u044B Codex. \u041D\u0430\u043B\u0438\u0447\u0438\u0435 evaluator \u043F\u0440\u043E\u0432\u0435\u0440\u044F\u0435\u0442 backend.")),
                    s.modal === 'confirm' && React.createElement("p", null, "\u041F\u043E\u0434\u0442\u0432\u0435\u0440\u0434\u0438\u0442\u044C \u0440\u0435\u0430\u043B\u044C\u043D\u043E\u0435 \u0432\u044B\u043F\u043E\u043B\u043D\u0435\u043D\u0438\u0435 \u043F\u043E\u0434\u0433\u043E\u0442\u043E\u0432\u043B\u0435\u043D\u043D\u043E\u0439 \u043A\u0430\u043C\u043F\u0430\u043D\u0438\u0438?"),
                    s.modal === 'stop' && React.createElement("p", null,
                        "\u041E\u0442\u043F\u0440\u0430\u0432\u0438\u0442\u044C \u0440\u0435\u0430\u043B\u044C\u043D\u0443\u044E \u043A\u043E\u043C\u0430\u043D\u0434\u0443 \u043E\u0441\u0442\u0430\u043D\u043E\u0432\u043A\u0438 \u043A\u0430\u043C\u043F\u0430\u043D\u0438\u0438 ",
                        cid,
                        "? \u041F\u0440\u0438\u043D\u044F\u0442\u0438\u0435 \u043A\u043E\u043C\u0430\u043D\u0434\u044B \u043D\u0435 \u043E\u0437\u043D\u0430\u0447\u0430\u0435\u0442 \u0437\u0430\u0432\u0435\u0440\u0448\u0435\u043D\u0438\u0435."),
                    React.createElement("div", { className: "modal-actions" },
                        React.createElement("button", { autoFocus: true, onClick: () => this.setState({ modal: null }) }, "\u041E\u0442\u043C\u0435\u043D\u0430"),
                        React.createElement("button", { className: "confirm", disabled: s.commandBusy, onClick: () => s.modal === 'stop' ? this.stop() : this.launch(s.modal === 'confirm') }, s.modal === 'stop' ? 'Остановить' : s.modal === 'confirm' ? 'Подтвердить' : t?.mode === 'supervised' ? 'Подготовить кампанию' : 'Начать исследование'))))),
        s.toast && React.createElement("div", { className: "toast", role: "status" }, s.toast)); }
}
const root = document.getElementById('root');
ReactDOM.createRoot(root).render(React.createElement(App, null));
