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

Figuras: com um modelo de visão, a descrição da figura é lida como texto e as setas de um diagrama
viram relações com origem "vision"; sem ele, a figura só é ligada às entidades que o OCR dela cita.

Entre execuções (kg_estado, arquivo registro.json): documento que não mudou não volta ao LLM; as
decisões do juiz e do portão ficam gravadas e se repetem; correções manuais desfazem uma fusão errada
sem recompilar tudo; e documentos novos entram na base que já existe.
"""
from __future__ import annotations

import hashlib
import inspect
import math
import re
import threading
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable, Iterable

from kg_compiler import (PARSERS, Chunk, Entity, KnowledgeBase, LLMExtractor, Provenance, RawRelation, Relation,
                         Schema, TableExtractor, _confidence, _flat, _iter_files, _key, _partial, _slug, _as_list,
                         apply_vision, build_chunks, extract_arrows, find_conflicts, quality_report)
from kg_estado import empty as empty_state, file_hash, load as load_state, save as save_state, text_hash
from kg_perfis import GENERIC, TOP_TYPES, Profile, load_profiles, route

_TITLES = {"senhor", "senhora", "sr", "sra", "d", "dona", "dom", "dr", "dra", "doutor", "doutora", "sinhá",
           "sinha", "sinhô", "sinho", "siô", "sio", "mr", "mrs", "ms"}
_STOP = {"de", "da", "do", "das", "dos", "e", "a", "o", "em", "of", "the", "and", "in"}

MENTION_PROMPT = """Liste as entidades citadas no trecho de documento abaixo.

Tipos permitidos: {types}
Regras:
{profile_rules}- "nome": o nome da entidade, copiado literalmente do trecho. Use nome próprio, sigla ou termo técnico
  que identifique a entidade em qualquer parte do documento.
- Lugar, evento, documento ou objeto central sem nome próprio: use o termo mais específico do trecho
  ("fazenda de Leôncio", "baile", "contrato de locação").
{people_rule}- "outros_nomes": outros NOMES que o trecho usa para a mesma entidade (nome completo, sigla, apelido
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
{profile_rules}Responda apenas com JSON: {{"itens":[{{"n":1,"classe":"","id":""}}]}}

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
{focus}{predicates}- "evidence": citação literal e curta do trecho que sustenta a relação.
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


FOCUS_PROMPT = """Releia o trecho de documento abaixo procurando só relações e fatos das entidades-alvo. Elas foram
encontradas no documento, mas ficaram sem nenhuma ligação com as outras.

Entidades-alvo (id | nome):
{targets}

Registro (id | nome | tipo | quem é):
{registry}

Regras:
- Use somente o que está escrito no trecho. Cada relação precisa ter uma entidade-alvo em uma ponta e
  outra entidade do registro na outra.
- Cada ponta é {{"mencao": "...", "id": "..."}}: "mencao" é o texto do trecho que cita a entidade,
  copiado literalmente; "id" é o id dela no registro.
{predicates}- "evidence": citação literal e curta do trecho que sustenta a relação.
- "attributes": fatos pontuais de uma entidade-alvo (quantias, datas, cargos, prazos), com "value"
  copiado literalmente do trecho.
- Se o trecho só cita a entidade-alvo, sem dizer como ela se liga a outra, devolva listas vazias.
  Não force uma relação. Responda apenas com JSON:
{{"relations":[{{"source":{{"mencao":"","id":""}},"target":{{"mencao":"","id":""}},"predicate":"",
               "description":"","evidence":"","confidence":0.0}}],
  "attributes":[{{"entity":{{"mencao":"","id":""}},"name":"","value":"","evidence":""}}]}}

Contexto (documento › seções): {context}
Trecho:
\"\"\"{text}\"\"\"
"""

# Limites provisórios dos portões de qualidade: ainda não foram calibrados com os gabaritos.
GATES = {"taxa_de_rejeicao_pct": ("max", 40.0), "relacoes_por_trecho": ("min", 0.5),
         "entidades_sem_ligacao_pct": ("max", 25.0), "trechos_sem_entidade_pct": ("max", 30.0)}


def quality_gates(metrics: dict[str, float | None], limits: dict | None = None) -> list[str]:
    """Nomes dos portões que o documento não passa."""
    failed = []
    for name, (kind, limit) in (limits or GATES).items():
        value = metrics.get(name)
        if value is not None and (value > limit if kind == "max" else value < limit):
            failed.append(name)
    return failed


PREDICATE_PROMPT = """Relações extraídas de documentos saíram com nomes de predicado variados. Para cada predicado
numerado, diga qual predicado do vocabulário diz O MESMO fato, no MESMO sentido (de quem para quem).
- Troque quando for o mesmo fato com outra palavra ("amor", "afeto_por", "apaixonado_por" → "ama";
  "reside_em", "vive_em" → "mora_em").
- Sentido contrário ("filho_de" quando o vocabulário só tem "pai_de"): responda null.
- Fato próprio, que o item do vocabulário não diz ("pontua_em" não é "participa_de", "define" não é
  "configura", "promete_alforriar" não é "ajuda"): responda null. Trocar não pode perder informação.
Na dúvida, responda null. O exemplo entre parênteses mostra as duas pontas de uma relação que usou o
predicado.
Responda apenas com JSON: {{"itens":[{{"n":1,"canonico":null}}]}}

Vocabulário: {vocab}

Predicados:
{items}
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
    keys: list[str] = field(default_factory=list)     # chaves de nome: ligam o id às execuções seguintes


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


# Etapas da compilação e o peso de cada uma no percentual de progresso (soma 100). Os pesos seguem a
# proporção de chamadas ao LLM que cada etapa costuma fazer; não medem tempo exato. A leitura não chama
# o LLM, mas um PDF longo leva minutos: o avanço dela em PDF é estimado pelo tempo (ver parse_pdf).
STAGES = [("leitura", "Lendo os documentos", 15), ("roteador", "Escolhendo o perfil de cada documento", 2),
          ("mencoes", "Coletando as entidades citadas", 30), ("juiz_do_registro", "Juntando nomes da mesma entidade", 5),
          ("portao_do_registro", "Separando entidades de palavras comuns", 3), ("resumos", "Resumindo as entidades", 3),
          ("extracao", "Extraindo relações e fatos", 30), ("predicados", "Padronizando os predicados", 2),
          ("laco_de_cobertura", "Procurando ligações que faltaram", 5), ("consolidacao", "Consolidando e gravando o grafo", 5)]


def progress_reporter(callback: Callable[[dict], None] | None) -> Callable[[str, int, int], None]:
    """Transforma (etapa, feitas, total) em um percentual que só cresce e entrega ao `callback`."""
    start, at = {}, 0
    for key, _, weight in STAGES:
        start[key], at = at, at + weight
    labels, weights = {k: label for k, label, _ in STAGES}, {k: w for k, _, w in STAGES}
    best = [0.0]
    lock = threading.Lock()

    def report(stage: str, done: int, total: int, detail: str | None = None) -> None:
        if callback is None or stage not in start:
            return
        with lock:
            # etapa sem nada a fazer só marca o começo dela: o percentual não anda para trás nem salta
            fraction = min(1.0, done / total) if total else 0.0
            best[0] = max(best[0], start[stage] + weights[stage] * fraction)
            event = {"etapa": stage, "descricao": labels[stage], "feito": done, "total": total, "pct": round(best[0], 1),
                     "detalhe": detail}                          # ex.: "livro.pdf, 258 páginas"; None nas outras etapas
        try:
            callback(event)
        except Exception:                                        # quem mostra o progresso não derruba a compilação
            pass
    return report


class _Asker:
    """Chamadas ao LLM em paralelo, com as mesmas tentativas e contagem de falhas do LLMExtractor.
    Conta as chamadas por passo; a coleta de menções pode usar um modelo próprio, mais barato."""

    def __init__(self, llm: Callable[[str], str], workers: int, llm_mentions: Callable[[str], str] | None = None):
        self.ex = LLMExtractor(llm, retries=1)
        self.ex_mentions = LLMExtractor(llm_mentions, retries=1) if llm_mentions else self.ex
        self.workers = max(1, workers)
        self.failures = 0
        self.calls = 0
        self.steps: Counter = Counter()
        self.on_step: Callable[[str, int, int], None] | None = None    # (passo, feitas, total) a cada resposta

    def many(self, prompts: list[str], step: str = "outros") -> list[dict | None]:
        if self.on_step:
            self.on_step(step, 0, len(prompts))                  # passo sem chamadas conta como feito
        if not prompts:
            return []
        ex = self.ex_mentions if step == "mencoes" else self.ex
        done, lock = [0], threading.Lock()

        def one(prompt: str) -> tuple:
            answer = ex._ask(prompt)
            with lock:
                done[0] += 1
                if self.on_step:
                    self.on_step(step, done[0], len(prompts))
            return answer

        with ThreadPoolExecutor(max_workers=self.workers) as pool:
            answers = list(pool.map(one, prompts))
        self.calls += len(prompts)
        self.steps[step] += len(prompts)
        self.failures += sum(a[0] is None for a in answers)
        if len(prompts) >= 5 and all(a[0] is None and a[2] for a in answers):
            raise RuntimeError(f"O LLM falhou em todas as {len(prompts)} chamadas; último erro: {answers[-1][1]}")
        return [a[0] for a in answers]


# --------------------------------------------------------------------------- #
# 1. Coleta de menções
# --------------------------------------------------------------------------- #
def collect_mentions(chunks: list[Chunk], ask: _Asker, rejected: Counter,
                     profile_of: dict[str, Profile] | None = None, answered: set | None = None) -> list[dict]:
    """Uma lista de {chunk, nome, tipo, outros, frase}, já conferida contra o trecho. `answered`
    recebe o id dos trechos que tiveram resposta (os outros voltam a ser pedidos na próxima vez)."""
    profile_of = profile_of or {}
    prompts = [MENTION_PROMPT.format(types=p.types_text(), profile_rules=p.mention_rules(),
                                     people_rule=p.people_rule(),
                                     context=c.context, text=c.text)
               for c in chunks for p in [profile_of.get(c.doc, GENERIC)]]
    out: list[dict] = []
    for chunk, data in zip(chunks, ask.many(prompts, "mencoes")):
        flat = _flat(chunk.text)
        if data is not None and answered is not None:
            answered.add(chunk.id)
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
            kind = str(e.get("tipo") or "Outro").strip()
            out.append({"chunk": chunk, "nome": name, "tipo": profile_of.get(chunk.doc, GENERIC).top(kind),
                        "tipo_do_perfil": kind, "outros": others, "frase": sentence[:300]})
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
                   gate_batch: int = 25, gate_named: int = 40, profile_of: dict[str, Profile] | None = None,
                   decisions: dict | None = None, corrections: dict | None = None
                   ) -> tuple[dict[str, RegistryEntry], dict[str, str]]:
    """Devolve (id -> entrada, chave de nome -> id).

    decisions  : o que já foi decidido em execuções anteriores (juiz, portão, resumos). O que está
                 lá não é perguntado de novo, e o que for decidido agora é acrescentado.
    corrections: correções manuais (separar, unir, manter, descartar); valem mais que o LLM.
    """
    profile_of = profile_of or {}
    decisions = decisions if decisions is not None else {}
    for k in ("juiz", "portao", "resumos"):
        decisions.setdefault(k, {})
    corrections = corrections or {}
    reused: Counter = Counter()
    applied: list[str] = []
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
    # dado de tabela e legenda de figura não passam pelo portão; linha de tabela e rótulo de figura
    # não têm tipo confiável
    exempt = {reg_key(m["nome"]) for m in mentions if m.get("method") in ("table", "structure")}
    untyped = {reg_key(m["nome"]) for m in mentions if m.get("method") in ("table", "vision")}
    for m in mentions:
        k = reg_key(m["nome"])
        find(k)
        forms[k][m["nome"]] += 1
        types[k][m["tipo"]] += 1
        seen[k].append(m)
        for a in m["outros"]:
            owners[reg_key(a)].add(k)
            forms[reg_key(a)][a] += 0

    apart = []
    for pair in corrections.get("separar", []):
        x, y = (reg_key(n) for n in pair)
        if x in forms and y in forms and x != y:
            apart.append((x, y))
            applied.append(f"separar: {pair[0]} | {pair[1]}")
    keep = {reg_key(n) for n in corrections.get("manter", [])} & set(forms)
    dropped: set = {reg_key(n) for n in corrections.get("descartar", [])} & set(forms)
    applied += [f"manter: {n}" for n in corrections.get("manter", []) if reg_key(n) in keep]
    applied += [f"descartar: {n}" for n in corrections.get("descartar", []) if reg_key(n) in dropped]

    def kept_apart(a: str, b: str) -> bool:
        ra, rb = find(a), find(b)
        return ra != rb and any({find(x), find(y)} == {ra, rb} for x, y in apart)

    def union(a: str, b: str) -> bool:
        """Funde b em a, a menos que uma correção mande manter os dois separados."""
        if kept_apart(a, b):
            return False
        parent[find(b)] = find(a)
        return True

    for pair in corrections.get("unir", []):
        x, y = (reg_key(n) for n in pair)
        if x in forms and y in forms and union(x, y):
            applied.append(f"unir: {pair[0]} | {pair[1]}")
    # outro nome declarado só funde se todos os que o declaram já forem a mesma entidade
    pending = dict(owners)
    while True:
        done = [ak for ak, ks in pending.items() if len({find(k) for k in ks}) == 1]
        if not done:
            break
        for ak in done:
            union(next(iter(pending.pop(ak))), ak)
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
                if a < b and (top_type(groups[a]) == top_type(groups[b])
                              or any(k in untyped for k in groups[a] + groups[b])):
                    if any(ta and tb and (ta <= tb or tb <= ta)
                           and re.findall(r"\d+", ka) == re.findall(r"\d+", kb)
                           for ka in groups[a] for kb in groups[b]
                           for ta, tb in [(_tokens(ka), _tokens(kb))]):
                        pairs.add((a, b))
    ordered = sorted(pairs)[:max_judge]

    def label(root: str) -> str:
        return max((f for k in groups[root] for f in forms[k]), key=lambda f: sum(forms[k][f] for k in groups[root]))

    def pair_key(a: str, b: str) -> str:
        return "||".join(sorted((reg_key(label(a)), reg_key(label(b)))))

    known = {p: decisions["juiz"][pair_key(*p)] for p in ordered
             if isinstance(decisions["juiz"].get(pair_key(*p)), bool)}
    reused["juiz_do_registro"] = len(known)
    todo = [p for p in ordered if p not in known]
    prompts = [SAME_PROMPT.format(a=label(a), ta=top_type(groups[a]), ea=" | ".join(evidence(groups[a], 3)),
                                  b=label(b), tb=top_type(groups[b]), eb=" | ".join(evidence(groups[b], 3)))
               for a, b in todo]
    for p, data in zip(todo, ask.many(prompts, "juiz_do_registro")):
        if isinstance(data, dict) and isinstance(data.get("same"), bool):
            known[p] = decisions["juiz"][pair_key(*p)] = data["same"]
    log["pares_julgados"] = len(ordered)
    log["fusoes_pelo_juiz"] = []
    log["descartadas_por_fusao_ambigua"] = []

    def gone(root: str) -> bool:
        return any(k in dropped for k in groups[root])

    def within(x: str, y: str) -> bool:                          # palavra comum x contida no nome y
        return (not any(_is_proper(f) for k in groups[x] for f in forms[k])
                and any(_tokens(kx) < _tokens(ky) for kx in groups[x] for ky in groups[y]))

    verdicts = [(a, b, known.get((a, b), False) and not kept_apart(a, b)) for a, b in ordered]
    votes: dict[str, set] = defaultdict(set)
    for a, b, same in verdicts:
        for x, y in ((a, b), (b, a)):
            if within(x, y):
                votes[x].add(same)
    # "casamento" é o mesmo que "casamento de Leôncio" mas não que "casamento de seu filho": não nomeia
    # uma coisa só, então não é fundida a nenhum dos dois e sai do registro
    for x in sorted(x for x, v in votes.items() if len(v) == 2 and not any(k in keep for k in groups[x])):
        dropped.update(groups[x])
        log["descartadas_por_fusao_ambigua"].append(label(x))
    for a, b, same in verdicts:
        if same and not gone(a) and not gone(b) and union(a, b):
            log["fusoes_pelo_juiz"].append([label(a), label(b)])

    # portão: entrada sem nome próprio é a mesma que uma com nome, é um item específico ou é palavra comum
    groups = clusters()
    n_seen = {root: sum(len(seen[k]) for k in keys) for root, keys in groups.items()}
    live = sorted((r for r in groups if n_seen[r] and not gone(r)), key=lambda r: (-n_seen[r], r))
    proper = [r for r in live if any(k in exempt or k in keep or any(_is_proper(f) for f in forms[k])
                                     for k in groups[r])]
    named_roots = set(proper)
    common = [r for r in live if r not in named_roots]
    codes = {f"N{i + 1}": r for i, r in enumerate(proper[:gate_named])}
    named = "\n".join(f"{code} | {label(r)} | {top_type(groups[r])} | {' '.join(evidence(groups[r], 1))[:160]}"
                      for code, r in codes.items())

    def profile_for(root: str) -> Profile:                       # o perfil do documento que mais cita a entrada
        docs = Counter(m["chunk"].doc for k in groups[root] for m in seen[k])
        return profile_of.get(docs.most_common(1)[0][0], GENERIC) if docs else GENERIC

    decided: dict[str, tuple[str, str | None]] = {}              # raiz -> (classe, raiz da entidade com nome)
    for r in common:
        old = next((decisions["portao"][k] for k in sorted(groups[r]) if k in decisions["portao"]), None) or {}
        if old.get("classe") == "mesma":
            if old.get("alvo") in forms and find(old["alvo"]) in named_roots:
                decided[r] = ("mesma", find(old["alvo"]))
        elif old.get("classe") in ("generica", "especifica"):
            decided[r] = (old["classe"], None)
    reused["portao_do_registro"] = len(decided)
    by_profile: dict[str, list[str]] = defaultdict(list)
    rules: dict[str, str] = {}
    for r in common:
        if r not in decided:
            p = profile_for(r)
            by_profile[p.id].append(r)
            rules[p.id] = p.gate_rules()
    batches = [(pid, rs[i:i + gate_batch]) for pid, rs in by_profile.items() for i in range(0, len(rs), gate_batch)]
    prompts = [GATE_PROMPT.format(named=named or "(nenhuma)", profile_rules=rules[pid], items="\n".join(
        f"{n + 1}. {label(r)} ({top_type(groups[r])}): " + " | ".join(s[:160] for s in evidence(groups[r], 3))
        for n, r in enumerate(batch))) for pid, batch in batches]
    batches = [batch for _, batch in batches]
    log.update({"sem_nome_proprio": len(common), "chamadas_do_portao": len(batches), "descartadas_por_serem_genericas": [],
                "fusoes_pelo_portao": [], "sem_resposta_do_portao": 0})
    for batch, data in zip(batches, ask.many(prompts, "portao_do_registro")):
        verdict = {}
        for it in _as_list((data or {}).get("itens")):
            if isinstance(it, dict) and str(it.get("n")).isdigit():
                verdict[int(it["n"])] = it
        for n, r in enumerate(batch):
            it = verdict.get(n + 1)
            kind = str((it or {}).get("classe") or "").strip().lower()
            target = codes.get(str((it or {}).get("id") or "").strip())
            if kind.startswith("gener"):
                decided[r] = ("generica", None)
            elif kind == "mesma" and target:
                decided[r] = ("mesma", target)
            elif kind.startswith("espec"):
                decided[r] = ("especifica", None)
            else:                                                # sem resposta: a entrada fica e volta a ser
                log["sem_resposta_do_portao"] += 1               # perguntada na próxima execução
                continue
            for k in groups[r]:                                  # a decisão vale para as próximas execuções
                decisions["portao"][k] = {"classe": decided[r][0]} | (
                    {"alvo": reg_key(label(target))} if target and decided[r][0] == "mesma" else {})
    for r in common:
        kind, target = decided.get(r, ("", None))
        if kind == "generica":
            dropped.update(groups[r])
            log["descartadas_por_serem_genericas"].append(label(r))
        elif kind == "mesma":
            # "casa" dentro de "casa de Isaura" e de "casa de Álvaro": não dá para saber qual é
            inside = {p for p in proper for k in groups[r] for kp in groups[p]
                      if _tokens(k) and _tokens(k) <= _tokens(kp)}
            if len(inside) >= 2:
                dropped.update(groups[r])
                log["descartadas_por_fusao_ambigua"].append(label(r))
            elif union(target, r):
                log["fusoes_pelo_portao"].append([label(r), label(target)])

    registry: dict[str, RegistryEntry] = {}
    key_to_id: dict[str, str] = {}
    to_summarize: list[tuple[str, list[str], str]] = []
    used: set = set()
    for root, keys in sorted(clusters().items()):
        count: Counter = Counter()
        for k in keys:
            count.update(forms[k])
        if not sum(count.values()) or any(k in dropped for k in keys):
            continue                                             # só "outro nome", ou palavra comum
        name = max(count, key=lambda f: (_is_proper(f), count[f], len(f)))    # nome próprio vence a descrição
        rid = "E" + hashlib.sha1(min(keys).encode()).hexdigest()[:6]
        sentences = evidence(keys, 10)
        entry = RegistryEntry(rid, name, [name] + [f for f in count if f != name], top_type(keys),
                              summary=sentences[0] if sentences else "",
                              mentions=sum(len(seen[k]) for k in keys),
                              docs=sorted({m["chunk"].doc for k in keys for m in seen[k]}), keys=sorted(keys))
        registry[rid] = entry
        for k in keys:
            key_to_id[k] = rid
        if entry.mentions >= summarize_from:
            key = text_hash(name, *sentences)
            used.add(key)
            if key in decisions["resumos"]:
                entry.summary = decisions["resumos"][key]
                reused["resumos"] += 1
            else:
                to_summarize.append((rid, sentences, key))
    prompts = [SUMMARY_PROMPT.format(name=registry[rid].name, sentences="\n".join("- " + s for s in ss))
               for rid, ss, _ in to_summarize]
    for (rid, _, key), data in zip(to_summarize, ask.many(prompts, "resumos")):
        text = str((data or {}).get("resumo") or "").strip()
        if text:
            registry[rid].summary = decisions["resumos"][key] = text[:400]
    for key in [k for k in decisions["resumos"] if k not in used]:
        del decisions["resumos"][key]
    log["reaproveitado"] = dict(reused)
    log["correcoes_aplicadas"] = applied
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


def normalize_predicates(chunks: list[Chunk], answers: dict[str, dict | None], profile_of: dict[str, Profile],
                         ask: _Asker, decisions: dict, batch: int = 40) -> dict[str, dict[str, str]]:
    """Perfil -> {predicado como saiu: predicado do vocabulário do perfil}.

    O extrator recebe o vocabulário como preferência e mesmo assim escreve "amor", "afeto_por" e
    "apaixonado_por" para o mesmo fato. Aqui cada predicado fora do vocabulário é comparado com ele
    uma vez; a resposta fica gravada e vale para as execuções seguintes. Sem equivalente, o
    predicado fica como saiu."""
    found: dict[str, dict[str, str]] = defaultdict(dict)         # perfil -> predicado -> exemplo
    by_id = {p.id: p for p in profile_of.values()}
    for c in chunks:
        p = profile_of.get(c.doc, GENERIC)
        vocab = {_slug(t) for t in p.tipos_de_relacao}
        for r in _as_list((answers.get(c.id) or {}).get("relations")) if vocab else []:
            if not isinstance(r, dict) or not str(r.get("predicate") or "").strip():
                continue
            slug = _slug(str(r["predicate"]))
            if slug not in vocab:
                ends = [str(e.get("mencao") or "") if isinstance(e, dict) else "" for e in (r.get("source"), r.get("target"))]
                found[p.id].setdefault(slug, " → ".join(ends)[:120])
    out: dict[str, dict[str, str]] = {}
    for pid, items in found.items():
        p = by_id[pid]
        vocab = [_slug(t) for t in p.tipos_de_relacao]
        store = decisions.setdefault(f"{pid}:{text_hash(PREDICATE_PROMPT, p.signature())}", {})
        todo = sorted(s for s in items if s not in store)
        groups = [todo[i:i + batch] for i in range(0, len(todo), batch)]
        prompts = [PREDICATE_PROMPT.format(vocab=", ".join(vocab), items="\n".join(
            f"{n + 1}. {s} (ex.: {items[s]})" for n, s in enumerate(g))) for g in groups]
        for g, data in zip(groups, ask.many(prompts, "predicados")):
            for it in _as_list((data or {}).get("itens")):
                if isinstance(it, dict) and str(it.get("n")).isdigit() and 1 <= int(it["n"]) <= len(g):
                    canon = _slug(str(it.get("canonico") or "")) if it.get("canonico") else ""
                    store[g[int(it["n"]) - 1]] = canon if canon in vocab else ""
        out[pid] = {s: store[s] for s in sorted(items) if store.get(s)}
    return out


def _predicate_stats(relations: list[Relation], profile_of: dict[str, Profile], mapping: dict | None = None) -> dict:
    """Quantos predicados diferentes saíram do texto e quantas relações usam o vocabulário do perfil."""
    text = [r for r in relations if any(p.method in ("llm", "registry") for p in r.provenance)]
    vocab = {_slug(t) for p in profile_of.values() for t in p.tipos_de_relacao}
    stats = {"relacoes_de_texto": len(text), "predicados_distintos": len({r.predicate for r in text}),
             "no_vocabulario_do_perfil_pct": round(100 * sum(r.predicate in vocab for r in text) / len(text), 1)
             if text and vocab else None}
    if mapping is not None:
        stats["normalizados"] = {pid: m for pid, m in mapping.items() if m}
    return stats


# --------------------------------------------------------------------------- #
# 4. Documentos: o que mudou desde a última execução
# --------------------------------------------------------------------------- #
def _reads_as_text(c: Chunk) -> bool:
    """Trecho que vai ao LLM: texto, ou figura descrita por um modelo de visão."""
    return c.kind == "text" or (c.kind == "figure" and c.source == "vision")


def load_documents(paths: Iterable[str | Path], state: dict, max_chunk_chars: int = 1400,
                   vision: Callable[[bytes, str], str] | None = None, ocr_lang: str | None = None,
                   remove: Iterable[str] = (),
                   on_read: Callable[[str, int, int, int, int], None] | None = None,
                   ) -> tuple[dict[str, list[Chunk]], dict]:
    """Trechos por documento, mais o que aconteceu com cada arquivo.

    Arquivo com a mesma impressão digital da execução anterior não é lido de novo. Documento que
    está no estado e não foi passado agora continua na base; para tirar, use `remove`.
    `on_read(arquivo, paginas_lidas, paginas, posicao, arquivos_a_ler)` acompanha a leitura."""
    records = state["documentos"]
    info: dict[str, list] = {"novos": [], "alterados": [], "sem_mudanca": [], "mantidos_do_estado": [],
                             "removidos": [], "ignorados": [], "falharam": []}
    for name in remove:
        if records.pop(name, None) is not None:
            info["removidos"].append(name)
    param = {"max_chunk_chars": max_chunk_chars, "visao": bool(vision)}
    passed: set = set()
    todo = []
    for f in _iter_files(paths):
        parser = PARSERS.get(f.suffix.lower())
        if not parser:
            info["ignorados"].append(f.name)
            continue
        passed.add(f.name)
        digest = file_hash(f)
        old = records.get(f.name)
        if old and old.get("sha256") == digest and old.get("param") == param:
            info["sem_mudanca"].append(f.name)
            continue
        todo.append((f, parser, digest, old))
    for index, (f, parser, digest, old) in enumerate(todo):
        stats: dict = {}

        def on_page(done: int, total: int, name: str = f.name, index: int = index) -> None:
            if on_read:
                on_read(name, done, total, index, len(todo))

        on_page(0, 1)
        try:
            accepted = inspect.signature(parser).parameters
            opts = {k: v for k, v in (("figures", bool(vision)), ("ocr_lang", ocr_lang)) if v and k in accepted}
            if "on_page" in accepted:
                opts["on_page"] = on_page
            blocks = parser(f, **opts)
            if vision:
                blocks = apply_vision(f.name, blocks, vision, ocr_lang or "eng", stats)
            chunks = build_chunks(f.name, blocks, max_chunk_chars)
        except Exception as exc:                                 # arquivo corrompido não derruba os outros
            info["falharam"].append(f"{f.name}: {type(exc).__name__}: {exc}"[:300])
            continue
        info["alterados" if old else "novos"].append(f.name)
        records[f.name] = {
            "sha256": digest, "param": param, "chunks": [asdict(c) for c in chunks],
            "notas": {"ilegiveis": sorted({f"p.{b.page}" for b in blocks if b.kind == "unreadable"}),
                      "bordas": [f"p.{b.page}: {b.text}" for b in blocks if b.kind == "dropped"],
                      "ordem": [b.text for b in blocks if b.kind == "note"], "visao": stats},
            "mencoes": {}, "extracao": {}}
    info["mantidos_do_estado"] = sorted(set(records) - passed)
    fields = Chunk.__dataclass_fields__
    return ({name: [Chunk(**{k: v for k, v in d.items() if k in fields}) for d in rec["chunks"]]
             for name, rec in sorted(records.items())}, info)


def figure_facts(figures: list[Chunk]) -> tuple[list[dict], list[RawRelation]]:
    """Figuras sem LLM de texto: a legenda entra como entidade, e as linhas "Origem -> Destino" que o
    modelo de visão escreveu viram menções e relações com origem "vision"."""
    schema = Schema(entity_types=list(TOP_TYPES))
    mentions: list[dict] = []
    relations: list[RawRelation] = []
    for c in figures:
        where = f"p.{c.pages[0]}" if c.pages else c.doc
        if c.caption and reg_key(c.caption):
            mentions.append({"chunk": c, "nome": c.caption, "tipo": "Documento", "outros": [],
                             "frase": f"Figura de {c.context}"[:300], "method": "structure",
                             "evidence": f"{where} (legenda)", "attributes": []})
        if c.source != "vision":
            continue
        ents, rels = extract_arrows(c, schema)
        for name in dict.fromkeys(e.name for e in ents):
            if reg_key(name):
                line = next(e.evidence for e in ents if e.name == name)
                mentions.append({"chunk": c, "nome": name, "tipo": "Outro", "outros": [], "frase": line[:300],
                                 "method": "vision", "evidence": line, "attributes": []})
        relations += rels
    return mentions, relations


def _ends(answer: dict | None) -> list[dict]:
    """As pontas {mencao, id} de uma resposta da extração: origem e destino das relações e dono dos atributos."""
    ends = [r.get(k) for r in _as_list((answer or {}).get("relations")) if isinstance(r, dict)
            for k in ("source", "target")]
    ends += [a.get("entity") for a in _as_list((answer or {}).get("attributes")) if isinstance(a, dict)]
    return [e for e in ends if isinstance(e, dict)]


def _stable_judge(judge: Callable[[dict, dict], bool], store: dict) -> Callable[[dict, dict], bool]:
    """Juiz da consolidação que lembra o que já decidiu sobre cada par de nomes."""
    def wrapped(a: dict, b: dict) -> bool:
        key = "||".join(sorted((a["name"], b["name"])))
        if key not in store:
            verdict = bool(judge(a, b))
            if getattr(judge, "last_failed", False):             # falha de chamada não vira decisão
                return verdict
            store[key] = verdict
        return store[key]
    return wrapped


# --------------------------------------------------------------------------- #
# 5. Compilação
# --------------------------------------------------------------------------- #
def build_with_registry(paths: Iterable[str | Path], llm: Callable[[str], str], workers: int = 8,
                        min_confidence: float = 0.5, frequent: int = 12, max_chunk_chars: int = 1400,
                        registry_path: str | Path | None = None, profile: str | None = None,
                        profiles_dir: str | Path | None = None,
                        vision: Callable[[bytes, str], str] | None = None, ocr_lang: str | None = None,
                        llm_mentions: Callable[[str], str] | None = None, reuse: bool = True,
                        remove: Iterable[str] = (), normalize: bool = True,
                        judge: Callable[[dict, dict], bool] | None = None,
                        coverage_budget: float = 0.2, gates: dict | None = None,
                        progress: Callable[[dict], None] | None = None) -> KnowledgeBase:
    """Compila os arquivos em uma KnowledgeBase usando coleta de menções, registro e extração.

    registry_path: arquivo de estado (ver kg_estado). Com ele, documento que não mudou não volta ao
                   LLM, as decisões do registro se repetem e os documentos de execuções anteriores
                   continuam na base; `paths` pode trazer só os arquivos novos, ou nada.
    profile      : None ou "generico" usa os prompts genéricos; "auto" deixa o roteador escolher um
                   perfil de perfis/ para cada documento; qualquer outro id força esse perfil.
    vision       : função (imagem, contexto) -> Markdown. Liga a leitura de figuras.
    llm_mentions : modelo mais barato só para a coleta de menções (padrão: o mesmo `llm`).
    reuse        : False ignora o que está no estado, menos as correções manuais.
    remove       : nomes de documentos a tirar da base.
    normalize    : traz os predicados para o vocabulário do perfil.
    judge        : juiz da consolidação final (kg_consolidate.llm_judge); None não consolida.
    coverage_budget: laço de cobertura. Entidade que ficou sem ligação volta ao LLM, com a pergunta
                   dirigida a ela, nos trechos em que foi citada. O valor é o teto de chamadas a
                   mais por documento, como fração das chamadas dele (0 desliga).
    gates        : limites dos portões de qualidade por documento (padrão: GATES).
    progress     : função chamada a cada avanço com {"etapa", "descricao", "feito", "total", "pct"}.
                   O percentual é uma estimativa pelas etapas (STAGES), não uma previsão de tempo.
    """
    report = progress_reporter(progress)
    report("leitura", 0, 1)
    state = load_state(registry_path)
    if not reuse:
        state = {**empty_state(), "correcoes": state["correcoes"]}
    def reading(name: str, done: int, total: int, index: int, count: int) -> None:
        detail = name if total <= 1 else f"{name}, {total} páginas"   # `done` em PDF é estimado pelo tempo
        report("leitura", index * total + done, count * total,
               detail if count == 1 else f"arquivo {index + 1} de {count}, {detail}")

    by_doc, ingest = load_documents(paths, state, max_chunk_chars, vision, ocr_lang, remove, on_read=reading)
    records = state["documentos"]
    all_chunks = [c for cs in by_doc.values() for c in cs]
    chunks = [c for c in all_chunks if _reads_as_text(c)]
    tables = [c for c in all_chunks if c.kind == "table"]
    figures = [c for c in all_chunks if c.kind == "figure"]
    if not chunks and not tables:
        raise ValueError("Nenhum trecho de texto ou tabela extraído dos caminhos informados."
                         + (f" Falhas: {ingest['falharam']}" if ingest["falharam"] else ""))
    report("leitura", 1, 1)
    ask = _Asker(llm, workers, llm_mentions)
    ask.on_step = report
    rejected: Counter = Counter()
    log: dict = {}
    reused: Counter = Counter()

    docs = list(by_doc)
    mode = profile or GENERIC.id
    profiles = load_profiles(profiles_dir) if mode != GENERIC.id else {GENERIC.id: GENERIC}
    if mode not in ("auto", GENERIC.id) and mode not in profiles:
        raise ValueError(f"Perfil desconhecido: {mode}. Disponíveis: {sorted(profiles)}")
    routing: dict[str, dict] = {}
    for doc in docs:
        rec = records[doc]
        old = rec.get("perfil") or {}
        if rec.get("modo_perfil") == mode and old.get("perfil") in profiles:
            routing[doc] = old
            reused["roteador"] += mode == "auto"
            continue
        if mode == "auto":                                       # uma chamada por documento
            routing[doc] = route(doc, by_doc[doc], lambda prompt: ask.many([prompt], "roteador")[0], profiles)
        elif mode == GENERIC.id:
            routing[doc] = {"perfil": GENERIC.id, "confianca": None, "motivo": "padrão"}
        else:
            routing[doc] = {"perfil": mode, "confianca": None, "motivo": "informado na chamada"}
        rec["perfil"] = routing[doc]
        # roteador sem resposta válida cai no genérico só nesta execução; na próxima, pergunta de novo
        rec["modo_perfil"] = None if routing[doc]["motivo"].startswith("resposta inválida") else mode
    profile_of = {doc: profiles[r["perfil"]] for doc, r in routing.items()}

    # menções: só dos trechos que ainda não têm resposta guardada para este perfil
    todo: list[Chunk] = []
    for doc in docs:
        rec, sig = records[doc], text_hash(MENTION_PROMPT, profile_of[doc].signature())
        if rec.get("mencoes_sig") != sig:
            rec["mencoes"], rec["mencoes_sig"] = {}, sig
        todo += [c for c in by_doc[doc] if _reads_as_text(c) and c.id not in rec["mencoes"]]
    answered: set = set()
    fresh: dict[str, list[dict]] = defaultdict(list)
    for m in collect_mentions(todo, ask, rejected, profile_of, answered):
        fresh[m["chunk"].id].append({k: v for k, v in m.items() if k != "chunk"})
    for c in todo:
        if c.id in answered:
            records[c.doc]["mencoes"][c.id] = fresh.get(c.id, [])
    reused["mencoes"] = len(chunks) - len(todo)
    text_mentions = [dict(m, chunk=c) for c in chunks for m in records[c.doc]["mencoes"].get(c.id, [])]

    table_mentions, table_relations, _ = table_facts(tables)
    figure_mentions, figure_relations = figure_facts(figures)
    mentions = text_mentions + table_mentions + figure_mentions
    registry, key_to_id = build_registry(mentions, ask, log, profile_of=profile_of, decisions=state["decisoes"],
                                         corrections=state["correcoes"])
    top = [rid for rid, _ in sorted(registry.items(), key=lambda kv: -kv[1].mentions)[:frequent]]

    # extração: a resposta guardada de um trecho vale enquanto as entidades que foram oferecidas a ele
    # continuarem inteiras e nenhuma entidade citada no trecho tiver ficado de fora
    answers: dict[str, dict | None] = {}
    id_maps: dict[str, dict[str, str | None]] = {}
    todo = []
    for doc in docs:
        rec, sig = records[doc], text_hash(EXTRACT_PROMPT, profile_of[doc].signature())
        if rec.get("extracao_sig") != sig:
            rec["extracao"], rec["extracao_sig"] = {}, sig
    for c in chunks:
        old = records[c.doc]["extracao"].get(c.id)
        if old:
            now = {rid: {key_to_id[k] for k in keys if k in key_to_id} for rid, keys in old["oferecidos"].items()}
            offered = {next(iter(v)) for v in now.values() if v}
            # entidade oferecida que depois foi partida em duas: só importa se a resposta apontou para
            # ela por descrição ("o pai"); menção que é um nome do registro se resolve pelo nome
            by_id = {str(e.get("id") or "") for e in _ends(old["resposta"])
                     if reg_key(str(e.get("mencao") or "")) not in key_to_id}
            if (not any(len(now.get(rid, ())) > 1 for rid in by_id)
                    and set(registry_slice(c, registry, [])) <= offered):
                answers[c.id] = old["resposta"]
                id_maps[c.id] = {rid: next(iter(v), None) for rid, v in now.items()}
                continue
        todo.append(c)
    slices = [registry_slice(c, registry, top) for c in todo]
    prompts = [EXTRACT_PROMPT.format(registry=_slice_text(ids, registry), focus=p.focus_text(),
                                     predicates=p.predicate_rule(), context=c.context, text=c.text)
               for c, ids in zip(todo, slices) for p in [profile_of[c.doc]]]
    for c, ids, data in zip(todo, slices, ask.many(prompts, "extracao")):
        answers[c.id] = data
        id_maps[c.id] = {rid: rid for rid in ids}
        if data is not None:
            records[c.doc]["extracao"][c.id] = {"resposta": data,
                                                "oferecidos": {rid: registry[rid].keys for rid in ids}}
    reused["extracao"] = len(chunks) - len(todo)
    renamed = (normalize_predicates(chunks, answers, profile_of, ask, state["decisoes"]["predicados"])
               if normalize else {})

    how: Counter = Counter()

    def resolve(end, id_map: dict, flat: str) -> tuple[str, str, bool] | None:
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
            if rid and id_map.get(rid) != literal:
                how["id_corrigido_pelo_nome"] += 1
            return literal, mention, False
        if not id_map.get(rid):
            rejected["mencao_nao_resolvida" if not rid else "id_fora_do_registro"] += 1
            return None
        return id_map[rid], mention, True

    entities: dict[str, Entity] = {}
    for m in mentions:                                           # proveniência das entidades: as menções
        rid = key_to_id.get(reg_key(m["nome"]))
        if rid is None:                                          # palavra comum, barrada pelo portão
            continue
        e = registry[rid]
        ent = entities.setdefault(rid, Entity(e.name, e.top_type, e.summary, [n for n in e.names if n != e.name]))
        c = m["chunk"]
        page = c.pages[0] if c.pages else None
        method = m.get("method") or ("vision" if c.source == "vision" else "llm")
        if method == "table" and c.source == "vision":
            method = "vision"                                    # tabela de dados lida de uma figura
        structured = "method" in m
        ent.provenance.append(Provenance(c.id, c.doc, page, m["evidence"] if structured else m["frase"], method))
        ent.facets.setdefault(c.doc, m["frase"] if structured else e.summary)
        for name, value, where in m.get("attributes", []):       # células da linha, com a coordenada
            ent.attributes.append({"name": _slug(name), "value": value, "doc": c.doc, "page": page,
                                   "chunk_id": c.id, "evidence": where, "method": method})

    merged: dict[tuple[str, str, str], Relation] = {}
    per_doc: dict[str, Counter] = defaultdict(Counter)           # relações brutas e aceitas, por documento

    def absorb(chunk: Chunk, data: dict | None, id_map: dict, targets: set | None = None) -> None:
        """Valida uma resposta da extração e junta ao grafo. Com `targets` (laço de cobertura), só
        entra o que tem uma das entidades-alvo em uma ponta."""
        flat = _flat(chunk.text)
        page = chunk.pages[0] if chunk.pages else None
        rename = renamed.get(profile_of[chunk.doc].id, {})
        seen_by_model = chunk.source == "vision"
        for r in _as_list((data or {}).get("relations")):
            if not isinstance(r, dict):
                continue
            per_doc[chunk.doc]["brutas"] += 1
            s, t = resolve(r.get("source"), id_map, flat), resolve(r.get("target"), id_map, flat)
            ev, pred = str(r.get("evidence") or "").strip(), _slug(str(r.get("predicate") or ""))
            if s is None or t is None:
                continue
            if targets is not None and s[0] not in targets and t[0] not in targets:
                rejected["relacao_fora_do_alvo"] += 1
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
            how["relacao_pelo_laco_de_cobertura"] += targets is not None
            per_doc[chunk.doc]["aceitas"] += 1
            if pred in rename:
                how["predicado_normalizado"] += 1
                pred = rename[pred]
            src, tgt = registry[s[0]].name, registry[t[0]].name
            note = "" if not by_registry else f" [menções: {s[1]} → {t[1]}]"
            rel = merged.setdefault((src, pred, tgt), Relation(src, tgt, pred, str(r.get("description") or ""),
                                                               weight=0, confidence=conf))
            rel.confidence = max(rel.confidence, conf)
            if chunk.id not in {p.chunk_id for p in rel.provenance}:
                rel.weight += 1
            rel.provenance.append(Provenance(chunk.id, chunk.doc, page, ev + note,
                                             "vision" if seen_by_model else "registry" if by_registry else "llm"))
        for a in _as_list((data or {}).get("attributes")):
            if not isinstance(a, dict):
                continue
            who = resolve(a.get("entity"), id_map, flat)
            name, value = _slug(str(a.get("name") or "")), str(a.get("value") or "").strip()
            if who is None or not value or _flat(value) not in flat:
                rejected["atributo_fora_da_fonte"] += who is not None
                continue
            if who[0] in entities and (targets is None or who[0] in targets):
                entities[who[0]].attributes.append({
                    "name": name, "value": value, "doc": chunk.doc, "page": page, "chunk_id": chunk.id,
                    "evidence": str(a.get("evidence") or "").strip() or value,
                    "method": "vision" if seen_by_model else "registry" if who[2] else "llm"})

    for chunk in chunks:
        absorb(chunk, answers.get(chunk.id), id_maps.get(chunk.id, {}))

    n_structured = 0
    for c in figures:                                            # a figura mostra as entidades que cita
        owner = key_to_id.get(reg_key(c.caption)) if c.caption else None
        if owner is None:
            continue
        flat, where = _flat(c.text + "\n" + c.ocr), f"p.{c.pages[0]}" if c.pages else c.doc
        for rid, e in registry.items():
            if rid != owner and any(_has(n, flat) for n in e.names):
                figure_relations.append(RawRelation(c.caption, e.name, "mostra", f"{c.caption} mostra {e.name}",
                                                    f"{where}, texto da figura", c, "structure"))

    for r in table_relations + figure_relations:                 # células e setas: as duas pontas pelo nome
        n_structured += 1
        from_figure = r.chunk.kind == "figure"
        s, t = key_to_id.get(reg_key(r.src)), key_to_id.get(reg_key(r.tgt))
        if s is None or t is None:
            # valor de célula que não é entidade do registro é atributo, não relação
            rejected["relacao_de_figura_nao_resolvida" if from_figure
                     else "relacao_de_tabela_nao_resolvida"] += not r.soft_target
            continue
        if s == t:
            continue
        how["relacao_de_figura" if from_figure else "relacao_de_tabela"] += 1
        method = "vision" if r.chunk.source == "vision" and r.method != "structure" else r.method
        src, tgt = registry[s].name, registry[t].name
        rel = merged.setdefault((src, r.predicate, tgt), Relation(src, tgt, r.predicate, r.description,
                                                                  weight=0, confidence=r.confidence))
        rel.confidence = max(rel.confidence, r.confidence)
        if r.chunk.id not in {p.chunk_id for p in rel.provenance}:
            rel.weight += 1
        rel.provenance.append(Provenance(r.chunk.id, r.chunk.doc, r.chunk.pages[0] if r.chunk.pages else None,
                                         r.evidence, method))

    # laço de cobertura: entidade do registro que ficou sem nenhuma ligação volta ao LLM nos trechos em
    # que foi citada, com a pergunta dirigida a ela. Orçamento por documento: uma fração das chamadas.
    def unlinked() -> list[str]:
        names = {x for r in merged.values() for x in (r.src, r.tgt)}
        return [rid for rid, e in entities.items() if e.name not in names and not e.attributes]

    orphans = set(unlinked())
    loop = {"sem_ligacao_antes": len(orphans), "alvos": 0, "chamadas": 0, "reaproveitadas": 0}
    cited: dict[str, set] = defaultdict(set)                     # trecho -> órfãs citadas nele
    for m in text_mentions:
        rid = key_to_id.get(reg_key(m["nome"]))
        if rid in orphans:
            cited[m["chunk"].id].add(rid)
    plan: list[tuple[Chunk, list[str]]] = []
    spent: Counter = Counter()
    times: Counter = Counter()                                   # cada órfã é perguntada em até 2 trechos
    n_text = Counter(c.doc for c in chunks)
    for c in sorted((c for c in chunks if cited.get(c.id)), key=lambda c: (-len(cited[c.id]), c.doc, c.order)):
        targets = sorted(rid for rid in cited[c.id] if times[rid] < 2)
        if not targets or coverage_budget <= 0 or spent[c.doc] >= math.ceil(coverage_budget * 2 * n_text[c.doc]):
            continue
        spent[c.doc] += 1
        times.update(targets)
        plan.append((c, targets))
    loop["alvos"] = len(times)
    todo_loop = []
    for c, targets in plan:
        rec = records[c.doc].setdefault("laco", {})
        old = rec.get(c.id)
        target_keys = sorted(k for rid in targets for k in registry[rid].keys)
        if old and old.get("alvos") == target_keys and old.get("sig") == text_hash(FOCUS_PROMPT, profile_of[c.doc].signature()):
            now = {rid: {key_to_id[k] for k in keys if k in key_to_id} for rid, keys in old["oferecidos"].items()}
            if all(len(v) <= 1 for v in now.values()):
                absorb(c, old["resposta"], {rid: next(iter(v), None) for rid, v in now.items()}, set(targets))
                loop["reaproveitadas"] += 1
                continue
        todo_loop.append((c, targets, target_keys))
    slices = [list(dict.fromkeys(targets + registry_slice(c, registry, top))) for c, targets, _ in todo_loop]
    prompts = [FOCUS_PROMPT.format(targets="\n".join(f"{rid} | {registry[rid].name}" for rid in targets),
                                   registry=_slice_text(ids, registry), predicates=profile_of[c.doc].predicate_rule(),
                                   context=c.context, text=c.text)
               for (c, targets, _), ids in zip(todo_loop, slices)]
    for (c, targets, target_keys), ids, data in zip(todo_loop, slices, ask.many(prompts, "laco_de_cobertura")):
        loop["chamadas"] += 1
        if data is not None:
            records[c.doc]["laco"][c.id] = {"alvos": target_keys, "resposta": data,
                                            "sig": text_hash(FOCUS_PROMPT, profile_of[c.doc].signature()),
                                            "oferecidos": {rid: registry[rid].keys for rid in ids}}
        absorb(c, data, {rid: rid for rid in ids}, set(targets))
    for doc in docs:                                             # resposta do laço de um trecho que saiu do plano
        planned = {c.id for c, _ in plan if c.doc == doc}
        records[doc]["laco"] = {k: v for k, v in records[doc].get("laco", {}).items() if k in planned}
    loop["sem_ligacao_depois"] = len(unlinked())
    loop["entidades_ligadas"] = len(orphans) - len(orphans & set(unlinked()))

    relations = list(merged.values())
    linked = {r.src for r in relations} | {r.tgt for r in relations}
    kept = {e.name: e for e in entities.values()
            # com nome próprio fica mesmo sem relação: o portão já tirou as palavras comuns
            if e.name in linked or e.attributes or len({p.chunk_id for p in e.provenance}) >= 2
            or _is_proper(e.name)}
    kb = KnowledgeBase(all_chunks, kept, relations, Schema(entity_types=list(TOP_TYPES)), {})
    kb.report = quality_report(kb, rejected, sum(len(e.names) - 1 for e in registry.values()),
                               len(mentions), sum(d["brutas"] for d in per_doc.values()) + n_structured,
                               ingest["ignorados"], ask.failures)
    steps = ("roteador", "mencoes", "juiz_do_registro", "portao_do_registro", "resumos", "extracao", "predicados",
             "laco_de_cobertura")
    reused["laco_de_cobertura"] = loop["reaproveitadas"]
    # portões de qualidade, por documento
    with_mention = {m["chunk"].id for m in text_mentions if key_to_id.get(reg_key(m["nome"]))}
    in_doc: dict[str, set] = defaultdict(set)
    for e in entities.values():
        for p in e.provenance:
            in_doc[p.doc].add(e.name)
    gate_report: dict[str, dict] = {}
    for doc in docs:
        texts = [c for c in chunks if c.doc == doc]
        if not texts:
            continue
        raw, ok = per_doc[doc]["brutas"], per_doc[doc]["aceitas"]
        metrics = {"taxa_de_rejeicao_pct": round(100 * (raw - ok) / raw, 1) if raw else None,
                   "relacoes_por_trecho": round(ok / len(texts), 2),
                   "entidades_sem_ligacao_pct": round(100 * len(in_doc[doc] - linked) / len(in_doc[doc]), 1)
                   if in_doc[doc] else None,
                   "trechos_sem_entidade_pct": round(100 * sum(c.id not in with_mention for c in texts) / len(texts), 1)}
        gate_report[doc] = {**metrics, "reprovado_em": quality_gates(metrics, gates)}
    reused.update(log["reaproveitado"])
    notes = {key: [f"{doc} {x}" for doc in docs for x in records[doc]["notas"][src]]
             for key, src in (("trechos_ilegiveis", "ilegiveis"), ("linhas_de_borda_removidas", "bordas"),
                              ("ordem_das_paginas", "ordem"))}
    kb.report.update({
        "extrator_de_texto": "kg_registry (menções, registro, extração)",
        "chamadas_ao_llm_por_passo": {s: ask.steps[s] for s in steps},
        "reaproveitado_do_estado": {s: reused[s] for s in steps if s != "predicados"},
        "laco_de_cobertura": loop,
        "portoes": gate_report,
        "documentos_para_revisao": sorted(d for d, g in gate_report.items() if g["reprovado_em"]),
        "ingestao": {k: v for k, v in ingest.items() if v},
        "registro": {"entradas": len(registry), "entidades_mantidas": len(kept),
                     "entidades_descartadas_sem_relacao": len(entities) - len(kept),
                     "fusoes_pelo_juiz": log["fusoes_pelo_juiz"],
                     "sem_nome_proprio": log["sem_nome_proprio"],
                     "descartadas_por_serem_genericas": log["descartadas_por_serem_genericas"],
                     "descartadas_por_fusao_ambigua": log["descartadas_por_fusao_ambigua"],
                     "fusoes_pelo_portao": log["fusoes_pelo_portao"],
                     "sem_resposta_do_portao": log["sem_resposta_do_portao"],
                     "outros_nomes_ambiguos": log["outros_nomes_ambiguos"],
                     "correcoes_aplicadas": log["correcoes_aplicadas"]},
        "como_as_relacoes_foram_resolvidas": dict(how),
        "perfis": routing,
        "predicados": _predicate_stats(relations, profile_of, renamed),
        "tabelas": {"trechos": len(tables), "linhas_e_colunas_no_registro": len(table_mentions)},
        "figuras": {"descritas_por_visao": sum(c.source == "vision" for c in figures),
                    "so_com_ocr": sum(c.source != "vision" for c in figures),
                    "rotulos_no_registro": len(figure_mentions)},
        **notes,
        "divergencias": find_conflicts(kb),
    })
    stats = [records[doc]["notas"]["visao"] for doc in docs if records[doc]["notas"].get("visao")]
    if stats:
        kb.report["visao"] = {"figuras": [f for s in stats for f in s.get("figuras", [])],
                              "falhas": [f for s in stats for f in s.get("falhas", [])],
                              "ignoradas_por_tamanho": sum(s.get("ignoradas_por_tamanho", 0) for s in stats)}
    state["entradas"] = [asdict(e) for e in registry.values()]
    report("consolidacao", 0, 1)
    if judge is not None:                                        # nomes sem palavra em comum ("nível Gold")
        from kg_consolidate import consolidate_entities
        kb = consolidate_entities(kb, judge=_stable_judge(judge, state["decisoes"]["consolidacao"]),
                                  never=state["correcoes"]["separar"])
    if registry_path:
        save_state(state, registry_path)
    report("consolidacao", 1, 2)                                 # falta gravar os formatos de saída
    return kb
