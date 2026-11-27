"""Regressão: o resultado do teste do Redpaper tem de ser idêntico ao da versão anterior.

    python test_regression.py <pasta_baseline> <pasta_resultado_novo>

Compara chunks, entidades (nome, tipo, descrição, apelidos, proveniência), relações (todos os
campos) e o payload do LightRAG, nos modos LLM e offline. A comparação ignora a ordem dos itens.
"""
import hashlib
import json
import sys
from pathlib import Path

base, new = Path(sys.argv[1]), Path(sys.argv[2])
E_FIELDS = ("name", "type", "description", "aliases", "provenance")


def view(path: Path) -> dict:
    d = json.loads(path.read_text(encoding="utf-8"))
    return {"entities": [{k: e[k] for k in E_FIELDS} for e in d["entities"]],
            "relations": d["relations"],
            "chunks": [{k: c[k] for k in ("id", "doc", "kind", "text", "heading_path", "pages")} for c in d["chunks"]]}


ok = True
for name in ("knowledge_base.json", "knowledge_base_offline.json"):
    a, b = view(base / name), view(new / name)
    for part in ("chunks", "entities", "relations"):
        canon = lambda xs: sorted(json.dumps(x, sort_keys=True, ensure_ascii=False) for x in xs)  # noqa: E731
        same = canon(a[part]) == canon(b[part])
        ok &= same
        print(f"{name:32s} {part:10s} {len(a[part]):4d} -> {len(b[part]):4d}  {'idêntico' if same else 'DIFERENTE'}")
        if not same:
            ka = {json.dumps(x, sort_keys=True, ensure_ascii=False) for x in a[part]}
            kb = {json.dumps(x, sort_keys=True, ensure_ascii=False) for x in b[part]}
            for x in list(ka - kb)[:3]:
                print("   só no baseline:", x[:300])
            for x in list(kb - ka)[:3]:
                print("   só no novo    :", x[:300])
def payload(path: Path) -> str:
    d = json.loads(path.read_text(encoding="utf-8"))
    for r in d["relationships"]:                 # aresta sem direção: normaliza a ordem interna
        r["description"] = " | ".join(sorted(r["description"].split(" | ")))
        r["keywords"] = ", ".join(sorted(r["keywords"].split(", ")))
        r["src_id"], r["tgt_id"] = sorted((r["src_id"], r["tgt_id"]))
    blob = json.dumps({k: sorted(json.dumps(x, sort_keys=True, ensure_ascii=False) for x in v)
                       for k, v in d.items()}, sort_keys=True)
    return hashlib.sha256(blob.encode()).hexdigest()


ha, hb = payload(base / "lightrag_custom_kg.json"), payload(new / "lightrag_custom_kg.json")
ok &= ha == hb
print(f"{'lightrag_custom_kg.json':32s} conteúdo   {ha[:12]} -> {hb[:12]}  {'idêntico' if ha == hb else 'DIFERENTE'}")
print("REGRESSÃO OK" if ok else "REGRESSÃO FALHOU")
sys.exit(0 if ok else 1)
