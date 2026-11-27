"""Teste: o mesmo assunto em quatro documentos, com nomes diferentes e conteúdo complementar.

    python test_multidoc.py [pasta_de_saida] [--lightrag]

Corpus sintético (escrito para este teste, com gabarito): o programa de fidelidade de uma
varejista fictícia, descrito por um regulamento (.md, seções 1, 2, 5 e 7), um FAQ informal
(.txt), uma planilha (.xlsx) e um trecho de ata (.docx, páginas 3 e 7).

Armadilhas do corpus:
  - mesmo objeto, nomes diferentes: "Programa de Fidelidade Ponto Certo" / "Ponto Certo" /
    "clube de pontos" / "PC Fidelidade"; "Categoria Ouro" / "nível Gold" / "Ouro"; etc.
  - objetos distintos com nomes parecidos: "Banco Litoral" x "Banco Litorâneo";
    "Ponto Certo" x "Ponto Extra"; "Aurora" x "cartão Aurora Litoral".
  - conteúdo que só existe em um documento (atendimento prioritário, categoria Diamante).
  - contradição: pontos expiram em 24 meses (regulamento) ou 12 meses (FAQ).

Como no teste anterior, não há chave de API: a extração e o juiz são respostas escritas pelo
Claude para os prompts reais, reproduzidas aqui. Extração idêntica em todos os braços.
"""
import importlib.util
import json
import re
import sys
import tempfile
from itertools import combinations
from pathlib import Path

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE))
import kg_compiler as v2  # noqa: E402
from kg_consolidate import consolidate_entities, llm_judge  # noqa: E402

spec = importlib.util.spec_from_file_location("kg_compiler_v1", HERE / "kg_compiler_v1.py")
v1 = importlib.util.module_from_spec(spec)
sys.modules["kg_compiler_v1"] = v1
spec.loader.exec_module(v1)

# --------------------------------------------------------------------------- corpus
REGULAMENTO = """# Regulamento do Programa de Fidelidade Ponto Certo

## 1 Objeto

O Programa de Fidelidade Ponto Certo é mantido pela Mercantil Aurora S.A. e administrado pela Diretoria de Marketing. Cada R$ 1,00 em compras gera 1 ponto.

## 2 Categorias

O participante entra na Categoria Prata ao acumular 2.000 pontos no ano e na Categoria Ouro ao acumular 10.000 pontos no ano. A Categoria Ouro dá direito a frete grátis.

## 5 Validade e resgate

Os pontos do Programa de Fidelidade Ponto Certo expiram em 24 meses a contar da data da compra. O resgate mínimo é de 500 pontos.

## 7 Parcerias

O Banco Litoral é o emissor do cartão de crédito vinculado ao Programa de Fidelidade Ponto Certo.
"""

FAQ = """PERGUNTAS FREQUENTES DA CENTRAL DE ATENDIMENTO

O que é o Ponto Certo? O Ponto Certo, também chamado de clube de pontos da Aurora, é o nosso programa de vantagens. Quem cuida dele é o time de Marketing.

Como subo de nível? Com 2.000 pontos no ano você vira nível Silver. Com 10.000 pontos no ano você chega ao nível Gold do Ponto Certo, que tem frete grátis e atendimento prioritário na Central de Atendimento.

Meus pontos vencem? Sim. Os pontos do Ponto Certo expiram em 12 meses. Para trocar por produtos você precisa de pelo menos 500 pontos.

Tenho o cartão Aurora Litoral. Ganho mais pontos? Sim. Compras no cartão Aurora Litoral, emitido pelo Banco Litoral, valem pontos em dobro no Ponto Certo.

O Ponto Extra é a mesma coisa? Não. O Ponto Extra é uma campanha de Natal que dá cupons de desconto e não mexe no saldo de pontos.
"""

ATA = [("h1", "Ata da reunião do Comitê de Clientes"),
       ("p", "Trecho disponível: páginas 3 e 7."),
       ("h2", "Item 4. PC Fidelidade"),
       ("p", "O PC Fidelidade (Ponto Certo) fechou o trimestre com 1,2 milhão de participantes ativos. "
             "A Diretoria de Marketing propôs criar a categoria Diamante para quem acumular 30.000 pontos no ano."),
       ("h2", "Item 9. Parceria bancária"),
       ("p", "O contrato com o Banco Litoral vence em dezembro de 2027. "
             "A Diretoria Financeira vai conduzir a renovação com o Litoral.")]

SHEETS = {"Categorias": [["Categoria", "Pontos por ano", "Benefício"],
                         ["Prata", 2000, "Cupom mensal"], ["Ouro", 10000, "Frete grátis"],
                         ["Diamante", 30000, "Gerente dedicado"]],
          "Parceiros": [["Parceiro", "Tipo", "Pontos por real"],
                        ["Banco Litoral", "Cartão de crédito", 2], ["Banco Litorâneo", "Seguro", 1],
                        ["Posto Rota Sul", "Combustível", 1]]}


def make_corpus(folder: Path) -> list[Path]:
    import docx
    import openpyxl
    (folder / "regulamento_ponto_certo.md").write_text(REGULAMENTO, encoding="utf-8")
    (folder / "faq_atendimento.txt").write_text(FAQ, encoding="utf-8")
    wb = openpyxl.Workbook()
    wb.remove(wb.active)
    for name, rows in SHEETS.items():
        ws = wb.create_sheet(name)
        for row in rows:
            ws.append(row)
    wb.save(folder / "categorias_e_parceiros.xlsx")
    d = docx.Document()
    for kind, text in ATA:
        d.add_heading(text, level=int(kind[1])) if kind.startswith("h") else d.add_paragraph(text)
    d.save(folder / "ata_comite_clientes.docx")
    return sorted(folder.iterdir())


# ------------------------------------------------- respostas do extrator (replay)
def E(name, type_, description="", aliases=(), attributes=()):
    return {"name": name, "type": type_, "description": description, "aliases": list(aliases),
            "attributes": [{"name": n, "value": v, "evidence": v} for n, v in attributes]}


def R(source, target, predicate, evidence):
    return {"source": source, "target": target, "predicate": predicate, "description": evidence,
            "evidence": evidence, "confidence": 0.9}


PROGRAMA = "Programa de Fidelidade Ponto Certo"
PACKS = {   # frase-âncora do parágrafo -> o que o extrator devolve para ele
    "é mantido pela Mercantil Aurora S.A.": (
        [E(PROGRAMA, "Programa", "Programa de fidelidade mantido pela Mercantil Aurora S.A.; cada R$ 1,00 em "
           "compras gera 1 ponto.", attributes=[("regra_de_acumulo", "Cada R$ 1,00 em compras gera 1 ponto")]),
         E("Mercantil Aurora S.A.", "Organizacao", "Empresa que mantém o programa de fidelidade."),
         E("Diretoria de Marketing", "Area", "Área que administra o programa de fidelidade.")],
        [R("Mercantil Aurora S.A.", PROGRAMA, "mantem", "é mantido pela Mercantil Aurora S.A."),
         R("Diretoria de Marketing", PROGRAMA, "administra", "administrado pela Diretoria de Marketing")]),
    "entra na Categoria Prata": (
        [E("Categoria Prata", "Categoria", "Categoria alcançada com 2.000 pontos no ano.",
           attributes=[("pontos_por_ano", "2.000 pontos no ano")]),
         E("Categoria Ouro", "Categoria", "Categoria alcançada com 10.000 pontos no ano; dá direito a frete grátis.",
           attributes=[("pontos_por_ano", "10.000 pontos no ano"), ("beneficio", "frete grátis")])], []),
    "expiram em 24 meses": (
        [E(PROGRAMA, "Programa", "Os pontos expiram em 24 meses a contar da data da compra; o resgate mínimo é "
           "de 500 pontos.", attributes=[("validade_dos_pontos", "24 meses"), ("resgate_minimo", "500 pontos")])],
        []),
    "é o emissor do cartão de crédito": (
        [E("Banco Litoral", "Organizacao", "Emissor do cartão de crédito vinculado ao programa."),
         E(PROGRAMA, "Programa")],
        [R("Banco Litoral", PROGRAMA, "parceiro_de",
           "O Banco Litoral é o emissor do cartão de crédito vinculado ao Programa de Fidelidade Ponto Certo")]),
    "também chamado de clube de pontos": (
        [E("Ponto Certo", "Programa", "Programa de vantagens da Aurora, cuidado pelo time de Marketing.",
           aliases=["clube de pontos"]),
         E("Aurora", "Organizacao", "Empresa dona do Ponto Certo."),
         E("time de Marketing", "Area", "Time que cuida do Ponto Certo.")],
        [R("time de Marketing", "Ponto Certo", "administra", "Quem cuida dele é o time de Marketing"),
         R("Aurora", "Ponto Certo", "mantem", "clube de pontos da Aurora")]),
    "você vira nível Silver": (
        [E("nível Silver", "Categoria", "Nível alcançado com 2.000 pontos no ano.",
           attributes=[("pontos_por_ano", "2.000 pontos no ano")]),
         E("nível Gold", "Categoria", "Nível alcançado com 10.000 pontos no ano; tem frete grátis e atendimento "
           "prioritário na Central de Atendimento.",
           attributes=[("pontos_por_ano", "10.000 pontos no ano"), ("beneficio", "frete grátis"),
                       ("beneficio", "atendimento prioritário")]),
         E("Central de Atendimento", "Area", "Canal que dá atendimento prioritário ao nível Gold."),
         E("Ponto Certo", "Programa")],
        [R("nível Gold", "Ponto Certo", "parte_de", "você chega ao nível Gold do Ponto Certo"),
         R("nível Gold", "Central de Atendimento", "tem_prioridade_em",
           "atendimento prioritário na Central de Atendimento")]),
    "expiram em 12 meses": (
        [E("Ponto Certo", "Programa", "Os pontos expiram em 12 meses; para trocar por produtos é preciso ter pelo "
           "menos 500 pontos.", attributes=[("validade_dos_pontos", "12 meses"), ("resgate_minimo", "500 pontos")])],
        []),
    "valem pontos em dobro": (
        [E("cartão Aurora Litoral", "Produto", "Cartão de crédito emitido pelo Banco Litoral; compras nele valem "
           "pontos em dobro no Ponto Certo."),
         E("Banco Litoral", "Organizacao", "Banco que emite o cartão Aurora Litoral."),
         E("Ponto Certo", "Programa")],
        [R("Banco Litoral", "cartão Aurora Litoral", "emite", "cartão Aurora Litoral, emitido pelo Banco Litoral"),
         R("cartão Aurora Litoral", "Ponto Certo", "pontua_em", "valem pontos em dobro no Ponto Certo")]),
    "campanha de Natal": (
        [E("Ponto Extra", "Campanha", "Campanha de Natal que dá cupons de desconto e não mexe no saldo de pontos.")],
        []),
    "fechou o trimestre com": (
        [E("PC Fidelidade", "Programa", "Programa que fechou o trimestre com 1,2 milhão de participantes ativos.",
           aliases=["Ponto Certo"], attributes=[("participantes_ativos", "1,2 milhão")]),
         E("Diretoria de Marketing", "Area", "Propôs criar a categoria Diamante."),
         E("categoria Diamante", "Categoria", "Categoria proposta para quem acumular 30.000 pontos no ano.",
           attributes=[("pontos_por_ano", "30.000 pontos no ano")])],
        [R("Diretoria de Marketing", "categoria Diamante", "propoe",
           "A Diretoria de Marketing propôs criar a categoria Diamante")]),
    "vence em dezembro de 2027": (
        [E("Banco Litoral", "Organizacao", "Banco parceiro cujo contrato vence em dezembro de 2027.",
           aliases=["Litoral"], attributes=[("vencimento_do_contrato", "dezembro de 2027")]),
         E("Diretoria Financeira", "Area", "Conduz a renovação do contrato com o Banco Litoral.")],
        [R("Diretoria Financeira", "Banco Litoral", "conduz_renovacao_com",
           "A Diretoria Financeira vai conduzir a renovação com o Litoral")]),
}


def replay_extractor(prompt: str) -> str:
    text = prompt.split('Trecho:\n"""', 1)[1].rsplit('"""', 1)[0]
    ents, rels = {}, []
    for anchor, (es, rs) in PACKS.items():
        if anchor in text:
            for e in es:
                cur = ents.setdefault(e["name"], dict(e, aliases=[], attributes=[]))
                cur["description"] = (cur["description"] + " " + e["description"]).strip() \
                    if e["description"] not in cur["description"] else cur["description"]
                cur["aliases"] += [a for a in e["aliases"] if a not in cur["aliases"]]
                cur["attributes"] += e["attributes"]
            rels += rs
    return json.dumps({"entities": list(ents.values()), "relations": rels})


# ------------------------------------------------------ respostas do juiz (replay)
JUDGE = {   # par de nomes -> o juiz considera o mesmo objeto?
    ("Programa de Fidelidade Ponto Certo", "Ponto Certo"): True,    # mesmo programa, mesma empresa, mesmo banco
    ("Categoria Ouro", "nível Gold"): True,                         # 10.000 pontos no ano e frete grátis nos dois
    ("Categoria Prata", "nível Silver"): True,                      # 2.000 pontos no ano nos dois
    ("Diretoria de Marketing", "time de Marketing"): True,          # ambos administram o programa
    ("Mercantil Aurora S.A.", "Aurora"): True,                      # ambos mantêm o programa
    ("Aurora", "cartão Aurora Litoral"): False,                     # empresa x produto
    ("Mercantil Aurora S.A.", "cartão Aurora Litoral"): False,
    ("Categoria Ouro", "Categoria Prata"): False,
    ("nível Gold", "nível Silver"): False,
    ("Ponto Certo", "Ponto Extra"): False,                          # o FAQ diz que não é a mesma coisa
}
JUDGE_LOG = {"respondidos": [], "sem_resposta": []}


def replay_judge_llm(prompt: str) -> str:
    sides = re.findall(r"^[AB]: nome='([^']*)'; outros nomes=(\[.*?\]);", prompt, flags=re.M)
    forms = [[name] + re.findall(r"'([^']*)'", rest) for name, rest in sides]
    for (x, y), same in JUDGE.items():
        if (x in forms[0] and y in forms[1]) or (y in forms[0] and x in forms[1]):
            JUDGE_LOG["respondidos"].append((forms[0][0], forms[1][0], same))
            return json.dumps({"same": same})
    JUDGE_LOG["sem_resposta"].append((forms[0][0], forms[1][0]))
    return json.dumps({"same": False, "reason": "sem resposta gravada"})


# ----------------------------------------------------------------------- gabarito
GOLD = [["Programa de Fidelidade Ponto Certo", "Ponto Certo", "PC Fidelidade", "clube de pontos"],
        ["Categoria Ouro", "nível Gold", "Ouro"], ["Categoria Prata", "nível Silver", "Prata"],
        ["categoria Diamante", "Diamante"], ["Diretoria de Marketing", "time de Marketing"],
        ["Mercantil Aurora S.A.", "Aurora"], ["Banco Litoral", "Litoral"],
        ["Banco Litorâneo"], ["Ponto Extra"], ["cartão Aurora Litoral"], ["Diretoria Financeira"],
        ["Central de Atendimento"], ["Posto Rota Sul"]]
GOLD_PAIRS = {frozenset(p) for g in GOLD for p in combinations(g, 2)}
FORMS = [f for g in GOLD for f in g]


def score(kb) -> dict:
    where = {}
    for e in kb.entities.values():
        for f in [e.name] + e.aliases:
            where[f] = e.name
    pred = {frozenset((a, b)) for a, b in combinations(FORMS, 2)
            if a in where and b in where and where[a] == where[b]}
    tp = len(pred & GOLD_PAIRS)
    prog = {where[f] for f in GOLD[0] if f in where}
    best = max((kb.entities[n] for n in prog), key=lambda e: len({p.doc for p in e.provenance}))
    ouro = {where[f] for f in GOLD[1] if f in where}
    ouro_best = max((kb.entities[n] for n in ouro), key=lambda e: len({p.doc for p in e.provenance}))
    conflicts = v2.find_conflicts(kb) if hasattr(next(iter(kb.entities.values())), "attributes") else []
    return {"entidades": len(kb.entities), "relações": len(kb.relations),
            "pares certos": f"{tp}/{len(GOLD_PAIRS)}", "pares errados": len(pred - GOLD_PAIRS),
            "nós do programa": len(prog), "docs no nó do programa": len({p.doc for p in best.provenance}),
            "docs no nó Ouro": len({p.doc for p in ouro_best.provenance}),
            "divergências": len(conflicts)}, pred - GOLD_PAIRS, conflicts


def main() -> None:
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    out = Path(args[0]) if args else Path("out_multidoc")
    out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        files = make_corpus(Path(tmp))
        types = ["Programa", "Organizacao", "Area", "Categoria", "Produto", "Campanha"]
        attrs = ["pontos_por_ano", "beneficio", "validade_dos_pontos", "resgate_minimo", "regra_de_acumulo",
                 "participantes_ativos", "vencimento_do_contrato"]
        kb_v1 = v1.build_knowledge_base(files, extractor=v1.LLMExtractor(replay_extractor),
                                        schema=v1.Schema(entity_types=types))
        kb_base = v2.build_knowledge_base(files, extractor=v2.LLMExtractor(replay_extractor),
                                          schema=v2.Schema(entity_types=types, attribute_types=attrs))
        # mesmo caminho pela função principal: build_knowledge_base(..., judge=...)
        kb_api = v2.build_knowledge_base(files, extractor=v2.LLMExtractor(replay_extractor),
                                         schema=v2.Schema(entity_types=types, attribute_types=attrs),
                                         judge=llm_judge(replay_judge_llm))
    JUDGE_LOG["respondidos"].clear()
    kb_decl = consolidate_entities(kb_base)                                   # só o que a fonte declara
    kb_full = consolidate_entities(kb_base, judge=llm_judge(replay_judge_llm))  # + juiz

    assert sorted(kb_api.entities) == sorted(kb_full.entities)
    try:    # o caminho de embeddings roda sem erro (vetor léxico; não mede semântica) e não funde sozinho
        from sklearn.feature_extraction.text import HashingVectorizer
        hv = HashingVectorizer(analyzer="char_wb", ngram_range=(3, 5), n_features=512, norm="l2", alternate_sign=False)
        kb_emb = consolidate_entities(kb_base, embed=lambda texts: hv.transform(texts).toarray(), embed_threshold=0.6)
        assert len(kb_emb.entities) == len(kb_decl.entities)
    except ImportError:
        pass

    arms = [("1. versão anterior", kb_v1), ("2. nova, sem consolidar", kb_base),
            ("3. consolidação sem juiz", kb_decl), ("4. consolidação com juiz", kb_full)]
    rows = []
    for name, kb in arms:
        s, wrong, conflicts = score(kb)
        rows.append({"braço": name, **s})
        assert not wrong, (name, wrong)                # nenhum braço pode fundir coisas distintas
    cols = list(rows[0])
    print(" | ".join(cols))
    for r in rows:
        print(" | ".join(str(r[c]) for c in cols))

    log = kb_full.report["consolidacao"]
    print("\nFusões (braço 4):")
    for f in log["fusoes"]:
        print(f"  {f['par'][0]}  =  {f['par'][1]}   [{f['motivo']}]  sinais={list(f['sinais'])}")
    print("Recusados pelo juiz:", [x["par"] for x in log["recusados"]])
    print("Bloqueados pela fonte:")
    for b in log["bloqueados"]:
        print(f"  {b['par'][0]}  x  {b['par'][1]}   [{b['motivo']}]")
    print("Sugestões sem juiz (braço 3):", [x["par"] for x in kb_decl.report["consolidacao"]["nao_julgados"]])
    print("Juiz: respondidos", len(JUDGE_LOG["respondidos"]), "| sem resposta gravada", JUDGE_LOG["sem_resposta"])
    print("\nDivergências (braço 4):")
    for c in kb_full.report["divergencias"]:
        print(f"  {c['entity']} · {c['attribute']}: " + "  x  ".join(f"{v['value']} {v['sources']}" for v in c["values"]))

    prog = next(e for e in kb_full.entities.values() if "PC Fidelidade" in [e.name] + e.aliases)
    print(f"\nNó do programa (braço 4): {prog.name!r}; apelidos={prog.aliases}")
    print("  documentos:", sorted({p.doc for p in prog.provenance}))
    print("  descrição :", prog.description)
    print("  atributos :", v2.describe_attributes(prog))

    # ---- verificações: o problema existe antes e some depois ----
    final = rows[-1]
    assert rows[0]["nós do programa"] == 3 and rows[0]["docs no nó do programa"] == 1
    assert final["pares certos"] == f"{len(GOLD_PAIRS)}/{len(GOLD_PAIRS)}" and final["pares errados"] == 0
    assert final["nós do programa"] == 1 and final["docs no nó do programa"] == 3
    assert final["docs no nó Ouro"] == 3
    assert [(c["entity"], c["attribute"]) for c in kb_full.report["divergencias"]] == \
        [(prog.name, "validade_dos_pontos")], kb_full.report["divergencias"]
    assert not JUDGE_LOG["sem_resposta"]
    for trap in ("Banco Litorâneo", "Ponto Extra", "cartão Aurora Litoral", "Diretoria Financeira"):
        assert trap in kb_full.entities and not kb_full.entities[trap].aliases, trap

    kb_v1.to_json(out / "kb_antes.json")
    kb_full.to_json(out / "kb_depois.json")
    (out / "lightrag_custom_kg.json").write_text(
        json.dumps(v2.to_lightrag_custom_kg(kb_full), ensure_ascii=False, indent=1), encoding="utf-8")
    (out / "comparacao.json").write_text(json.dumps(rows, ensure_ascii=False, indent=1), encoding="utf-8")
    try:
        from kg_viz import export_html
        export_html(kb_full, out / "grafo.html", title="Grafo Ponto Certo consolidado",
                    subtitle=("Quatro documentos sobre o mesmo programa de fidelidade, cada um com nomes e conteúdo "
                              "próprios, viraram um grafo só. Toque em Ponto Certo ou Categoria Ouro para ver as "
                              "fontes de cada documento."),
                    groups={"Programa e campanhas": ["Programa", "Campanha"], "Categorias": ["Categoria"],
                            "Empresas e parceiros": ["Organizacao", "Parceiro"], "Áreas": ["Area"],
                            "Produtos": ["Produto"], "Tabelas": ["Table"]},
                    compare=[{k: r[k] for k in ("braço", "entidades", "pares certos", "nós do programa",
                                                "docs no nó do programa", "divergências")} for r in rows],
                    focus=prog.name)
    except ImportError:
        pass
    print("\nOK: gabarito atingido, nenhuma fusão indevida.")
    if "--lightrag" in sys.argv:
        import asyncio
        asyncio.run(lightrag_compare(kb_v1, kb_full, out))


async def lightrag_compare(kb_before, kb_after, out: Path) -> None:
    """Mesma pergunta nos dois grafos dentro de um LightRAG real (embedding léxico, 3 nós por consulta)."""
    import numpy as np
    from lightrag import LightRAG, QueryParam
    from lightrag.utils import EmbeddingFunc, Tokenizer
    from sklearn.feature_extraction.text import HashingVectorizer
    vec = HashingVectorizer(analyzer="char_wb", ngram_range=(3, 5), n_features=768, norm="l2", alternate_sign=False)

    async def emb(texts, **_):
        return vec.transform([t.lower() for t in texts]).toarray().astype(np.float32)

    async def no_llm(prompt, **_):
        raise RuntimeError("o teste não chama LLM")

    class Tok:
        def encode(self, content):
            return list(content.encode("utf-8"))[::4] or [0]

        def decode(self, tokens):
            return ""

    questions = [("Quais benefícios tem a Categoria Ouro?", ["Categoria Ouro"],
                  ["frete grátis", "atendimento prioritário"]),
                 ("Em quanto tempo expiram os pontos do Programa de Fidelidade Ponto Certo?",
                  ["Programa de Fidelidade Ponto Certo"], ["24 meses", "12 meses", "DIVERGÊNCIA"])]
    print("\nLightRAG (modo local, top_k=3):")
    for label, kb, mod in (("antes", kb_before, v1), ("depois", kb_after, v2)):
        work = out / f"lightrag_{label}"
        work.mkdir(parents=True, exist_ok=True)
        rag = LightRAG(working_dir=str(work), llm_model_func=no_llm, tokenizer=Tokenizer("local", Tok()),
                       embedding_func=EmbeddingFunc(embedding_dim=768, max_token_size=8192, func=emb))
        await rag.initialize_storages()
        await mod.insert_into_lightrag(rag, kb)
        for q, kw, needles in questions:
            ctx = await rag.aquery(q, param=QueryParam(mode="local", only_need_context=True, top_k=3,
                                                       ll_keywords=kw, hl_keywords=[], enable_rerank=False))
            text = ctx if isinstance(ctx, str) else json.dumps(ctx, ensure_ascii=False)
            print(f"  {label:6s} | {q[:44]:44s} | " + " · ".join(f"{n}: {'sim' if n.lower() in text.lower() else 'NÃO'}" for n in needles))
        await rag.finalize_storages()


if __name__ == "__main__":
    main()
