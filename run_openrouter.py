"""Compila arquivos em um grafo usando um modelo do OpenRouter e gera a página HTML.

    $env:OPENROUTER_API_KEY = "sk-or-..."            (a chave nunca fica no código)
    python run_openrouter.py <arquivo ou pasta> --saida out/base [--titulo "..."] [--foco "Entidade"]

No dia seguinte, com um arquivo novo (os documentos anteriores continuam na base):
    python run_openrouter.py novo.pdf --saida out/base

Desfazer uma fusão errada e recompilar do estado gravado, sem passar os arquivos de novo:
    python run_openrouter.py --saida out/base --separar "Campos" "fazenda de Campos"

Variáveis de ambiente:
    OPENROUTER_API_KEY        obrigatória
    OPENROUTER_MODEL          padrão: deepseek/deepseek-v4.1-flash-1017
    OPENROUTER_MODEL_MENCOES  modelo só para a coleta de menções (padrão: o mesmo)
    OPENROUTER_MODEL_VISAO    modelo multimodal usado com --visao (padrão: o mesmo)
    OPENROUTER_WORKERS        chamadas simultâneas (padrão 8)

O estado da base fica em <saida>/registro.json: documento que não mudou não volta ao modelo. As
respostas do modelo ficam também em <saida>/cache_llm.json.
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
from kg_compiler import openai_compatible_llm, openai_compatible_vision  # noqa: E402
from lastro import compilar, corrigir, exportar  # noqa: E402

BASE_URL = "https://openrouter.ai/api/v1"
MODEL = os.environ.get("OPENROUTER_MODEL", "deepseek/deepseek-v4.1-flash-1017")


def cached(llm, path: Path, model: str = MODEL):
    """Guarda cada resposta em disco pela impressão digital do modelo e do prompt."""
    store = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    lock = threading.Lock()
    stats = {"novas": 0, "do_cache": 0}

    def call(prompt: str) -> str:
        key = hashlib.sha256((model + "\n" + prompt).encode()).hexdigest()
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
    ap.add_argument("caminhos", nargs="*", help="arquivos ou pastas; vazio recompila do estado gravado em --saida")
    ap.add_argument("--saida", default="out")
    ap.add_argument("--titulo", default="Grafo de conhecimento")
    ap.add_argument("--foco", default=None)
    ap.add_argument("--sem-juiz", action="store_true", help="não consolida nomes diferentes da mesma entidade")
    ap.add_argument("--classico", action="store_true",
                    help="usa o extrator anterior (um trecho por vez, sem registro de entidades)")
    ap.add_argument("--registro", action="store_true", help="(padrão; mantido por compatibilidade)")
    ap.add_argument("--perfil", default="auto",
                    help="auto (o roteador escolhe por documento), generico, ou o id de um perfil de perfis/")
    ap.add_argument("--visao", action="store_true", help="lê gráficos e diagramas com um modelo multimodal")
    ap.add_argument("--sem-laco", action="store_true",
                    help="não volta ao modelo para as entidades que ficaram sem ligação")
    ap.add_argument("--refazer", action="store_true", help="ignora o estado gravado e processa tudo de novo")
    ap.add_argument("--remover", action="append", default=[], metavar="DOCUMENTO", help="tira um documento da base")
    ap.add_argument("--separar", nargs=2, action="append", default=[], metavar=("A", "B"),
                    help="correção: nunca fundir estes dois nomes")
    ap.add_argument("--unir", nargs=2, action="append", default=[], metavar=("A", "B"),
                    help="correção: fundir sempre estes dois nomes")
    ap.add_argument("--manter", action="append", default=[], metavar="NOME",
                    help="correção: não descartar como palavra comum")
    ap.add_argument("--descartar", action="append", default=[], metavar="NOME", help="correção: tirar do registro")
    args = ap.parse_args()
    key = os.environ.get("OPENROUTER_API_KEY")
    if not key:
        sys.exit("Defina a variável de ambiente OPENROUTER_API_KEY.")
    out = Path(args.saida)
    out.mkdir(parents=True, exist_ok=True)
    for kind in ("separar", "unir", "manter", "descartar"):
        for names in getattr(args, kind):
            names = names if isinstance(names, list) else [names]
            print(f"correção {kind}: {' | '.join(names)}", "" if corrigir(out, kind, *names) else "(já estava gravada)")
    llm = cached(openai_compatible_llm(BASE_URL, key, MODEL), out / "cache_llm.json")
    cheap_model = os.environ.get("OPENROUTER_MODEL_MENCOES")
    cheap = cached(openai_compatible_llm(BASE_URL, key, cheap_model), out / "cache_llm_mencoes.json",
                   cheap_model) if cheap_model and not args.classico else None
    vision = (openai_compatible_vision(BASE_URL, key, os.environ.get("OPENROUTER_MODEL_VISAO", MODEL))
              if args.visao else None)
    t0 = time.time()
    try:
        extra = {} if args.classico else {"llm_mencoes": cheap, "refazer": args.refazer, "remover": args.remover,
                                              "laco": 0.0 if args.sem_laco else 0.2}
        kb = compilar(args.caminhos, llm=llm, saida=out, modo="classico" if args.classico else "registro",
                      perfil=args.perfil, consolidar=not args.sem_juiz, visao=vision,
                      workers=int(os.environ.get("OPENROUTER_WORKERS", "8")), **extra)
    finally:
        llm.save()
        if cheap:
            cheap.save()
    kb.report["segundos"] = round(time.time() - t0, 1)
    kb.report["modelo"] = MODEL
    kb.report["chamadas_ao_llm"] = dict(llm.stats)
    if cheap:
        kb.report["modelo_das_mencoes"] = cheap_model
        kb.report["chamadas_ao_llm_mencoes"] = dict(cheap.stats)
    r = kb.report
    n_pages = max((p for c in kb.chunks for p in c.pages), default=0)
    files = exportar(kb, out, titulo=args.titulo, foco=args.foco,
                     subtitulo=(f"{n_pages} páginas viraram {len(kb.entities)} entidades e {len(kb.relations)} "
                                f"relações, extraídas com {MODEL}. Toque em um nó para ver o trecho que sustenta "
                                "cada relação."))
    for k in ("chunks", "entidades", "entidades_por_tipo", "relacoes", "relacoes_por_metodo", "candidatos_brutos",
              "fusoes_de_entidades", "rejeicoes", "falhas_de_llm", "pct_orfas", "componentes_conexos",
              "maior_componente", "cobertura_de_chunks_pct", "chamadas_ao_llm", "chamadas_ao_llm_mencoes",
              "segundos"):
        if k in r:
            print(f"{k:26s} {r.get(k)}")
    if r.get("falha_ao_induzir_schema"):
        print("falha_ao_induzir_schema   ", r["falha_ao_induzir_schema"])
    for e in r.get("erros_de_llm", [])[:5]:
        print("erro:", e)
    for k in ("ingestao", "perfis", "predicados", "chamadas_ao_llm_por_passo", "reaproveitado_do_estado", "registro",
              "como_as_relacoes_foram_resolvidas", "laco_de_cobertura", "portoes", "documentos_para_revisao",
              "figuras", "ordem_das_paginas"):
        if r.get(k):
            print(f"{k:26s} {json.dumps(r[k], ensure_ascii=False)[:900]}")
    c = r.get("consolidacao") or {}
    if c:
        print("consolidação: fusões", len(c["fusoes"]), "| recusados", len(c["recusados"]),
              "| bloqueados", len(c["bloqueados"]), "| julgados", c["julgados"])
    print("top grau:", r["top_grau"])
    print("html:", files["html"])


if __name__ == "__main__":
    main()
