"""Testa o que a base guarda entre execuções, com um LLM falso (sem chave de API).

    python test_estado.py

Cobre: decisões do portão e do juiz gravadas (mesmo documento, mesmo grafo), correções manuais,
ingestão incremental (só o que mudou volta ao LLM), normalização de predicados, figuras ligadas ao
registro e páginas fora de ordem.
"""
import json
import re
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import kg_compiler as kg  # noqa: E402
import kg_registry as reg  # noqa: E402
import lastro  # noqa: E402

A = """# Um

Miguel é pai de Isaura. Miguel vive no Recife.

# Dois

A carta chegou ao Recife. Isaura leu a carta.

# Quatro

Leôncio mora em Campos. A fazenda de Campos é de Leôncio.
"""
B = """# Três

Álvaro ama Isaura. Álvaro mora no Recife.
"""
CATALOG = [("Miguel", "Personagem"), ("Isaura", "Personagem"), ("Recife", "Lugar"), ("carta", "Objeto"),
           ("Leôncio", "Personagem"), ("fazenda de Campos", "Lugar"), ("Campos", "Lugar"), ("Álvaro", "Personagem"),
           ("Diretoria de Marketing", "Grupo"), ("Gerência de Fidelidade", "Grupo"),
           ("Geraldo", "Personagem"), ("Malvina", "Personagem")]
C = """# Seis

Geraldo visitou Malvina. Geraldo é advogado no Recife.
"""
ORG = """Tipo: organograma
Descrição: Organograma da área de fidelidade. A Diretoria de Marketing está no topo e a Gerência de Fidelidade abaixo dela.

Ligações:
- Gerência de Fidelidade -> Diretoria de Marketing: responde a
- Gerência de CRM -> Diretoria de Marketing: responde a
"""
calls: list[str] = []
gate_calls = [0]


def fake_llm(prompt: str) -> str:
    calls.append(prompt)
    text = prompt.split('Trecho:\n"""', 1)[1].rsplit('"""', 1)[0] if 'Trecho:\n"""' in prompt else ""
    if prompt.startswith("Liste as entidades"):
        return json.dumps({"entidades": [{"nome": n, "tipo": t, "outros_nomes": [], "frase": ""}
                                         for n, t in CATALOG if n in text]})
    if prompt.startswith("Classifique entradas"):                # o portão muda de ideia a cada chamada
        gate_calls[0] += 1
        kind = "especifica" if gate_calls[0] == 1 else "generica"
        return json.dumps({"itens": [{"n": int(n), "classe": kind, "id": ""}
                                     for n in re.findall(r"^(\d+)\. ", prompt, flags=re.M)]})
    if prompt.startswith("Dois nomes"):                          # o juiz erra: funde a fazenda com a vila
        pair = set(re.findall(r"^[AB]: (.+) \(\w+\)$", prompt, flags=re.M))
        return json.dumps({"same": pair == {"Campos", "fazenda de Campos"}})
    if prompt.startswith("Escreva em até duas frases"):
        return '{"resumo": "resumo de teste"}'
    if prompt.startswith("Relações extraídas"):
        return json.dumps({"itens": [{"n": int(n), "canonico": "mora_em" if p == "vive_em" else None}
                                     for n, p in re.findall(r"^(\d+)\. (\w+) \(", prompt, flags=re.M)]})
    ids = {}
    for rid, name, also in re.findall(r"^(E\w{6}) \| ([^|(]+?)(?: \(também: ([^)]*)\))? \|", prompt, flags=re.M):
        for n in [name] + [x.strip() for x in also.split(",") if x.strip()]:
            ids[n] = rid

    def rel(s, t, pred, ev, sm=None, tm=None):
        return {"source": {"mencao": sm or s, "id": ids.get(s, "")}, "target": {"mencao": tm or t, "id": ids.get(t, "")},
                "predicate": pred, "evidence": ev, "confidence": 0.9}
    rels = []
    if prompt.startswith("Releia o trecho"):                     # laço de cobertura: pergunta dirigida
        if re.search(r"^E\w{6} \| Malvina$", prompt, flags=re.M):
            rels = [rel("Geraldo", "Malvina", "visita", "Geraldo visitou Malvina"),
                    rel("Geraldo", "Recife", "mora_em", "Geraldo é advogado no Recife")]   # fora do alvo
        return json.dumps({"relations": rels, "attributes": []})
    if "Geraldo" in text:                                        # a extração esquece Malvina
        rels = [rel("Geraldo", "Recife", "trabalha_em", "Geraldo é advogado no Recife")]
    elif "pai de Isaura" in text:
        rels = [rel("Miguel", "Isaura", "pai_de", "Miguel é pai de Isaura"),
                rel("Miguel", "Recife", "vive_em", "Miguel vive no Recife")]
    elif "carta" in text:
        rels = [rel("Isaura", "carta", "lê", "Isaura leu a carta")]
    elif "Leôncio" in text:
        rels = [rel("Leôncio", "Campos", "mora_em", "Leôncio mora em Campos"),
                rel("fazenda de Campos", "Leôncio", "pertence_a", "A fazenda de Campos é de Leôncio", sm="A fazenda")]
    elif "Álvaro" in text:
        rels = [rel("Álvaro", "Isaura", "ama", "Álvaro ama Isaura"),
                rel("Álvaro", "Recife", "mora_em", "Álvaro mora no Recife")]
    return json.dumps({"relations": rels, "attributes": []})


results = []


def check(name: str, ok: bool) -> None:
    results.append(bool(ok))
    print(f"{'ok    ' if ok else 'FALHOU'} {name}")


def graph(kb) -> tuple[set, set]:
    return set(kb.entities), {(r.src, r.predicate, r.tgt) for r in kb.relations}


def build(paths, out, **kw):
    calls.clear()
    return lastro.compilar(paths, llm=fake_llm, saida=out, perfil="narrativo", consolidar=False, workers=1, **kw)


with tempfile.TemporaryDirectory() as tmp:
    tmp = Path(tmp)
    a, b, out = tmp / "a.md", tmp / "b.md", tmp / "base"
    a.write_text(A, encoding="utf-8")
    b.write_text(B, encoding="utf-8")

    # ------------------------------------------------------------- decisões gravadas
    kb1 = build([a], out)
    rel1 = graph(kb1)[1]
    check("primeira execução: o portão mantém a entrada e o juiz funde os dois nomes",
          "carta" in kb1.entities and kb1.report["registro"]["fusoes_pelo_juiz"] != []
          and sum(n in kb1.entities for n in ("Campos", "fazenda de Campos")) == 1)
    check("predicado fora do vocabulário é trazido para ele", ("Miguel", "mora_em", "Recife") in rel1
          and kb1.report["predicados"]["normalizados"] == {"narrativo": {"vive_em": "mora_em"}})
    check("predicado sem equivalente fica como saiu", ("Miguel", "pai_de", "Isaura") in rel1)
    kb2 = build([a], out)
    check("segunda execução: nenhuma chamada ao LLM", calls == [] and sum(kb2.report["chamadas_ao_llm_por_passo"].values()) == 0)
    check("segunda execução: o mesmo grafo", graph(kb2) == graph(kb1))
    check("relatório diz o que veio do estado", kb2.report["reaproveitado_do_estado"]["mencoes"] == 3
          and kb2.report["reaproveitado_do_estado"]["extracao"] == 3
          and kb2.report["reaproveitado_do_estado"]["portao_do_registro"] == 1
          and kb2.report["ingestao"] == {"sem_mudanca": ["a.md"]})
    calls.clear()
    loose = reg.build_with_registry([a], fake_llm, workers=1, profile="narrativo")
    check("sem o estado, o portão decide de novo e o grafo muda", "carta" not in loose.entities)

    # ------------------------------------------------------------- ingestão incremental
    kb3 = build([b], out)                                        # só o arquivo novo
    steps = kb3.report["chamadas_ao_llm_por_passo"]
    check("documento novo: só ele vai ao LLM", steps["mencoes"] == 1 and steps["extracao"] == 1
          and steps["juiz_do_registro"] == 0 and steps["portao_do_registro"] == 0)
    check("documento anterior continua na base sem ser passado de novo",
          kb3.report["ingestao"] == {"novos": ["b.md"], "mantidos_do_estado": ["a.md"]}
          and {"Miguel", "carta", "Álvaro"} <= set(kb3.entities))
    check("a mesma entidade é reconhecida entre os arquivos",
          {p.doc for p in kb3.entities["Isaura"].provenance} == {"a.md", "b.md"}
          and ("Álvaro", "ama", "Isaura") in graph(kb3)[1])
    gate_calls[0] = 0
    whole = reg.build_with_registry([a, b], fake_llm, workers=1, profile="narrativo")
    check("incremental e de uma vez dão o mesmo grafo", graph(whole) == graph(kb3))

    # ------------------------------------------------------------- correção manual
    check("correção é gravada uma vez", lastro.corrigir(out, "separar", "Campos", "fazenda de Campos")
          and not lastro.corrigir(out, "separar", "fazenda de Campos", "Campos"))
    kb4 = build([], out)                                         # recompila do estado, sem os arquivos
    check("fusão errada é desfeita", {"Campos", "fazenda de Campos"} <= set(kb4.entities)
          and ("Leôncio", "mora_em", "Campos") in graph(kb4)[1]
          and ("fazenda de Campos", "pertence_a", "Leôncio") in graph(kb4)[1]
          and kb4.report["registro"]["fusoes_pelo_juiz"] == []
          and kb4.report["registro"]["correcoes_aplicadas"] == ["separar: Campos | fazenda de Campos"])
    check("só o trecho que citava a entidade desfeita é extraído de novo",
          kb4.report["chamadas_ao_llm_por_passo"]["extracao"] == 1
          and kb4.report["chamadas_ao_llm_por_passo"]["mencoes"] == 0)
    lastro.corrigir(out, "descartar", "carta")
    kb5 = build([], out)
    check("descartar tira a entrada do registro", "carta" not in kb5.entities and "Isaura" in kb5.entities)
    lastro.corrigir(out, "manter", "carta")
    check("manter desfaz o descartar e dispensa o portão", "carta" in build([], out).entities)

    # ------------------------------------------------------------- remover e alterar
    kb6 = build([], out, remover=["b.md"])
    check("documento removido sai da base", "Álvaro" not in kb6.entities and kb6.report["ingestao"]["removidos"] == ["b.md"])
    a.write_text(A + "\n# Cinco\n\nÁlvaro ama Isaura.\n", encoding="utf-8")
    kb7 = build([a], out)
    check("arquivo alterado é lido de novo", kb7.report["ingestao"] == {"alterados": ["a.md"]}
          and kb7.report["chamadas_ao_llm_por_passo"]["mencoes"] == 4 and "Álvaro" in kb7.entities)
    kb8 = build([a], out, refazer=True)
    check("refazer ignora o estado e mantém as correções", kb8.report["chamadas_ao_llm_por_passo"]["mencoes"] == 4
          and {"Campos", "fazenda de Campos", "carta"} <= set(kb8.entities))
    (tmp / "ruim.pdf").write_bytes(b"isto nao e um pdf")
    kb9 = build([a, tmp / "ruim.pdf"], out)
    check("arquivo corrompido não derruba os outros", "Isaura" in kb9.entities
          and kb9.report["ingestao"]["falharam"][0].startswith("ruim.pdf"))

    # ------------------------------------------------------------- laço de cobertura e portões
    c, out_c = tmp / "c.md", tmp / "base_c"
    c.write_text(C, encoding="utf-8")
    off = reg.build_with_registry([c], fake_llm, workers=1, profile="narrativo", coverage_budget=0)
    check("sem o laço, a entidade fica sem ligação", "Malvina" in off.entities
          and not any("Malvina" in (r.src, r.tgt) for r in off.relations)
          and off.report["laco_de_cobertura"] == {"sem_ligacao_antes": 1, "alvos": 0, "chamadas": 0,
                                                  "reaproveitadas": 0, "sem_ligacao_depois": 1, "entidades_ligadas": 0})
    kbl = build([c], out_c)
    loop = kbl.report["laco_de_cobertura"]
    check("o laço pergunta só pela entidade sem ligação e a liga", ("Geraldo", "visita", "Malvina") in graph(kbl)[1]
          and loop["chamadas"] == 1 and loop["sem_ligacao_antes"] == 1 and loop["sem_ligacao_depois"] == 0
          and kbl.report["chamadas_ao_llm_por_passo"]["laco_de_cobertura"] == 1)
    check("relação do laço que não toca a entidade-alvo é recusada",
          kbl.report["rejeicoes"].get("relacao_fora_do_alvo") == 1 and ("Geraldo", "mora_em", "Recife") not in graph(kbl)[1]
          and kbl.report["como_as_relacoes_foram_resolvidas"]["relacao_pelo_laco_de_cobertura"] == 1)
    kbl2 = build([c], out_c)
    check("resposta do laço é reaproveitada", calls == [] and graph(kbl2) == graph(kbl)
          and kbl2.report["laco_de_cobertura"]["reaproveitadas"] == 1)
    gate = kbl.report["portoes"]["c.md"]
    check("portões medem o documento", gate["relacoes_por_trecho"] == 2.0 and gate["entidades_sem_ligacao_pct"] == 0.0
          and gate["trechos_sem_entidade_pct"] == 0.0 and gate["taxa_de_rejeicao_pct"] == 33.3
          and gate["reprovado_em"] == [] and kbl.report["documentos_para_revisao"] == [])
    strict = reg.build_with_registry([c], fake_llm, workers=1, profile="narrativo",
                                     gates={"relacoes_por_trecho": ("min", 5.0)})
    check("documento que não passa em um portão é marcado para revisão",
          strict.report["documentos_para_revisao"] == ["c.md"]
          and strict.report["portoes"]["c.md"]["reprovado_em"] == ["relacoes_por_trecho"])
    check("portão sem medida não reprova, e medida acima do limite reprova",
          reg.quality_gates({"taxa_de_rejeicao_pct": 50.0, "relacoes_por_trecho": None}) == ["taxa_de_rejeicao_pct"])

    # ------------------------------------------------------------- figuras
    png = Path(__file__).parent / "corpus_visao" / "organograma.png"
    calls.clear()
    kbf = reg.build_with_registry([png], fake_llm, workers=1, vision=lambda image, context: ORG)
    relf = {(r.src, r.predicate, r.tgt): r for r in kbf.relations}
    arrow = relf.get(("Gerência de CRM", "responde_a", "Diretoria de Marketing"))
    check("seta do diagrama vira relação com origem 'vision'",
          arrow is not None and arrow.provenance[0].method == "vision" and arrow.confidence == 0.8)
    check("descrição da figura passa pela coleta de menções",
          any(p.startswith("Liste as entidades") and "Organograma da área" in p for p in calls))
    check("a figura é um nó ligado ao que mostra",
          ("organograma.png", "mostra", "Diretoria de Marketing") in relf
          and relf[("organograma.png", "mostra", "Diretoria de Marketing")].provenance[0].method == "structure")
    check("relatório conta as figuras", kbf.report["figuras"]["descritas_por_visao"] == 1
          and kbf.report["visao"]["figuras"][0]["ligacoes"] == 2)

seen = []
stable = reg._stable_judge(lambda x, y: seen.append(1) or True, store := {})
check("juiz da consolidação não repete a pergunta", stable({"name": "A"}, {"name": "B"})
      and stable({"name": "B"}, {"name": "A"}) and len(seen) == 1 and store == {"A||B": True})

# ----------------------------------------------------------------- páginas fora de ordem
P = kg.Block
check("ordem pelos números impressos", kg._page_order([3, 1, 2, 5, 4, 6]) == [1, 2, 0, 4, 3, 5]
      and kg._page_order([1, 2, 3, 4, 5, 6]) is None and kg._page_order([7, 7, 7, 7, 7, 7]) is None
      and kg._page_order([None, 2, None, None, 1, None]) is None)
check("página sem número fica antes da seguinte", kg._page_order([None, 4, 1, 2, 5, 6]) == [2, 3, 0, 1, 4, 5])
shuffled = [P("paragraph", f"texto da página {n}.", page=i) for i, n in enumerate([3, 1, 2, 4], 1)]
shuffled = [x for b, n in zip(shuffled, [3, 1, 2, 4]) for x in (b, P("paragraph", str(n), page=b.page))]
notes: list = []
fixed = kg._fix_page_order(shuffled, notes)
check("páginas voltam à ordem de leitura e a página do arquivo fica na proveniência",
      [b.text for b in fixed if b.text.startswith("texto")] == [f"texto da página {n}." for n in (1, 2, 3, 4)]
      and [b.page for b in fixed if b.text.startswith("texto")] == [2, 3, 1, 4] and "reordenadas" in notes[0].text)
check("'CAPÍTULO 16' no alto da página não é número de página",
      kg._printed_page([P("paragraph", "CAPÍTULO 16", page=1), P("paragraph", "Era uma vez.", page=1)]) is None)
book = []
for page, chapter in enumerate([16, 0, 3, 0, 21, 12, 1], 1):     # 0 = página sem título
    if chapter:
        book.append(P("heading", f"CAPÍTULO {chapter}", level=1, page=page))
    book.append(P("paragraph", f"Texto da página {page}.", page=page))
notes = []
isolated = kg._isolate_pages(book, notes)
chunks = kg.build_chunks("livro.pdf", isolated)
path_of = {c.pages[0]: c.heading_path for c in chunks}
check("sem número impresso, página sem título não herda o capítulo da página anterior",
      notes and path_of[2] == [] and path_of[4] == [] and path_of[1] == ["CAPÍTULO 16"] and path_of[6] == ["CAPÍTULO 12"])
in_order = [P("heading", f"CAPÍTULO {n}", level=1, page=n) for n in range(1, 8)]
check("capítulos em sequência não mudam nada", kg._isolate_pages(in_order, []) == in_order)
print(f"\n{sum(results)}/{len(results)} verificações passaram")
sys.exit(0 if all(results) else 1)
