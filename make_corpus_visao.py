"""Gera o corpus do teste de visão: gráficos e diagramas com dados conhecidos (gabarito).

    python make_corpus_visao.py <pasta>

Arquivos: relatorio_trimestral.pdf (gráfico de barras em imagem + gráfico de linha vetorial),
processo_resgate.docx (fluxograma embutido) e organograma.png (imagem solta).
Os dados são fictícios e ficam em GOLD, usado pelo test_visao.py.
"""
import io
import sys
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
from matplotlib.patches import FancyBboxPatch  # noqa: E402

GOLD = {
    "resgates": {"T1": 12, "T2": 15, "T3": 21, "T4": 34},                  # milhões de pontos, com rótulos
    "participantes": {"Jan": 950, "Fev": 1010, "Mar": 1080, "Abr": 1120, "Mai": 1170, "Jun": 1200},  # mil, sem rótulos
    "organograma": [("Gerência de Fidelidade", "Diretoria de Marketing"), ("Gerência de CRM", "Diretoria de Marketing"),
                    ("Equipe Ponto Certo", "Gerência de Fidelidade"), ("Equipe Parcerias", "Gerência de Fidelidade")],
    "fluxo": [("Cliente solicita resgate", "Saldo mínimo de 500 pontos?", ""),
              ("Saldo mínimo de 500 pontos?", "Emite vale-compra", "sim"),
              ("Saldo mínimo de 500 pontos?", "Recusa e informa saldo", "não"),
              ("Emite vale-compra", "Debita pontos", "")],
}
INK, FILL, ACC = "#1f2933", "#e8eef7", "#257de0"


def bar_chart() -> bytes:
    fig, ax = plt.subplots(figsize=(6, 3.4), dpi=150)
    xs, ys = list(GOLD["resgates"]), list(GOLD["resgates"].values())
    bars = ax.bar(xs, ys, color=ACC, width=0.55)
    for b, y in zip(bars, ys):
        ax.text(b.get_x() + b.get_width() / 2, y + 0.6, str(y), ha="center", fontsize=11, color=INK)
    ax.set_title("Resgates de pontos por trimestre de 2026", fontsize=12, color=INK)
    ax.set_ylabel("milhões de pontos")
    ax.set_ylim(0, 40)
    ax.spines[["top", "right"]].set_visible(False)
    buf = io.BytesIO()
    fig.tight_layout()
    fig.savefig(buf, format="png")
    plt.close(fig)
    return buf.getvalue()


def line_chart_pdf() -> bytes:
    fig, ax = plt.subplots(figsize=(6, 3.4))
    xs, ys = list(GOLD["participantes"]), list(GOLD["participantes"].values())
    ax.plot(xs, ys, color=ACC, linewidth=2, marker="o")
    ax.set_title("Participantes ativos do Ponto Certo em 2026", fontsize=12, color=INK)
    ax.set_ylabel("mil participantes")
    ax.set_ylim(900, 1250)
    ax.set_yticks(range(900, 1251, 50))
    ax.grid(axis="y", color="#d0d7e0", linewidth=0.6)
    ax.spines[["top", "right"]].set_visible(False)
    buf = io.BytesIO()
    fig.tight_layout()
    fig.savefig(buf, format="pdf")
    plt.close(fig)
    return buf.getvalue()


def _boxes(ax, boxes: dict, w: float, h: float) -> None:
    for label, (x, y) in boxes.items():
        ax.add_patch(FancyBboxPatch((x - w / 2, y - h / 2), w, h, boxstyle="round,pad=0.02",
                                    fc=FILL, ec=INK, linewidth=1.2))
        ax.text(x, y, label, ha="center", va="center", fontsize=10, color=INK)


def org_chart() -> bytes:
    fig, ax = plt.subplots(figsize=(7, 3.8), dpi=150)
    pos = {"Diretoria de Marketing": (0.5, 0.85), "Gerência de Fidelidade": (0.27, 0.5),
           "Gerência de CRM": (0.75, 0.5), "Equipe Ponto Certo": (0.13, 0.15), "Equipe Parcerias": (0.42, 0.15)}
    w, h = 0.25, 0.14
    for child, parent in GOLD["organograma"]:
        (cx, cy), (px, py) = pos[child], pos[parent]
        ax.plot([px, px, cx, cx], [py - h / 2, (py + cy) / 2, (py + cy) / 2, cy + h / 2], color=INK, linewidth=1.2)
    _boxes(ax, pos, w, h)
    ax.set_title("Organograma da área de fidelidade", fontsize=12, color=INK)
    ax.set_xlim(0, 1)
    ax.set_ylim(0, 1)
    ax.axis("off")
    buf = io.BytesIO()
    fig.tight_layout()
    fig.savefig(buf, format="png")
    plt.close(fig)
    return buf.getvalue()


def flowchart() -> bytes:
    fig, ax = plt.subplots(figsize=(7, 3.6), dpi=150)
    pos = {"Cliente solicita resgate": (0.14, 0.7), "Saldo mínimo de 500 pontos?": (0.47, 0.7),
           "Emite vale-compra": (0.82, 0.7), "Recusa e informa saldo": (0.47, 0.2), "Debita pontos": (0.82, 0.2)}
    w, h = 0.24, 0.18
    arrow = dict(arrowstyle="-|>", color=INK, linewidth=1.3)
    for a, b, label in GOLD["fluxo"]:
        (ax_, ay), (bx, by) = pos[a], pos[b]
        if ay == by:
            ax.annotate("", xy=(bx - w / 2 - 0.01, by), xytext=(ax_ + w / 2 + 0.01, ay), arrowprops=arrow)
            if label:
                ax.text((ax_ + bx) / 2, ay + 0.05, label, ha="center", fontsize=10, color=INK)
        else:
            ax.annotate("", xy=(bx, by + h / 2 + 0.02), xytext=(ax_, ay - h / 2 - 0.02), arrowprops=arrow)
            if label:
                ax.text(ax_ + 0.03, (ay + by) / 2, label, ha="left", fontsize=10, color=INK)
    _boxes(ax, pos, w, h)
    ax.set_title("Fluxo de resgate de pontos", fontsize=12, color=INK)
    ax.set_xlim(0, 1)
    ax.set_ylim(0, 1)
    ax.axis("off")
    buf = io.BytesIO()
    fig.tight_layout()
    fig.savefig(buf, format="png")
    plt.close(fig)
    return buf.getvalue()


def build(folder: Path) -> None:
    import docx
    import pymupdf
    from docx.shared import Inches
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "organograma.png").write_bytes(org_chart())

    pdf = pymupdf.open()
    page = pdf.new_page()
    page.insert_text((72, 80), "Relatório trimestral do Ponto Certo", fontsize=18)
    page.insert_text((72, 108), "1 Resgates", fontsize=13)
    page.insert_textbox(pymupdf.Rect(72, 118, 523, 165),
                        "O volume de resgates do Ponto Certo cresceu em todos os trimestres de 2026. "
                        "A Diretoria de Marketing atribui o salto do quarto trimestre à campanha de Natal.", fontsize=11)
    page.insert_image(pymupdf.Rect(90, 170, 505, 405), stream=bar_chart())
    page.insert_text((90, 422), "Figura 1 Resgates de pontos por trimestre", fontsize=10, fontname="heit")
    page = pdf.new_page()
    page.insert_text((72, 84), "2 Base de participantes", fontsize=13)
    page.insert_textbox(pymupdf.Rect(72, 96, 523, 130),
                        "A base ativa do programa é acompanhada mensalmente pela Gerência de CRM.", fontsize=11)
    src = pymupdf.open(stream=line_chart_pdf(), filetype="pdf")
    page.show_pdf_page(pymupdf.Rect(90, 140, 505, 375), src, 0)
    page.insert_text((90, 392), "Figura 2 Participantes ativos por mês", fontsize=10, fontname="heit")
    pdf.save(folder / "relatorio_trimestral.pdf")

    d = docx.Document()
    d.add_heading("Processo de resgate de pontos", level=1)
    d.add_paragraph("O resgate é atendido pela Central de Atendimento conforme o fluxo abaixo.")
    d.add_picture(io.BytesIO(flowchart()), width=Inches(6))
    d.add_paragraph("Figura 1 Fluxo de resgate de pontos")
    d.save(folder / "processo_resgate.docx")


if __name__ == "__main__":
    build(Path(sys.argv[1] if len(sys.argv) > 1 else "corpus_visao"))
    print("ok")
