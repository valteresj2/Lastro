"""
lastro.py — a entrada única da biblioteca.

    from lastro import compilar, exportar, corrigir

    kb = compilar(["documentos/"], llm=meu_llm, saida="out/base")     # registro, perfis e consolidação
    exportar(kb, "out/base", titulo="Minha base")

    kb = compilar(["novo.pdf"], llm=meu_llm, saida="out/base")        # no dia seguinte: só o arquivo novo
    corrigir("out/base", "separar", "Campos", "fazenda de Campos")    # desfaz uma fusão errada
    kb = compilar([], llm=meu_llm, saida="out/base")                  # recompila do estado gravado

Modos de extração:
    registro  (padrão quando há LLM) menções, registro global de entidades e extração — kg_registry
    classico  o extrator anterior, um trecho por vez, sem registro — kg_compiler
    offline   sem LLM, com spaCy (padrão quando não há LLM)
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Callable, Iterable

from kg_compiler import KnowledgeBase, build_knowledge_base, to_graphml, to_lightrag_custom_kg
from kg_consolidate import llm_judge
from kg_estado import add_correction, load as load_state, save as save_state

STATE_FILE = "registro.json"


def compilar(caminhos: Iterable[str | Path], llm: Callable[[str], str] | None = None,
             saida: str | Path | None = None, modo: str | None = None, perfil: str = "auto",
             consolidar: bool = True, visao: Callable[[bytes, str], str] | None = None,
             llm_mencoes: Callable[[str], str] | None = None, refazer: bool = False,
             remover: Iterable[str] = (), laco: float = 0.2, workers: int = 8, lang: str = "pt",
             progresso: Callable[[dict], None] | None = None, **opcoes) -> KnowledgeBase:
    """Compila arquivos (PDF, DOCX, XLSX, CSV, TXT, MD, imagens) em uma KnowledgeBase.

    saida      : pasta da base. Com ela, o estado fica em <saida>/registro.json e a compilação é
                 incremental: só o que mudou volta ao LLM, e o que já estava na base continua.
    modo       : "registro", "classico" ou "offline" (padrão: registro com LLM, offline sem).
    perfil     : "auto" (o roteador escolhe por documento), "generico" ou o id de um perfil.
    consolidar : junta no fim nomes diferentes da mesma entidade, com o LLM como juiz.
    visao      : função (imagem, contexto) -> Markdown para ler gráficos e diagramas.
    llm_mencoes: modelo mais barato só para a coleta de menções.
    refazer    : ignora o estado gravado (as correções manuais continuam valendo).
    remover    : nomes de documentos a tirar da base.
    laco       : laço de cobertura. Entidade que ficou sem ligação volta ao LLM com a pergunta dirigida
                 a ela; o valor é o teto de chamadas a mais, como fração das do documento (0 desliga).
    progresso  : função chamada a cada avanço com {"etapa", "descricao", "feito", "total", "pct"}
                 (só no modo registro). O percentual é uma estimativa pelas etapas da compilação.
    """
    modo = modo or ("registro" if llm else "offline")
    if modo not in ("registro", "classico", "offline"):
        raise ValueError(f"Modo desconhecido: {modo}")
    if modo != "offline" and llm is None:
        raise ValueError(f"O modo {modo} precisa de um LLM.")
    judge = llm_judge(llm) if consolidar and llm else None
    if modo == "registro":
        from kg_registry import build_with_registry
        if saida:
            Path(saida).mkdir(parents=True, exist_ok=True)
        return build_with_registry(caminhos, llm, workers=workers, profile=perfil, vision=visao,
                                   registry_path=Path(saida) / STATE_FILE if saida else None,
                                   llm_mentions=llm_mencoes, reuse=not refazer, remove=remover, judge=judge,
                                   coverage_budget=laco, progress=progresso, **opcoes)
    return build_knowledge_base(caminhos, llm=llm if modo == "classico" else None, lang=lang, llm_workers=workers,
                                judge=judge if modo == "classico" else None, vision=visao, **opcoes)


def corrigir(saida: str | Path, tipo: str, *nomes: str) -> bool:
    """Grava uma correção manual no estado da base; ela vale a partir da próxima compilação.

        corrigir(saida, "separar", "A", "B")    nunca fundir A e B (desfaz uma fusão errada)
        corrigir(saida, "unir", "A", "B")       fundir sempre
        corrigir(saida, "manter", "A")          não descartar A como palavra comum
        corrigir(saida, "descartar", "A")       tirar A do registro

    Devolve False se a correção já estava gravada."""
    path = Path(saida) / STATE_FILE
    state = load_state(path)
    new = add_correction(state, tipo, *nomes)
    Path(saida).mkdir(parents=True, exist_ok=True)
    save_state(state, path)
    return new


def exportar(kb: KnowledgeBase, saida: str | Path, titulo: str = "Grafo de conhecimento", foco: str | None = None,
             subtitulo: str = "", lang: str = "pt") -> dict[str, Path]:
    """Grava a base e os formatos de saída na pasta: JSON, LightRAG, GraphML e a página HTML."""
    from kg_viz import export_html
    out = Path(saida)
    out.mkdir(parents=True, exist_ok=True)
    files = {"json": out / "knowledge_base.json", "lightrag": out / "lightrag_custom_kg.json",
             "graphml": out / "graph.graphml", "html": out / "grafo.html"}
    kb.to_json(files["json"])
    files["lightrag"].write_text(json.dumps(to_lightrag_custom_kg(kb, lang=lang), ensure_ascii=False, indent=1),
                                 encoding="utf-8")
    to_graphml(kb, files["graphml"])
    export_html(kb, files["html"], title=titulo, focus=foco, subtitle=subtitulo)
    return files
