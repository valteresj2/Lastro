"""
kg_registry.py — extração em três passos com registro global de entidades (fase 1 do projeto em
docs/projeto_extracao_por_perfis.md).

  1. coleta de menções : por trecho, só os nomes das entidades (barato, sem relações);
  2. registro          : agrupa os nomes em entidades do documento inteiro, com um resumo de cada uma;
  3. extração          : por trecho, com a fatia relevante do registro. Cada ponta de uma relação é
                         {menção literal do trecho, id do registro}; assim "o pai" pode ser ligado a
                         Miguel mesmo quando o nome não está no trecho.

O validador continua exigindo texto literal: a menção e a evidência precisam estar no trecho, e o id
precisa ser um dos oferecidos. Saída: a mesma KnowledgeBase do kg_compiler (adaptadores, página HTML e
medir.py funcionam sem mudança).

Tabelas não passam por LLM: o TableExtractor do kg_compiler lê linhas e células, e os nomes das linhas
entram no mesmo registro, de modo que a entidade da planilha e a do texto viram um nó só.

Limites desta fase: figuras ficam de fora e são contadas no relatório; o registro é gravado em disco,
mas ainda não é reaproveitado entre execuções.
"""
from __future__ import annotations

import hashlib
import json
import re
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable, Iterable

from kg_compiler import (PARSERS, Chunk, Entity, KnowledgeBase, LLMExtractor, Provenance, Relation, Schema,
                         TableExtractor, _confidence, _flat, _iter_files, _key, _partial, _slug, _as_list,
                         build_chunks, find_conflicts, quality_report)

TOP_TYPES = ["Pessoa", "Organização", "Lugar", "Evento", "Documento", "Produto", "Conceito", "Regra",
             "Valor", "Outro"]
_TITLES = {"senhor", "senhora", "sr", "sra", "d", "dona", "dom", "dr", "dra", "doutor", "doutora", "sinhá",
           "sinha", "sinhô", "sinho", "siô", "sio", "mr", "mrs", "ms"}
_STOP = {"de", "da", "do", "das", "dos", "e", "a", "o", "em", "of", "the", "and", "in"}

MENTION_PROMPT = """Liste as entidades citadas no trecho de documento abaixo.

Tipos permitidos: {types}
Regras:
- "nome": o nome da entidade, copiado literalmente do trecho. Use nome próprio, sigla ou termo técnico
  que identifique a entidade em qualquer parte do documento.
- Lugar, evento, documento ou objeto central sem nome próprio: use o termo mais específico do trecho
  ("fazenda de Leôncio", "baile", "contrato de locação").
- Não liste pessoa citada só por parentesco, cargo ou tratamento ("o pai", "o senhor", "a moça"), nem
  pronomes.
- "outros_nomes": outros NOMES que o trecho usa para a mesma entidade (nome completo, sigla, apelido
  próprio, nome falso), copiados literalmente. Nunca descrições genéricas.
- "frase": uma frase curta do trecho, copiada literalmente, que diga quem ou o que é a entidade.
- Responda apenas com JSON:
{{"entidades":[{{"nome":"","tipo":"","outros_nomes":[],"frase":""}}]}}

Contexto (documento › seções): {context}
Trecho:
\"\"\"{text}\"\"\"
"""

SUMMARY_PROMPT = """Escreva em até duas frases quem ou o que é "{name}", usando só as frases abaixo, tiradas de
um documento. Não acrescente nada que não esteja nelas. Responda apenas com JSON: {{"resumo": ""}}

{sentences}
"""

SAME_PROMPT = """Dois nomes foram encontrados no mesmo documento. Decida se indicam A MESMA entidade.
- A mesma: nome completo e nome curto da mesma pessoa ("Leôncio Gomes da Fonseca" e "Leôncio"); o nome
  com e sem a palavra de categoria ou o tratamento ("vila de Campos" e "Campos", "cidade do Recife" e
  "Recife", "Dr. Geraldo" e "Geraldo"). Nesses casos responda true, a menos que as frases mostrem que
  são coisas diferentes.
- Diferentes: algo que pertence à outra, fica nela ou é parente dela ("fazenda de Campos" e "Campos",
  "pai de Leôncio" e "Leôncio", "casa de Isaura" e "Isaura").
Responda apenas com JSON: {{"same": true|false}}

A: {a} ({ta})
   {ea}
B: {b} ({tb})
   {eb}
"""

GATE_PROMPT = """Classifique entradas sem nome próprio encontradas em um documento. Para cada entrada numerada,
escolha uma classe:
- "mesma": em todas as frases mostradas, é outro modo de chamar UMA das entidades com nome da lista
  abaixo (por exemplo "a corte" para a capital do país, "a companhia" para a empresa do contrato).
  Informe em "id" o código dela.
- "especifica": o documento trata como um item único e identificável: um evento determinado, um
  documento determinado, um lugar determinado, ou um termo técnico, produto, regra ou conceito que o
  documento define ou usa como termo próprio do assunto.
- "generica": palavra comum. Pode indicar coisas diferentes a cada ocorrência, ou é sentimento, ideia
  abstrata, parte do corpo, ação, qualidade, cômodo, objeto qualquer, quantia solta, ou pessoa citada
  só pelo papel ("escrava", "feitor", "cliente").
Na dúvida entre "especifica" e "generica", responda "generica". Só use "mesma" quando tiver certeza.
Responda apenas com JSON: {{"itens":[{{"n":1,"classe":"","id":""}}]}}

Entidades com nome (código | nome | tipo | quem é):
{named}

Entradas:
{items}
"""

EXTRACT_PROMPT = """Você extrai relações e fatos de um trecho de documento e liga cada ponta a uma entidade do registro.

Registro (id | nome | tipo | quem é):
{registry}

Regras:
- Use somente o que está escrito no trecho. O registro serve só para identificar de quem se fala.
- Cada ponta de uma relação é {{"mencao": "...", "id": "..."}}: "mencao" é o texto do trecho que cita a
  entidade, copiado literalmente; "id" é o id dela no registro.
- A menção pode ser o nome ou uma descrição ("o pai", "seu senhor", "a cidade", "a empresa") quando o
  trecho, junto com o registro, deixa claro de quem se trata. Se não der para saber, não use a relação.
- Extraia:
  a) relações entre pessoas e organizações: parentesco, posse, afeto, conflito, hierarquia, negócio;
  b) relações de lugar: onde alguém ou algo está, mora, fica, nasce, vai, de onde vem ou foge;
  c) participação em eventos e uso, autoria ou destino de documentos e objetos.
- "evidence": citação literal e curta do trecho que sustenta a relação.
- "attributes": fatos pontuais de uma entidade (quantias, datas, cargos, prazos, idade), com "value"
  copiado literalmente do trecho.
- Prefira poucas relações certas a muitas duvidosas. Responda apenas com JSON:
{{"relations":[{{"source":{{"mencao":"","id":""}},"target":{{"mencao":"","id":""}},"predicate":"",
               "description":"","evidence":"","confidence":0.0}}],
  "attributes":[{{"entity":{{"mencao":"","id":""}},"name":"","value":"","evidence":""}}]}}

Contexto (documento › seções): {context}
Trecho:
\"\"\"{text}\"\"\"
"""


@dataclass
class RegistryEntry:
    id: str
    name: str
    names: list[str]
    top_type: str
    summary: str = ""
    mentions: int = 0
    docs: list[str] = field(default_factory=list)


def reg_key(name: str) -> str:
    """Chave de registro: a do kg_compiler, sem tratamento na frente ("D. Elvira" = "Elvira")."""
    words = _key(name).split()
    while len(words) > 1 and words[0].strip(".") in _TITLES:
        words = words[1:]
    return " ".join(w.strip(".") if w.strip(".") in _TITLES else w for w in words)


def _tokens(key: str) -> frozenset:
    # sem o "s" final: a chave do kg_compiler tira o plural só da última palavra ("campos", "vila de campo")
    return frozenset(w[:-1] if len(w) > 3 and w.endswith("s") else w
                     for w in re.split(r"[^\w*]+", key) if w and w not in _STOP and w not in _TITLES)


def _has(form: str, flat_text: str) -> bool:
    f = _flat(form)
    return len(f) >= 3 and re.search(r"(?<!\w)" + re.escape(f) + r"(?!\w)", flat_text) is not None


def load_chunks(paths: Iterable[str | Path], max_chunk_chars: int = 1400) -> tuple[list[Chunk], list[str]]:
    chunks: list[Chunk] = []
    skipped: list[str] = []
    for f in _iter_files(paths):
        parser = PARSERS.get(f.suffix.lower())
        if not parser:
            skipped.append(f.name)
            continue
        chunks += build_chunks(f.name, parser(f), max_chunk_chars)
    return chunks, skipped


class _Asker:
    """Chamadas ao LLM em paralelo, com as mesmas tentativas e contagem de falhas do LLMExtractor."""

    def __init__(self, llm: Callable[[str], str], workers: int):
        self.ex = LLMExtractor(llm, retries=1)
        self.workers = max(1, workers)
        self.failures = 0
        self.calls = 0

    def many(self, prompts: list[str]) -> list[dict | None]:
        if not prompts:
            return []
        with ThreadPoolExecutor(max_workers=self.workers) as pool:
            answers = list(pool.map(self.ex._ask, prompts))
        self.calls += len(prompts)
        self.failures += sum(a[0] is None for a in answers)
        if len(prompts) >= 5 and all(a[0] is None and a[2] for a in answers):
            raise RuntimeError(f"O LLM falhou em todas as {len(prompts)} chamadas; último erro: {answers[-1][1]}")
        return [a[0] for a in answers]


# --------------------------------------------------------------------------- #
# 1. Coleta de menções
# --------------------------------------------------------------------------- #
def collect_mentions(chunks: list[Chunk], ask: _Asker, rejected: Counter) -> list[dict]:
    """Uma lista de {chunk, nome, tipo, outros, frase}, já conferida contra o trecho."""
    prompts = [MENTION_PROMPT.format(types=", ".join(TOP_TYPES), context=c.context, text=c.text) for c in chunks]
    out: list[dict] = []
    for chunk, data in zip(chunks, ask.many(prompts)):
        flat = _flat(chunk.text)
        for e in _as_list((data or {}).get("entidades")):
            if not isinstance(e, dict):
                continue
            name = str(e.get("nome") or "").strip()
            if not name or len(name) > 120 or not reg_key(name):
                rejected["mencao_nome_invalido"] += 1
                continue
            if _flat(name) not in flat:
                rejected["mencao_fora_da_fonte"] += 1
                continue
            others = []
            for a in _as_list(e.get("outros_nomes")):
                a = str(a).strip() if isinstance(a, (str, int, float)) else ""
                if a and _flat(a) in flat and reg_key(a) and reg_key(a) != reg_key(name):
                    others.append(a)
                elif a:
                    rejected["outro_nome_fora_da_fonte"] += 1
            sentence = str(e.get("frase") or "").strip()
            if len(_flat(sentence)) < 8 or _flat(sentence) not in flat:
                pos = flat.find(_flat(name))                     # sem frase válida: o entorno do nome
                plain = re.sub(r"\s+", " ", re.sub(r"[*_`]", "", chunk.text))
                sentence = plain[max(0, pos - 80):pos + len(name) + 140].strip()
            top = str(e.get("tipo") or "Outro").strip()
            out.append({"chunk": chunk, "nome": name, "tipo": top if top in TOP_TYPES else "Outro",
                        "outros": others, "frase": sentence[:300]})
    return out


_TABLE_TYPES = {"Table": "Documento", "Person": "Pessoa", "Organization": "Organização", "Location": "Lugar",
                "Product": "Produto", "Event": "Evento", "Concept": "Conceito", "Term": "Conceito", "Law": "Regra"}


def table_facts(chunks: list[Chunk], lang: str = "pt") -> tuple[list[dict], list, int]:
    """Tabelas sem LLM, pelo TableExtractor do kg_compiler: as linhas e colunas entram como menções
    (para o registro reconhecer a mesma entidade no texto e na planilha) e as células como relações
    e atributos com a coordenada de origem."""
    extractor, schema = TableExtractor(lang), Schema(entity_types=list(TOP_TYPES))
    mentions: list[dict] = []
    relations: list = []
    for c in chunks:
        ents, rels = extractor.extract(c, schema)
        by_name: dict[str, dict] = {}
        for e in ents:
            if e.alias_of:
                continue
            m = by_name.get(e.name)
            if m is None:
                top = e.type if e.type in TOP_TYPES else _TABLE_TYPES.get(e.type, "Outro")
                m = by_name[e.name] = {"chunk": c, "nome": e.name, "tipo": top, "outros": [],
                                       "frase": (e.description or e.evidence)[:300], "method": "table",
                                       "evidence": e.evidence, "attributes": []}
                mentions.append(m)
            m["attributes"] += e.attributes
        for e in ents:                                           # "Tabela 2" como outro nome da tabela
            if e.alias_of in by_name and reg_key(e.name):
                by_name[e.alias_of]["outros"].append(e.name)
        relations += rels
    return [m for m in mentions if reg_key(m["nome"])], relations, len(chunks)


# --------------------------------------------------------------------------- #
# 2. Registro
# --------------------------------------------------------------------------- #
def _is_proper(form: str) -> bool:
    """Tem nome próprio, sigla ou número: alguma palavra com maiúscula ou dígito."""
    return any(w[:1].isupper() or any(ch.isdigit() for ch in w) for w in re.split(r"[^\w]+", form) if w)


def build_registry(mentions: list[dict], ask: _Asker, log: dict, summarize_from: int = 3, max_judge: int = 200,
                   gate_batch: int = 25, gate_named: int = 40) -> tuple[dict[str, RegistryEntry], dict[str, str]]:
    """Devolve (id -> entrada, chave de nome -> id)."""
    parent: dict[str, str] = {}

    def find(x: str) -> str:
        parent.setdefault(x, x)
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    forms: dict[str, Counter] = defaultdict(Counter)
    types: dict[str, Counter] = defaultdict(Counter)
    seen: dict[str, list[dict]] = defaultdict(list)
    owners: dict[str, set] = defaultdict(set)
    in_table = {reg_key(m["nome"]) for m in mentions if m.get("method") == "table"}
    for m in mentions:
        k = reg_key(m["nome"])
        find(k)
        forms[k][m["nome"]] += 1
        types[k][m["tipo"]] += 1
        seen[k].append(m)
        for a in m["outros"]:
            owners[reg_key(a)].add(k)
            forms[reg_key(a)][a] += 0
    # outro nome declarado só funde se todos os que o declaram já forem a mesma entidade
    pending = dict(owners)
    while True:
        done = [ak for ak, ks in pending.items() if len({find(k) for k in ks}) == 1]
        if not done:
            break
        for ak in done:
            parent[find(ak)] = find(next(iter(pending.pop(ak))))
    log["outros_nomes_ambiguos"] = sorted(pending)

    def clusters() -> dict[str, list[str]]:
        groups: dict[str, list[str]] = defaultdict(list)
        for k in forms:
            groups[find(k)].append(k)
        return groups

    def top_type(keys: list[str]) -> str:
        votes: Counter = Counter()
        for k in keys:
            votes.update({t: n for t, n in types[k].items() if t != "Outro"})
        return votes.most_common(1)[0][0] if votes else "Outro"

    def evidence(keys: list[str], n: int) -> list[str]:
        return list(dict.fromkeys(m["frase"] for k in keys for m in seen[k]))[:n]

    # candidatos a "mesmo nome": um nome contido no outro, mesmo tipo, mesmos números
    groups = clusters()
    index: dict[str, set] = defaultdict(set)
    for root, keys in groups.items():
        for k in keys:
            for tk in _tokens(k):
                index[tk].add(root)
    pairs: set = set()
    for tk, roots in index.items():
        if not 2 <= len(roots) <= 8:
            continue
        for a in roots:
            for b in roots:
                # linha de tabela não tem tipo confiável: compara com nome de qualquer tipo
                if a < b and (top_type(groups[a]) == top_type(groups[b])
                              or any(k in in_table for k in groups[a] + groups[b])):
                    if any(ta and tb and (ta <= tb or tb <= ta)
                           and re.findall(r"\d+", ka) == re.findall(r"\d+", kb)
                           for ka in groups[a] for kb in groups[b]
                           for ta, tb in [(_tokens(ka), _tokens(kb))]):
                        pairs.add((a, b))
    ordered = sorted(pairs)[:max_judge]

    def label(root: str) -> str:
        return max((f for k in groups[root] for f in forms[k]), key=lambda f: sum(forms[k][f] for k in groups[root]))

    prompts = [SAME_PROMPT.format(a=label(a), ta=top_type(groups[a]), ea=" | ".join(evidence(groups[a], 3)),
                                  b=label(b), tb=top_type(groups[b]), eb=" | ".join(evidence(groups[b], 3)))
               for a, b in ordered]
    log["pares_julgados"] = len(ordered)
    log["fusoes_pelo_juiz"] = []
    log["descartadas_por_fusao_ambigua"] = []
    dropped: set = set()

    def within(x: str, y: str) -> bool:                          # palavra comum x contida no nome y
        return (not any(_is_proper(f) for k in groups[x] for f in forms[k])
                and any(_tokens(kx) < _tokens(ky) for kx in groups[x] for ky in groups[y]))

    verdicts = [(a, b, bool(data and data.get("same") is True)) for (a, b), data in zip(ordered, ask.many(prompts))]
    votes: dict[str, set] = defaultdict(set)
    for a, b, same in verdicts:
        for x, y in ((a, b), (b, a)):
            if within(x, y):
                votes[x].add(same)
    # "casamento" é o mesmo que "casamento de Leôncio" mas não que "casamento de seu filho": não nomeia
    # uma coisa só, então não é fundida a nenhum dos dois e sai do registro
    for x in sorted(x for x, v in votes.items() if len(v) == 2):
        dropped.update(groups[x])
        log["descartadas_por_fusao_ambigua"].append(label(x))
    for a, b, same in verdicts:
        if same and groups[a][0] not in dropped and groups[b][0] not in dropped:
            log["fusoes_pelo_juiz"].append([label(a), label(b)])
            parent[find(b)] = find(a)

    # portão: entrada sem nome próprio é a mesma que uma com nome, é um item específico ou é palavra comum
    groups = clusters()
    n_seen = {root: sum(len(seen[k]) for k in keys) for root, keys in groups.items()}
    live = sorted((r for r in groups if n_seen[r] and groups[r][0] not in dropped), key=lambda r: (-n_seen[r], r))
    proper =[r for r in live if any(k in in_table or any(_is_proper(f) for f in forms[k])    # dado de tabela fica
                                     for k in groups[r])]
    common = [r for r in live if r not in set(proper)]
    codes = {f"N{i + 1}": r for i, r in enumerate(proper[:gate_named])}
    named = "\n".join(f"{code} | {label(r)} | {top_type(groups[r])} | {' '.join(evidence(groups[r], 1))[:160]}"
                      for code, r in codes.items())
    batches = [common[i:i + gate_batch] for i in range(0, len(common), gate_batch)]
    prompts = [GATE_PROMPT.format(named=named or "(nenhuma)", items="\n".join(
        f"{n + 1}. {label(r)} ({top_type(groups[r])}): " + " | ".join(s[:160] for s in evidence(groups[r], 3))
        for n, r in enumerate(batch))) for batch in batches]
    log.update({"sem_nome_proprio": len(common), "chamadas_do_portao": len(batches), "descartadas_por_serem_genericas": [],
                "fusoes_pelo_portao": [], "sem_resposta_do_portao": 0})
    for batch, data in zip(batches, ask.many(prompts)):
        verdict = {}
        for it in _as_list((data or {}).get("itens")):
            if isinstance(it, dict) and str(it.get("n")).isdigit():
                verdict[int(it["n"])] = it
        for n, r in enumerate(batch):
            it = verdict.get(n + 1)
            kind = str((it or {}).get("classe") or "").strip().lower()
            target = codes.get(str((it or {}).get("id") or "").strip())
            if kind.startswith("gener"):
                dropped.update(groups[r])
                log["descartadas_por_serem_genericas"].append(label(r))
            elif kind == "mesma" and target:
                # "casa" dentro de "casa de Isaura" e de "casa de Álvaro": não dá para saber qual é
                inside = {p for p in proper for k in groups[r] for kp in groups[p]
                          if _tokens(k) and _tokens(k) <= _tokens(kp)}
                if len(inside) >= 2:
                    dropped.update(groups[r])
                    log["descartadas_por_fusao_ambigua"].append(label(r))
                    continue
                log["fusoes_pelo_portao"].append([label(r), label(target)])
                parent[find(r)] = find(target)
            elif not kind.startswith("espec"):                   # sem resposta: a entrada fica
                log["sem_resposta_do_portao"] += 1

    registry: dict[str, RegistryEntry] = {}
    key_to_id: dict[str, str] = {}
    to_summarize: list[tuple[str, list[str]]] = []
    for root, keys in sorted(clusters().items()):
        count: Counter = Counter()
        for k in keys:
            count.update(forms[k])
        if not sum(count.values()) or keys[0] in dropped:
            continue                                             # só "outro nome", ou palavra comum
        name = max(count, key=lambda f: (_is_proper(f), count[f], len(f)))    # nome próprio vence a descrição
        rid = "E" + hashlib.sha1(min(keys).encode()).hexdigest()[:6]
        sentences = evidence(keys, 10)
        entry = RegistryEntry(rid, name, [name] + [f for f in count if f != name], top_type(keys),
                              summary=sentences[0] if sentences else "",
                              mentions=sum(len(seen[k]) for k in keys),
                              docs=sorted({m["chunk"].doc for k in keys for m in seen[k]}))
        registry[rid] = entry
        for k in keys:
            key_to_id[k] = rid
        if entry.mentions >= summarize_from:
            to_summarize.append((rid, sentences))
    prompts = [SUMMARY_PROMPT.format(name=registry[rid].name, sentences="\n".join("- " + s for s in ss))
               for rid, ss in to_summarize]
    for (rid, _), data in zip(to_summarize, ask.many(prompts)):
        text = str((data or {}).get("resumo") or "").strip()
        if text:
            registry[rid].summary = text[:400]
    return registry, key_to_id


# --------------------------------------------------------------------------- #
# 3. Extração com a fatia do registro
# --------------------------------------------------------------------------- #
def registry_slice(chunk: Chunk, registry: dict[str, RegistryEntry], frequent: list[str], limit: int = 30) -> list[str]:
    flat = _flat(chunk.text)
    present = [rid for rid, e in registry.items() if any(_has(n, flat) for n in e.names)]
    present.sort(key=lambda rid: -registry[rid].mentions)
    return list(dict.fromkeys(present + frequent))[:limit]


def _slice_text(ids: list[str], registry: dict[str, RegistryEntry]) -> str:
    lines = []
    for rid in ids:
        e = registry[rid]
        also = f" (também: {', '.join(e.names[1:4])})" if len(e.names) > 1 else ""
        lines.append(f"{rid} | {e.name}{also} | {e.top_type} | {e.summary[:180]}")
    return "\n".join(lines)


def build_with_registry(paths: Iterable[str | Path], llm: Callable[[str], str], workers: int = 8,
                        min_confidence: float = 0.5, frequent: int = 12, max_chunk_chars: int = 1400,
                        registry_path: str | Path | None = None) -> KnowledgeBase:
    """Compila os arquivos em uma KnowledgeBase usando coleta de menções, registro e extração."""
    all_chunks, skipped = load_chunks(paths, max_chunk_chars)
    chunks = [c for c in all_chunks if c.kind == "text"]
    tables = [c for c in all_chunks if c.kind == "table"]
    if not chunks and not tables:
        raise ValueError("Nenhum trecho de texto ou tabela extraído dos caminhos informados.")
    ask = _Asker(llm, workers)
    rejected: Counter = Counter()
    log: dict = {}

    table_mentions, table_relations, _ = table_facts(tables)
    mentions = collect_mentions(chunks, ask, rejected) + table_mentions
    registry, key_to_id = build_registry(mentions, ask, log)
    top = [rid for rid, _ in sorted(registry.items(), key=lambda kv: -kv[1].mentions)[:frequent]]

    slices = [registry_slice(c, registry, top) for c in chunks]
    prompts = [EXTRACT_PROMPT.format(registry=_slice_text(ids, registry), context=c.context, text=c.text)
               for c, ids in zip(chunks, slices)]
    answers = ask.many(prompts)

    how: Counter = Counter()

    def resolve(end, chunk: Chunk, offered: list[str], flat: str) -> tuple[str, str, bool] | None:
        """(id, menção, resolvida pelo registro?) ou None, contando o motivo da recusa."""
        if not isinstance(end, dict):
            rejected["ponta_invalida"] += 1
            return None
        mention, rid = str(end.get("mencao") or "").strip(), str(end.get("id") or "").strip()
        if not mention or _flat(mention) not in flat:
            rejected["mencao_fora_da_fonte"] += 1
            return None
        literal = key_to_id.get(reg_key(mention))                # a menção é um nome do registro
        if literal:
            if rid and rid != literal:
                how["id_corrigido_pelo_nome"] += 1
            return literal, mention, False
        if rid not in offered:
            rejected["mencao_nao_resolvida" if not rid else "id_fora_do_registro"] += 1
            return None
        return rid, mention, True

    entities: dict[str, Entity] = {}
    for m in mentions:                                           # proveniência das entidades: as menções
        rid = key_to_id.get(reg_key(m["nome"]))
        if rid is None:                                          # palavra comum, barrada pelo portão
            continue
        e = registry[rid]
        ent = entities.setdefault(rid, Entity(e.name, e.top_type, e.summary, [n for n in e.names if n != e.name]))
        c = m["chunk"]
        page = c.pages[0] if c.pages else None
        by_table = m.get("method") == "table"
        ent.provenance.append(Provenance(c.id, c.doc, page, m["evidence"] if by_table else m["frase"],
                                         "table" if by_table else "llm"))
        ent.facets.setdefault(c.doc, m["frase"] if by_table else e.summary)
        for name, value, where in m.get("attributes", []):       # células da linha, com a coordenada
            ent.attributes.append({"name": _slug(name), "value": value, "doc": c.doc, "page": page,
                                   "chunk_id": c.id, "evidence": where, "method": "table"})

    merged: dict[tuple[str, str, str], Relation] = {}
    n_raw = 0
    for chunk, offered, data in zip(chunks, slices, answers):
        flat = _flat(chunk.text)
        page = chunk.pages[0] if chunk.pages else None
        for r in _as_list((data or {}).get("relations")):
            if not isinstance(r, dict):
                continue
            n_raw += 1
            s, t = resolve(r.get("source"), chunk, offered, flat), resolve(r.get("target"), chunk, offered, flat)
            ev, pred = str(r.get("evidence") or "").strip(), _slug(str(r.get("predicate") or ""))
            if s is None or t is None:
                continue
            if s[0] == t[0]:
                rejected["relacao_auto_referente"] += 1
                continue
            if len(_flat(ev)) < 12:
                rejected["relacao_sem_evidencia"] += 1
                continue
            if _flat(ev) not in flat and _partial(_flat(ev), flat) < 95:
                rejected["relacao_evidencia_nao_encontrada"] += 1
                continue
            by_registry = s[2] or t[2]
            conf = _confidence(r.get("confidence")) * (0.85 if by_registry else 1.0)
            if conf < min_confidence:
                rejected["relacao_baixa_confianca"] += 1
                continue
            how["relacao_por_descricao" if by_registry else "relacao_por_nome"] += 1
            src, tgt = registry[s[0]].name, registry[t[0]].name
            note = "" if not by_registry else f" [menções: {s[1]} → {t[1]}]"
            rel = merged.setdefault((src, pred, tgt), Relation(src, tgt, pred, str(r.get("description") or ""),
                                                               weight=0, confidence=conf))
            rel.confidence = max(rel.confidence, conf)
            if chunk.id not in {p.chunk_id for p in rel.provenance}:
                rel.weight += 1
            rel.provenance.append(Provenance(chunk.id, chunk.doc, page, ev + note,
                                             "registry" if by_registry else "llm"))
        for a in _as_list((data or {}).get("attributes")):
            if not isinstance(a, dict):
                continue
            who = resolve(a.get("entity"), chunk, offered, flat)
            name, value = _slug(str(a.get("name") or "")), str(a.get("value") or "").strip()
            if who is None or not value or _flat(value) not in flat:
                rejected["atributo_fora_da_fonte"] += who is not None
                continue
            if who[0] in entities:
                entities[who[0]].attributes.append({
                    "name": name, "value": value, "doc": chunk.doc, "page": page, "chunk_id": chunk.id,
                    "evidence": str(a.get("evidence") or "").strip() or value,
                    "method": "registry" if who[2] else "llm"})

    for r in table_relations:                                    # células: as duas pontas pelo nome
        n_raw += 1
        s, t = key_to_id.get(reg_key(r.src)), key_to_id.get(reg_key(r.tgt))
        if s is None or t is None:
            # valor de célula que não é entidade do registro é atributo, não relação
            rejected["relacao_de_tabela_nao_resolvida"] += not r.soft_target
            continue
        if s == t:
            continue
        how["relacao_de_tabela"] += 1
        src, tgt = registry[s].name, registry[t].name
        rel = merged.setdefault((src, r.predicate, tgt), Relation(src, tgt, r.predicate, r.description,
                                                                  weight=0, confidence=1.0))
        rel.confidence = 1.0
        if r.chunk.id not in {p.chunk_id for p in rel.provenance}:
            rel.weight += 1
        rel.provenance.append(Provenance(r.chunk.id, r.chunk.doc, r.chunk.pages[0] if r.chunk.pages else None,
                                         r.evidence, "table"))

    relations = list(merged.values())
    linked = {r.src for r in relations} | {r.tgt for r in relations}
    kept = {e.name: e for e in entities.values()
            if e.name in linked or e.attributes or len({p.chunk_id for p in e.provenance}) >= 2}
    kb = KnowledgeBase(all_chunks, kept, relations, Schema(entity_types=list(TOP_TYPES)), {})
    kb.report = quality_report(kb, rejected, sum(len(e.names) - 1 for e in registry.values()),
                               len(mentions), n_raw, skipped, ask.failures)
    kb.report.update({
        "extrator_de_texto": "kg_registry (menções, registro, extração)",
        "chamadas_ao_llm_por_passo": {"mencoes": len(chunks), "juiz_do_registro": log["pares_julgados"],
                                       "portao_do_registro": log["chamadas_do_portao"],
                                       "resumos": ask.calls - 2 * len(chunks) - log["pares_julgados"]
                                       - log["chamadas_do_portao"],
                                       "extracao": len(chunks)},
        "registro": {"entradas": len(registry), "entidades_mantidas": len(kept),
                     "entidades_descartadas_sem_relacao": len(entities) - len(kept),
                     "fusoes_pelo_juiz": log["fusoes_pelo_juiz"],
                     "sem_nome_proprio": log["sem_nome_proprio"],
                     "descartadas_por_serem_genericas": log["descartadas_por_serem_genericas"],
                     "descartadas_por_fusao_ambigua": log["descartadas_por_fusao_ambigua"],
                     "fusoes_pelo_portao": log["fusoes_pelo_portao"],
                     "sem_resposta_do_portao": log["sem_resposta_do_portao"],
                     "outros_nomes_ambiguos": log["outros_nomes_ambiguos"]},
        "como_as_relacoes_foram_resolvidas": dict(how),
        "tabelas": {"trechos": len(tables), "linhas_e_colunas_no_registro": len(table_mentions)},
        "trechos_fora_desta_fase": dict(Counter(c.kind for c in all_chunks if c.kind not in ("text", "table"))),
        "divergencias": find_conflicts(kb),
    })
    if registry_path:
        Path(registry_path).write_text(json.dumps([asdict(e) for e in registry.values()], ensure_ascii=False,
                                                  indent=1), encoding="utf-8")
    return kb
