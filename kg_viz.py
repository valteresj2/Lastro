"""
kg_viz.py — exporta uma KnowledgeBase (kg_compiler) como página HTML interativa e autocontida.

    from kg_viz import export_html
    export_html(kb, "grafo.html", title="Meu grafo")

Cada nó abre um painel com descrição, fontes e, para cada relação, o trecho de evidência.
Cor + forma identificam o grupo do nó (a cor nunca é o único sinal).
"""
from __future__ import annotations

import json
import math
from collections import Counter
from pathlib import Path

SHAPES = ["circle", "square", "diamond"]          # linha da grade forma x cor
N_COLORS = 3                                      # só 3 matizes passam em todos os pares (daltonismo)
METHOD_LABEL = {"table": "tabela", "llm": "LLM", "structure": "legenda/figura", "spacy": "spaCy",
                "vision": "visão"}


def _layout(names: list[str], edges: list[tuple[str, str]]) -> dict[str, tuple[float, float]]:
    """Maior componente no centro (Kamada-Kawai); componentes pequenos em faixa abaixo."""
    try:
        import networkx as nx
    except ImportError:
        return {n: (300 * math.cos(2 * math.pi * i / len(names)), 300 * math.sin(2 * math.pi * i / len(names)))
                for i, n in enumerate(names)}
    g = nx.Graph()
    g.add_nodes_from(names)
    g.add_edges_from(edges)
    comps = sorted(nx.connected_components(g), key=len, reverse=True)
    pos: dict[str, tuple[float, float]] = {}
    main = g.subgraph(comps[0])
    scale = 46 * math.sqrt(len(main))
    p = nx.kamada_kawai_layout(main, scale=scale) if len(main) > 2 else nx.circular_layout(main, scale=40)
    pos.update({n: (float(x), float(y)) for n, (x, y) in p.items()})
    y0 = max((y for _, y in pos.values()), default=0) + 110
    x = -scale
    row_h = 0.0
    for comp in comps[1:]:
        sub = g.subgraph(comp)
        r = 26 * math.sqrt(len(sub)) + 14
        if x + 2 * r > scale:
            x, y0, row_h = -scale, y0 + row_h + 50, 0.0
        q = nx.spring_layout(sub, seed=3, scale=r) if len(sub) > 1 else {next(iter(comp)): (0.0, 0.0)}
        pos.update({n: (x + r + float(a), y0 + r + float(b)) for n, (a, b) in q.items()})
        x += 2 * r + 60
        row_h = max(row_h, 2 * r)
    return pos


def export_html(kb, path: str | Path, title: str = "Grafo de conhecimento", subtitle: str = "",
                groups: dict[str, list[str]] | None = None, compare: list[dict] | None = None,
                focus: str | None = None) -> Path:
    """groups: {"rótulo do grupo": [tipos...]} (até 9). Sem isso, usa os 8 tipos mais comuns + Outros.
    compare: linhas extras para a tabela de qualidade, ex. [{"modo": "Offline", "entidades": 81, ...}]."""
    types = Counter(e.type for e in kb.entities.values())
    if groups is None:
        top = [t for t, _ in types.most_common(8)]
        groups = {t: [t] for t in top}
        if len(types) > 8:
            groups["Outros"] = [t for t in types if t not in top]
    labels = list(groups)[:9]
    type_group = {t: i for i, g in enumerate(labels) for t in groups[g]}
    other = len(labels) - 1

    names = list(kb.entities)
    index = {n: i for i, n in enumerate(names)}
    degree: Counter = Counter()
    for r in kb.relations:
        degree[r.src] += 1
        degree[r.tgt] += 1
    pos = _layout(names, [(r.src, r.tgt) for r in kb.relations])

    def sources(prov) -> list[str]:
        seen = dict.fromkeys(f"{p.doc} p.{p.page}" if p.page else p.doc for p in prov)
        return list(seen)[:6]

    try:
        from kg_compiler import describe_attributes
    except ImportError:
        def describe_attributes(_e):
            return ""
    nodes = [{
        "n": e.name, "t": e.type, "g": type_group.get(e.type, other),
        "d": (e.description[:900] + " " + describe_attributes(e)).strip(), "a": e.aliases[:6], "s": sources(e.provenance),
        "x": round(pos[e.name][0], 1), "y": round(pos[e.name][1], 1), "k": degree[e.name],
    } for e in kb.entities.values()]
    links = [{
        "s": index[r.src], "t": index[r.tgt], "p": r.predicate.replace("_", " "),
        "e": (r.provenance[0].evidence if r.provenance else "")[:260],
        "pg": r.provenance[0].page if r.provenance else None,
        "m": METHOD_LABEL.get(r.provenance[0].method, r.provenance[0].method) if r.provenance else "",
        "w": r.weight,
    } for r in kb.relations]
    rep = kb.report
    if focus is None:
        focus = max((n for n in names if kb.entities[n].type not in ("Table", "Figure")),
                    key=lambda n: degree[n], default=names[0])
    data = {
        "nodes": nodes, "links": links, "groups": labels, "focus": index.get(focus, 0),
        "stats": {
            "entidades": rep.get("entidades"), "relacoes": rep.get("relacoes"),
            "prov": rep.get("itens_com_proveniencia_pct"), "orfas": rep.get("pct_orfas"),
            "metodos": {METHOD_LABEL.get(k, k): v for k, v in rep.get("relacoes_por_metodo", {}).items()},
            "rejeicoes": rep.get("rejeicoes", {}), "fusoes": rep.get("fusoes_de_entidades"),
            "ilegiveis": rep.get("trechos_ilegiveis", []), "chunks": rep.get("chunks", {}),
            "componentes": rep.get("componentes_conexos"), "maior": rep.get("maior_componente"),
        },
        "compare": compare or [],
    }
    blob = json.dumps(data, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
    html = (_TEMPLATE.replace("__TITLE__", title).replace("__SUBTITLE__", subtitle)
            .replace("__DATA__", blob))
    path = Path(path)
    path.write_text(html, encoding="utf-8")
    return path


_TEMPLATE = r"""<!DOCTYPE html>
<html lang="pt-BR">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>__TITLE__</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link href="https://fonts.googleapis.com/css2?family=IBM+Plex+Mono:wght@400;500&family=IBM+Plex+Sans:wght@400;500;600&display=swap" rel="stylesheet">
<style>
/* Layout: cabeçalho com números, grafo + painel de evidência lado a lado (empilhados no celular), lista e qualidade abaixo. */
:root {
  --bg: #f3f5f8; --surface: #ffffff; --text: #151a21; --muted: #5a6472; --line: #d7dde5;
  --accent: #257de0; --s1: #257de0; --s2: #f47230; --s3: #00b894; --edge: #aab3bf;
  --display: "IBM Plex Sans", "Segoe UI", system-ui, sans-serif;
  --mono: "IBM Plex Mono", ui-monospace, "SFMono-Regular", Menlo, monospace;
}
@media (prefers-color-scheme: dark) {
  :root:not([data-theme="light"]) {
    color-scheme: dark;
    --bg: #101317; --surface: #191919; --text: #eceff3; --muted: #9aa3ae; --line: #2c3239;
    --accent: #338ced; --s1: #338ced; --s2: #e76624; --s3: #00a888; --edge: #58616c;
  }
}
:root[data-theme="dark"] {
  color-scheme: dark;
  --bg: #101317; --surface: #191919; --text: #eceff3; --muted: #9aa3ae; --line: #2c3239;
  --accent: #338ced; --s1: #338ced; --s2: #e76624; --s3: #00a888; --edge: #58616c;
}
* { box-sizing: border-box; }
html, body { margin: 0; }
body { background: var(--bg); color: var(--text); font: 15px/1.5 var(--display); -webkit-text-size-adjust: 100%; }
main { max-width: 1180px; margin: 0 auto; padding: 20px 16px 48px; display: flex; flex-direction: column; gap: 16px; }
h1 { font-size: 1.45rem; line-height: 1.2; margin: 0; font-weight: 600; text-wrap: balance; }
h2 { font-size: 1rem; margin: 0; font-weight: 600; }
p { margin: 0; }
.eyebrow { font: 500 0.72rem var(--mono); color: var(--muted); letter-spacing: 0.04em; text-transform: uppercase; }
.lede { color: var(--muted); max-width: 65ch; }
header { display: flex; flex-direction: column; gap: 6px; }
.tiles { display: grid; grid-template-columns: repeat(auto-fit, minmax(130px, 1fr)); gap: 10px; }
.tile { background: var(--surface); border: 1px solid var(--line); border-radius: 8px; padding: 10px 12px; }
.tile b { display: block; font-size: 1.5rem; font-weight: 600; font-variant-numeric: tabular-nums; line-height: 1.2; }
.tile span { color: var(--muted); font-size: 0.8rem; }
.work { display: grid; grid-template-columns: minmax(0, 1.65fr) minmax(0, 1fr); gap: 16px; align-items: start; }
@media (max-width: 860px) { .work { grid-template-columns: minmax(0, 1fr); } #detail { max-height: none; } }
.card { background: var(--surface); border: 1px solid var(--line); border-radius: 8px; min-width: 0; }
.bar { display: flex; flex-wrap: wrap; gap: 8px; padding: 10px; align-items: center; border-bottom: 1px solid var(--line); }
input[type=search] { flex: 1 1 160px; min-width: 0; font: inherit; padding: 7px 10px; border-radius: 6px; border: 1px solid var(--line); background: var(--bg); color: var(--text); }
button { font: inherit; color: var(--text); background: var(--bg); border: 1px solid var(--line); border-radius: 6px; padding: 6px 10px; cursor: pointer; }
button:hover { border-color: var(--accent); }
:focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; }
.legend { display: flex; flex-wrap: wrap; gap: 6px; padding: 10px; border-bottom: 1px solid var(--line); }
.chip { display: inline-flex; align-items: center; gap: 5px; padding: 3px 8px; border-radius: 999px; font-size: 0.76rem; }
.chip[aria-pressed="false"] { opacity: 0.45; text-decoration: line-through; }
.chip svg, .row svg { flex: none; }
.stage { position: relative; height: min(62vh, 600px); min-height: 340px; }
canvas { position: absolute; inset: 0; width: 100%; height: 100%; touch-action: none; cursor: grab; border-radius: 0 0 8px 8px; }
#tip { position: absolute; pointer-events: none; background: var(--text); color: var(--surface); font-size: 0.78rem; padding: 4px 8px; border-radius: 4px; display: none; max-width: 240px; z-index: 2; }
.hint { position: absolute; left: 10px; bottom: 8px; font-size: 0.75rem; color: var(--muted); background: var(--surface); padding: 2px 6px; border-radius: 4px; }
#detail { padding: 14px; display: flex; flex-direction: column; gap: 10px; max-height: min(78vh, 720px); overflow: auto; }
#detail h2 { font-size: 1.1rem; overflow-wrap: anywhere; }
.type { font: 500 0.75rem var(--mono); color: var(--muted); }
.desc { overflow-wrap: anywhere; }
.src { font-size: 0.8rem; color: var(--muted); }
.rels { list-style: none; margin: 0; padding: 0; display: flex; flex-direction: column; gap: 8px; }
.rels li { border-left: 3px solid var(--line); padding: 2px 0 2px 10px; }
.rels .line { display: flex; flex-wrap: wrap; gap: 4px 6px; align-items: baseline; }
.pred { font: 500 0.78rem var(--mono); color: var(--muted); }
.link { background: none; border: none; padding: 0; color: var(--accent); text-align: left; font-weight: 500; overflow-wrap: anywhere; }
.link:hover { text-decoration: underline; }
.ev { font-size: 0.82rem; color: var(--muted); overflow-wrap: anywhere; margin-top: 2px; }
.badge { font: 500 0.68rem var(--mono); border: 1px solid var(--line); border-radius: 4px; padding: 0 5px; color: var(--muted); white-space: nowrap; }
.split { display: grid; grid-template-columns: repeat(auto-fit, minmax(280px, 1fr)); gap: 16px; }
.pad { padding: 14px; display: flex; flex-direction: column; gap: 10px; }
.scroll { overflow-x: auto; }
table { border-collapse: collapse; width: 100%; font-size: 0.86rem; font-variant-numeric: tabular-nums; }
th, td { text-align: right; padding: 5px 8px; border-bottom: 1px solid var(--line); white-space: nowrap; }
th:first-child, td:first-child { text-align: left; }
th { color: var(--muted); font-weight: 500; }
.list { max-height: 360px; overflow: auto; display: flex; flex-direction: column; }
.row { display: flex; align-items: center; gap: 8px; padding: 6px 4px; border: none; border-bottom: 1px solid var(--line); border-radius: 0; background: none; text-align: left; width: 100%; }
.row .nm { flex: 1; min-width: 0; overflow-wrap: anywhere; }
.row .ty { font: 0.72rem var(--mono); color: var(--muted); white-space: nowrap; }
.note { font-size: 0.84rem; color: var(--muted); }
@media (prefers-reduced-motion: reduce) { * { transition: none !important; } }
</style>
</head>
<body>
<main>
  <header>
    <span class="eyebrow">Grafo de conhecimento compilado</span>
    <h1>__TITLE__</h1>
    <p class="lede">__SUBTITLE__</p>
  </header>
  <section class="tiles" id="tiles" aria-label="Resumo"></section>
  <section class="work">
    <div class="card">
      <div class="bar">
        <input type="search" id="q" placeholder="Buscar entidade" aria-label="Buscar entidade">
        <button id="zin" aria-label="Aproximar">+</button>
        <button id="zout" aria-label="Afastar">−</button>
        <button id="fit">Enquadrar</button>
      </div>
      <div class="legend" id="legend" aria-label="Grupos de entidades (toque para ocultar)"></div>
      <div class="stage">
        <canvas id="cv" role="img" aria-label="Grafo de entidades e relações. A lista de entidades abaixo oferece o mesmo conteúdo em texto."></canvas>
        <div id="tip"></div>
        <span class="hint">Arraste para mover, pince para aproximar, toque em um nó</span>
      </div>
    </div>
    <aside class="card" id="detail" aria-live="polite"></aside>
  </section>
  <section class="split">
    <div class="card pad">
      <h2>Entidades</h2>
      <div class="list" id="list"></div>
    </div>
    <div class="card pad">
      <h2>Qualidade da compilação</h2>
      <div id="quality"></div>
    </div>
  </section>
</main>
<script id="data" type="application/json">__DATA__</script>
<script>
(function () {
  var D = JSON.parse(document.getElementById('data').textContent);
  var N = D.nodes, L = D.links, G = D.groups;
  var SHAPES = ['circle', 'square', 'diamond'], COLORS = ['--s1', '--s2', '--s3'];
  var cv = document.getElementById('cv'), ctx = cv.getContext('2d'), tip = document.getElementById('tip');
  var view = { x: 0, y: 0, k: 1 }, W = 0, H = 0, dpr = 1;
  var selected = D.focus, hidden = {}, query = '';
  var adj = N.map(function () { return []; });
  L.forEach(function (l, i) { adj[l.s].push(i); adj[l.t].push(i); });

  function css(name) { return getComputedStyle(document.documentElement).getPropertyValue(name).trim(); }
  function shapeOf(g) { return SHAPES[Math.floor(g / 3) % 3]; }
  function colorOf(g) { return css(COLORS[g % 3]); }
  function radius(n) { return 4 + 2.1 * Math.sqrt(n.k); }
  function visible(i) { return !hidden[N[i].g]; }
  function matches(n) { return !query || n.n.toLowerCase().indexOf(query) >= 0 || n.a.join(' ').toLowerCase().indexOf(query) >= 0; }
  function esc(s) { return String(s).replace(/[&<>"]/g, function (c) { return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]; }); }

  function path(c, shape, x, y, r) {
    c.beginPath();
    if (shape === 'square') { c.rect(x - r * 0.9, y - r * 0.9, r * 1.8, r * 1.8); }
    else if (shape === 'diamond') { c.moveTo(x, y - r * 1.25); c.lineTo(x + r * 1.25, y); c.lineTo(x, y + r * 1.25); c.lineTo(x - r * 1.25, y); c.closePath(); }
    else { c.arc(x, y, r, 0, Math.PI * 2); }
  }
  function icon(g) {
    var s = shapeOf(g), col = 'var(' + COLORS[g % 3] + ')';
    var m = s === 'square' ? '<rect x="2" y="2" width="10" height="10"/>' : s === 'diamond' ? '<path d="M7 0 14 7 7 14 0 7z"/>' : '<circle cx="7" cy="7" r="6"/>';
    return '<svg width="14" height="14" viewBox="0 0 14 14" fill="' + col + '" aria-hidden="true">' + m + '</svg>';
  }

  function resize() {
    var r = cv.getBoundingClientRect(); dpr = window.devicePixelRatio || 1;
    W = r.width; H = r.height; cv.width = Math.round(W * dpr); cv.height = Math.round(H * dpr); draw();
  }
  function fit(ids) {
    var xs = [], ys = [];
    (ids || N.map(function (_, i) { return i; })).forEach(function (i) { if (visible(i)) { xs.push(N[i].x); ys.push(N[i].y); } });
    if (!xs.length) return;
    var x0 = Math.min.apply(0, xs), x1 = Math.max.apply(0, xs), y0 = Math.min.apply(0, ys), y1 = Math.max.apply(0, ys);
    var k = Math.min((W - 70) / Math.max(x1 - x0, 60), (H - 70) / Math.max(y1 - y0, 60), 2.4);
    view.k = k; view.x = W / 2 - k * (x0 + x1) / 2; view.y = H / 2 - k * (y0 + y1) / 2; draw();
  }
  function sx(n) { return n.x * view.k + view.x; }
  function sy(n) { return n.y * view.k + view.y; }

  function draw() {
    var surface = css('--surface'), text = css('--text'), edge = css('--edge'), accent = css('--accent');
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0); ctx.clearRect(0, 0, W, H);
    var near = {}; near[selected] = true;
    if (selected != null) adj[selected].forEach(function (i) { near[L[i].s] = near[L[i].t] = true; });
    var focusMode = selected != null;
    ctx.lineCap = 'round';
    L.forEach(function (l) {
      if (!visible(l.s) || !visible(l.t)) return;
      var on = focusMode && (l.s === selected || l.t === selected);
      if (on) return;
      ctx.globalAlpha = focusMode ? 0.4 : 0.7; ctx.strokeStyle = edge; ctx.lineWidth = 1;
      ctx.beginPath(); ctx.moveTo(sx(N[l.s]), sy(N[l.s])); ctx.lineTo(sx(N[l.t]), sy(N[l.t])); ctx.stroke();
    });
    if (focusMode) adj[selected].forEach(function (i) {
      var l = L[i]; if (!visible(l.s) || !visible(l.t)) return;
      var a = N[l.s], b = N[l.t], ax = sx(a), ay = sy(a), bx = sx(b), by = sy(b);
      ctx.globalAlpha = 1; ctx.strokeStyle = text; ctx.lineWidth = 1.6;
      ctx.beginPath(); ctx.moveTo(ax, ay); ctx.lineTo(bx, by); ctx.stroke();
      var ang = Math.atan2(by - ay, bx - ax), rr = Math.max(radius(b) * Math.min(view.k, 1.6), 5) + 4;
      var tx = bx - Math.cos(ang) * rr, ty = by - Math.sin(ang) * rr;
      ctx.fillStyle = text; ctx.beginPath(); ctx.moveTo(tx, ty);
      ctx.lineTo(tx - Math.cos(ang - 0.42) * 8, ty - Math.sin(ang - 0.42) * 8);
      ctx.lineTo(tx - Math.cos(ang + 0.42) * 8, ty - Math.sin(ang + 0.42) * 8); ctx.closePath(); ctx.fill();
    });
    var order = N.map(function (_, i) { return i; }).filter(visible).sort(function (a, b) { return N[a].k - N[b].k; });
    order.forEach(function (i) {
      var n = N[i], r = Math.max(radius(n) * Math.min(view.k, 1.6), 3.5);
      var dim = (focusMode && !near[i]) || (query && !matches(n));
      ctx.globalAlpha = dim ? 0.38 : 1;
      path(ctx, shapeOf(n.g), sx(n), sy(n), r);
      ctx.fillStyle = colorOf(n.g); ctx.fill(); ctx.lineWidth = 2; ctx.strokeStyle = surface; ctx.stroke();
      if (i === selected) { path(ctx, shapeOf(n.g), sx(n), sy(n), r + 4); ctx.lineWidth = 2; ctx.strokeStyle = accent; ctx.stroke(); }
    });
    // rótulos: do nó mais conectado para o menos, sem sobrepor
    ctx.globalAlpha = 1; ctx.font = '500 11px "IBM Plex Sans", system-ui, sans-serif'; ctx.textBaseline = 'middle';
    var boxes = [];
    order.slice().reverse().sort(function (a, b) {
      var pa = (a === selected ? 3 : near[a] && focusMode ? 2 : 0) + (query && matches(N[a]) ? 1 : 0);
      var pb = (b === selected ? 3 : near[b] && focusMode ? 2 : 0) + (query && matches(N[b]) ? 1 : 0);
      return pb - pa || N[b].k - N[a].k;
    }).forEach(function (i) {
      var n = N[i], x = sx(n), y = sy(n);
      if (x < -40 || x > W + 40 || y < -20 || y > H + 20) return;
      if ((focusMode && !near[i]) || (query && !matches(n))) return;
      var label = n.n.length > 30 ? n.n.slice(0, 29) + '…' : n.n;
      var r = Math.max(radius(n) * Math.min(view.k, 1.6), 3.5), w = ctx.measureText(label).width;
      var b = { x: x + r + 4, y: y - 8, w: w + 4, h: 16 };
      if (b.x + b.w > W - 2) b.x = x - r - 6 - w;
      for (var j = 0; j < boxes.length; j++) { var o = boxes[j]; if (b.x < o.x + o.w && o.x < b.x + b.w && b.y < o.y + o.h && o.y < b.y + b.h) return; }
      boxes.push(b);
      ctx.lineWidth = 3; ctx.strokeStyle = surface; ctx.lineJoin = 'round'; ctx.strokeText(label, b.x + 2, y);
      ctx.fillStyle = text; ctx.fillText(label, b.x + 2, y);
    });
  }

  function hit(px, py) {
    var best = -1, bd = 1e9;
    N.forEach(function (n, i) {
      if (!visible(i)) return;
      var d = Math.hypot(sx(n) - px, sy(n) - py), r = Math.max(radius(n) * Math.min(view.k, 1.6), 3.5) + 12;
      if (d < r && d < bd) { bd = d; best = i; }
    });
    return best;
  }
  function select(i, center) {
    selected = i;
    if (center && i != null) { view.x = W / 2 - N[i].x * view.k; view.y = H / 2 - N[i].y * view.k; }
    detail(); draw();
  }
  function detail() {
    var el = document.getElementById('detail');
    if (selected == null) { el.innerHTML = '<h2>Nenhum nó selecionado</h2><p class="note">Toque em um nó do grafo ou em um item da lista para ver descrição, fontes e a evidência de cada relação.</p>'; return; }
    var n = N[selected], h = '';
    h += '<div><span class="type">' + icon(n.g) + ' ' + esc(n.t) + ' · ' + esc(G[n.g]) + '</span><h2>' + esc(n.n) + '</h2></div>';
    if (n.d) h += '<p class="desc">' + esc(n.d) + '</p>';
    if (n.a.length) h += '<p class="src">Também citado como: ' + esc(n.a.join(', ')) + '</p>';
    h += '<p class="src">Fontes: ' + esc(n.s.join(' · ')) + '</p>';
    h += '<h2>' + adj[selected].length + ' relações</h2><ul class="rels">';
    adj[selected].slice().sort(function (a, b) { return L[b].w - L[a].w; }).forEach(function (i) {
      var l = L[i], out = l.s === selected, o = out ? l.t : l.s;
      h += '<li><div class="line">' + (out ? '' : '<button class="link" data-go="' + o + '">' + esc(N[o].n) + '</button>') +
        '<span class="pred">' + (out ? '' : '') + '— ' + esc(l.p) + ' →</span>' +
        (out ? '<button class="link" data-go="' + o + '">' + esc(N[o].n) + '</button>' : '<span>este nó</span>') +
        '<span class="badge">' + esc(l.m) + (l.pg ? ' · p.' + l.pg : '') + '</span></div>' +
        (l.e ? '<div class="ev">“' + esc(l.e) + '”</div>' : '') + '</li>';
    });
    el.innerHTML = h + '</ul>'; el.scrollTop = 0;
  }
  document.getElementById('detail').addEventListener('click', function (e) {
    var b = e.target.closest('[data-go]'); if (b) select(+b.getAttribute('data-go'), true);
  });

  // ponteiros: arrastar, pinça, toque
  var pts = {}, moved = 0, pinch = 0;
  cv.addEventListener('pointerdown', function (e) { cv.setPointerCapture(e.pointerId); pts[e.pointerId] = { x: e.offsetX, y: e.offsetY }; moved = 0; pinch = 0; });
  cv.addEventListener('pointermove', function (e) {
    var p = pts[e.pointerId], ids = Object.keys(pts);
    if (!p) {
      var h = hit(e.offsetX, e.offsetY);
      if (h >= 0 && e.pointerType === 'mouse') { tip.style.display = 'block'; tip.textContent = N[h].n + ' · ' + N[h].t; tip.style.left = Math.min(e.offsetX + 12, W - 200) + 'px'; tip.style.top = (e.offsetY + 14) + 'px'; cv.style.cursor = 'pointer'; }
      else { tip.style.display = 'none'; cv.style.cursor = 'grab'; }
      return;
    }
    if (ids.length === 1) { view.x += e.offsetX - p.x; view.y += e.offsetY - p.y; moved += Math.abs(e.offsetX - p.x) + Math.abs(e.offsetY - p.y); }
    p.x = e.offsetX; p.y = e.offsetY;
    if (ids.length === 2) {
      var a = pts[ids[0]], b = pts[ids[1]], d = Math.hypot(a.x - b.x, a.y - b.y);
      if (pinch) zoom(d / pinch, (a.x + b.x) / 2, (a.y + b.y) / 2);
      pinch = d; moved = 99;
    }
    draw();
  });
  function up(e) {
    if (pts[e.pointerId] && moved < 6 && Object.keys(pts).length === 1) { var h = hit(e.offsetX, e.offsetY); select(h >= 0 ? h : null, false); }
    delete pts[e.pointerId]; pinch = 0;
  }
  cv.addEventListener('pointerup', up); cv.addEventListener('pointercancel', function (e) { delete pts[e.pointerId]; pinch = 0; });
  cv.addEventListener('pointerleave', function () { tip.style.display = 'none'; });
  cv.addEventListener('wheel', function (e) { e.preventDefault(); zoom(e.deltaY < 0 ? 1.15 : 1 / 1.15, e.offsetX, e.offsetY); draw(); }, { passive: false });
  function zoom(f, cx, cy) {
    var k = Math.max(0.15, Math.min(6, view.k * f)); f = k / view.k;
    view.x = cx - (cx - view.x) * f; view.y = cy - (cy - view.y) * f; view.k = k;
  }
  document.getElementById('zin').onclick = function () { zoom(1.35, W / 2, H / 2); draw(); };
  document.getElementById('zout').onclick = function () { zoom(1 / 1.35, W / 2, H / 2); draw(); };
  document.getElementById('fit').onclick = function () { fit(); };
  document.getElementById('q').addEventListener('input', function (e) { query = e.target.value.trim().toLowerCase(); list(); draw(); });

  function legend() {
    var counts = G.map(function () { return 0; }); N.forEach(function (n) { counts[n.g]++; });
    document.getElementById('legend').innerHTML = G.map(function (g, i) {
      return '<button class="chip" aria-pressed="' + (!hidden[i]) + '" data-g="' + i + '">' + icon(i) + esc(g) + ' <span class="type">' + counts[i] + '</span></button>';
    }).join('');
  }
  document.getElementById('legend').addEventListener('click', function (e) {
    var b = e.target.closest('[data-g]'); if (!b) return;
    var g = +b.getAttribute('data-g'); hidden[g] = !hidden[g];
    if (selected != null && hidden[N[selected].g]) selected = null;
    legend(); list(); detail(); draw();
  });
  function list() {
    var rows = N.map(function (n, i) { return i; }).filter(function (i) { return visible(i) && matches(N[i]); })
      .sort(function (a, b) { return N[b].k - N[a].k || N[a].n.localeCompare(N[b].n); });
    document.getElementById('list').innerHTML = rows.map(function (i) {
      var n = N[i];
      return '<button class="row" data-go="' + i + '">' + icon(n.g) + '<span class="nm">' + esc(n.n) + '</span><span class="ty">' + esc(n.t) + ' · ' + n.k + '</span></button>';
    }).join('') || '<p class="note">Nenhuma entidade corresponde à busca.</p>';
  }
  document.getElementById('list').addEventListener('click', function (e) {
    var b = e.target.closest('[data-go]'); if (!b) return;
    select(+b.getAttribute('data-go'), true); cv.scrollIntoView({ block: 'center', behavior: 'smooth' });
  });

  function summary() {
    var s = D.stats;
    var tiles = [[s.entidades, 'entidades'], [s.relacoes, 'relações'], [s.prov + '%', 'itens com fonte rastreável'], [s.orfas + '%', 'entidades sem relação']];
    document.getElementById('tiles').innerHTML = tiles.map(function (t) { return '<div class="tile"><b>' + esc(t[0]) + '</b><span>' + t[1] + '</span></div>'; }).join('');
    var h = '<p class="note">Origem das relações: ' + Object.keys(s.metodos).map(function (k) { return '<b>' + s.metodos[k] + '</b> ' + esc(k); }).join(' · ') + '.</p>';
    var rej = Object.keys(s.rejeicoes);
    h += '<p class="note">' + s.fusoes + ' formas de nome fundidas na resolução de entidades. ' +
      (rej.length ? 'Rejeições: ' + rej.map(function (k) { return s.rejeicoes[k] + ' ' + esc(k.replace(/_/g, ' ')); }).join(', ') + '.' : 'Nenhum candidato rejeitado na validação.') + '</p>';
    h += '<p class="note">' + s.componentes + ' componentes conexos; o maior reúne ' + s.maior + ' entidades.</p>';
    if (s.ilegiveis.length) h += '<p class="note">Trechos sem texto legível, candidatos a OCR: ' + esc(s.ilegiveis.join(', ')) + '.</p>';
    if (D.compare.length) {
      var cols = Object.keys(D.compare[0]);
      h += '<div class="scroll"><table><thead><tr>' + cols.map(function (c) { return '<th>' + esc(c) + '</th>'; }).join('') + '</tr></thead><tbody>' +
        D.compare.map(function (r) { return '<tr>' + cols.map(function (c) { return '<td>' + esc(r[c]) + '</td>'; }).join('') + '</tr>'; }).join('') + '</tbody></table></div>';
    }
    document.getElementById('quality').innerHTML = h;
  }

  summary(); legend(); list(); detail();
  new ResizeObserver(resize).observe(cv);
  resize(); fit();
  if (document.fonts && document.fonts.ready) document.fonts.ready.then(draw);
  new MutationObserver(draw).observe(document.documentElement, { attributes: true, attributeFilter: ['data-theme'] });
  matchMedia('(prefers-color-scheme: dark)').addEventListener('change', draw);
})();
</script>
</body>
</html>
"""
