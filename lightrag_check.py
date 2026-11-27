"""Insere a KnowledgeBase compilada em um LightRAG real e confere o que ficou gravado.

    python lightrag_check.py <knowledge_base.json> <pasta_de_trabalho>

Sem LLM nem modelo de embedding no ambiente de teste: o embedding é um hashing léxico
(n-gramas de caracteres) e a consulta passa as palavras-chave prontas, então o LightRAG
só precisa recuperar o contexto (only_need_context). Isso valida formato, gravação e
ligação entidade -> chunk; não mede qualidade semântica de recuperação.
"""
import asyncio
import json
import sys
from pathlib import Path

import numpy as np
from sklearn.feature_extraction.text import HashingVectorizer

sys.path.insert(0, str(Path(__file__).parent))
from kg_compiler import (Chunk, Entity, KnowledgeBase, Provenance, Relation, Schema,  # noqa: E402
                         insert_into_lightrag)
from lightrag import LightRAG, QueryParam  # noqa: E402
from lightrag.utils import EmbeddingFunc, Tokenizer  # noqa: E402


class _WordTokenizer:
    """Tokenizador local (o tiktoken precisa baixar o vocabulário, bloqueado no ambiente de teste)."""

    def encode(self, content: str) -> list[int]:
        return list(content.encode("utf-8"))[::4] or [0]

    def decode(self, tokens: list[int]) -> str:
        return ""

_vec = HashingVectorizer(analyzer="char_wb", ngram_range=(3, 5), n_features=768, norm="l2", alternate_sign=False)


async def lexical_embedding(texts: list[str], **_) -> np.ndarray:
    return _vec.transform([t.lower() for t in texts]).toarray().astype(np.float32)


async def no_llm(prompt, **_):
    raise RuntimeError("o teste não deveria chamar o LLM")


def load_kb(path: str) -> KnowledgeBase:
    d = json.loads(Path(path).read_text(encoding="utf-8"))
    chunks = [Chunk(**{k: v for k, v in c.items() if k != "context"}) for c in d["chunks"]]
    ents = {e["name"]: Entity(e["name"], e["type"], e["description"], e["aliases"],
                              [Provenance(**p) for p in e["provenance"]]) for e in d["entities"]}
    rels = [Relation(r["src"], r["tgt"], r["predicate"], r["description"], r["weight"], r["confidence"],
                     [Provenance(**p) for p in r["provenance"]]) for r in d["relations"]]
    return KnowledgeBase(chunks, ents, rels, Schema(**d["schema"]), d["report"])


async def main(kb_path: str, workdir: str) -> None:
    kb = load_kb(kb_path)
    rag = LightRAG(working_dir=workdir, llm_model_func=no_llm,
                   tokenizer=Tokenizer("local-bytes", _WordTokenizer()),
                   embedding_func=EmbeddingFunc(embedding_dim=768, max_token_size=8192, func=lexical_embedding))
    await rag.initialize_storages()
    try:
        from lightrag.kg.shared_storage import initialize_pipeline_status
        await initialize_pipeline_status()
    except Exception:
        pass
    passes = await insert_into_lightrag(rag, kb, lang="en")

    graph = rag.chunk_entity_relation_graph
    nodes = await graph.get_all_nodes() if hasattr(graph, "get_all_nodes") else []
    edges = await graph.get_all_edges() if hasattr(graph, "get_all_edges") else []
    stored = {n.get("entity_id") or n.get("id") for n in nodes}
    pairs = {frozenset((r.src, r.tgt)) for r in kb.relations}
    print(f"passadas de inserção: {passes}")
    print(f"entidades: enviadas {len(kb.entities)} | gravadas {len(nodes)} | "
          f"nomes preservados {len(stored & set(kb.entities))}")
    print(f"relações : enviadas {len(kb.relations)} ({len(pairs)} pares distintos) | arestas gravadas {len(edges)}")
    missing = sorted(set(kb.entities) - stored)
    if missing:
        print("nomes alterados/ausentes:", missing[:10])

    node = await graph.get_node("Row and Column Access Control")
    n_src = len((node or {}).get("source_id", "").split("<SEP>"))
    print(f"'Row and Column Access Control' ligado a {n_src} chunks; tipo={node and node.get('entity_type')}")

    questions = [
        ("Which function usage IDs allow running Visual Explain outside of Run SQL scripts?",
         ["Visual Explain outside of Run SQL scripts"], ["function usage IDs", "authority"]),
        ("What does the CLIENT_IPADDR global variable contain?", ["CLIENT_IPADDR"], ["built-in global variables"]),
        ("Who can grant the QIBM_DB_SECADM function usage?", ["QIBM_DB_SECADM", "*SECADM"], ["grant authority"]),
    ]
    for q, ll, hl in questions:
        ctx = await rag.aquery(q, param=QueryParam(mode="local", only_need_context=True, top_k=8,
                                                   ll_keywords=ll, hl_keywords=hl, enable_rerank=False))
        text = ctx if isinstance(ctx, str) else json.dumps(ctx, ensure_ascii=False)
        print(f"\nQ: {q}\n   contexto recuperado: {len(text)} caracteres")
        for needle in {"Visual Explain outside": ["QIBM_DB_SQLADM", "*JOBCTL", "marked for"],
                       "CLIENT_IPADDR": ["IP address", "VARCHAR(128)"],
                       "QIBM_DB_SECADM": ["*SECADM", "can be granted only by a user"]}[
                           next(k for k in ("Visual Explain outside", "CLIENT_IPADDR", "QIBM_DB_SECADM") if k in q)]:
            print(f"   contém {needle!r}: {needle in text}")
    await rag.finalize_storages()


asyncio.run(main(sys.argv[1], sys.argv[2]))
