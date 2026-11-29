"""Compila arquivos em um grafo usando um modelo do OpenRouter e gera a página HTML.

    $env:OPENROUTER_API_KEY = "sk-or-..."            (a chave nunca fica no código)
    python run_openrouter.py <arquivo ou pasta> [pasta_de_saida] [--titulo "..."] [--foco "Entidade"]

Variáveis de ambiente:
    OPENROUTER_API_KEY   obrigatória
    OPENROUTER_MODEL     padrão: deepseek/deepseek-v4.1-flash-1017
    OPENROUTER_WORKERS   chamadas simultâneas (padrão 8)

As respostas do modelo ficam em <saida>/cache_llm.json: rodar de novo não paga as mesmas chamadas.
"""
import argparse
import hashlib
import json
import os
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from kg_compiler import (build_knowledge_base, openai_compatible_llm, to_graphml,  # noqa: E402
                         to_lightrag_custom_kg)
from kg_consolidate import llm_judge  # noqa: E402
from kg_viz import export_html  # noqa: E402

BASE_URL = "https://openrouter.ai/api/v1"
MODEL = os.environ.get("OPENROUTER_MODEL", "deepseek/deepseek-v4.1-flash-1017")


def cached(llm, path: Path):
    """Guarda cada resposta em disco pela impressão digital do prompt."""
    store = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    lock = threading.Lock()
    stats = {"novas": 0, "do_cache": 0}

    def call(prompt: str) -> str:
        key = hashlib.sha256((MODEL + "\n" + prompt).encode()).hexdigest()
        with lock:
            if key in store:
                stats["do_cache"] += 1
                return store[key]
        answer = llm(prompt)
        if not isinstance(answer, str) or not answer.strip():    # resposta vazia não vai para o cache
            return ""
        with lock:
            store[key] = answer
            stats["novas"] += 1
            if stats["novas"] % 10 == 0:
                path.write_text(json.dumps(store, ensure_ascii=False), encoding="utf-8")
                print(f"  {stats['novas']} respostas novas...", flush=True)
        return answer

    def save() -> None:
        path.write_text(json.dumps(store, ensure_ascii=False), encoding="utf-8")
    call.stats, call.save = stats, save
    return call


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("caminhos", nargs="+")
    ap.add_argument("--saida", default="out")
    ap.add_argument("--titulo", default="Grafo de conhecimento")
    ap.add_argument("--foco", default=None)
    ap.add_argument("--sem-juiz", action="store_true", help="não consolida nomes diferentes da mesma entidade")
    ap.add_argument("--registro", action="store_true",
                    help="usa kg_registry: coleta de menções, registro global de entidades e extração")
    args = ap.parse_args()
    key = os.environ.get("OPENROUTER_API_KEY")
    if not key:
        sys.exit("Defina a variável de ambiente OPENROUTER_API_KEY.")
    out = Path(args.saida)
    out.mkdir(parents=True, exist_ok=True)
    llm = cached(openai_compatible_llm(BASE_URL, key, MODEL), out / "cache_llm.json")
    t0 = time.time()
    workers = int(os.environ.get("OPENROUTER_WORKERS", "8"))
    try:
        if args.registro:                                        # menções, registro global e extração
            from kg_registry import build_with_registry
            kb = build_with_registry(args.caminhos, llm, workers=workers, registry_path=out / "registro.json")
            if not args.sem_juiz:                                # nomes sem palavra em comum ("nível Gold")
                from kg_consolidate import consolidate_entities
                kb = consolidate_entities(kb, judge=llm_judge(llm))
        else:
            kb = build_knowledge_base(args.caminhos, llm=llm, lang="pt", llm_workers=workers,
                                      judge=None if args.sem_juiz else llm_judge(llm))
    finally:
        llm.save()
    kb.report["segundos"] = round(time.time() - t0, 1)
    kb.report["modelo"] = MODEL
    kb.report["chamadas_ao_llm"] = dict(llm.stats)
    kb.to_json(out / "knowledge_base.json")
    (out / "lightrag_custom_kg.json").write_text(
        json.dumps(to_lightrag_custom_kg(kb, lang="pt"), ensure_ascii=False, indent=1), encoding="utf-8")
    to_graphml(kb, out / "graph.graphml")
    r = kb.report
    n_pages = max((p for c in kb.chunks for p in c.pages), default=0)
    export_html(kb, out / "grafo.html", title=args.titulo, focus=args.foco,
                subtitle=(f"{n_pages} páginas viraram {len(kb.entities)} entidades e {len(kb.relations)} relações, "
                          f"extraídas com {MODEL}. Toque em um nó para ver o trecho que sustenta cada relação."))
    for k in ("chunks", "entidades", "entidades_por_tipo", "relacoes", "relacoes_por_metodo", "candidatos_brutos",
              "fusoes_de_entidades", "rejeicoes", "falhas_de_llm", "pct_orfas", "componentes_conexos",
              "maior_componente", "cobertura_de_chunks_pct", "chamadas_ao_llm", "segundos"):
        print(f"{k:26s} {r.get(k)}")
    if r.get("falha_ao_induzir_schema"):
        print("falha_ao_induzir_schema   ", r["falha_ao_induzir_schema"])
    for e in r.get("erros_de_llm", [])[:5]:
        print("erro:", e)
    for k in ("chamadas_ao_llm_por_passo", "registro", "como_as_relacoes_foram_resolvidas"):
        if k in r:
            print(f"{k:26s} {json.dumps(r[k], ensure_ascii=False)[:900]}")
    c = r.get("consolidacao") or {}
    if c:
        print("consolidação: fusões", len(c["fusoes"]), "| recusados", len(c["recusados"]),
              "| bloqueados", len(c["bloqueados"]), "| julgados", c["julgados"])
    print("top grau:", r["top_grau"])
    print("html:", out / "grafo.html")


if __name__ == "__main__":
    main()
