"""Teste: compila o Redpaper REDP-5110 da IBM (PDF público) nos dois modos e exporta os artefatos.

    python run_test.py <arquivo.pdf> [pasta_de_saida]
"""
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from kg_compiler import (LLMExtractor, Schema, build_knowledge_base, induce_schema,  # noqa: E402
                         to_graphml, to_lightrag_custom_kg, to_neo4j_csv)
from llm_replay import ReplayLLM  # noqa: E402

pdf = sys.argv[1]
out = Path(sys.argv[2] if len(sys.argv) > 2 else "out")
out.mkdir(parents=True, exist_ok=True)
HINTS = {r"^\*[A-Z]+$": "SpecialAuthority", r"^QIBM_": "FunctionUsageID"}

# --- modo offline (spaCy) ---------------------------------------------------
t0 = time.time()
offline = build_knowledge_base(
    [pdf], lang="en",
    schema=Schema(type_hints=HINTS, glossary={"DB2 for i": "Product", "IBM i": "Product",
                                              "System i Navigator": "Product"}))
offline.report["segundos"] = round(time.time() - t0, 1)
offline.to_json(out / "knowledge_base_offline.json")

# --- modo LLM ----------------------------------------------------------------
class TestExtractor(LLMExtractor):
    """LLMExtractor que induz o schema na preparação e mantém os type_hints do teste."""

    def prepare(self, chunks, schema):
        induced = induce_schema(self.llm, chunks)
        schema.entity_types, schema.relation_types = induced.entity_types, induced.relation_types


llm = ReplayLLM()
t0 = time.time()
kb = build_knowledge_base([pdf], extractor=TestExtractor(llm), schema=Schema(type_hints=HINTS), lang="en")
kb.report["segundos"] = round(time.time() - t0, 1)
kb.report["llm_chunks_respondidos"] = llm.hits
kb.report["llm_chunks_sem_resposta"] = llm.misses

kb.to_json(out / "knowledge_base.json")
(out / "lightrag_custom_kg.json").write_text(
    json.dumps(to_lightrag_custom_kg(kb, lang="en"), ensure_ascii=False, indent=1), encoding="utf-8")
to_graphml(kb, out / "graph.graphml")
to_neo4j_csv(kb, out / "neo4j")

for name, k in (("OFFLINE (spaCy)", offline), ("LLM", kb)):
    r = k.report
    print(f"\n== {name} ==")
    for key in ("chunks", "entidades", "relacoes", "relacoes_por_metodo", "candidatos_brutos",
                "fusoes_de_entidades", "rejeicoes", "entidades_podadas", "entidades_orfas", "pct_orfas",
                "componentes_conexos", "maior_componente", "cobertura_de_chunks_pct",
                "itens_com_proveniencia_pct", "trechos_ilegiveis", "segundos"):
        print(f"{key:28s} {r.get(key)}")
print("\nLLM: chunks respondidos", llm.hits, "| sem resposta", llm.misses)
print("tipos:", kb.report["entidades_por_tipo"])
print("top grau:", kb.report["top_grau"])

# --- página do grafo ----------------------------------------------------------
from kg_viz import export_html  # noqa: E402

GROUPS = {
    "Conceitos e recursos": ["Concept", "Feature", "Role", "Term"],
    "Objetos de banco": ["DatabaseObject", "Column", "GlobalVariable", "SpecialRegister", "Function", "SystemValue"],
    "Pessoas e organizações": ["Person", "Organization", "Location"],
    "Autoridades e perfis": ["SpecialAuthority", "FunctionUsageID", "UserProfile"],
    "Comandos e instruções": ["Command", "SQLStatement", "UserAction"],
    "Produtos e publicações": ["Product", "Publication"],
    "Tabelas e figuras": ["Table", "Figure"],
}
compare = [{"modo": name, "entidades": k.report["entidades"], "relações": k.report["relacoes"],
            "órfãs": f'{k.report["pct_orfas"]}%', "maior comp.": k.report["maior_componente"]}
           for name, k in (("Offline", offline), ("Com LLM", kb))]
n_pages = max(p for c in kb.chunks for p in c.pages)
export_html(kb, out / "index.html", title="Grafo do Redpaper REDP-5110",
            subtitle=(f"As {n_pages} páginas do PDF da IBM sobre Row and Column Access Control viraram "
                      f"{len(kb.entities)} entidades e {len(kb.relations)} relações. Toque em um nó para ver "
                      "o trecho do documento que sustenta cada relação."),
            groups=GROUPS, compare=compare, focus="Row and Column Access Control")
print("html:", (out / "index.html").stat().st_size, "bytes")
