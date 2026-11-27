"""Testes rápidos: validação contra a fonte e parsers de cada formato.

    python test_kg_compiler.py <pasta_com_docx_xlsx_png_md>
"""
import json
import sys
import tempfile
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from kg_compiler import Schema, build_knowledge_base, resolve_entities, RawEntity, Chunk  # noqa: E402

# 1) Um LLM que mistura fatos reais com alucinações: só os reais podem sobreviver.
DOC = """# Contrato de fornecimento

## 1 Partes

A Acme Ltda contrata a Beta Logística para transportar cargas entre Santos e Campinas.
O contrato é assinado por Maria Souza, diretora da Acme Ltda.
"""


def fake_llm(prompt: str) -> str:
    return json.dumps({
        "entities": [
            {"name": "Acme Ltda", "type": "Organization", "description": "Contratante."},
            {"name": "Beta Logística", "type": "Organization", "description": "Transportadora."},
            {"name": "Maria Souza", "type": "Person", "description": "Diretora da Acme Ltda."},
            {"name": "Gama Seguros", "type": "Organization", "description": "Seguradora."},   # não está no texto
            # apelido e atributo: um de cada está no texto, o outro é inventado
            {"name": "Santos", "type": "Location", "description": "Origem das cargas.",
             "aliases": ["Porto de Santos"],
             "attributes": [{"name": "destino", "value": "Campinas"}, {"name": "prazo", "value": "48 horas"}]},
        ],
        "relations": [
            {"source": "Acme Ltda", "target": "Beta Logística", "predicate": "contrata",
             "evidence": "A Acme Ltda contrata a Beta Logística para transportar cargas", "confidence": 0.9},
            {"source": "Maria Souza", "target": "Acme Ltda", "predicate": "dirige",
             "evidence": "assinado por Maria Souza, diretora da Acme Ltda", "confidence": 0.9},
            # entidade inventada
            {"source": "Gama Seguros", "target": "Acme Ltda", "predicate": "segura",
             "evidence": "A Gama Seguros cobre a carga da Acme Ltda", "confidence": 0.9},
            # entidades reais, evidência inventada
            {"source": "Beta Logística", "target": "Maria Souza", "predicate": "emprega",
             "evidence": "Maria Souza trabalha na Beta Logística desde 2019", "confidence": 0.9},
            # sem evidência
            {"source": "Maria Souza", "target": "Beta Logística", "predicate": "audita",
             "evidence": "", "confidence": 0.9},
            # baixa confiança
            {"source": "Beta Logística", "target": "Acme Ltda", "predicate": "concorre_com",
             "evidence": "A Acme Ltda contrata a Beta Logística", "confidence": 0.2},
        ]})


with tempfile.TemporaryDirectory() as tmp:
    path = Path(tmp) / "contrato.md"
    path.write_text(DOC, encoding="utf-8")
    kb = build_knowledge_base([path], llm=fake_llm, schema=Schema())
kept = {(r.src, r.predicate, r.tgt) for r in kb.relations}
assert kept == {("Acme Ltda", "contrata", "Beta Logística"), ("Maria Souza", "dirige", "Acme Ltda")}, kept
assert "Gama Seguros" not in kb.entities
assert kb.entities["Santos"].aliases == [] and [a["value"] for a in kb.entities["Santos"].attributes] == ["Campinas"]
assert kb.report["rejeicoes"] == {"entidade_fora_da_fonte": 1, "relacao_entidade_fora_da_fonte": 1,
                                  "apelido_fora_da_fonte": 1, "atributo_fora_da_fonte": 1,
                                  "relacao_evidencia_nao_encontrada": 1, "relacao_sem_evidencia": 1,
                                  "relacao_baixa_confianca": 1}, kb.report["rejeicoes"]
assert all(r.provenance and r.provenance[0].evidence for r in kb.relations)
print("1) validação: 2 relações reais mantidas; relações, apelido e atributo inventados rejeitados ->", kb.report["rejeicoes"])

# 2) Resolução: funde variações, não funde o que difere por dígito.
c = Chunk("c1", "d", "text", "x", [], [1], 0)
names = ["YOLOv5", "YOLOv3", "Security Policies", "security policy", "Table 1", "Table 2",
         "Banco Central do Brasil", "Banco Central do Brazil"]
canon, ents, merges, _, _ = resolve_entities([RawEntity(n, "Concept", "", "", c, "llm") for n in names])
assert len(ents) == 6 and merges == 2, (sorted(ents), merges)
print("2) resolução: 8 menções -> 6 entidades;", sorted(ents))

# 3) Formatos: DOCX, XLSX, PNG (OCR) e MD no modo offline.
if len(sys.argv) > 1:
    kb = build_knowledge_base([sys.argv[1]], lang="en")
    per_doc = Counter((ch.doc, ch.kind) for ch in kb.chunks)
    for (doc, kind), n in sorted(per_doc.items()):
        print(f"3) {doc:28s} {kind:7s} {n} chunk(s)")
    print("   entidades:", kb.report["entidades"], "| relações:", kb.report["relacoes"],
          "| por método:", kb.report["relacoes_por_metodo"], "| ignorados:", kb.report["arquivos_ignorados"])
    assert kb.report["itens_com_proveniencia_pct"] == 100.0
    docs = {ch.doc for ch in kb.chunks}
    assert {"xlsx_01.xlsx", "word_tables.docx", "page9.png", "notes.md"} <= docs, docs
print("OK")
