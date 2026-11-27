"""Robustez: falhas que só aparecem com um LLM real ou com arquivos grandes.

    python test_robustez.py

Só usa a biblioteca padrão (não precisa de PDF, spaCy nem chave de API).
"""
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import kg_compiler as kg  # noqa: E402

TEXT = "# Programa\n\nAna Lima coordena o programa Ponto Certo na Mercantil Aurora desde 2020."
CHUNK = kg.build_chunks("d.md", kg.markdown_to_blocks(TEXT))[0]
results: list[tuple[str, bool]] = []


def check(name: str, ok: bool) -> None:
    results.append((name, bool(ok)))
    print(f"{'ok    ' if ok else 'FALHOU'} {name}")


# 1. erro de rede em um chunk não derruba a compilação; erro persistente para com mensagem clara
def flaky():
    calls = {"n": 0}

    def llm(prompt: str) -> str:
        calls["n"] += 1
        if calls["n"] <= 2:                                      # primeira tentativa e a repetição
            raise OSError("HTTP 429")
        return ('{"entities":[{"name":"Ana Lima","type":"Person"},{"name":"Ponto Certo","type":"Product"}],'
                '"relations":[{"source":"Ana Lima","target":"Ponto Certo","predicate":"coordena",'
                '"evidence":"Ana Lima coordena o programa Ponto Certo","confidence":0.9}]}')
    return llm


ex = kg.LLMExtractor(flaky())
first = ex.extract(CHUNK, kg.Schema())
second = ex.extract(CHUNK, kg.Schema())
check("erro de rede: chunk fica sem extração e o seguinte segue", first == ([], []) and len(second[1]) == 1)
check("erro de rede: registrado em failures e errors", ex.failures == 1 and "429" in ex.errors[0])


def always_down(prompt: str) -> str:
    raise OSError("HTTP 401")


ex = kg.LLMExtractor(always_down, retries=0, max_consecutive_errors=3)
try:
    for _ in range(3):
        ex.extract(CHUNK, kg.Schema())
    check("LLM fora do ar: para depois de N chunks seguidos", False)
except RuntimeError as exc:
    check("LLM fora do ar: para depois de N chunks seguidos", "401" in str(exc))

with tempfile.TemporaryDirectory() as tmp:
    doc = Path(tmp) / "d.md"
    doc.write_text(TEXT, encoding="utf-8")
    answers = iter(["isto não é JSON"])                          # a indução de schema falha

    def llm(prompt: str) -> str:
        return next(answers, '{"entities":[{"name":"Ana Lima","type":"Person"}],"relations":[]}')
    kb = kg.build_knowledge_base([doc], llm=llm)
    check("schema não induzido: segue com o schema padrão e avisa no relatório",
          "Ana Lima" in kb.entities and "falha_ao_induzir_schema" in kb.report)

# 2. "aliases" como string não vira um apelido por letra
bad = ('{"entities":[{"name":"Ponto Certo","type":"Product","aliases":"programa"},'
       '{"name":"Mercantil Aurora","type":"Organization","aliases":"Aurora"}],"relations":null}')
ents, rels = kg.LLMExtractor(lambda p: bad).extract(CHUNK, kg.Schema())
ok_e, _, _ = kg.validate(ents, rels)
_, merged, *_ = kg.resolve_entities(ok_e)
check("aliases como string: entidades continuam separadas",
      set(merged) == {"Ponto Certo", "Mercantil Aurora"} and merged["Ponto Certo"].aliases == ["programa"])

# 3. confiança não numérica usa o padrão
bad = ('{"entities":[],"relations":[{"source":"Ana Lima","target":"Ponto Certo","predicate":"coordena",'
       '"evidence":"Ana Lima coordena o programa","confidence":"alta"}]}')
_, rels = kg.LLMExtractor(lambda p: bad).extract(CHUNK, kg.Schema())
check("confidence='alta': usa 0.7", len(rels) == 1 and rels[0].confidence == 0.7)

# 4. tabela grande é dividida, sem perder linhas nem a coordenada de origem
rows = [["Cliente", "Cidade", "Pontos"]] + [[f"Cliente {i}", "Recife", str(i * 10)] for i in range(5000)]
chunks = kg.build_chunks("big.csv", [kg.Block("table", rows=rows, caption="Clientes")], max_table_chars=6000)
check("tabela de 5000 linhas: várias partes dentro do limite",
      len(chunks) > 1 and max(len(c.text) for c in chunks) <= 6000)
check("tabela dividida: cada parte repete legenda e cabeçalho",
      all(c.text.startswith("Clientes\n| Cliente | Cidade | Pontos |") for c in chunks))
check("tabela dividida: nenhuma linha perdida", sum(len(c.rows) - 1 for c in chunks) == 5000)
table = kg.TableExtractor("pt")
raw = [e for c in chunks for e in table.extract(c, kg.Schema())[0]]
last = next(e for e in raw if e.name == "Cliente 4999")
check("tabela dividida: linha aponta para a posição na tabela original", last.evidence.endswith("row 5001"))
check("tabela dividida: todas as partes usam o mesmo nome de tabela",
      {e.name for e in raw if e.type == "Table"} == {"Clientes"})
matrix = [["Perfil", "Ler", "Gravar"]] + [[f"Perfil {i}", "X" if i < 3 else "", ""] for i in range(400)]
parts = kg.build_chunks("m.md", [kg.Block("table", rows=matrix)], max_table_chars=1500)
kinds = {r.predicate for c in parts for r in table.extract(c, kg.Schema())[1]}
names = {e.name for c in parts for e in table.extract(c, kg.Schema())[0] if e.type == "Table"}
check("tabela matriz dividida: parte sem marcas continua sendo matriz",
      len(parts) > 1 and kinds == {"marked_for", "listed_in"} and len(names) == 1)
small = kg.build_chunks("s.csv", [kg.Block("table", rows=rows[:20], caption="Clientes")])
check("tabela pequena: um chunk, como antes", len(small) == 1 and small[0].row_offset == 0 and small[0].layout is None)


# 5. linha curta na borda da página só sai se for mesmo cabeçalho/rodapé
def page(n: int, first: str, last: str) -> list:
    return [kg.Block("paragraph", first, page=n), kg.Block("paragraph", "Texto do meio da página. " * 6, page=n),
            kg.Block("paragraph", last, page=n)]


blocks = (page(1, "Did the program change in the last year?", "Chapter 1. Securing and protecting data 7")
          + page(2, "2024 foi o ano de maior resgate de pontos.", "Dose máxima diária: 500 ml")
          + page(3, "I recomendo revisar o regulamento.", "viii Regulamento do programa")
          + page(4, "12 Regulamento do programa", "O prazo de expiração passou a ser de 24"))
dropped: list = []
kept = {b.text for b in kg._drop_page_furniture(blocks, 4, dropped)}
check("borda: frases e medidas ficam",
      {"Did the program change in the last year?", "2024 foi o ano de maior resgate de pontos.",
       "Dose máxima diária: 500 ml", "I recomendo revisar o regulamento."} <= kept)
check("borda: rodapés com número de página saem",
      not {"Chapter 1. Securing and protecting data 7", "viii Regulamento do programa",
           "12 Regulamento do programa"} & kept)
check("borda: tudo que sai por essa regra fica anotado",
      len(dropped) == 4 and "O prazo de expiração passou a ser de 24" in {b.text for b in dropped})
check("borda: bloco anotado não vira chunk",
      all("Regulamento" not in c.text for c in kg.build_chunks("d.pdf", dropped)))

failed = [name for name, ok in results if not ok]
print(f"\n{len(results) - len(failed)}/{len(results)} verificações passaram")
sys.exit(1 if failed else 0)
