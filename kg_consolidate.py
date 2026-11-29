"""
kg_consolidate.py — consolidação entre documentos para o kg_compiler.

Problema: o mesmo assunto aparece em arquivos diferentes, com nomes diferentes e conteúdo
complementar (ou contraditório). A resolução léxica do kg_compiler só une nomes parecidos,
então o grafo fica com vários nós para a mesma coisa, cada um enxergando um documento.

O que esta etapa faz, sobre uma KnowledgeBase já validada:
  1. gera candidatos a "mesma entidade" por sinais independentes da grafia exata:
     nome contido no outro, valores de atributo iguais, vizinhos em comum, mesmo papel
     (mesma relação com o mesmo nó), apelido declarado no texto, parênteses "A (B)" e,
     se houver, similaridade de embeddings;
  2. bloqueia pares que a própria fonte mostra serem distintos (linhas diferentes da mesma
     tabela, relação direta entre os dois, números diferentes no nome);
  3. funde sozinha só o que a fonte declara (apelido explícito, nome qualificado pelo tipo
     da coluna); o resto vai para um juiz (LLM) ou fica listado como sugestão;
  4. junta descrições por documento, proveniência e atributos, e aponta divergências.

Sem `judge` nem `embed`, só as fusões declaradas pela fonte acontecem. Nada aqui roda se
`build_knowledge_base` não for chamado com consolidate/judge/embed.
"""
from __future__ import annotations

import copy
import re
import unicodedata
from collections import Counter, defaultdict
from typing import Callable

from kg_compiler import (Entity, KnowledgeBase, Relation, _flat, _key, _parse_json, _ratio,
                         _value_parts, compose_description, find_conflicts, quality_report)

GENERIC_TYPES = {"concept", "term", "record", "conceito", "termo"}
NEVER_MERGE_TYPES = {"table", "figure"}
EQUIVALENCE_PREDICATES = {"alias_of", "also_known_as", "same_as", "aka", "tambem_chamado_de",
                          "conhecido_como", "equivale_a", "sinonimo_de"}
_STOP = {"de", "da", "do", "das", "dos", "e", "a", "o", "em", "para", "of", "the", "for", "and", "in", "on",
         "s.a.", "sa", "ltda", "inc"}
_CUE = (r"(?:também\s+(?:chamad|conhecid)[oa]s?\s+(?:de|como|por)|conhecid[oa]s?\s+como|ou\s+simplesmente|"
        r"doravante|vulgo|apelidad[oa]s?\s+de|a\.?k\.?a\.?|also\s+(?:known|referred\s+to)\s+as|"
        r"hereinafter(?:\s+referred\s+to\s+as)?|or\s+simply)")
_LEAD = r"\s*[\"“'‘]?(?:[oa]s?\s+|the\s+)?"


def _tokens(key: str) -> frozenset:
    return frozenset(w for w in re.split(r"[^\w*]+", key) if w and w not in _STOP)


def _strip_accents(text: str) -> str:
    return "".join(ch for ch in unicodedata.normalize("NFD", text) if unicodedata.category(ch) != "Mn")


class _Cluster:
    """Perfil agregado de um grupo de entidades já consideradas a mesma."""

    def __init__(self, root: str, members: list[Entity]):
        self.root, self.members = root, members
        self.forms = list(dict.fromkeys(f for e in members for f in [e.name] + e.aliases))
        self.keys = {_key(f) for f in self.forms if _key(f)}
        self.tokens = [(k, _tokens(k)) for k in self.keys]
        self.types = Counter(e.type.casefold() for e in members)
        self.docs = {p.doc for e in members for p in e.provenance}
        self.row_tables = {p.chunk_id for e in members for p in e.provenance
                           if p.method == "table" and " row " in f" {p.evidence} " and "col " not in p.evidence}
        self.table_types = {e.type for e in members if any(p.method == "table" for p in e.provenance)}
        self.values = set()
        for e in members:
            for a in e.attributes:
                num, _, text = _value_parts(a["value"])
                if num is not None and num >= 100:
                    self.values.add(f"{num:g}")
                elif num is None and len(text) >= 6:
                    self.values.add(text)
        self.neighbors: set = set()

    def profile(self, name_of: dict) -> dict:
        facets: dict[str, str] = {}
        for e in self.members:
            for doc, text in (e.facets or {next(iter({p.doc for p in e.provenance}), "?"): e.description}).items():
                facets[doc] = (facets.get(doc, "") + " " + text).strip()[:500]
        return {
            "name": self.members[0].name, "aliases": self.forms[1:8], "type": self.types.most_common(1)[0][0],
            "docs": sorted(self.docs), "description": facets,
            "attributes": [(a["name"], a["value"], a["doc"]) for e in self.members for a in e.attributes][:12],
            "neighbors": sorted(name_of[n] for n in self.neighbors)[:12],
            "evidence": [p.evidence for e in self.members for p in e.provenance if p.evidence][:3],
        }


def llm_judge(llm: Callable[[str], str]) -> Callable[[dict, dict], bool]:
    """Transforma uma função prompt -> texto em juiz de fusão. Na dúvida, o juiz deve dizer não."""

    def side(tag: str, p: dict) -> str:
        desc = " ".join(f"[{d}] {t}" for d, t in p["description"].items())
        attrs = "; ".join(f"{n}={v} [{d}]" for n, v, d in p["attributes"])
        return (f"{tag}: nome={p['name']!r}; outros nomes={p['aliases']}; tipo={p['type']}; "
                f"documentos={p['docs']}\n   descrição: {desc or '-'}\n   atributos: {attrs or '-'}\n"
                f"   ligado a: {', '.join(p['neighbors']) or '-'}")

    def judge(a: dict, b: dict) -> bool:
        prompt = ("Duas entidades foram extraídas de documentos que tratam do mesmo assunto com palavras "
                  "diferentes. Decida se são O MESMO objeto do mundo real.\n"
                  "Não basta serem do mesmo tipo, uma ser parte da outra, ou estarem relacionadas. "
                  "Na dúvida, responda false.\n"
                  'Responda apenas JSON: {"same": true|false, "reason": "..."}\n\n'
                  + side("A", a) + "\n" + side("B", b))
        judge.last_failed = False
        try:
            return bool(_parse_json(llm(prompt)).get("same"))
        except Exception:
            judge.last_failed = True                             # quem guarda decisões não grava esta
            return False
    judge.last_failed = False
    return judge


def consolidate_entities(kb: KnowledgeBase, judge: Callable[[dict, dict], bool] | None = None,
                         embed: Callable[[list[str]], list] | None = None,
                         summarize: Callable[[str, dict], str] | None = None,
                         embed_threshold: float = 0.8, max_judge_calls: int = 300,
                         max_rounds: int = 3, never: list | None = None) -> KnowledgeBase:
    """Devolve uma nova KnowledgeBase com as entidades equivalentes fundidas e auditadas.
    `never`: pares de nomes que uma pessoa mandou manter separados; não são fundidos nem julgados."""
    parent = {n: n for n in kb.entities}
    apart = [(_key(a), _key(b)) for a, b in (never or [])]

    def find(x: str) -> str:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    flat_chunks = [(c, _flat(c.text)) for c in kb.chunks]
    negatives: set = set()                                        # pares que o juiz recusou
    log = {"fusoes": [], "recusados": [], "bloqueados": [], "nao_julgados": [], "julgados": 0}
    asked = 0

    for _ in range(max_rounds):
        groups: dict[str, list[Entity]] = defaultdict(list)
        for n, e in kb.entities.items():
            groups[find(n)].append(e)
        clusters = {r: _Cluster(r, m) for r, m in groups.items()}
        name_of = {r: c.members[0].name for r, c in clusters.items()}
        direct: dict[frozenset, set] = defaultdict(set)
        roles: dict[tuple, set] = defaultdict(set)               # (predicado, sentido, outro nó) -> quem
        for r in kb.relations:
            a, b = find(r.src), find(r.tgt)
            if a != b:
                clusters[a].neighbors.add(b)
                clusters[b].neighbors.add(a)
                direct[frozenset((a, b))].add(r.predicate)
                roles[(r.predicate, "->", b)].add(a)
                roles[(r.predicate, "<-", a)].add(b)

        # ---- candidatos por índice invertido (sem comparar todos contra todos) ----
        cand: dict[frozenset, dict] = defaultdict(dict)

        def propose(a: str, b: str, signal: str, value) -> None:
            if a != b:
                cand[frozenset((a, b))][signal] = value

        index: dict[tuple, set] = defaultdict(set)
        for r, c in clusters.items():
            for _, toks in c.tokens:
                for tk in toks:
                    index[("tok", _strip_accents(tk))].add(r)
            for v in c.values:
                index[("val", v)].add(r)
            for n in c.neighbors:
                index[("nbr", n)].add(r)
        limit = max(12, len(clusters) // 20)                     # chave comum demais não discrimina
        for (kind, _), rs in index.items():
            if len(rs) < 2 or len(rs) > limit:
                continue
            rs = sorted(rs)
            for i, a in enumerate(rs):
                for b in rs[i + 1:]:
                    ca, cb = clusters[a], clusters[b]
                    if kind == "tok":
                        best = 0.0
                        for ka, ta in ca.tokens:
                            for kb_, tb in cb.tokens:
                                sa, sb = {_strip_accents(x) for x in ta}, {_strip_accents(x) for x in tb}
                                inter = len(sa & sb)
                                if not inter:
                                    continue
                                contain = inter / min(len(sa), len(sb))
                                best = max(best, _ratio(ka, kb_) / 100, 0.9 if contain == 1 else 0.0)
                        if best >= 0.85:
                            propose(a, b, "nome", round(best, 2))
                    elif kind == "val":
                        shared = ca.values & cb.values
                        propose(a, b, "valores_iguais", sorted(shared)[:3])
                    else:
                        shared = ca.neighbors & cb.neighbors
                        union = ca.neighbors | cb.neighbors
                        if len(shared) >= 2 and len(shared) / len(union) >= 0.34:
                            propose(a, b, "vizinhos_comuns", sorted(name_of[n] for n in shared)[:3])

        # mesmo papel: a mesma relação com o mesmo nó, e ao menos uma palavra do nome em comum
        for (pred, _, other), rs in roles.items():
            if 2 <= len(rs) <= 4:
                for a, b in ((x, y) for i, x in enumerate(sorted(rs)) for y in sorted(rs)[i + 1:]):
                    ta = {_strip_accents(w) for _, t in clusters[a].tokens for w in t}
                    tb = {_strip_accents(w) for _, t in clusters[b].tokens for w in t}
                    if ta & tb:
                        propose(a, b, "mesmo_papel", f"{pred} {name_of[other]}")

        # nome qualificado pelo tipo da coluna: "Ouro" (coluna Categoria) = "Categoria Ouro"
        by_key = {k: r for r, c in clusters.items() for k in c.keys}
        for r, c in clusters.items():
            for t in c.table_types:
                for k in list(c.keys):
                    other = by_key.get(_key(f"{t} {k}"))
                    if other and other != r:
                        propose(r, other, "nome_qualificado_pelo_tipo", f"{t} + {k}")

        # apelido declarado no texto e parênteses "A (B)"
        for chunk, text in flat_chunks:
            present = [(f, r) for r, c in clusters.items() for f in (_flat(x) for x in c.forms)
                       if len(f) >= 3 and f in text]
            for fa, ra in present:
                for fb, rb in present:
                    if ra == rb or fa == fb:
                        continue
                    m = re.search(re.escape(fa) + r"\W{0,4}(?:\(\s*)?" + _CUE + _LEAD + re.escape(fb) + r"(?!\w)", text)
                    if m:
                        propose(ra, rb, "apelido_declarado", f"{chunk.doc}: “{m.group(0)}”")
                    elif re.search(re.escape(fa) + r"\s*\(\s*" + re.escape(fb) + r"\s*\)", text):
                        propose(ra, rb, "parenteses", f"{chunk.doc}: “{fa} ({fb})”")

        for pair, preds in direct.items():
            if preds & EQUIVALENCE_PREDICATES:
                a, b = tuple(pair)
                propose(a, b, "relacao_de_equivalencia", sorted(preds & EQUIVALENCE_PREDICATES))

        if embed is not None and len(clusters) > 1:
            import numpy as np
            roots = list(clusters)
            texts = [f"{clusters[r].members[0].name}. " + " ".join(e.description for e in clusters[r].members)[:600]
                     for r in roots]
            v = np.asarray(embed(texts), dtype=float)
            v /= np.linalg.norm(v, axis=1, keepdims=True) + 1e-9
            sim = v @ v.T
            for i, j in zip(*np.where(np.triu(sim, 1) >= embed_threshold)):
                propose(roots[i], roots[j], "embedding", round(float(sim[i, j]), 2))

        # ---- travas: o que a própria fonte mostra ser distinto ----
        def blocked(a: str, b: str, signals: dict) -> str | None:
            ca, cb = clusters[a], clusters[b]
            na, nb = {_key(f) for f in ca.forms}, {_key(f) for f in cb.forms}
            if any((x in na and y in nb) or (x in nb and y in na) for x, y in apart):
                return "correção manual: manter separados"
            if set(ca.types) & NEVER_MERGE_TYPES or set(cb.types) & NEVER_MERGE_TYPES:
                return "tabela/figura não se funde"
            if ("person" in ca.types) != ("person" in cb.types) and "person" in set(ca.types) | set(cb.types):
                return "pessoa x não-pessoa"
            if ca.row_tables & cb.row_tables:
                return "linhas distintas da mesma tabela"
            da = {tuple(re.findall(r"\d+", k)) for k in ca.keys}
            db = {tuple(re.findall(r"\d+", k)) for k in cb.keys}
            if (da - {()}) and (db - {()}) and not (da & db):
                return "números diferentes no nome"
            preds = direct.get(frozenset((a, b)), set())
            if preds and not (preds & EQUIVALENCE_PREDICATES) and "apelido_declarado" not in signals:
                return f"a fonte relaciona os dois como coisas distintas ({', '.join(sorted(preds))})"
            if any(frozenset((x.name, y.name)) in negatives for x in ca.members for y in cb.members):
                return "juiz já recusou"
            return None

        def score(signals: dict) -> float:
            return (0.5 * float(signals.get("nome", 0)) + 0.3 * ("valores_iguais" in signals)
                    + 0.2 * ("vizinhos_comuns" in signals) + 0.3 * float(signals.get("embedding", 0))
                    + 0.3 * ("mesmo_papel" in signals)
                    + 0.4 * ("parenteses" in signals))

        merged_now = 0
        ordered = sorted(cand.items(), key=lambda kv: (-score(kv[1]), sorted(kv[0])))
        for pair, signals in ordered:
            a, b = sorted(pair)
            if find(a) == find(b):
                continue
            why = blocked(a, b, signals)
            names = sorted((name_of[a], name_of[b]))
            if why:
                if why != "juiz já recusou" and names not in [x["par"] for x in log["bloqueados"]]:
                    log["bloqueados"].append({"par": names, "motivo": why, "sinais": signals})
                continue
            declared = [s for s in ("apelido_declarado", "nome_qualificado_pelo_tipo", "relacao_de_equivalencia")
                        if s in signals]
            if declared:
                reason = "declarado na fonte: " + declared[0]
            elif judge is None:
                if names not in [x["par"] for x in log["nao_julgados"]]:
                    log["nao_julgados"].append({"par": names, "sinais": signals})
                continue
            elif asked >= max_judge_calls:
                continue
            else:
                asked += 1
                log["julgados"] += 1
                if not judge(clusters[a].profile(name_of), clusters[b].profile(name_of)):
                    negatives.update(frozenset((x.name, y.name))
                                     for x in clusters[a].members for y in clusters[b].members)
                    log["recusados"].append({"par": names, "sinais": signals})
                    continue
                reason = "confirmado pelo juiz"
            parent[find(b)] = find(a)
            merged_now += 1
            log["fusoes"].append({"par": names, "motivo": reason, "sinais": signals})
        if not merged_now:
            break
    # sugestões que acabaram resolvidas em rodada posterior saem da lista
    log["nao_julgados"] = [x for x in log["nao_julgados"]
                           if find(_by_name(kb, x["par"][0])) != find(_by_name(kb, x["par"][1]))]
    return _rebuild(kb, find, log, summarize)


def _by_name(kb: KnowledgeBase, name: str) -> str:
    if name in kb.entities:
        return name
    return next(n for n, e in kb.entities.items() if name in e.aliases)


def _rebuild(kb: KnowledgeBase, find, log: dict, summarize) -> KnowledgeBase:
    groups: dict[str, list[Entity]] = defaultdict(list)
    for n, e in kb.entities.items():
        groups[find(n)].append(e)
    canon: dict[str, str] = {}
    entities: dict[str, Entity] = {}
    for members in groups.values():
        if len(members) == 1:
            e = copy.deepcopy(members[0])
        else:
            # nome canônico: o mais citado; empate, o mais longo
            head = max(members, key=lambda m: (len(m.provenance), len(m.name)))
            votes: Counter = Counter()
            for m in members:
                votes[m.type] += len(m.provenance) * (1 if m.type.casefold() in GENERIC_TYPES else 2)
            e = Entity(head.name, votes.most_common(1)[0][0])
            for m in members:
                for f in [m.name] + m.aliases:
                    if f != e.name and f not in e.aliases:
                        e.aliases.append(f)
                e.provenance += copy.deepcopy(m.provenance)
                e.attributes += copy.deepcopy(m.attributes)
                facets = m.facets or ({m.provenance[0].doc: m.description} if m.provenance and m.description else {})
                for doc, text in facets.items():
                    cur = e.facets.get(doc, "")
                    if text and text not in cur:
                        e.facets[doc] = (cur + " " + text).strip()
            e.description = (compose_description(e.facets) if len(e.facets) > 1
                             else next(iter(e.facets.values()), head.description))
        if summarize and len(e.facets) > 1:
            e.description = summarize(e.name, e.facets)
        entities[e.name] = e
        for m in members:
            canon[m.name] = e.name

    merged: dict[tuple, Relation] = {}
    dropped = 0
    for r in kb.relations:
        s, t = canon[r.src], canon[r.tgt]
        if s == t:
            dropped += 1                                         # relação entre dois nomes da mesma coisa
            continue
        key = (s, r.predicate, t)
        if key in merged:
            m = merged[key]
            m.weight += r.weight
            m.confidence = max(m.confidence, r.confidence)
            m.provenance += copy.deepcopy(r.provenance)
        else:
            merged[key] = Relation(s, t, r.predicate, r.description, r.weight, r.confidence,
                                   copy.deepcopy(r.provenance))
    new = KnowledgeBase(kb.chunks, entities, list(merged.values()), kb.schema, {})
    old = kb.report
    raw = old.get("candidatos_brutos", {})
    new.report = quality_report(new, Counter(old.get("rejeicoes", {})), old.get("fusoes_de_entidades", 0),
                                raw.get("entidades", 0), raw.get("relacoes", 0),
                                old.get("arquivos_ignorados", []), old.get("falhas_de_llm", 0))
    for k in ("entidades_podadas", "trechos_ilegiveis", "extrator_de_texto", "segundos", "visao",
              "erros_de_llm", "falha_ao_induzir_schema", "linhas_de_borda_removidas",
              "chamadas_ao_llm_por_passo", "registro", "como_as_relacoes_foram_resolvidas", "tabelas", "perfis", "predicados",
              "figuras", "reaproveitado_do_estado", "laco_de_cobertura", "portoes", "documentos_para_revisao", "ingestao", "ordem_das_paginas"):
        if k in old:
            new.report[k] = old[k]
    log["entidades_antes"], log["entidades_depois"] = len(kb.entities), len(entities)
    log["relacoes_internas_removidas"] = dropped
    new.report["consolidacao"] = log
    new.report["entidades_multi_documento"] = sum(len({p.doc for p in e.provenance}) > 1 for e in entities.values())
    new.report["divergencias"] = find_conflicts(new)
    return new
