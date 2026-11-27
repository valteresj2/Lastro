"""Teste da etapa de visão: gráficos e diagramas viram fatos no grafo.

    python test_visao.py [pasta_de_saida]

Corpus (gerado por make_corpus_visao.py, com gabarito):
  - relatorio_trimestral.pdf : gráfico de barras em imagem (valores escritos) e gráfico de linha
                               vetorial (sem valores escritos: só dá para estimar pelo eixo);
  - processo_resgate.docx    : fluxograma embutido, com rótulos "sim"/"não" nas setas;
  - organograma.png          : organograma como imagem solta.

Não há modelo de visão no ambiente de teste. As descrições em VISION foram escritas pelo Claude
olhando as imagens que o pipeline recortou de cada arquivo, seguindo o VISION_PROMPT, e são
reproduzidas aqui. O recorte das figuras, o parsing da descrição, a conferência por OCR e a
entrada no grafo rodam de verdade.
"""
import json
import re
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE))
import kg_compiler as kg  # noqa: E402
from make_corpus_visao import GOLD, build  # noqa: E402

# ------------------------------------------------------------ respostas de visão (replay)
VISION = {
    ("relatorio_trimestral.pdf", 1): """Tipo: gráfico de barras
Descrição: Gráfico de barras com o título "Resgates de pontos por trimestre de 2026". O eixo vertical está em milhões de pontos e cada barra traz o valor escrito acima dela. Os resgates crescem de T1 a T4.

| Trimestre | Resgates (milhões de pontos) |
|---|---|
| T1 | 12 |
| T2 | 15 |
| T3 | 21 |
| T4 | 34 |
""",
    ("relatorio_trimestral.pdf", 2): """Tipo: gráfico de linha
Descrição: Gráfico de linha com o título "Participantes ativos do Ponto Certo em 2026". O eixo vertical está em mil participantes, de 900 a 1250. Os pontos não trazem o valor escrito; os números abaixo foram estimados pelas linhas de grade. A série cresce todos os meses, de janeiro a junho.

| Mês | Participantes ativos (mil) |
|---|---|
| Jan | ~950 |
| Fev | ~1010 |
| Mar | ~1080 |
| Abr | ~1120 |
| Mai | ~1170 |
| Jun | ~1200 |
""",
    ("organograma.png", 1): """Tipo: organograma
Descrição: Organograma com o título "Organograma da área de fidelidade". A Diretoria de Marketing está no topo, com duas gerências abaixo dela. A Gerência de Fidelidade tem duas equipes.

Ligações:
- Gerência de Fidelidade -> Diretoria de Marketing: responde a
- Gerência de CRM -> Diretoria de Marketing: responde a
- Equipe Ponto Certo -> Gerência de Fidelidade: responde a
- Equipe Parcerias -> Gerência de Fidelidade: responde a
""",
    ("processo_resgate.docx", 1): """Tipo: fluxograma
Descrição: Fluxograma com o título "Fluxo de resgate de pontos". O processo começa quando o cliente solicita o resgate, passa por uma decisão sobre o saldo mínimo de 500 pontos e termina em débito dos pontos ou em recusa.

Ligações:
- Cliente solicita resgate -> Saldo mínimo de 500 pontos?
- Saldo mínimo de 500 pontos? -> Emite vale-compra: sim
- Saldo mínimo de 500 pontos? -> Recusa e informa saldo: não
- Emite vale-compra -> Debita pontos
""",
}
CALLS = []


def replay_vision(image: bytes, context: str) -> str:
    doc = context.split(" · ")[0]
    n = int(re.search(r"figura (\d+)", context).group(1))
    CALLS.append((doc, n, len(image)))
    return VISION.get((doc, n), "")


def hallucinating_vision(image: bytes, context: str) -> str:
    """Mesmo modelo, mas inventando uma caixa e uma seta no organograma."""
    md = replay_vision(image, context)
    if context.startswith("organograma.png"):
        md += "- Diretoria Fantasma -> Diretoria de Marketing: responde a\n"
    return md


# ------------------------------------------------- extrator do texto corrido (replay)
def E(name, type_, description=""):
    return {"name": name, "type": type_, "description": description}


PACKS = {
    "atribui o salto do quarto trimestre": (
        [E("Ponto Certo", "Programa", "Programa cujo volume de resgates cresceu em todos os trimestres de 2026."),
         E("Diretoria de Marketing", "Area", "Atribui o salto do quarto trimestre à campanha de Natal."),
         E("campanha de Natal", "Campanha", "Campanha apontada como causa do salto de resgates no quarto trimestre.")],
        [{"source": "Diretoria de Marketing", "target": "campanha de Natal", "predicate": "atribui_crescimento_a",
          "evidence": "atribui o salto do quarto trimestre à campanha de Natal", "confidence": 0.9}]),
    "acompanhada mensalmente pela": (
        [E("Gerência de CRM", "Area", "Acompanha mensalmente a base ativa do programa.")], []),
    "atendido pela Central de Atendimento": (
        [E("Central de Atendimento", "Area", "Atende o resgate de pontos conforme o fluxo.")], []),
}


def replay_extractor(prompt: str) -> str:
    text = prompt.split('Trecho:\n"""', 1)[1].rsplit('"""', 1)[0]
    ents, rels = [], []
    for anchor, (es, rs) in PACKS.items():
        if anchor in text:
            ents += es
            rels += rs
    return json.dumps({"entities": ents, "relations": rels})


# ----------------------------------------------------------------------- medição
def number(value: str) -> float | None:
    m = re.search(r"\d[\d.,]*", value)
    return float(m.group(0).replace(".", "").replace(",", ".")) if m else None


def measure(kb) -> dict:
    def attr(entity: str, key: str):
        e = kb.entities.get(entity)
        return next((a for a in (e.attributes if e else []) if key in a["name"].lower()), None)

    exact = sum(1 for k, v in GOLD["resgates"].items() if (a := attr(k, "resgates")) and number(a["value"]) == v)
    approx = [(k, v, attr(k, "participantes")) for k, v in GOLD["participantes"].items()]
    close = sum(1 for _, v, a in approx if a and abs(number(a["value"]) - v) <= 15)
    flagged = sum(1 for _, _, a in approx if a and a["value"].startswith("~"))
    rel = {(r.src, r.tgt): r for r in kb.relations}
    org = sum(1 for child, parent in GOLD["organograma"] if (child, parent) in rel)
    flow = sum(1 for a, b, label in GOLD["fluxo"]
               if (a, b) in rel and (not label or rel[(a, b)].predicate == label))
    return {"entidades": len(kb.entities), "relações": len(kb.relations),
            "barras (valor exato)": f"{exact}/4", "linha (±15 mil)": f"{close}/6",
            "linha marcada como estimativa": f"{flagged}/6",
            "organograma": f"{org}/4", "fluxograma": f"{flow}/4"}


def main() -> None:
    out = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("out_visao")
    out.mkdir(parents=True, exist_ok=True)
    schema = lambda: kg.Schema(entity_types=["Programa", "Area", "Campanha", "Elemento"])  # noqa: E731
    with tempfile.TemporaryDirectory() as tmp:
        build(Path(tmp))
        files = sorted(Path(tmp).iterdir())
        common = dict(extractor=kg.LLMExtractor(replay_extractor), ocr_lang="por")
        kb_ocr = kg.build_knowledge_base(files, schema=schema(), **common)
        kb_vis = kg.build_knowledge_base(files, schema=schema(), vision=replay_vision, **common)
        n_calls = len(CALLS)
        kb_bad = kg.build_knowledge_base(files, schema=schema(), vision=hallucinating_vision, **common)
        kb_strict = kg.build_knowledge_base(files, schema=schema(), vision=hallucinating_vision,
                                            vision_requires_confirmation=True, **common)

    arms = [("1. sem visão (só OCR)", kb_ocr), ("2. com visão", kb_vis),
            ("3. visão que inventa, modo padrão", kb_bad), ("4. visão que inventa, modo estrito", kb_strict)]
    rows = [{"braço": name, **measure(kb), "nó inventado": "sim" if "Diretoria Fantasma" in kb.entities else "não"}
            for name, kb in arms]
    cols = list(rows[0])
    print(" | ".join(cols))
    for r in rows:
        print(" | ".join(str(r[c]) for c in cols))

    print("\nFiguras enviadas ao modelo de visão:", n_calls, [(d, n) for d, n, _ in CALLS[:n_calls]])
    print("Conferência por OCR (braço 2):")
    for f in kb_vis.report["visao"]["figuras"]:
        print(f"  {f['documento']} · {f['figura'][:44]:44s} números {f['numeros_confirmados_por_ocr']} · "
              f"rótulos {f['rotulos_confirmados_por_ocr']} · estimados {f['valores_estimados']}")
    print("Origem das relações (braço 2):", kb_vis.report["relacoes_por_metodo"])

    crm = kb_vis.entities["Gerência de CRM"]
    t4 = kb_vis.entities["T4"]
    print("\n'Gerência de CRM' :", sorted({p.doc for p in crm.provenance}), "| métodos", sorted({p.method for p in crm.provenance}))
    print("'T4'              :", t4.description, "|", [(a["name"], a["value"], a["doc"], a["page"]) for a in t4.attributes])
    figs = sorted(n for n, e in kb_vis.entities.items() if e.type == "Figure")
    print("Nós de figura     :", figs)
    print("Apelidos          :", {n: kb_vis.entities[n].aliases for n in figs})

    # ---- verificações ----
    base, vis, bad, strict = rows
    assert base["barras (valor exato)"] == "0/4" and base["organograma"] == "0/4" and base["fluxograma"] == "0/4"
    assert vis["barras (valor exato)"] == "4/4" and vis["linha (±15 mil)"] == "6/6"
    assert vis["linha marcada como estimativa"] == "6/6"
    assert vis["organograma"] == "4/4" and vis["fluxograma"] == "4/4"
    assert n_calls == 4
    # o que veio de figura fica rotulado e aponta para a página
    assert all(p.method == "vision" for p in t4.provenance) and t4.attributes[0]["page"] == 1
    # entidade do organograma (imagem) é a mesma citada no texto do PDF
    assert {p.doc for p in crm.provenance} == {"organograma.png", "relatorio_trimestral.pdf"}
    # "Figura 1" do PDF e "Figura 1" do DOCX não podem virar o mesmo nó
    assert "Figura 1 Resgates de pontos por trimestre" in figs and "Figura 1 Fluxo de resgate de pontos" in figs
    # alucinação: entra rotulada no modo padrão, é barrada no modo estrito
    assert bad["nó inventado"] == "sim" and strict["nó inventado"] == "não"
    assert strict["organograma"] == "4/4"

    # imagem colada em planilha também é recortada para a etapa de visão
    import openpyxl
    from openpyxl.drawing.image import Image
    with tempfile.TemporaryDirectory() as tmp:
        build(Path(tmp))
        wb = openpyxl.Workbook()
        wb.active.append(["Mês", "Valor"])
        wb.active.append(["Jan", 10])
        wb.active.add_image(Image(str(Path(tmp) / "organograma.png")), "D2")
        wb.save(Path(tmp) / "com_imagem.xlsx")
        assert [b.kind for b in kg.parse_xlsx(Path(tmp) / "com_imagem.xlsx", figures=True) if b.image] == ["figure"]

    kb_vis.to_json(out / "kb_visao.json")
    kb_ocr.to_json(out / "kb_sem_visao.json")
    (out / "comparacao.json").write_text(json.dumps(rows, ensure_ascii=False, indent=1), encoding="utf-8")
    (out / "lightrag_custom_kg.json").write_text(
        json.dumps(kg.to_lightrag_custom_kg(kb_vis), ensure_ascii=False, indent=1), encoding="utf-8")
    try:
        from kg_viz import export_html
        export_html(kb_vis, out / "grafo.html", title="Grafo lido de gráficos e diagramas",
                    subtitle=("Dois gráficos de um PDF, um fluxograma de um DOCX e um organograma em PNG viraram "
                              "nós e relações. Toque em T4, Gerência de Fidelidade ou Emite vale-compra para ver "
                              "de qual figura veio cada fato."),
                    groups={"Áreas e elementos": ["Area", "Elemento"], "Dados de gráfico": ["Trimestre", "Mês"],
                            "Figuras": ["Figure"], "Programa e campanhas": ["Programa", "Campanha"]},
                    compare=[{k: r[k] for k in ("braço", "barras (valor exato)", "linha (±15 mil)", "organograma",
                                                "fluxograma", "nó inventado")} for r in rows],
                    focus="Gerência de Fidelidade")
    except ImportError:
        pass
    print("\nOK: gabarito atingido.")


if __name__ == "__main__":
    main()
