"""
kg_compiler.py — compila uma base de conhecimento heterogênea em um grafo auditável.

Entrada : PDF, DOCX, XLSX/CSV, TXT/MD e imagens (arquivos ou pastas).
Saída   : KnowledgeBase (chunks + entidades + relações, tudo com proveniência),
          exportável para LightRAG (insert_custom_kg), GraphML, CSV (Neo4j) e JSON.

Etapas  : parsing -> blocos estruturais -> chunking por estrutura -> extração
          (tabelas: determinística | texto: LLM ou spaCy offline) -> validação
          contra a fonte -> resolução de entidades -> relatório de qualidade.

Uso mínimo:
    from kg_compiler import build_knowledge_base, to_lightrag_custom_kg
    kb = build_knowledge_base(["./docs"], llm=minha_funcao_llm)   # llm: prompt -> str
    rag.insert_custom_kg(to_lightrag_custom_kg(kb))

Sem `llm`, usa o extrator offline (spaCy), que é conservador: menos relações,
mas nenhuma chamada externa. Dependências opcionais são importadas sob demanda.
"""
from __future__ import annotations

import base64
import csv
import hashlib
import inspect
import json
import re
import unicodedata
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable, Iterable, Protocol

try:
    from rapidfuzz import fuzz

    def _ratio(a: str, b: str) -> float:
        return fuzz.ratio(a, b)

    def _partial(a: str, b: str) -> float:
        return fuzz.partial_ratio(a, b)
except ImportError:  # fallback sem dependência
    from difflib import SequenceMatcher

    def _ratio(a: str, b: str) -> float:
        return 100 * SequenceMatcher(None, a, b).ratio()

    def _partial(a: str, b: str) -> float:
        return 100.0 if a in b else _ratio(a, b)


# --------------------------------------------------------------------------- #
# 1. Modelo de dados (representação intermediária, neutra em relação à ferramenta)
# --------------------------------------------------------------------------- #
@dataclass
class Block:
    """Unidade estrutural devolvida pelos parsers."""
    kind: str                     # heading | paragraph | table | figure | caption | unreadable
    text: str = ""
    level: int = 0                # nível do título
    page: int | None = None
    rows: list[list[str]] | None = None
    caption: str = ""
    locator: str = ""             # ex.: "Plan1!A1:D20"
    terms: list[str] = field(default_factory=list)   # termos destacados (negrito)
    image: bytes | None = None    # pixels da figura (só quando a etapa de visão está ligada)
    origin: str = ""              # picture = veio de uma imagem | vision = descrito por modelo de visão
    ocr: str = ""                 # texto lido por OCR na mesma imagem (leitura independente)


@dataclass
class Chunk:
    id: str
    doc: str
    kind: str                     # text | table | figure
    text: str                     # conteúdo sem o cabeçalho de contexto
    heading_path: list[str]
    pages: list[int]
    order: int
    rows: list[list[str]] | None = None
    caption: str = ""
    locator: str = ""
    terms: list[str] = field(default_factory=list)
    source: str = ""              # "vision" quando o conteúdo foi descrito por um modelo de visão
    ocr: str = ""                 # OCR da mesma figura, usado para conferir a descrição
    row_offset: int = 0           # tabela dividida: quantas linhas de dados vieram antes desta parte
    layout: list | None = None    # tabela dividida: [coluna-chave, é_matriz] decididos na tabela inteira

    @property
    def context(self) -> str:
        return " › ".join([self.doc] + self.heading_path)

    @property
    def content(self) -> str:
        """Texto indexado: o chunk carrega o caminho de seções onde ele vive."""
        return f"[{self.context}]\n{self.text}"


@dataclass
class Provenance:
    chunk_id: str
    doc: str
    page: int | None
    evidence: str                 # trecho literal ou coordenada da célula
    method: str                   # table | llm | spacy | structure | vision


@dataclass
class Entity:
    name: str
    type: str
    description: str = ""
    aliases: list[str] = field(default_factory=list)
    provenance: list[Provenance] = field(default_factory=list)
    facets: dict[str, str] = field(default_factory=dict)       # documento -> o que ele diz da entidade
    attributes: list[dict] = field(default_factory=list)       # {name, value, doc, page, chunk_id, evidence, method}


@dataclass
class Relation:
    src: str
    tgt: str
    predicate: str
    description: str = ""
    weight: float = 1.0
    confidence: float = 1.0
    provenance: list[Provenance] = field(default_factory=list)


@dataclass
class Schema:
    """Schema do domínio. `type_hints` força tipos por regex sobre o nome."""
    entity_types: list[str] = field(default_factory=lambda: [
        "Person", "Organization", "Location", "Product", "Concept", "Term",
        "Identifier", "Event", "Law", "Record"])
    relation_types: list[str] = field(default_factory=list)   # vazio = livre
    type_hints: dict[str, str] = field(default_factory=dict)   # regex -> tipo
    glossary: dict[str, str] = field(default_factory=dict)     # termo do domínio -> tipo
    attribute_types: list[str] = field(default_factory=list)   # nomes de atributo padronizados (vazio = livre)

    def hinted(self, name: str) -> str | None:
        for pattern, etype in self.type_hints.items():
            if re.search(pattern, name):
                return etype
        return None


@dataclass
class RawEntity:
    name: str
    type: str
    description: str
    evidence: str
    chunk: Chunk
    method: str
    alias_of: str | None = None
    weak: bool = False            # só sobrevive se houver outra menção confiável
    aliases: list[str] = field(default_factory=list)            # outros nomes da entidade no mesmo trecho
    attributes: list[tuple[str, str, str]] = field(default_factory=list)   # (atributo, valor, evidência)


@dataclass
class RawRelation:
    src: str
    tgt: str
    predicate: str
    description: str
    evidence: str
    chunk: Chunk
    method: str
    confidence: float = 1.0
    soft_target: bool = False     # só mantém se o alvo existir por outra evidência


@dataclass
class KnowledgeBase:
    chunks: list[Chunk]
    entities: dict[str, Entity]
    relations: list[Relation]
    schema: Schema
    report: dict

    def to_json(self, path: str | Path | None = None) -> str:
        payload = {
            "schema": asdict(self.schema),
            "chunks": [asdict(c) | {"context": c.context} for c in self.chunks],
            "entities": [asdict(e) for e in self.entities.values()],
            "relations": [asdict(r) for r in self.relations],
            "report": self.report,
        }
        text = json.dumps(payload, ensure_ascii=False, indent=2)
        if path:
            Path(path).write_text(text, encoding="utf-8")
        return text


# --------------------------------------------------------------------------- #
# 2. Parsers: cada formato vira uma lista de Block
# --------------------------------------------------------------------------- #
_CAPTION = re.compile(
    r"^(Figure|Fig\.|Table|Example|Figura|Tabela|Quadro|Exemplo|Gráfico)\s+[\w.\-]+", re.I)
_PICTURE = re.compile(r"<!-- Start of picture text -->(.*?)<!-- End of picture text -->", re.S)
_BOLD = re.compile(r"\*\*(.+?)\*\*")
_NUMBERED = re.compile(r"^(\d+(?:\.\d+)*)\.?\s+\S")
_ROMAN = r"(?:[ivxlcdm]+|\d+)"


def _clean_inline(text: str) -> str:
    text = text.replace("<br>", " ").replace("�", " ")
    text = re.sub(r"<sup>.*?</sup>|</?(mark|sub|u|b|i|span)[^>]*>", "", text)   # notas e tags soltas
    text = re.sub(r"(?<=[\w)])\*\*(?=\w)|(?<=\w)\*\*(?=\()", " ", text)   # "**A**or**B**" -> "A or B"
    text = re.sub(r"\*\*|__", "", text)
    text = re.sub(r"(?<!\w)_([^_\n]+)_(?!\w)", r"\1", text)
    text = re.sub(r"[®™©]", "", text)
    return re.sub(r"[ \t]+", " ", text).strip()


def _unreadable(text: str) -> bool:
    """Texto com fonte sem mapeamento Unicode (precisa de OCR): muitos símbolos soltos."""
    if len(text) < 40:
        return False
    odd = sum(1 for ch in text if ch in "†‡§¶•£¢¤¥°±" or unicodedata.category(ch) in ("So", "Sc", "Sk"))
    return odd / len(text) > 0.05


def _heading_level(text: str, md_level: int) -> int:
    m = _NUMBERED.match(text)
    if m:
        return m.group(1).count(".") + 2          # "1.3.1" -> 4 ; "2" -> 2
    if re.match(r"^(chapter|cap[ií]tulo|part|parte|appendix|ap[êe]ndice)\b", text, re.I):
        return 1
    return min(md_level, 3)


def markdown_to_blocks(md: str, page: int | None = None) -> list[Block]:
    """Converte Markdown (de qualquer parser) em blocos estruturais."""
    blocks: list[Block] = []
    figures: list[str] = []

    def _stash(m: re.Match) -> str:
        figures.append(m.group(1))
        return f"\n\n@@FIGURE{len(figures) - 1}@@\n\n"

    md = _PICTURE.sub(_stash, md)
    lines = md.splitlines()
    buf: list[str] = []

    def flush() -> None:
        if not buf:
            return
        raw = " ".join(s.strip() for s in buf).strip()
        buf.clear()
        text = _clean_inline(raw)
        if not text:
            return
        if _unreadable(text):
            blocks.append(Block("unreadable", text[:80], page=page))
            return
        bare = text.strip("_ ")
        if _CAPTION.match(bare) and len(bare) < 250:
            blocks.append(Block("caption", bare, page=page))
        else:
            terms = [_clean_inline(t) for t in _BOLD.findall(raw)]
            blocks.append(Block("paragraph", text, page=page,
                                terms=[t for t in terms if 2 < len(t) < 60]))

    i = 0
    while i < len(lines):
        line = lines[i].rstrip()
        fig = re.fullmatch(r"@@FIGURE(\d+)@@", line.strip())
        head = re.match(r"^(#{1,6})\s+(.*)$", line)
        if fig:
            flush()
            text = re.sub(r"\s*<br>\s*", "\n", figures[int(fig.group(1))]).strip()
            blocks.append(Block("unreadable" if _unreadable(text) else "figure", text, page=page,
                                origin="picture"))
        elif head:
            flush()
            text = _clean_inline(head.group(2))
            if text:
                blocks.append(Block("heading", text, level=_heading_level(text, len(head.group(1))),
                                    page=page))
        elif line.lstrip().startswith("|"):
            flush()
            rows = []
            while i < len(lines) and lines[i].lstrip().startswith("|"):
                cells = [c for c in re.split(r"(?<!\\)\|", lines[i].strip().strip("|"))]
                if not all(re.fullmatch(r"\s*:?-{2,}:?\s*", c) for c in cells):
                    rows.append([_clean_inline(c) for c in cells])
                i += 1
            cells = [c for r in rows for c in r]
            is_toc = sum(bool(re.search(r"(\.\s?){5,}", c)) for c in cells) > 0.3 * max(1, len(rows))
            if len(rows) >= 2 and not is_toc:
                blocks.append(Block("table", rows=rows, page=page))
            continue
        elif not line.strip():
            flush()
        else:
            buf.append(line)
        i += 1
    flush()
    return blocks


def _attach_captions(blocks: list[Block]) -> list[Block]:
    """Liga legendas à tabela/figura vizinha e as remove do fluxo de texto."""
    out: list[Block] = []
    pending: str | None = None
    for b in blocks:
        if b.kind == "caption":
            is_fig = re.match(r"^(fig|gr[áa]f)", b.text, re.I)
            if is_fig and out and out[-1].kind == "figure" and not out[-1].caption:
                out[-1].caption = b.text
            elif out and out[-1].kind == "table" and not out[-1].caption and not pending:
                # legenda depois da tabela só vale se não houver outra tabela adiante
                pending = b.text
            else:
                pending = b.text
            continue
        if b.kind in ("table", "figure") and pending and not b.caption:
            b.caption, pending = pending, None
        elif pending:
            if out and out[-1].kind in ("table", "figure") and not out[-1].caption:
                out[-1].caption = pending
            else:
                out.append(Block("paragraph", pending, page=b.page))
            pending = None
        out.append(b)
    if pending:
        if out and out[-1].kind in ("table", "figure") and not out[-1].caption:
            out[-1].caption = pending
        else:
            out.append(Block("paragraph", pending))
    return out


def _normalize_headings(blocks: list[Block]) -> list[Block]:
    """Em documentos com seções numeradas, títulos sem número depois da primeira
    seção numerada são subtítulos da seção corrente (não a encerram)."""
    heads = [b for b in blocks if b.kind == "heading"]
    if not any(_NUMBERED.match(h.text) for h in heads):
        return blocks
    seen = False
    for h in heads:
        if _NUMBERED.match(h.text) or h.level == 1 and re.match(r"^(chapter|cap)", h.text, re.I):
            seen = True
        else:
            h.level = 9 if seen else 1
    return blocks


_CHAPTER_WORD = re.compile(r"(chapter|cap[ií]tulo|part|parte|book|livro|section|se[cç][aã]o|appendix|"
                           r"ap[êe]ndice|anexo)", re.I)


def _is_page_number(token: str) -> bool:
    """Número de página: até 4 dígitos, ou romano até 89 todo em minúsculas ou todo em maiúsculas.
    "I", "Did", "Vi", "mil" e "ml" não contam."""
    if token.isdigit():
        return len(token) <= 4
    if token == "I" or not token.isalpha() or not (token.islower() or token.isupper()):
        return False
    return re.fullmatch(r"(?:xl|l?x{0,3})(?:ix|iv|v?i{0,3})", token.lower()) is not None


def _without_page_number(text: str) -> str | None:
    """Texto de uma linha de borda sem o número de página do início ou do fim (None se não houver)."""
    first, _, rest = text.partition(" ")
    if rest.strip() and _is_page_number(first):
        return rest.strip()
    head, _, last = text.rpartition(" ")
    if head.strip() and _is_page_number(last):
        return head.strip()
    return None


def _drop_page_furniture(blocks: list[Block], n_pages: int, dropped: list[Block] | None = None) -> list[Block]:
    """Remove cabeçalhos/rodapés repetidos, números de página e linhas de sumário.

    Linha curta na borda da página com número de página só sai se o resto do texto se repete em
    outra página, é aviso de direitos autorais ou não termina como frase. As que saem por essa
    regra são anotadas em `dropped`, para o relatório."""
    def norm(t: str) -> str:
        return re.sub(r"\b" + _ROMAN + r"\b", "#", t.lower()).strip()

    seen: dict[str, set] = defaultdict(set)
    for b in blocks:
        if b.kind == "paragraph" and len(b.text) < 110:
            seen[norm(b.text)].add(b.page)
    repeated = {k for k, pages in seen.items() if len(pages) >= max(3, 0.15 * n_pages)}
    by_page: dict[int | None, list[Block]] = defaultdict(list)
    for b in blocks:
        by_page[b.page].append(b)
    candidates: dict[int, str] = {}                              # id do bloco -> texto sem o número
    rest_pages: dict[str, set] = defaultdict(set)
    for page_blocks in by_page.values():
        for b in (page_blocks[0], page_blocks[-1]):
            t = re.sub(r"\s+", " ", b.text.strip())
            rest = _without_page_number(t) if b.kind == "paragraph" and len(t) < 110 else None
            if rest is not None and _CHAPTER_WORD.fullmatch(rest):
                b.kind, b.level = "heading", 1                   # "CAPÍTULO 16" no alto da página é título
            elif rest is not None:
                candidates[id(b)] = rest
                rest_pages[norm(rest)].add(b.page)
    edge = set()
    for key, rest in candidates.items():
        sentence = rest.rstrip("\"'”’)")[-1:] in ".!?;:…"
        legal = re.search(r"©|copyright|all rights reserved|todos os direitos", rest, re.I)
        if len(rest_pages[norm(rest)]) >= 2 or legal or not sentence:
            edge.add(key)
    out = []
    for b in blocks:
        if b.kind == "paragraph":
            if norm(b.text) in repeated and len(b.text) < 110:
                continue
            if id(b) in edge:
                if dropped is not None:
                    dropped.append(Block("dropped", b.text.strip(), page=b.page))
                continue
            if re.search(r"(\.\s){6,}", b.text):
                continue
            if re.fullmatch(_ROMAN, b.text.strip(), re.I) or b.text.strip().lower() in ("front cover", "back cover"):
                continue
        out.append(b)
    return out


_CHAPTER_NUM = re.compile(r"^\W*(chapter|cap[ií]tulo|part|parte|book|livro|appendix|ap[êe]ndice|anexo)\s+(\d{1,3})\b",
                          re.I)


def _printed_page(page_blocks: list[Block]) -> int | None:
    """Número arábico impresso na última ou na primeira linha curta da página."""
    for b in (page_blocks[-1], page_blocks[0]):
        t = re.sub(r"\s+", " ", re.sub(r"[*_#]", "", b.text)).strip()
        if b.kind != "paragraph" or not t or len(t) >= 110:
            continue
        if t.isdigit():
            if len(t) <= 4:
                return int(t)
            continue
        rest = _without_page_number(t)
        if rest is None or _CHAPTER_WORD.fullmatch(rest):        # "CAPÍTULO 16" não é número de página
            continue
        for token in (t.split(" ")[0], t.split(" ")[-1]):
            if token.isdigit() and len(token) <= 4:
                return int(token)
    return None


def _page_order(numbers: list[int | None]) -> list[int] | None:
    """Ordem de leitura das páginas pelo número impresso, ou None se o arquivo já está em ordem ou
    os números não parecem numeração de página (poucos, repetidos ou muito espalhados)."""
    known = [n for n in numbers if n is not None]
    if len(known) < max(4, 0.6 * len(numbers)) or len(set(known)) < 0.95 * len(known):
        return None
    if max(known) - min(known) + 1 > 1.2 * len(numbers):
        return None
    if all(a < b for a, b in zip(known, known[1:])):
        return None
    used = set(known)
    keys: list[tuple] = []
    for i, n in enumerate(numbers):
        if n is None:                                            # sem número: página antes da seguinte,
            nxt = numbers[i + 1] if i + 1 < len(numbers) else None   # depois da anterior, ou onde está
            prev = numbers[i - 1] if i else None
            if nxt is not None and nxt - 1 not in used:
                n = nxt - 1
            elif prev is not None and prev + 1 not in used:
                n = prev + 1
            if n is not None:
                used.add(n)
        keys.append((n, i) if n is not None else (keys[-1][0], i) if keys else (min(known) - 1, i))
    return sorted(range(len(numbers)), key=lambda i: keys[i])


def _out_of_sequence(blocks: list[Block]) -> str:
    """Títulos numerados ("CAPÍTULO 16", "CAPÍTULO 3"...) que não seguem a ordem: sinal de páginas
    fora de ordem. Devolve a descrição do problema, ou "" se não há."""
    seqs: dict[str, list[int]] = defaultdict(list)
    for b in blocks:
        m = _CHAPTER_NUM.match(b.text) if b.kind == "heading" else None
        if m:
            seqs[_flat(m.group(1))].append(int(m.group(2)))
    for word, nums in seqs.items():
        drops = sum(b < a for a, b in zip(nums, nums[1:]))
        if len(nums) >= 4 and len(set(nums)) == len(nums) and drops >= max(2, 0.2 * (len(nums) - 1)):
            return f"títulos \"{word} N\" fora de sequência ({drops} recuos em {len(nums)} títulos)"
    return ""


def _fix_page_order(blocks: list[Block], notes: list[Block]) -> list[Block]:
    """Páginas fora de ordem. Com número de página impresso, as páginas voltam à ordem de leitura
    (a página do arquivo continua na proveniência). Sem ele, quando os títulos numerados estão fora
    de sequência não dá para saber a ordem: cada página passa a ser lida sozinha, sem herdar o
    título da página anterior do arquivo, que seria de outro capítulo."""
    pages: dict[int, list[Block]] = defaultdict(list)
    for b in blocks:
        if b.page is not None:
            pages[b.page].append(b)
    physical = sorted(pages)
    order = _page_order([_printed_page(pages[p]) for p in physical]) if len(physical) >= 4 else None
    if order:
        moved = sum(i != j for i, j in enumerate(order))
        notes.append(Block("note", f"{moved} de {len(physical)} páginas reordenadas pelo número impresso"))
        return [b for i in order for b in pages[physical[i]]] + [b for b in blocks if b.page is None]
    return blocks


def _isolate_pages(blocks: list[Block], notes: list[Block]) -> list[Block]:
    why = _out_of_sequence(blocks)
    if not why:
        return blocks
    notes.append(Block("note", why + "; sem número de página impresso, cada página é lida sozinha e só leva "
                                     "o título que está nela"))
    out: list[Block] = []
    for i, b in enumerate(blocks):
        if i and b.page != blocks[i - 1].page:
            out.append(Block("pagebreak", page=b.page))
        out.append(b)
    return out


_PDF_SECONDS_PER_PAGE = 0.6                                      # só para estimar o avanço da leitura


def parse_pdf(path: Path, figures: bool = False, on_page: Callable[[int, int], None] | None = None) -> list[Block]:
    """figures=True recorta cada figura (imagem ou desenho vetorial) para a etapa de visão.

    on_page(paginas_estimadas, total) é chamada a cada 2 s enquanto o PDF é lido. O leitor não avisa em
    que página está, e ler em lotes de páginas muda os níveis de título e demora mais; por isso o avanço é
    uma estimativa pelo tempo decorrido, que para em 95% até a leitura terminar."""
    blocks: list[Block] = []
    try:
        import pymupdf4llm
        stop = None
        if on_page:
            import threading
            import time
            import pymupdf
            with pymupdf.open(str(path)) as counted:
                total = counted.page_count
            stop, t0 = threading.Event(), time.time()

            def tick() -> None:
                while not stop.wait(2.0):
                    on_page(int(min(0.95 * total, (time.time() - t0) / _PDF_SECONDS_PER_PAGE)), total)

            on_page(0, total)
            threading.Thread(target=tick, daemon=True).start()
        try:
            pages = pymupdf4llm.to_markdown(str(path), page_chunks=True, show_progress=False)
        finally:
            if stop:
                stop.set()
        if on_page:
            on_page(total, total)
        pdf = None
        if figures:
            import pymupdf
            pdf = pymupdf.open(str(path))
        for n, page in enumerate(pages, 1):
            text = page["text"]
            boxes = []
            if pdf is not None:
                boxes = sorted((b for b in page.get("page_boxes") or [] if b.get("class") == "picture"),
                               key=lambda b: b["pos"][0])
                for b in reversed(boxes):                        # figura sem texto de OCR também vira bloco
                    start, end = b["pos"]
                    if not _PICTURE.search(text[start:end]):
                        text = (text[:start] + "\n\n<!-- Start of picture text --><!-- End of picture text -->\n\n"
                                + text[end:])
            page_blocks = markdown_to_blocks(text, page=n)
            pics = [b for b in page_blocks if b.origin == "picture"]
            if boxes and len(pics) == len(boxes):
                for blk, box in zip(pics, boxes):
                    blk.image = pdf[n - 1].get_pixmap(clip=pymupdf.Rect(box["bbox"]), dpi=150).tobytes("png")
            blocks += page_blocks
        n_pages = len(pages)
    except ImportError:
        import pdfplumber
        with pdfplumber.open(path) as pdf:
            n_pages = len(pdf.pages)
            for n, page in enumerate(pdf.pages, 1):
                for para in re.split(r"\n\s*\n", page.extract_text() or ""):
                    if para.strip():
                        blocks.append(Block("paragraph", _clean_inline(para.replace("\n", " ")), page=n))
                for table in page.extract_tables():
                    rows = [[_clean_inline(c or "") for c in row] for row in table]
                    if len(rows) >= 2:
                        blocks.append(Block("table", rows=rows, page=n))
    dropped: list[Block] = []
    notes: list[Block] = []
    blocks = _fix_page_order(blocks, notes)
    kept = _normalize_headings(_drop_page_furniture(blocks, n_pages, dropped))
    if not notes:
        kept = _isolate_pages(kept, notes)
    return _attach_captions(kept) + dropped + notes              # só para o relatório; não viram chunk


_IMAGE_TYPES = ("image/png", "image/jpeg", "image/gif", "image/webp", "image/bmp", "image/tiff")


def parse_docx(path: Path, figures: bool = False) -> list[Block]:
    import docx
    from docx.table import Table
    from docx.text.paragraph import Paragraph
    doc = docx.Document(str(path))
    blocks: list[Block] = []
    for child in doc.element.body.iterchildren():
        tag = child.tag.rsplit("}", 1)[-1]
        if tag == "p":
            p = Paragraph(child, doc)
            if figures:                                          # imagens embutidas no parágrafo
                for blip in child.iter("{http://schemas.openxmlformats.org/drawingml/2006/main}blip"):
                    rid = blip.get("{http://schemas.openxmlformats.org/officeDocument/2006/relationships}embed")
                    part = doc.part.related_parts.get(rid)
                    if part is not None and part.content_type in _IMAGE_TYPES:
                        blocks.append(Block("figure", "", image=part.blob, origin="picture"))
            text = _clean_inline(p.text)
            if not text:
                continue
            style = (p.style.name if p.style is not None else "") or ""
            m = re.match(r"(heading|t[íi]tulo)\s*(\d+)", style, re.I)
            if m or style.lower() in ("title", "título"):
                blocks.append(Block("heading", text, level=int(m.group(2)) if m else 1))
            elif _CAPTION.match(text) and len(text) < 250:
                blocks.append(Block("caption", text))
            else:
                terms = [r.text.strip() for r in p.runs if r.bold and 2 < len(r.text.strip()) < 60]
                blocks.append(Block("paragraph", text, terms=terms))
        elif tag == "tbl":
            t = Table(child, doc)
            rows = [[_clean_inline(c.text) for c in row.cells] for row in t.rows]
            if len(rows) >= 2:
                blocks.append(Block("table", rows=rows))
    return _attach_captions(blocks)


def _split_regions(grid: list[list[str]]) -> list[tuple[int, list[list[str]]]]:
    """Separa uma planilha em tabelas usando linhas totalmente vazias como fronteira."""
    regions, cur, start = [], [], 0
    for r, row in enumerate(grid):
        if any(c for c in row):
            if not cur:
                start = r
            cur.append(row)
        elif cur:
            regions.append((start, cur))
            cur = []
    if cur:
        regions.append((start, cur))
    return regions


def parse_xlsx(path: Path, figures: bool = False) -> list[Block]:
    import openpyxl
    from openpyxl.utils import get_column_letter
    wb = openpyxl.load_workbook(str(path), data_only=True, read_only=True)
    blocks: list[Block] = []
    pictures: dict[str, list[bytes]] = {}
    if figures:                                                  # imagens coladas nas planilhas
        try:
            full = openpyxl.load_workbook(str(path))
            pictures = {w.title: [img._data() for img in getattr(w, "_images", [])] for w in full.worksheets}
        except Exception:
            pictures = {}
    for ws in wb.worksheets:
        grid = [["" if v is None else str(v).strip() for v in row]
                for row in ws.iter_rows(values_only=True)]
        blocks.append(Block("heading", ws.title, level=1))
        for i, blob in enumerate(pictures.get(ws.title, []), 1):
            blocks.append(Block("figure", "", image=blob, origin="picture", caption=f"Imagem {i} de {ws.title}"))
        for start, region in _split_regions(grid):
            cols = [j for j in range(max(len(r) for r in region)) if any(j < len(r) and r[j] for r in region)]
            if not cols:
                continue
            rows = [[r[j] if j < len(r) else "" for j in cols] for r in region]
            loc = (f"{ws.title}!{get_column_letter(cols[0] + 1)}{start + 1}:"
                   f"{get_column_letter(cols[-1] + 1)}{start + len(rows)}")
            if len(rows) == 1 or len(cols) == 1:
                blocks.append(Block("paragraph", " ".join(c for r in rows for c in r if c), locator=loc))
            else:
                blocks.append(Block("table", rows=rows, locator=loc, caption=f"{ws.title} ({loc})"))
    return blocks


def parse_csv(path: Path) -> list[Block]:
    raw = path.read_text(encoding="utf-8-sig", errors="replace")
    try:
        dialect = csv.Sniffer().sniff(raw[:4096], delimiters=",;\t|")
    except csv.Error:
        dialect = csv.excel
    rows = [[c.strip() for c in row] for row in csv.reader(raw.splitlines(), dialect) if any(row)]
    return [Block("table", rows=rows, caption=path.stem, locator=path.name)] if len(rows) >= 2 else []


def parse_text(path: Path) -> list[Block]:
    blocks = markdown_to_blocks(path.read_text(encoding="utf-8", errors="replace"))
    return _attach_captions(_normalize_headings(blocks))


def _ocr(image: bytes, lang: str = "eng") -> str:
    """Texto visível na imagem (Tesseract). Devolve "" se o OCR não estiver instalado."""
    try:
        import io

        import pytesseract
        from PIL import Image
        img = Image.open(io.BytesIO(image))
        try:
            return pytesseract.image_to_string(img, lang=lang).strip()
        except pytesseract.TesseractError:
            return pytesseract.image_to_string(img).strip()
    except Exception:
        return ""


def parse_image(path: Path, ocr_lang: str = "eng",
                describe: Callable[[Path], str] | None = None, figures: bool = False) -> list[Block]:
    """OCR (Tesseract). Com figures=True a imagem segue para a etapa de visão."""
    blocks: list[Block] = []
    if describe:
        blocks += markdown_to_blocks(describe(path))
    if figures:
        data = path.read_bytes()
        return blocks + [Block("figure", _ocr(data, ocr_lang), caption=path.name, image=data, origin="picture")]
    try:
        import pytesseract
        from PIL import Image
        text = pytesseract.image_to_string(Image.open(path), lang=ocr_lang).strip()
        if text:
            blocks.append(Block("figure", text, caption=path.name))
    except ImportError:
        pass
    return blocks


# --------------------------------------------------------------------------- #
# 2b. Etapa de visão: cada figura vira texto estruturado (descrição, dados, ligações)
# --------------------------------------------------------------------------- #
VISION_PROMPT = """Você lê uma figura de um documento e devolve o conteúdo em Markdown, sem inventar nada.

1. Primeira linha: "Tipo: <gráfico de barras | gráfico de linha | pizza | fluxograma | organograma |
   diagrama | tabela | foto | captura de tela | outro>".
2. "Descrição:" duas ou três frases factuais sobre o que a figura mostra, com os nomes como aparecem.
3. Gráfico ou tabela: uma tabela Markdown com os dados. Primeira coluna = categoria; uma coluna por
   série, com a unidade no cabeçalho. Use o valor escrito na figura; se tiver de estimar pelo eixo,
   prefixe com "~".
4. Diagrama, fluxograma ou organograma: seção "Ligações:" com uma linha por seta ou conector, no
   formato "- Origem -> Destino: rótulo" (sem rótulo se não houver). Em organograma use
   "- Subordinado -> Superior: responde a".
5. Transcreva os textos exatamente como estão. Se algo estiver ilegível, escreva "ilegível".

Contexto: {context}
"""
_ARROW = re.compile(r"^\s*[-*•]?\s*(.+?)\s*(?:->|→|=>)\s*(.+?)\s*(?::\s*(.*))?$")


def _chat_completion(base_url: str, api_key: str, payload: dict, timeout: float, retries: int = 4) -> str:
    """POST em /chat/completions. Repete com espera crescente em limite de taxa (429), erro do
    servidor (5xx), tempo esgotado e queda de conexão; os demais erros sobem na hora."""
    import time
    import urllib.error
    import urllib.request

    body = json.dumps(payload).encode()
    for attempt in range(retries + 1):
        req = urllib.request.Request(base_url.rstrip("/") + "/chat/completions", data=body,
                                     headers={"Authorization": f"Bearer {api_key}",
                                              "Content-Type": "application/json"})
        wait = 2.0 ** attempt
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read())["choices"][0]["message"]["content"]
        except urllib.error.HTTPError as exc:
            if attempt == retries or not (exc.code in (408, 409, 429) or exc.code >= 500):
                raise
            after = (exc.headers.get("Retry-After") or "") if exc.headers else ""
            if after.strip().isdigit():
                wait = float(after)
        except (urllib.error.URLError, TimeoutError, ConnectionError):
            if attempt == retries:
                raise
        time.sleep(min(60.0, wait))
    raise RuntimeError("sem resposta do endpoint")               # inalcançável; satisfaz o tipo


def openai_compatible_vision(base_url: str, api_key: str, model: str):
    """Devolve vision(imagem_png, contexto) -> Markdown para um endpoint /chat/completions multimodal."""

    def call(image: bytes, context: str) -> str:
        url = "data:image/png;base64," + base64.b64encode(image).decode()
        return _chat_completion(base_url, api_key, {"model": model, "temperature": 0, "messages": [
            {"role": "user", "content": [
                {"type": "text", "text": VISION_PROMPT.format(context=context)},
                {"type": "image_url", "image_url": {"url": url}}]}]}, timeout=180)
    return call


def _plain(text: str) -> str:
    text = unicodedata.normalize("NFD", text.casefold())
    return re.sub(r"\s+", " ", "".join(ch for ch in text if unicodedata.category(ch) != "Mn")).strip()


def confirmed_by_ocr(label: str, ocr: str) -> bool:
    """O rótulo lido pelo modelo de visão também aparece no OCR da mesma imagem?"""
    a, b = _plain(label), _plain(ocr)
    return bool(a) and bool(b) and (a in b or (len(a) >= 5 and _partial(a, b) >= 85))


def _image_size(image: bytes) -> tuple[int, int]:
    if image[:8] == b"\x89PNG\r\n\x1a\n":                      # largura e altura no cabeçalho do PNG
        return int.from_bytes(image[16:20], "big"), int.from_bytes(image[20:24], "big")
    try:
        import io

        from PIL import Image
        return Image.open(io.BytesIO(image)).size
    except Exception:
        return 0, 0


def apply_vision(doc: str, blocks: list[Block], vision: Callable[[bytes, str], str], ocr_lang: str = "eng",
                 stats: dict | None = None, min_side: int = 64) -> list[Block]:
    """Troca cada figura com pixels por: um bloco de figura com a descrição do modelo e um bloco de
    tabela por tabela de dados devolvida. O OCR da mesma imagem fica guardado para conferência."""
    stats = stats if stats is not None else {}
    out: list[Block] = []
    n = 0
    for b in blocks:
        if b.image is None:
            out.append(b)
            continue
        w, h = _image_size(b.image)
        if 0 < min(w, h) < min_side:                             # ícones e logotipos não vão ao modelo
            stats["ignoradas_por_tamanho"] = stats.get("ignoradas_por_tamanho", 0) + 1
            out.append(b)
            continue
        n += 1
        ocr = b.text if b.kind == "figure" and b.text.strip() else _ocr(b.image, ocr_lang)
        context = (f"{doc} · " + (f"página {b.page} · " if b.page else "") + f"figura {n}"
                   + (f" · legenda: {b.caption}" if b.caption else ""))
        try:
            md = (vision(b.image, context) or "").strip()
        except Exception as exc:                                  # falha de visão não derruba a compilação
            md = ""
            stats.setdefault("falhas", []).append(f"{context}: {exc}")
        if not md:
            out.append(b)                                        # sem descrição: fica o OCR, como antes
            continue
        caption = b.caption or f"Figura {n} de {doc}"
        tables = [t for t in markdown_to_blocks(md, b.page) if t.kind == "table"]
        prose = "\n".join(ln for ln in md.splitlines() if not ln.lstrip().startswith("|"))
        prose = re.sub(r"\n{3,}", "\n\n", re.sub(r"\*\*|__", "", prose)).strip()
        out.append(Block("figure", prose, page=b.page, caption=caption, origin="vision", ocr=ocr))
        for t in tables:
            out.append(Block("table", rows=t.rows, page=b.page, caption=caption, origin="vision", ocr=ocr,
                             locator=f"figura {n}"))
        numbers = {x for x in re.findall(r"\d[\d.,]*", md) if len(re.sub(r"\D", "", x)) >= 2}
        ocr_digits = re.sub(r"[.,]", "", ocr)
        labels = {x.strip() for ln in md.splitlines() if (m := _ARROW.match(ln)) and "|" not in ln
                  for x in m.group(1, 2)} | {t.rows[i][0] for t in tables for i in range(1, len(t.rows))}
        stats.setdefault("figuras", []).append({
            "documento": doc, "pagina": b.page, "figura": caption,
            "tabelas": len(tables), "ligacoes": sum(bool(_ARROW.match(ln)) and "|" not in ln for ln in md.splitlines()),
            "numeros_confirmados_por_ocr": f"{sum(re.sub(r'[.,]', '', x) in ocr_digits for x in numbers)}/{len(numbers)}",
            "rotulos_confirmados_por_ocr": f"{sum(confirmed_by_ocr(x, ocr) for x in labels)}/{len(labels)}",
            "valores_estimados": md.count("~"),
        })
    return out


def extract_arrows(chunk: Chunk, schema: Schema) -> tuple[list[RawEntity], list[RawRelation]]:
    """Linhas "- Origem -> Destino: rótulo" da descrição de um diagrama viram relações."""
    ents: list[RawEntity] = []
    rels: list[RawRelation] = []
    for line in chunk.text.splitlines():
        m = _ARROW.match(line)
        if not m or "|" in line:
            continue
        src, tgt, label = (x.strip() if x else "" for x in m.groups())
        if not src or not tgt or len(src) > 120 or len(tgt) > 120:
            continue
        ev = line.strip(" -*•")
        for name in (src, tgt):
            ents.append(RawEntity(name, schema.hinted(name) or "Elemento", "", ev, chunk, "vision"))
        rels.append(RawRelation(src, tgt, _slug(label) if label else "liga_a", ev, ev, chunk, "vision",
                                confidence=0.8))
    return ents, rels


PARSERS: dict[str, Callable[[Path], list[Block]]] = {
    ".pdf": parse_pdf, ".docx": parse_docx, ".xlsx": parse_xlsx, ".xlsm": parse_xlsx,
    ".csv": parse_csv, ".tsv": parse_csv, ".txt": parse_text, ".md": parse_text,
    ".png": parse_image, ".jpg": parse_image, ".jpeg": parse_image, ".tif": parse_image,
    ".tiff": parse_image, ".bmp": parse_image, ".webp": parse_image,
}


# --------------------------------------------------------------------------- #
# 3. Chunking por estrutura
# --------------------------------------------------------------------------- #
def _table_markdown(rows: list[list[str]]) -> str:
    width = max(len(r) for r in rows)
    rows = [r + [""] * (width - len(r)) for r in rows]
    out = ["| " + " | ".join(rows[0]) + " |", "|" + "---|" * width]
    out += ["| " + " | ".join(r) + " |" for r in rows[1:]]
    return "\n".join(out)


def _split_table(rows: list[list[str]], caption: str, max_chars: int) -> list[tuple[int, list[list[str]]]]:
    """Divide uma tabela longa em partes que cabem em `max_chars`, repetindo o cabeçalho.
    Devolve (linhas de dados antes da parte, linhas da parte com o cabeçalho)."""
    header, body = rows[0], rows[1:]
    width = max(len(r) for r in rows)
    fixed = len(caption) + 1 + len(" | ".join(header)) + 3 * (width - len(header)) + 5 + 4 * width + 2
    parts: list[tuple[int, list[list[str]]]] = []
    start, cur, size = 0, [], fixed
    for i, row in enumerate(body):
        cost = len(" | ".join(row)) + 3 * max(0, width - len(row)) + 5
        if cur and size + cost > max_chars:
            parts.append((start, [header] + cur))
            start, cur, size = i, [], fixed
        cur.append(row)
        size += cost
    if cur:
        parts.append((start, [header] + cur))
    return parts


def build_chunks(doc: str, blocks: list[Block], max_chars: int = 1400,
                 max_table_chars: int = 6000) -> list[Chunk]:
    """Nunca mistura seções; cada tabela/figura é um chunk próprio com sua legenda. Tabela maior
    que `max_table_chars` vira várias partes, cada uma com o cabeçalho e a legenda."""
    chunks: list[Chunk] = []
    stack: list[tuple[int, str]] = []
    buf: list[Block] = []
    n_tables = 0

    def path() -> list[str]:
        return [t for _, t in stack]

    def add(kind: str, text: str, pages: list[int], **kw) -> None:
        cid = "chunk-" + hashlib.sha1(f"{doc}|{len(chunks)}|{text}".encode()).hexdigest()[:12]
        chunks.append(Chunk(cid, doc, kind, text, path(), sorted(set(pages)), len(chunks), **kw))

    def flush() -> None:
        if buf:
            add("text", "\n\n".join(b.text for b in buf), [b.page for b in buf if b.page],
                terms=[t for b in buf for t in b.terms])
            buf.clear()

    for b in blocks:
        if b.kind == "heading":
            flush()
            while stack and stack[-1][0] >= b.level:
                stack.pop()
            num = _NUMBERED.match(b.text)
            while num and stack and (top := _NUMBERED.match(stack[-1][1])) \
                    and not num.group(1).startswith(top.group(1) + "."):
                stack.pop()                                      # "2.1.6" não é filha de "1.2"
            stack.append((b.level, b.text))
        elif b.kind == "table":
            flush()
            text = (b.caption + "\n" if b.caption else "") + _table_markdown(b.rows)
            common = dict(caption=b.caption, locator=b.locator,
                          source="vision" if b.origin == "vision" else "", ocr=b.ocr)
            rows = [r for r in b.rows if any(c.strip() for c in r)]
            n_tables += 1
            if len(text) <= max_table_chars or len(rows) < 3:
                add("table", text, [b.page] if b.page else [], rows=b.rows, **common)
            else:                                                # o tipo da tabela é decidido nela inteira
                if not (b.caption or b.locator or b.page):       # as partes precisam do mesmo nome
                    common["locator"] = f"tabela {n_tables}"
                width = len(rows[0])
                layout = list(TableExtractor.layout(rows[0], [r + [""] * (width - len(r)) for r in rows[1:]]))
                for offset, part in _split_table(rows, b.caption, max_table_chars):
                    add("table", (b.caption + "\n" if b.caption else "") + _table_markdown(part),
                        [b.page] if b.page else [], rows=part, row_offset=offset, layout=layout, **common)
        elif b.kind in ("unreadable", "dropped", "note"):
            continue
        elif b.kind == "pagebreak":                              # páginas fora de ordem: nada passa adiante
            flush()
            stack.clear()
        elif b.kind == "figure":
            flush()
            text = (b.caption + "\n" if b.caption else "") + b.text
            add("figure", text, [b.page] if b.page else [], caption=b.caption,
                source="vision" if b.origin == "vision" else "", ocr=b.ocr)
        else:
            if buf and sum(len(x.text) for x in buf) + len(b.text) > max_chars:
                flush()
            buf.append(b)
    flush()
    return chunks


# --------------------------------------------------------------------------- #
# 4. Extração
# --------------------------------------------------------------------------- #
class Extractor(Protocol):
    def prepare(self, chunks: list[Chunk], schema: Schema) -> None: ...
    def extract(self, chunk: Chunk, schema: Schema) -> tuple[list[RawEntity], list[RawRelation]]: ...


_REF = re.compile(r"^(Table|Figure|Tabela|Figura|Quadro)\s+\d+(?:[-.]\d+)*", re.I)
_MARKS = {"x", "✓", "✔", "sim", "yes", "y", "s", "true", "1", "●", "•"}
_EMPTY = {"", "-", "—", "n/a", "na", "não", "no", "false", "0"}


def _is_number(s: str) -> bool:
    return bool(re.fullmatch(r"[-+(]?[\d.,\s]+[%)]?", s.strip() or "x"))


TEMPLATES = {
    "pt": {
        "table": "Tabela em {ctx} com colunas: {cols}.",
        "unnamed": "Tabela em {where}",
        "column": "Coluna da tabela '{table}'.",
        "matrix_row": "{kind} da tabela '{table}'. Marcado para: {cols}.",
        "none": "nenhuma coluna",
        "marked": "Na tabela '{table}', '{row}' está marcado para '{col}'.",
        "record": "{kind} em '{table}'. {attrs}",
        "cell": "Em '{table}', {col} de '{row}' é '{value}'.",
        "listed": "'{row}' é uma linha da tabela '{table}'.",
        "figure": "Figura em {ctx}.",
        "shows": "A figura '{fig}' contém o rótulo '{name}'.",
        "about": "A legenda '{cap}' cita '{name}'.",
        "aka": "Também citado como: {names}.",
    },
    "en": {
        "table": "Table in {ctx} with columns: {cols}.",
        "unnamed": "Table in {where}",
        "column": "Column of table '{table}'.",
        "matrix_row": "{kind} in table '{table}'. Marked for: {cols}.",
        "none": "no column",
        "marked": "In table '{table}', '{row}' is marked for '{col}'.",
        "record": "{kind} in '{table}'. {attrs}",
        "cell": "In '{table}', {col} of '{row}' is '{value}'.",
        "listed": "'{row}' is a row of table '{table}'.",
        "figure": "Figure in {ctx}.",
        "shows": "Figure '{fig}' contains the label '{name}'.",
        "about": "The caption '{cap}' mentions '{name}'.",
        "aka": "Also referred to as: {names}.",
    },
}


class TableExtractor:
    """Tabelas viram fatos sem passar por LLM: cada célula tem coordenada de origem.

    - Tabela matriz (células X/✓): relação linha -> coluna para cada marca.
    - Tabela de registros: cada linha vira uma entidade com atributos tipados.
    """

    def __init__(self, lang: str = "pt"):
        self.t = TEMPLATES[lang]

    def prepare(self, chunks, schema) -> None:
        pass

    def extract(self, chunk: Chunk, schema: Schema):
        t = self.t
        rows = [r for r in (chunk.rows or []) if any(c.strip() for c in r)]
        if len(rows) < 2:
            return [], []
        header, body = rows[0], rows[1:]
        width = len(header)
        body = [r + [""] * (width - len(r)) for r in body]
        table_name = chunk.caption or t["unnamed"].format(where=" › ".join(
            chunk.heading_path[-1:] + [chunk.locator or (f"p.{chunk.pages[0]}" if chunk.pages else chunk.id)]))
        ents: list[RawEntity] = []
        rels: list[RawRelation] = []
        where = chunk.locator or (f"p.{chunk.pages[0]}" if chunk.pages else chunk.doc)

        key, is_matrix = chunk.layout or self.layout(header, body)
        value_cols = [j for j in range(width) if j != key and header[j].strip()]

        ents.append(RawEntity(table_name, "Table",
                              t["table"].format(ctx=chunk.context, cols=", ".join(h for h in header if h)),
                              f"{where} (cabeçalho)", chunk, "table"))
        ref = _REF.match(table_name)
        if ref and ref.group(0) != table_name:                   # "Table 2-2" aponta para a tabela
            ents.append(RawEntity(ref.group(0), "Table", "", f"{where} (legenda)", chunk, "table",
                                  alias_of=table_name))
        if is_matrix:
            for j in value_cols:
                ents.append(RawEntity(header[j], schema.hinted(header[j]) or "Term",
                                      t["column"].format(table=table_name), f"{where} col {j + 1}",
                                      chunk, "table"))
        for i, row in enumerate(body, start=2 + chunk.row_offset):
            name = row[key].strip()
            if not name or _is_number(name) or len(name) > 160:
                continue
            ev = f"{where} row {i}"
            if is_matrix:
                allowed = [header[j] for j in value_cols if row[j].strip().lower() in _MARKS]
                desc = t["matrix_row"].format(kind=header[key] or "Item", table=table_name,
                                              cols=", ".join(allowed) or t["none"])
                ents.append(RawEntity(name, schema.hinted(name) or _type_from_header(header[key]),
                                      desc, ev, chunk, "table"))
                for col in allowed:
                    rels.append(RawRelation(name, col, "marked_for",
                                            t["marked"].format(table=table_name, row=name, col=col),
                                            f"{ev}, col '{col}'", chunk, "table"))
            else:
                attrs = "; ".join(f"{header[j]}: {row[j]}" for j in value_cols if row[j].strip())
                ents.append(RawEntity(name, schema.hinted(name) or _type_from_header(header[key]),
                                      t["record"].format(kind=header[key] or "Record", table=table_name,
                                                         attrs=attrs), ev, chunk, "table",
                                      attributes=[(header[j], row[j].strip(), f"{ev}, col '{header[j]}'")
                                                  for j in value_cols if row[j].strip() and len(row[j]) <= 80]))
                for j in value_cols:
                    cell = row[j].strip()
                    if cell and not _is_number(cell) and len(cell) <= 60:
                        rels.append(RawRelation(name, cell, _slug(header[j]),
                                                t["cell"].format(table=table_name, col=header[j],
                                                                 row=name, value=cell),
                                                f"{ev}, col '{header[j]}'", chunk, "table",
                                                soft_target=True))
            rels.append(RawRelation(name, table_name, "listed_in",
                                    t["listed"].format(row=name, table=table_name), ev, chunk, "table"))
        return ents, rels

    @staticmethod
    def layout(header: list[str], body: list[list[str]]) -> tuple[int, bool]:
        """(coluna-chave, é tabela matriz de marcas X/✓)."""
        key = TableExtractor._key_column(header, body)
        value_cols = [j for j in range(len(header)) if j != key and header[j].strip()]
        marks = [row[j].strip().lower() for row in body for j in value_cols]
        return key, (bool(marks) and all(m in _MARKS | _EMPTY for m in marks)
                     and any(m in _MARKS for m in marks))

    @staticmethod
    def _key_column(header: list[str], body: list[list[str]]) -> int:
        best, best_score = 0, -1.0
        for j in range(len(header)):
            col = [r[j].strip() for r in body if r[j].strip()]
            if not col or sum(_is_number(c) for c in col) > len(col) / 2:
                continue
            score = len(set(col)) / len(body) - 0.05 * j     # único e à esquerda
            if score > best_score:
                best, best_score = j, score
        return best


def _slug(text: str) -> str:
    return re.sub(r"[^\w]+", "_", text.strip().lower()).strip("_") or "has_value"


def _type_from_header(header: str) -> str:
    header = re.sub(r"\b(name|nome|id|code|código)\b", "", header, flags=re.I).strip(" _-")
    return header.title().replace(" ", "") if header else "Record"


_JSON_PROMPT = """Você extrai um grafo de conhecimento de um trecho de documento.

Tipos de entidade permitidos: {entity_types}
{relation_rule}
Regras:
- Use somente o que está escrito no trecho. Não complete com conhecimento externo.
- "name" deve aparecer literalmente no trecho (forma canônica, sem artigos).
- Toda relação precisa de "evidence": uma citação literal e curta do trecho que a sustenta.
- Resolva pronomes para o nome da entidade. Prefira poucas relações certas a muitas duvidosas.
- Pessoa, lugar ou coisa específica citada por descrição genérica (parentesco, cargo, tratamento,
  condição: "o pai", "o senhor", "a moça", "a escrava", "o gerente"): use como "name" o nome próprio
  dela, se ele aparece no trecho. Se o trecho não diz o nome, NÃO crie a entidade nem relações com ela.
- "aliases" (opcional): outros NOMES da MESMA entidade no trecho, copiados literalmente: nome completo,
  sigla, apelido próprio, nome falso ou pseudônimo. Nunca descrições genéricas que servem para outras
  entidades ("senhor", "pai", "moça", "empresa").
- "attributes" (opcional): fatos pontuais da entidade (prazos, limites, valores, datas), com "value"
  copiado literalmente do trecho. {attribute_rule}
- Responda apenas com JSON no formato:
{{"entities":[{{"name":"","type":"","description":"","evidence":"","aliases":[],
               "attributes":[{{"name":"","value":"","evidence":""}}]}}],
  "relations":[{{"source":"","target":"","predicate":"","description":"","evidence":"","confidence":0.0}}]}}

Contexto (documento › seções): {context}
Trecho:
\"\"\"{text}\"\"\"
"""


def _parse_json(text: str) -> dict:
    if not isinstance(text, str) or not text.strip():            # modelo devolveu conteúdo vazio ou nulo
        raise ValueError("resposta vazia")
    text = re.sub(r"^```(?:json)?|```$", "", text.strip(), flags=re.M).strip()
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end < 0:
        raise ValueError("sem JSON na resposta")
    return json.loads(text[start:end + 1])


def _as_list(value) -> list:
    """Campo que deveria ser lista: uma string solta vira lista de um item (nunca letra por letra)."""
    if isinstance(value, str):
        return [value] if value.strip() else []
    return list(value) if isinstance(value, (list, tuple)) else []


def _confidence(value, default: float = 0.7) -> float:
    """Confiança entre 0 e 1; valor ausente ou não numérico ("alta") vira o padrão."""
    try:
        return min(1.0, max(0.0, float(value))) if value else default
    except (TypeError, ValueError):
        return default


class LLMExtractor:
    """Extrator com LLM. `llm` é qualquer função prompt -> texto (OpenAI, Claude, Ollama...).

    Falha em um chunk (rede, limite de taxa, resposta sem JSON) não derruba a compilação: o chunk
    fica sem extração e entra em `failures`/`errors`. Se a chamada ao LLM falhar em
    `max_consecutive_errors` chunks seguidos (chave inválida, serviço fora), a compilação para.
    """

    def __init__(self, llm: Callable[[str], str], retries: int = 1, max_consecutive_errors: int = 5,
                 workers: int = 1):
        self.llm, self.retries = llm, retries
        self.max_consecutive_errors = max_consecutive_errors
        self.workers = workers                                   # chamadas simultâneas ao LLM
        self.failures = 0
        self.errors: list[str] = []
        self._streak = 0
        self._ready: dict[str, tuple] = {}                       # chunk -> resposta já pedida em paralelo

    def prepare(self, chunks, schema) -> None:
        """Com workers > 1, pede as respostas de todos os chunks de texto de uma vez, em paralelo."""
        todo = [c for c in chunks if c.kind != "table"]
        if self.workers <= 1 or len(todo) < 2:
            return
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=self.workers) as pool:
            answers = list(pool.map(lambda c: self._ask(self._prompt(c, schema)), todo))
        self._ready = {c.id: a for c, a in zip(todo, answers)}

    @staticmethod
    def _prompt(chunk: Chunk, schema: Schema) -> str:
        rule = (f"Predicados permitidos: {', '.join(schema.relation_types)}"
                if schema.relation_types else "Predicados: verbos curtos em snake_case.")
        attr_rule = (f"Nomes de atributo permitidos: {', '.join(schema.attribute_types)}."
                     if schema.attribute_types else "Use nomes de atributo curtos em snake_case.")
        return _JSON_PROMPT.format(entity_types=", ".join(schema.entity_types), relation_rule=rule,
                                   attribute_rule=attr_rule, context=chunk.context, text=chunk.text)

    def _ask(self, prompt: str) -> tuple:
        """(dados | None, erro, a chamada falhou?) depois das tentativas."""
        data, error, call_failed = None, "", False
        for _ in range(self.retries + 1):
            call_failed = False
            try:
                answer = self.llm(prompt)
            except Exception as exc:                             # rede, limite de taxa, tempo esgotado
                call_failed, error = True, f"{type(exc).__name__}: {exc}"
                continue
            try:
                data = _parse_json(answer)
                if not isinstance(data, dict):
                    raise ValueError("JSON não é um objeto")
                break
            except (ValueError, TypeError) as exc:
                data, error = None, f"resposta inválida: {exc}"
        return data, error, call_failed

    def extract(self, chunk: Chunk, schema: Schema):
        data, error, call_failed = self._ready.pop(chunk.id, None) or self._ask(self._prompt(chunk, schema))
        if data is None:
            self.failures += 1
            self.errors.append(f"{chunk.id} ({chunk.context}): {error}"[:300])
            self._streak = self._streak + 1 if call_failed else 0
            if self._streak >= self.max_consecutive_errors:
                raise RuntimeError(f"O LLM falhou em {self._streak} chunks seguidos; último erro: {error}")
            return [], []
        self._streak = 0
        ents = [RawEntity(str(e.get("name") or "").strip(), schema.hinted(str(e.get("name") or ""))
                          or str(e.get("type") or "Concept"), str(e.get("description") or ""),
                          str(e.get("evidence") or ""), chunk, "llm",
                          aliases=[str(a).strip() for a in _as_list(e.get("aliases"))
                                   if isinstance(a, (str, int, float)) and str(a).strip()],
                          attributes=[(_slug(str(a.get("name") or "")), str(a.get("value") or "").strip(),
                                       str(a.get("evidence") or "").strip())
                                      for a in _as_list(e.get("attributes")) if isinstance(a, dict)])
                for e in _as_list(data.get("entities")) if isinstance(e, dict)]
        rels = [RawRelation(str(r.get("source") or "").strip(), str(r.get("target") or "").strip(),
                            _slug(str(r.get("predicate") or "")), str(r.get("description") or ""),
                            str(r.get("evidence") or ""), chunk, "llm",
                            confidence=_confidence(r.get("confidence")))
                for r in _as_list(data.get("relations")) if isinstance(r, dict)]
        return ents, rels


def induce_schema(llm: Callable[[str], str], chunks: list[Chunk], sample: int = 12) -> Schema:
    """Pede ao LLM um schema do domínio a partir de uma amostra do corpus."""
    step = max(1, len(chunks) // sample)
    excerpt = "\n---\n".join(c.content[:600] for c in chunks[::step][:sample])
    prompt = ("A partir dos trechos abaixo, proponha o schema de um grafo de conhecimento para este "
              "domínio. Responda só com JSON: {\"entity_types\": [8 a 15 tipos em PascalCase], "
              "\"relation_types\": [10 a 25 predicados em snake_case]}.\n\n" + excerpt)
    data = _parse_json(llm(prompt))
    return Schema(entity_types=list(data["entity_types"]) + ["Table", "Record"],
                  relation_types=list(data.get("relation_types", [])))


_NER_TYPES = {"PERSON": "Person", "ORG": "Organization", "GPE": "Location", "LOC": "Location",
              "FAC": "Location", "PRODUCT": "Product", "EVENT": "Event", "LAW": "Law",
              "WORK_OF_ART": "Product", "NORP": "Organization"}
_IDENT = re.compile(r"(?<![\w*])(\*[A-Z]{3,}|[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+|[A-Z][A-Z0-9]{2,})(?![\w])")
_ACRONYM_DEF = re.compile(r"((?:[A-Z][\w\-]*\s+(?:(?:and|of|for|de|e|da|do)\s+)?){1,6}[A-Z][\w\-]*)\s*\(\s*([A-Z][A-Z0-9]{1,9})\s*\)")
_REF_ANY = re.compile(r"\b(Table|Figure|Tabela|Figura|Quadro)\s+\d+(?:[-.]\d+)*")
_STRUCTURAL = {"contents", "tables", "table", "figures", "figure", "preface", "notices", "authors", "index",
               "introduction", "summary", "example", "examples", "chapter", "definition", "overview",
               "abstract", "references", "conclusion", "appendix", "trademarks", "sumário", "índice",
               "prefácio", "introdução", "tabela", "figura", "exemplo", "resumo", "conclusão",
               "referências", "anexo", "apêndice"}
_CAPS_STOP = {"NOTE", "TIP", "AND", "THE", "FOR", "NOT", "ALL", "FROM", "WHERE", "SELECT", "WITH",
              "THEN", "ELSE", "WHEN", "END", "NULL", "ORDER", "INTO", "VALUES", "SET"}


_CONNECT = {"and", "of", "for", "the", "de", "e", "da", "do", "das", "dos"}


def _acronym_long_form(candidate: str, short: str) -> str | None:
    """'... Row and Column Access Control' + 'RCAC' -> 'Row and Column Access Control'."""
    words = candidate.split()
    i, start = len(words) - 1, None
    for ch in reversed(short.upper()):
        while i >= 0 and words[i].lower() in _CONNECT:
            i -= 1
        if i < 0 or words[i][0].upper() != ch:
            return None
        start, i = i, i - 1
    return " ".join(words[start:])


class SpacyExtractor:
    """Extrator offline e conservador: NER + termos do documento + sujeito-verbo-objeto.

    Só cria relação quando as duas entidades estão ligadas pelo mesmo verbo na
    árvore sintática; coocorrência sozinha não gera aresta.
    """

    def __init__(self, model: str = "en_core_web_sm", min_term_df: int = 3, max_terms: int = 200):
        import spacy
        self.nlp = spacy.load(model)
        self.min_term_df, self.max_terms = min_term_df, max_terms
        self.matcher = None
        self.term_type: dict[str, str] = {}

    # -- vocabulário do corpus: títulos, termos em negrito e sintagmas frequentes
    def prepare(self, chunks: list[Chunk], schema: Schema) -> None:
        from spacy.matcher import PhraseMatcher
        vocab: dict[str, str] = {k.lower(): v for k, v in schema.glossary.items()}
        self.glossary = set(vocab)
        for c in chunks:
            for h in c.heading_path:
                h = re.sub(r"^(\d+(\.\d+)*\.?|chapter\s+\d+\.?)\s*", "", h, flags=re.I).strip()
                if 1 <= len(h.split()) <= 5 and not re.search(r"[?:]", h) and len(h) > 3 \
                        and h.lower() not in _STRUCTURAL:
                    vocab.setdefault(h.lower(), "Concept")
            for t in c.terms:
                if 1 <= len(t.split()) <= 5 and not _is_number(t) and not _IDENT.fullmatch(t) \
                        and t.lower() not in _STRUCTURAL and re.search(r"[a-z]", t):
                    vocab.setdefault(t.lower(), "Term")
        df: Counter = Counter()
        texts = [c.text for c in chunks if c.kind == "text"]
        for doc in self.nlp.pipe(texts, batch_size=32):
            seen = set()
            for nc in doc.noun_chunks:
                toks = [t for t in nc if not (t.is_stop and t.i == nc.start) and t.pos_ != "DET"]
                if 2 <= len(toks) <= 4 and all(t.is_alpha for t in toks) and toks[-1].pos_ in ("NOUN", "PROPN"):
                    if not any(t.pos_ == "PRON" or t.is_stop for t in toks):
                        seen.add(" ".join(t.lemma_.lower() if t.i == toks[-1].i else t.lower_ for t in toks))
            df.update(seen)
        for term, n in df.most_common(self.max_terms):
            if n >= self.min_term_df:
                vocab.setdefault(term, "Concept")
        self.term_type = vocab
        self.matcher = PhraseMatcher(self.nlp.vocab, attr="LEMMA")
        self.matcher.add("TERM", list(self.nlp.pipe(vocab.keys())))
        self._lemma_type = {d.text.lower(): vocab[d.text.lower()] for d in self.nlp.pipe(vocab.keys())}
        self._lemma_type.update({" ".join(t.lemma_.lower() for t in d): vocab[d.text.lower()]
                                 for d in self.nlp.pipe(vocab.keys())})

    def extract(self, chunk: Chunk, schema: Schema):
        if chunk.kind == "table":
            return [], []
        doc = self.nlp(chunk.text)
        code_sents = {sent.start for sent in doc.sents if _code_like(sent)}
        spans: dict[tuple[int, int], tuple[str, str, bool]] = {}   # (ini, fim) -> (nome, tipo, fraco)
        aliases: dict[str, str] = {}

        def add(start: int, end: int, name: str, etype: str, force: bool = False, weak: bool = False) -> None:
            name = name.strip(" .,;:()\"'")
            if len(name) < 2 or name.upper() in _CAPS_STOP or name.lower() in _STRUCTURAL:
                return
            for (s0, e0) in list(spans):
                if s0 < end and start < e0:                     # sobreposição: fica o maior
                    if (e0 - s0) >= (end - start) and not force:
                        return
                    del spans[(s0, e0)]
            spans[(start, end)] = (name, schema.hinted(name) or etype, weak)

        for m in _ACRONYM_DEF.finditer(chunk.text):
            long_form = _acronym_long_form(m.group(1), m.group(2))
            if long_form:
                aliases[m.group(2)] = long_form
        for _, s0, e0 in self.matcher(doc):
            span = doc[s0:e0]
            etype = self._lemma_type.get(span.text.lower()) or self._lemma_type.get(span.lemma_.lower(), "Concept")
            add(s0, e0, span.text, etype, force=span.text.lower() in self.glossary)
        for ent in doc.ents:
            text = ent.text
            if ent.label_ not in _NER_TYPES or re.search(r"[\d_*=()/\\<>\n]", text) or (text.isupper() and " " not in text):
                continue                                         # siglas e identificadores: regex abaixo
            toks = [t for t in ent if t.pos_ != "DET"]
            if toks and not (ent.label_ == "PERSON" and not all(t.text[:1].isupper() for t in toks)):
                add(toks[0].i, ent.end, doc[toks[0].i:ent.end].text, _NER_TYPES[ent.label_])
        for m in _IDENT.finditer(chunk.text):
            span = doc.char_span(m.start(), m.end(), alignment_mode="expand")
            if span is None:
                continue
            if m.group(1).startswith("*") or "_" in m.group(1):
                add(span.start, span.end, m.group(1), "Identifier", force=True)
            elif span.sent.start not in code_sents:
                add(span.start, span.end, m.group(1), "Term")
        for m in _REF_ANY.finditer(chunk.text):                  # "Table 2-1", "Figure 3-5"
            span = doc.char_span(m.start(), m.end(), alignment_mode="expand")
            if span is not None:
                add(span.start, span.end, m.group(0), "Table" if m.group(1)[0] in "TtQq" else "Figure",
                    force=True, weak=True)

        ents: list[RawEntity] = []
        rels: list[RawRelation] = []
        tok2ent: dict[int, str] = {}
        for (s0, e0), (name, etype, weak) in spans.items():
            sent = doc[s0].sent.text.strip()
            ents.append(RawEntity(name, etype, "" if weak else sent[:320], sent[:320], chunk, "spacy",
                                  alias_of=aliases.get(name), weak=weak))
            for i in range(s0, e0):
                tok2ent[i] = name
        if chunk.kind == "figure":                               # texto de OCR: sem relações
            return ents, rels

        def heads(tok) -> list[str]:
            """Entidades que são o núcleo do sintagma de `tok` (não as que só o modificam de longe)."""
            near = [tok] + [c for c in tok.children if c.dep_ in ("compound", "appos", "nmod", "conj")]
            near += [g for c in near[1:] for g in c.children if g.dep_ == "compound"]
            out: list[str] = []
            for t in near:
                n = tok2ent.get(t.i)
                if n and n not in out:
                    out.append(n)
            return out[:2]

        for sent in doc.sents:
            if sent.start in code_sents:
                continue
            n_rel = 0
            for v in sent:
                if v.pos_ not in ("VERB", "AUX") or n_rel >= 4:
                    continue
                subs = [c for c in v.children if c.dep_ in ("nsubj", "nsubjpass")]
                subjects = [n for sub in subs for n in heads(sub)][:2]
                if not subjects:
                    continue
                neg = "not_" if any(c.dep_ == "neg" for c in v.children) else ""
                targets: list[tuple[str, object, bool]] = []
                for c in v.children:
                    if c.dep_ in ("dobj", "attr", "oprd", "dative"):
                        targets.append((v.lemma_ if v.lemma_ != "be" else "is_a", c, False))
                    elif c.dep_ in ("prep", "agent"):
                        for pobj in c.children:
                            if pobj.dep_ == "pobj":
                                swap = c.dep_ == "agent"
                                targets.append((v.lemma_ if swap else f"{v.lemma_}_{c.lower_}", pobj, swap))
                for pred, tok, swap in targets:
                    for obj in heads(tok):
                        for sub in subjects:
                            if sub == obj:
                                continue
                            a, b2 = (obj, sub) if swap else (sub, obj)
                            text = sent.text.strip()[:400]
                            rels.append(RawRelation(a, b2, _slug(neg + pred), text, text, chunk, "spacy",
                                                    confidence=0.6))
                            n_rel += 1
        return ents, rels


def _code_like(sent) -> bool:
    alpha = [t for t in sent if t.is_alpha]
    return len(alpha) < 4 or sum(t.is_upper for t in alpha) > 0.5 * len(alpha)


# --------------------------------------------------------------------------- #
# 5. Validação contra a fonte
# --------------------------------------------------------------------------- #
def _flat(text: str) -> str:
    text = unicodedata.normalize("NFKC", text).casefold()
    return re.sub(r"\s+", " ", re.sub(r"[*_`]", "", text)).strip()


_TRUSTED = ("table", "structure")       # fatos derivados da estrutura do documento


def validate(ents: list[RawEntity], rels: list[RawRelation]):
    """Descarta o que não se sustenta no chunk de origem. Devolve (ents, rels, rejeições)."""
    rejected: Counter = Counter()
    ok_e, ok_r = [], []
    cache: dict[str, str] = {}

    def src(chunk: Chunk) -> str:
        return cache.setdefault(chunk.id, _flat(chunk.text))

    for e in ents:
        if not e.name or len(e.name) > 160:
            rejected["entidade_nome_invalido"] += 1
        elif e.method not in _TRUSTED and _flat(e.name) not in src(e.chunk):
            rejected["entidade_fora_da_fonte"] += 1
        else:
            if not e.evidence.strip():                           # sem citação: usa o trecho onde aparece
                pos = src(e.chunk).find(_flat(e.name))
                flat = re.sub(r"\s+", " ", re.sub(r"[*_`]", "", e.chunk.text))
                e.evidence = flat[max(0, pos - 80):pos + len(e.name) + 120].strip() if pos >= 0 else ""
            if e.method not in _TRUSTED:                         # apelido e valor precisam estar no trecho
                kept = [a for a in e.aliases if _flat(a) and _flat(a) in src(e.chunk)]
                if len(kept) < len(e.aliases):
                    rejected["apelido_fora_da_fonte"] += len(e.aliases) - len(kept)
                e.aliases = kept
                good = [a for a in e.attributes if a[0] and a[1] and _flat(a[1]) in src(e.chunk)]
                if len(good) < len(e.attributes):
                    rejected["atributo_fora_da_fonte"] += len(e.attributes) - len(good)
                e.attributes = good
            ok_e.append(e)
    for r in rels:
        if not r.src or not r.tgt or not r.predicate:
            rejected["relacao_incompleta"] += 1
        elif _flat(r.src) == _flat(r.tgt):
            rejected["relacao_auto_referente"] += 1
        elif r.method in _TRUSTED:
            ok_r.append(r)                                       # coordenada de célula é a evidência
        elif _flat(r.src) not in src(r.chunk) or _flat(r.tgt) not in src(r.chunk):
            rejected["relacao_entidade_fora_da_fonte"] += 1
        elif len(_flat(r.evidence)) < 12:
            rejected["relacao_sem_evidencia"] += 1
        elif _flat(r.evidence) not in src(r.chunk) and _partial(_flat(r.evidence), src(r.chunk)) < 95:
            rejected["relacao_evidencia_nao_encontrada"] += 1
        else:
            ok_r.append(r)
    return ok_e, ok_r, rejected


# --------------------------------------------------------------------------- #
# 6. Resolução de entidades
# --------------------------------------------------------------------------- #
def _key(name: str) -> str:
    k = unicodedata.normalize("NFKC", name).casefold().replace("_", " ").replace("`", "")
    k = re.sub(r"\s+", " ", k).strip()
    k = re.sub(r"^(the|a|an|o|os|as|um|uma)\s+", "", k)
    k = re.sub(r"[^\w*\s\-/.]", "", k).strip(" .-")
    words = k.split()
    last = words[-1] if words else ""
    if len(words) > 1 and len(last) > 4 and last.endswith("s") and not last.endswith("ss"):
        words[-1] = last[:-3] + "y" if last.endswith("ies") else last[:-1]   # plural simples
    return " ".join(words)


def compose_description(facets: dict[str, str]) -> str:
    """Descrição de entidade citada em vários documentos: um trecho por documento, com a origem."""
    return " ".join(f"[{doc}] {text}" for doc, text in facets.items() if text)


def find_acronyms(chunks: list[Chunk]) -> dict[str, str]:
    """Siglas definidas no próprio corpus: 'Row and Column Access Control (RCAC)'."""
    found: dict[str, str] = {}
    for c in chunks:
        for m in _ACRONYM_DEF.finditer(c.text):
            long_form = _acronym_long_form(m.group(1), m.group(2))
            if long_form:
                found.setdefault(m.group(2), long_form)
    return found


def resolve_entities(ents: list[RawEntity], fuzzy_threshold: float = 93,
                     confirm_merge: Callable[[str, str], bool] | None = None,
                     acronyms: dict[str, str] | None = None):
    """Agrupa menções da mesma entidade. Devolve (mapa chave->canônico, entidades, nº de
    fusões, apelidos locais por chunk, nomes com ao menos uma menção confiável).

    Fusão exige: mesma chave normalizada, sigla definida no texto, ou similaridade
    alta sem divergência de dígitos (evita unir 'v5' com 'v3', 'Table 1' com 'Table 2').
    `confirm_merge(a, b)` permite que um LLM decida os casos na zona cinzenta (85–93).
    """
    parent: dict[str, str] = {}

    def find(x: str) -> str:
        parent.setdefault(x, x)
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: str, b: str) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    # primeiro nome sozinho ("Jim") vira o nome completo citado no mesmo chunk, se for único
    full_by_chunk: dict[str, set] = defaultdict(set)
    for e in ents:
        if e.type == "Person" and len(e.name.split()) > 1:
            full_by_chunk[e.chunk.id].add(e.name)
    local: dict[tuple[str, str], str] = {}
    for e in ents:
        if e.type == "Person" and len(e.name.split()) == 1:
            match = [f for f in full_by_chunk[e.chunk.id] if f.split()[0].lower() == e.name.lower()]
            if len(match) == 1:
                local[(e.chunk.id, _key(e.name))] = _key(match[0])
                e.name = match[0]

    surface: dict[str, Counter] = defaultdict(Counter)
    strong: set = set()
    for e in ents:
        k = _key(e.name)
        if not k:
            continue
        surface[k][e.name] += 1
        if not e.weak:
            strong.add(k)
        find(k)
        if e.alias_of:
            surface[_key(e.alias_of)][e.alias_of] += 0
            union(_key(e.alias_of), k)
    # apelido declarado no trecho só funde se apontar sempre para a mesma entidade. "senhor", "pai" ou
    # "a escrava", declarados para personagens diferentes, são ambíguos e não fundem ninguém.
    owners: dict[str, set] = defaultdict(set)
    alias_form: dict[str, str] = {}
    for e in ents:
        k = _key(e.name)
        for a in e.aliases if k else []:
            if _key(a) and _key(a) != k:
                owners[_key(a)].add(k)
                alias_form.setdefault(_key(a), a)
    pending = dict(owners)
    while True:
        done = [ak for ak, ks in pending.items() if len({find(k) for k in ks}) == 1]
        if not done:
            break
        for ak in done:
            surface[ak][alias_form[ak]] += 0
            union(next(iter(pending.pop(ak))), ak)
    ambiguous = set(pending)
    preferred: set = set()
    for short, long_form in (acronyms or {}).items():
        ks, kl = _key(short), _key(long_form)
        if ks in surface:                                        # a sigla vira apelido da forma longa
            surface[kl][long_form] += 0
            if ks in strong:
                strong.add(kl)
            union(kl, ks)
            preferred.add(kl)
    keys = sorted(surface)
    digits = {k: re.findall(r"\d+", k) for k in keys}
    for i, a in enumerate(keys):
        for b in keys[i + 1:]:
            if b[0] != a[0] or abs(len(a) - len(b)) > 3 or min(len(a), len(b)) < 7 or digits[a] != digits[b]:
                continue
            score = _ratio(a, b)
            if score >= fuzzy_threshold or (confirm_merge and score >= 85 and confirm_merge(a, b)):
                union(a, b)

    groups: dict[str, list[str]] = defaultdict(list)
    for k in keys:
        groups[find(k)].append(k)
    canon: dict[str, str] = {}
    for members in groups.values():
        if not any(k in strong for k in members):
            continue                                             # só menções fracas: descarta
        forms: Counter = Counter()
        for k in members:
            forms.update(surface[k])
        best = max(forms, key=lambda n: (len(n.split()) > 1 or len(members) == 1, forms[n], len(n)))
        single = max((n for n in forms if len(n.split()) == 1), key=lambda n: (forms[n], len(n)), default=None)
        if single and len(best.split()) > 1 and forms[single] >= 3 * max(1, forms[best]):
            best = single                                        # "Isaura" (200 vezes) vence "D. Elvira" (10)
        long_forms = [e.alias_of for e in ents if e.alias_of and _key(e.alias_of) in members]
        if long_forms:                                           # sigla definida: fica a forma longa
            best = Counter(long_forms).most_common(1)[0][0]
        for k in members:
            if k in preferred:
                best = max(surface[k], key=lambda n: (surface[k][n], len(n)))
        for k in members:
            canon[k] = best

    merged: dict[str, Entity] = {}
    generic = {"Concept", "Term", "Record", "Elemento"}
    votes: dict[str, Counter] = defaultdict(Counter)
    for e in ents:
        k = _key(e.name)
        if k not in canon:
            continue
        name = canon[k]
        ent = merged.setdefault(name, Entity(name, e.type))
        votes[name][e.type] += 3 if e.method == "table" else (1 if e.type in generic else 2)
        if e.name != name and e.name not in ent.aliases:
            ent.aliases.append(e.name)
        ent.provenance.append(Provenance(e.chunk.id, e.chunk.doc, e.chunk.pages[0] if e.chunk.pages else None,
                                         e.evidence, e.method))
        if e.description and e.description not in ent.description and len(ent.description) < 700:
            is_def = re.search(rf"{re.escape(e.name)}\S*\s+(is|are|é|são)\s", e.description, re.I)
            ent.description = (e.description + " " + ent.description if is_def or e.method == "table"
                               else ent.description + " " + e.description).strip()
        doc, page = e.chunk.doc, (e.chunk.pages[0] if e.chunk.pages else None)
        facet = ent.facets.get(doc, "")
        if e.description and e.description not in facet and len(facet) < 700:
            ent.facets[doc] = (facet + " " + e.description).strip()
        for a in e.aliases:
            if a != name and a not in ent.aliases and _key(a) not in ambiguous:
                ent.aliases.append(a)
        for attr, value, ev in e.attributes:
            ent.attributes.append({"name": attr, "value": value, "doc": doc, "page": page,
                                   "chunk_id": e.chunk.id, "evidence": ev, "method": e.method})
    for name, ent in merged.items():
        ent.type = votes[name].most_common(1)[0][0]
        if len(ent.facets) > 1:                                  # vários documentos: cada um tem sua cota
            ent.description = compose_description(ent.facets)
    n_merges = len({e.name for e in ents if _key(e.name) in canon}) - len(merged)   # formas distintas fundidas
    strong_names = {canon[k] for k in strong if k in canon}
    return canon, merged, n_merges, local, strong_names


# --------------------------------------------------------------------------- #
# 7. Função principal
# --------------------------------------------------------------------------- #
def _scope_references(ents: list[RawEntity], rels: list[RawRelation]) -> None:
    """"Figura 1" ou "Tabela 2" existe em cada documento. Quando a mesma referência aparece em mais
    de um arquivo, ela ganha o nome do arquivo para não unir figuras diferentes."""
    docs: dict[str, set] = defaultdict(set)
    for e in ents:
        if _REF.fullmatch(e.name.strip()):
            docs[_key(e.name)].add(e.chunk.doc)
    shared = {k for k, d in docs.items() if len(d) > 1}
    if not shared:
        return
    for e in ents:
        if _key(e.name) in shared and _REF.fullmatch(e.name.strip()):
            e.name = f"{e.name.strip()} ({e.chunk.doc})"
    for r in rels:
        if _key(r.src) in shared and _REF.fullmatch(r.src.strip()):
            r.src = f"{r.src.strip()} ({r.chunk.doc})"
        if _key(r.tgt) in shared and _REF.fullmatch(r.tgt.strip()):
            r.tgt = f"{r.tgt.strip()} ({r.chunk.doc})"


def _iter_files(paths: Iterable[str | Path]) -> list[Path]:
    files: list[Path] = []
    for p in map(Path, paths):
        files += sorted(f for f in p.rglob("*") if f.is_file()) if p.is_dir() else [p]
    return files


def build_knowledge_base(
    paths: Iterable[str | Path],
    llm: Callable[[str], str] | None = None,
    extractor: Extractor | None = None,
    schema: Schema | None = None,
    spacy_model: str = "en_core_web_sm",
    max_chunk_chars: int = 1400,
    min_confidence: float = 0.5,
    confirm_merge: Callable[[str, str], bool] | None = None,
    prune_isolated_singletons: bool | None = None,
    lang: str = "pt",
    consolidate: bool = False,
    judge: Callable[[dict, dict], bool] | None = None,
    embed: Callable[[list[str]], list] | None = None,
    summarize: Callable[[str, dict], str] | None = None,
    vision: Callable[[bytes, str], str] | None = None,
    vision_requires_confirmation: bool = False,
    ocr_lang: str | None = None,
    max_table_chars: int = 6000,
    llm_workers: int = 1,
) -> KnowledgeBase:
    """Compila arquivos em uma KnowledgeBase validada e com proveniência.

    paths         : arquivos e/ou pastas (PDF, DOCX, XLSX, CSV, TXT, MD, imagens).
    llm           : função prompt -> texto. Se dada, extrai com LLM e induz o schema.
    extractor     : extrator próprio (tem prioridade sobre `llm`).
    schema        : tipos de entidade/relação e `type_hints` do domínio.
    spacy_model   : modelo do extrator offline (ex.: "pt_core_news_sm" para português).
    min_confidence: relações abaixo disso são descartadas.
    prune_isolated_singletons: remove entidades citadas uma única vez e sem relação
                    (padrão: ligado só no modo offline, onde o ruído de NER é maior).
    lang          : idioma ("pt" ou "en") das descrições geradas para tabelas e figuras.
    consolidate   : liga a consolidação entre documentos (kg_consolidate): funde a mesma entidade
                    escrita de formas diferentes. Passar `judge` ou `embed` também liga.
    judge         : função (entidade_a, entidade_b) -> bool que confirma fusões duvidosas (LLM).
    embed         : função textos -> vetores, usada para achar candidatos por significado.
    summarize     : função (nome, {documento: texto}) -> str que redige a descrição unificada.
    vision        : função (imagem_png, contexto) -> Markdown. Liga a leitura de gráficos e diagramas
                    em PDF, DOCX, XLSX e imagens soltas (ver VISION_PROMPT e openai_compatible_vision).
    vision_requires_confirmation: modo estrito. Entidade lida só pelo modelo de visão é descartada,
                    a menos que o OCR da mesma imagem ou outro trecho da base a confirme.
    ocr_lang      : idioma do Tesseract (ex.: "por"). Padrão: inglês.
    max_table_chars: tabela maior que isso é dividida em partes, cada uma com cabeçalho e legenda.
    llm_workers   : chamadas simultâneas ao LLM na extração (1 = uma por vez).
    """
    t = TEMPLATES[lang]
    chunks: list[Chunk] = []
    skipped: list[str] = []
    unreadable: list[str] = []
    edge_dropped: list[str] = []
    page_order: list[str] = []
    vision_stats: dict = {}
    for f in _iter_files(paths):
        parser = PARSERS.get(f.suffix.lower())
        if not parser:
            skipped.append(f.name)
            continue
        accepted = inspect.signature(parser).parameters
        opts = {k: v for k, v in (("figures", bool(vision)), ("ocr_lang", ocr_lang)) if v and k in accepted}
        blocks = parser(f, **opts)
        if vision:
            blocks = apply_vision(f.name, blocks, vision, ocr_lang or "eng", vision_stats)
        unreadable += sorted({f"{f.name} p.{b.page}" for b in blocks if b.kind == "unreadable"})
        edge_dropped += [f"{f.name} p.{b.page}: {b.text}" for b in blocks if b.kind == "dropped"]
        page_order += [f"{f.name}: {b.text}" for b in blocks if b.kind == "note"]
        chunks += build_chunks(f.name, blocks, max_chunk_chars, max_table_chars)
    if not chunks:
        raise ValueError("Nenhum conteúdo extraído dos caminhos informados.")

    schema_error = ""
    if schema is None:
        schema = Schema()
        if llm and not extractor:
            try:
                schema = induce_schema(llm, chunks)
            except Exception as exc:                             # sem schema induzido: segue com o padrão
                schema_error = f"{type(exc).__name__}: {exc}"[:300]
    text_extractor = extractor or (LLMExtractor(llm, workers=llm_workers) if llm else SpacyExtractor(spacy_model))
    offline = isinstance(text_extractor, SpacyExtractor)
    if prune_isolated_singletons is None:
        prune_isolated_singletons = offline
    table_extractor = TableExtractor(lang)
    text_extractor.prepare(chunks, schema)

    raw_e: list[RawEntity] = []
    raw_r: list[RawRelation] = []
    for c in chunks:
        if c.kind == "table":
            e, r = table_extractor.extract(c, schema)
        else:
            e, r = text_extractor.extract(c, schema)
        seen_by_model = c.source == "vision"
        if seen_by_model and c.kind == "table":
            for x in e:
                if x.type == "Table":
                    x.type = "Figure"                            # a tabela de dados é a própria figura
                elif vision_requires_confirmation and not confirmed_by_ocr(x.name, c.ocr):
                    x.weak = True
        if c.kind == "figure":
            if seen_by_model:
                # descrição do modelo de visão: entra no grafo com origem "vision"; no modo estrito,
                # o que o OCR da mesma imagem não confirma só fica se aparecer em outro lugar
                e2, r2 = extract_arrows(c, schema)
                e, r = e + e2, r + r2
                for x in e:
                    x.weak = vision_requires_confirmation and not confirmed_by_ocr(x.name, c.ocr)
            else:
                # OCR de figura é pouco confiável: só liga a figura a entidades confirmadas em outro lugar
                for x in e:
                    x.weak = True
                r = []
            if c.caption:
                where = f"p.{c.pages[0]}" if c.pages else c.doc
                raw_e.append(RawEntity(c.caption, "Figure", t["figure"].format(ctx=c.context),
                                       f"{where} (caption)", c, "structure"))
                ref = _REF.match(c.caption)
                if ref and ref.group(0) != c.caption:
                    raw_e.append(RawEntity(ref.group(0), "Figure", "", f"{where} (caption)", c, "structure",
                                           alias_of=c.caption))
                for x in e:
                    if _key(x.name) != _key(c.caption) and not _REF.match(x.name):
                        r.append(RawRelation(c.caption, x.name, "shows",
                                             t["shows"].format(fig=c.caption, name=x.name),
                                             f"{where}, figure text (OCR)", c, "structure", soft_target=True))
        raw_e += e
        raw_r += r

    ok_e, ok_r, rejected = validate(raw_e, raw_r)
    for x in ok_e + ok_r:                                        # origem auditável do que veio de figura
        if x.chunk.source == "vision" and x.method != "structure":
            x.method = "vision"
    _scope_references(ok_e, ok_r)
    canon, entities, n_merges, local, strong_names = resolve_entities(
        ok_e, confirm_merge=confirm_merge, acronyms=find_acronyms(chunks))

    # legendas de tabela/figura são texto confiável: ligam o objeto às entidades que citam
    for c in chunks:
        owner = canon.get(_key(c.caption)) if c.caption and c.kind in ("table", "figure") else None
        if not owner:
            continue
        rest = _flat(_REF.sub("", c.caption))
        for name in sorted(strong_names):                  # ordem estável entre execuções
            ent = entities.get(name)
            if ent is None or name == owner or ent.type in ("Table", "Figure"):
                continue
            for form in [name] + ent.aliases:
                # siglas e identificadores exigem a mesma caixa ("USAGE" não casa com "usage")
                f, hay = (form, _REF.sub("", c.caption)) if form.isupper() else (_flat(form), rest)
                if len(f) >= 4 and re.search(r"(?<![\w*])" + re.escape(f) + r"s?(?![\w])", hay):
                    ok_r.append(RawRelation(owner, name, "about", t["about"].format(cap=c.caption, name=name),
                                            c.caption, c, "structure"))
                    break

    def lookup(name: str, chunk: Chunk) -> str | None:
        k = _key(name)
        return canon.get(local.get((chunk.id, k), k))

    # relações: endpoints canônicos, fusão por (origem, predicado, destino)
    merged: dict[tuple[str, str, str], Relation] = {}
    for r in ok_r:
        s, t = lookup(r.src, r.chunk), lookup(r.tgt, r.chunk)
        if r.confidence < min_confidence:
            rejected["relacao_baixa_confianca"] += 1
            continue
        if r.soft_target:
            if s is None or t is None or t not in strong_names:
                continue                                         # valor de célula que não é entidade
        elif s is None or t is None:
            rejected["relacao_entidade_nao_resolvida"] += 1
            continue
        if s == t:
            rejected["relacao_auto_referente"] += 1
            continue
        rel = merged.setdefault((s, r.predicate, t), Relation(s, t, r.predicate, r.description,
                                                              weight=0, confidence=r.confidence))
        rel.confidence = max(rel.confidence, r.confidence)
        if r.chunk.id not in {p.chunk_id for p in rel.provenance}:
            rel.weight += 1
        rel.provenance.append(Provenance(r.chunk.id, r.chunk.doc, r.chunk.pages[0] if r.chunk.pages else None,
                                         r.evidence, r.method))
    relations = list(merged.values())

    pruned = 0
    if prune_isolated_singletons:
        linked = {r.src for r in relations} | {r.tgt for r in relations}
        for name in list(entities):
            e = entities[name]
            if name not in linked and len({p.chunk_id for p in e.provenance}) < 2 \
                    and all(p.method == "spacy" for p in e.provenance):
                del entities[name]
                pruned += 1

    kb = KnowledgeBase(chunks, entities, relations, schema, {})
    kb.report = quality_report(kb, rejected, n_merges, len(raw_e), len(raw_r), skipped,
                               getattr(text_extractor, "failures", 0))
    kb.report["entidades_podadas"] = pruned
    kb.report["trechos_ilegiveis"] = unreadable
    kb.report["extrator_de_texto"] = type(text_extractor).__name__
    kb.report["erros_de_llm"] = list(getattr(text_extractor, "errors", []))[:50]
    if schema_error:
        kb.report["falha_ao_induzir_schema"] = schema_error
    kb.report["linhas_de_borda_removidas"] = edge_dropped
    if page_order:
        kb.report["ordem_das_paginas"] = page_order
    if vision:
        kb.report["visao"] = vision_stats
    kb.report["entidades_multi_documento"] = sum(len({p.doc for p in e.provenance}) > 1 for e in entities.values())
    kb.report["divergencias"] = find_conflicts(kb)
    if consolidate or judge or embed:
        from kg_consolidate import consolidate_entities
        kb = consolidate_entities(kb, judge=judge, embed=embed, summarize=summarize)
    return kb


# --------------------------------------------------------------------------- #
# 8. Relatório de qualidade
# --------------------------------------------------------------------------- #
def quality_report(kb: KnowledgeBase, rejected: Counter, n_merges: int, n_raw_e: int, n_raw_r: int,
                   skipped: list[str], llm_failures: int = 0) -> dict:
    degree: Counter = Counter()
    adj: dict[str, set] = defaultdict(set)
    for r in kb.relations:
        degree[r.src] += 1
        degree[r.tgt] += 1
        adj[r.src].add(r.tgt)
        adj[r.tgt].add(r.src)
    orphans = [n for n in kb.entities if degree[n] == 0]
    seen: set = set()
    components = []
    for n in kb.entities:
        if n in seen:
            continue
        stack, size = [n], 0
        seen.add(n)
        while stack:
            x = stack.pop()
            size += 1
            for y in adj[x] - seen:
                seen.add(y)
                stack.append(y)
        components.append(size)
    covered = {p.chunk_id for e in kb.entities.values() for p in e.provenance}
    with_prov = sum(bool(e.provenance) for e in kb.entities.values()) + sum(bool(r.provenance) for r in kb.relations)
    total = len(kb.entities) + len(kb.relations)
    methods = Counter(p.method for r in kb.relations for p in r.provenance[:1])
    return {
        "documentos": sorted({c.doc for c in kb.chunks}),
        "arquivos_ignorados": skipped,
        "chunks": dict(Counter(c.kind for c in kb.chunks)),
        "entidades": len(kb.entities),
        "entidades_por_tipo": dict(Counter(e.type for e in kb.entities.values()).most_common()),
        "relacoes": len(kb.relations),
        "relacoes_por_metodo": dict(methods),
        "candidatos_brutos": {"entidades": n_raw_e, "relacoes": n_raw_r},
        "fusoes_de_entidades": n_merges,
        "rejeicoes": dict(rejected),
        "falhas_de_llm": llm_failures,
        "entidades_orfas": len(orphans),
        "pct_orfas": round(100 * len(orphans) / max(1, len(kb.entities)), 1),
        "componentes_conexos": len(components),
        "maior_componente": max(components, default=0),
        "cobertura_de_chunks_pct": round(100 * len(covered) / max(1, len(kb.chunks)), 1),
        "itens_com_proveniencia_pct": round(100 * with_prov / max(1, total), 1),
        "top_grau": degree.most_common(10),
    }


# --------------------------------------------------------------------------- #
# 9. Adaptadores
# --------------------------------------------------------------------------- #
def _value_parts(value: str) -> tuple[float | None, frozenset, str]:
    """Separa número, unidade e texto de um valor: '2.000 pontos' -> (2000.0, {'pontos'}, ...)."""
    v = unicodedata.normalize("NFKC", value).casefold().strip(" .;,")
    nums = re.findall(r"\d[\d.,]*", v)
    if len(nums) == 1:
        n = nums[0].rstrip(".,")
        if re.fullmatch(r"\d{1,3}([.,]\d{3})+", n):             # separador de milhar
            n = re.sub(r"[.,]", "", n)
        n = n.replace(",", ".")
        if re.fullmatch(r"\d+(\.\d+)?", n):
            unit = re.sub(r"[^a-zà-ú%$ ]", " ", v.replace(nums[0], " "))
            return float(n), frozenset(w for w in unit.split() if len(w) > 2), v
    return None, frozenset(), re.sub(r"\s+", " ", v)


def _same_value(a: str, b: str) -> bool:
    """'2.000 pontos no ano' = '2000' = '2.000 pontos'; '24 meses' != '12 meses'."""
    (na, ua, ta), (nb, ub, tb) = _value_parts(a), _value_parts(b)
    if na is None or nb is None:
        return ta == tb
    return na == nb and (not ua or not ub or bool(ua & ub))


def group_attribute_values(e: Entity) -> dict[str, list[list[dict]]]:
    """Atributo -> grupos de valores equivalentes (cada grupo guarda de onde veio)."""
    out: dict[str, list[list[dict]]] = defaultdict(list)
    for a in e.attributes:
        name = _key(a["name"])                                   # "Benefício" (coluna) = "beneficio" (LLM)
        groups = out["".join(ch for ch in unicodedata.normalize("NFD", name) if unicodedata.category(ch) != "Mn")]
        for g in groups:
            if _same_value(g[0]["value"], a["value"]):
                g.append(a)
                break
        else:
            groups.append([a])
    return out


def _src(a: dict) -> str:
    return a["doc"] + (f' p.{a["page"]}' if a["page"] else "")


def _is_conflict(groups: list[list[dict]]) -> bool:
    """Valores diferentes vindos de documentos diferentes. Se um mesmo documento já lista
    mais de um valor, o atributo é multivalorado (ex.: benefícios) e não há divergência."""
    if len(groups) < 2:
        return False
    per_doc: Counter = Counter(doc for g in groups for doc in {a["doc"] for a in g})
    return len(per_doc) > 1 and max(per_doc.values()) == 1


def find_conflicts(kb: KnowledgeBase) -> list[dict]:
    """Mesmo atributo da mesma entidade com valores diferentes em documentos diferentes."""
    out = []
    for e in kb.entities.values():
        for attr, groups in group_attribute_values(e).items():
            if _is_conflict(groups):
                out.append({"entity": e.name, "attribute": groups[0][0]["name"],
                            "values": [{"value": g[0]["value"], "sources": sorted({_src(a) for a in g})}
                                       for g in groups]})
    return out


def describe_attributes(e: Entity, lang: str = "pt") -> str:
    """Atributos com a origem; valores divergentes ficam lado a lado, sinalizados."""
    parts = []
    for attr, groups in group_attribute_values(e).items():
        groups = [[a for a in g if a["method"] != "table" or len(e.facets) > 1] for g in groups]
        groups = [g for g in groups if g]                        # atributo de tabela já está na descrição
        if not groups:
            continue
        texts = [f'{g[0]["value"]} [{", ".join(sorted({a["doc"] for a in g}))}]' for g in groups]
        conflict = _is_conflict(groups)
        flag = ((" (DIVERGÊNCIA entre documentos)" if lang == "pt" else " (CONFLICT across documents)")
                if conflict else "")
        parts.append(f"{groups[0][0]['name'].replace('_', ' ')}: {' | '.join(texts)}{flag}")
    if not parts:
        return ""
    return ("Atributos: " if lang == "pt" else "Attributes: ") + "; ".join(parts) + "."


def to_lightrag_custom_kg(kb: KnowledgeBase, drop_orphans: bool = False, source_rank: int = 0,
                          lang: str = "pt") -> dict:
    """Formato de `LightRAG.insert_custom_kg`. `source_rank` escolhe qual chunk de
    proveniência vai em `source_id` (o LightRAG aceita um por chamada e funde os demais)."""
    by_id = {c.id: c for c in kb.chunks}
    used: set = set()
    linked = {r.src for r in kb.relations} | {r.tgt for r in kb.relations}

    def pick(prov: list[Provenance]) -> Provenance | None:
        # chunks intercalados por documento: com poucas ligações, cada documento ainda aparece
        per_doc: dict[str, list[str]] = defaultdict(list)
        for p in prov:
            if p.chunk_id not in per_doc[p.doc]:
                per_doc[p.doc].append(p.chunk_id)
        ids = [q[i] for i in range(max(map(len, per_doc.values()), default=0))
               for q in per_doc.values() if i < len(q)]
        if source_rank >= len(ids):
            return None
        return next(p for p in prov if p.chunk_id == ids[source_rank])

    entities, relationships = [], []
    for e in kb.entities.values():
        p = pick(e.provenance)
        if p is None or (drop_orphans and e.name not in linked):
            continue
        used.add(p.chunk_id)
        desc = e.description or e.name
        if e.aliases:
            desc += " " + TEMPLATES[lang]["aka"].format(names=", ".join(e.aliases[:6]))
        facts = describe_attributes(e, lang)
        if facts:
            desc += " " + facts
        entities.append({"entity_name": e.name, "entity_type": e.type, "description": desc,
                         "source_id": p.chunk_id, "file_path": p.doc})
    # o LightRAG guarda uma aresta por par de nós: relações paralelas são combinadas
    by_pair: dict[frozenset, list[Relation]] = defaultdict(list)
    for r in kb.relations:
        by_pair[frozenset((r.src, r.tgt))].append(r)
    for group in by_pair.values():
        picked = [(r, pick(r.provenance)) for r in group]
        picked = [(r, p) for r, p in picked if p is not None]
        if not picked:
            continue
        first, p = picked[0]
        used.add(p.chunk_id)
        relationships.append({
            "src_id": first.src, "tgt_id": first.tgt,
            "description": " | ".join(dict.fromkeys(
                f"{r.src} —{r.predicate.replace('_', ' ')}→ {r.tgt}: {r.description}" for r in group)),
            "keywords": ", ".join(dict.fromkeys(r.predicate.replace("_", " ") for r in group)),
            "weight": float(max(1.0, sum(r.weight for r in group))),
            "source_id": p.chunk_id, "file_path": p.doc})
    chunk_ids = [c.id for c in kb.chunks] if source_rank == 0 else [c.id for c in kb.chunks if c.id in used]
    chunks = [{"content": by_id[i].content, "source_id": i, "file_path": by_id[i].doc,
               "chunk_order_index": by_id[i].order} for i in chunk_ids]
    return {"chunks": chunks, "entities": entities, "relationships": relationships}


async def insert_into_lightrag(rag, kb: KnowledgeBase, max_sources: int = 5, lang: str = "pt") -> int:
    """Insere no LightRAG ligando cada entidade/relação a até `max_sources` chunks."""
    passes = 0
    for rank in range(max_sources):
        payload = to_lightrag_custom_kg(kb, source_rank=rank, lang=lang)
        if rank and not payload["entities"] and not payload["relationships"]:
            break
        await rag.ainsert_custom_kg(payload)
        passes += 1
    return passes


def to_networkx(kb: KnowledgeBase):
    import networkx as nx
    g = nx.MultiDiGraph()
    for e in kb.entities.values():
        g.add_node(e.name, type=e.type, description=e.description,
                   sources="; ".join(sorted({f"{p.doc} p.{p.page}" for p in e.provenance})))
    for r in kb.relations:
        g.add_edge(r.src, r.tgt, key=r.predicate, predicate=r.predicate, description=r.description,
                   weight=r.weight, evidence=r.provenance[0].evidence if r.provenance else "")
    return g


def to_graphml(kb: KnowledgeBase, path: str | Path) -> None:
    import networkx as nx
    nx.write_graphml(to_networkx(kb), str(path))


def to_neo4j_csv(kb: KnowledgeBase, folder: str | Path) -> None:
    """Gera nodes.csv e edges.csv para LOAD CSV / neo4j-admin import."""
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    with open(folder / "nodes.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["name:ID", "type:LABEL", "description", "aliases", "sources"])
        for e in kb.entities.values():
            w.writerow([e.name, e.type, e.description, "|".join(e.aliases),
                        "|".join(sorted({f"{p.doc}#p{p.page}" for p in e.provenance}))])
    with open(folder / "edges.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow([":START_ID", ":END_ID", ":TYPE", "description", "weight:float", "evidence"])
        for r in kb.relations:
            w.writerow([r.src, r.tgt, r.predicate.upper(), r.description, r.weight,
                        r.provenance[0].evidence if r.provenance else ""])


def openai_compatible_llm(base_url: str, api_key: str, model: str, temperature: float = 0.0):
    """Devolve uma função prompt -> texto para qualquer endpoint /chat/completions."""

    def call(prompt: str) -> str:
        return _chat_completion(base_url, api_key, {"model": model, "temperature": temperature,
                                                    "messages": [{"role": "user", "content": prompt}]},
                                timeout=120)
    return call


if __name__ == "__main__":
    import sys
    kb = build_knowledge_base(sys.argv[1:] or ["."])
    kb.to_json("knowledge_base.json")
    print(json.dumps(kb.report, ensure_ascii=False, indent=2))
