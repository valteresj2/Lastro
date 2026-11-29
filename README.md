# Lastro

Lastro compila documentos (PDF, DOCX, XLSX/CSV, TXT/MD e imagens) em um **grafo de conhecimento
auditável**: toda entidade, relação e atributo aponta para o arquivo, a página e o trecho literal que
o sustenta. O grafo sai pronto para LightRAG, GraphML, CSV do Neo4j, JSON e uma página HTML navegável.

O nome vem daí: nada entra no grafo sem lastro na fonte.

## Que problema resolve

Ferramentas de GraphRAG costumam montar o grafo pedindo a um LLM que leia cada trecho e devolva
entidades e relações. Em documentos reais isso falha de quatro modos conhecidos:

| Problema | O que acontece | Como o Lastro trata |
|---|---|---|
| Invenção | O modelo devolve um nome ou um fato que não está no texto | Um validador recusa toda entidade cujo nome não aparece no trecho e toda relação cuja evidência não é citação literal dele |
| Entidade partida | "Leôncio", "Leôncio Gomes da Fonseca" e "o senhor" viram três nós | Um registro de entidades do documento inteiro: os nomes são agrupados antes da extração, com um juiz para os casos duvidosos |
| Entidades misturadas | "o pai" de um capítulo e "o pai" de outro viram o mesmo nó | Apelido ambíguo nunca funde; descrição genérica só é ligada a uma entidade quando o trecho e o registro deixam claro de quem se fala |
| Nós de ruído | "casa", "alma", "liberdade" viram entidades muito ligadas | Um portão classifica cada entrada sem nome próprio e descarta palavras comuns |

Além disso:

- **Tabelas e planilhas não passam por LLM.** Cada célula vira fato com a coordenada de origem, e a
  linha da planilha é reconhecida como a mesma entidade citada no texto.
- **Vários documentos sobre o mesmo assunto** são consolidados: mesmo objeto com nomes diferentes vira
  um nó, e valores conflitantes entre documentos ficam lado a lado, sinalizados.
- **Tudo é medido.** O repositório traz gabaritos e scripts para medir cobertura e precisão de um
  grafo, em vez de avaliar "no olho".

É indicado para quem alimenta um RAG com acervo heterogêneo (livros, manuais, regulamentos, atas,
planilhas) e precisa conseguir responder "de onde saiu essa informação?" para cada aresta do grafo.

### Resultados medidos

No romance *A Escrava Isaura* (PDF de 258 páginas, com capítulos fora de ordem), contra um gabarito de
22 entidades, 44 relações e 30 perguntas:

| Medida | Extração trecho a trecho | Com registro de entidades |
|---|---|---|
| Relações no grafo | 166 | 774 |
| Entidades do gabarito com nó | 21/22 | 22/22 |
| Entidades partidas em vários nós | 2 | 0 |
| Relações esperadas encontradas | 23/44 (52%) | 40/44 (91%) |
| Perguntas cobertas (aproximação pelo grafo) | 21/30 | 28/30 |
| Precisão por amostragem | 58/60 (96,7%) | 96/100 (96,0%) |

Limites desses números: o gabarito e o julgamento de precisão foram feitos por modelos (Claude), sem
revisão humana; é um documento só; "perguntas cobertas" é uma aproximação pelo grafo, não respostas
medidas em um RAG. Em um segundo conjunto, pequeno e sintético (`corpus_ponto_certo/`), o registro
achou mais entidades (12/13 contra 10/13), mas não mais relações (5/9 contra 6/9). Detalhes em
`docs/projeto_extracao_por_perfis.md`, seção 10.

## Instalação

Requer Python 3.10 ou mais novo. O Lastro ainda não é um pacote do PyPI: usa-se a partir da pasta do
repositório.

    git clone https://github.com/valteresj2/Lastro.git
    cd Lastro
    python -m venv .venv
    .venv\Scripts\activate            # Windows;  no Linux/macOS: source .venv/bin/activate
    pip install -r requirements.txt

Opcionais:

- **OCR de figuras:** instale o [Tesseract](https://github.com/tesseract-ocr/tesseract) no sistema, com
  o idioma `por`.
- **Modo sem LLM:** `python -m spacy download pt_core_news_sm`.
- **Instalação mínima** (só PDF, DOCX e XLSX com LLM):
  `pip install pymupdf4llm python-docx openpyxl rapidfuzz networkx scipy`.

O `pymupdf4llm` é AGPL. Para uso comercial fechado, troque `PARSERS[".pdf"]` por outro parser que
devolva Markdown (Docling, MinerU) e passe o resultado por `markdown_to_blocks`.

Para conferir a instalação, sem chave de API:

    python test_robustez.py
    python test_registro.py

## Uso rápido: linha de comando

`run_openrouter.py` compila um arquivo ou uma pasta com um modelo do [OpenRouter](https://openrouter.ai)
e grava o grafo em todos os formatos. A chave vem da variável de ambiente, nunca do código:

    $env:OPENROUTER_API_KEY = "sk-or-..."          # Linux/macOS: export OPENROUTER_API_KEY=...
    python run_openrouter.py livro.pdf --registro --saida out\livro --titulo "Grafo do livro" --foco "Personagem"

| Opção | O que faz |
|---|---|
| `caminhos` | Um ou mais arquivos ou pastas |
| `--registro` | Usa o registro de entidades (recomendado). Sem ela, roda a extração trecho a trecho |
| `--saida` | Pasta de saída (padrão `out`) |
| `--titulo`, `--foco` | Título da página HTML e entidade em destaque |
| `--sem-juiz` | Não consolida nomes diferentes da mesma entidade |

Variáveis de ambiente: `OPENROUTER_MODEL` (padrão `deepseek/deepseek-v4.1-flash-1017`) e
`OPENROUTER_WORKERS` (chamadas simultâneas, padrão 8).

O que fica na pasta de saída:

| Arquivo | Conteúdo |
|---|---|
| `grafo.html` | Página interativa: toque em um nó para ver o trecho que sustenta cada relação |
| `knowledge_base.json` | Trechos, entidades, relações, proveniência e relatório de qualidade |
| `lightrag_custom_kg.json` | Payload para `rag.ainsert_custom_kg` do LightRAG |
| `graph.graphml` | Para Gephi, yEd, NetworkX |
| `registro.json` | O registro de entidades (só com `--registro`) |
| `cache_llm.json` | Respostas do modelo: rodar de novo não repete chamadas já pagas |

Ordem de grandeza do custo: o livro de 258 páginas fez cerca de 640 chamadas ao modelo com
`--registro` (cerca de 270 sem ela).

## Uso em Python

Qualquer função `prompt -> texto` serve como LLM. `openai_compatible_llm` cobre os serviços com API
no formato da OpenAI.

### Com registro de entidades

    from kg_compiler import openai_compatible_llm, to_lightrag_custom_kg, to_graphml
    from kg_registry import build_with_registry
    from kg_consolidate import consolidate_entities, llm_judge
    from kg_viz import export_html

    llm = openai_compatible_llm("https://openrouter.ai/api/v1", API_KEY, "deepseek/deepseek-v4.1-flash-1017")

    kb = build_with_registry(["./base"], llm, workers=8, registry_path="registro.json")
    kb = consolidate_entities(kb, judge=llm_judge(llm))     # opcional: nomes sem palavra em comum

    print(kb.report)                    # rejeições, órfãs, cobertura, decisões do registro
    kb.to_json("knowledge_base.json")
    to_graphml(kb, "graph.graphml")
    export_html(kb, "grafo.html", title="Minha base")
    payload = to_lightrag_custom_kg(kb, lang="pt")

Como funciona, em três passos:

1. **Coleta de menções:** por trecho, só os nomes das entidades.
2. **Registro:** os nomes são agrupados em entidades do documento inteiro, cada uma com um resumo. Um
   juiz decide os pares em que um nome contém o outro; um portão descarta palavras comuns.
3. **Extração:** cada trecho é lido junto com a fatia relevante do registro. Cada ponta de uma
   relação é uma menção literal do trecho mais o id da entidade, o que permite ligar "o pai" a Miguel
   sem inventar texto. Relação ligada por descrição recebe confiança menor e fica marcada.

Figuras ainda não entram por este caminho; use o pipeline abaixo com `vision=` para elas.

### Extração trecho a trecho (pipeline original)

    from kg_compiler import build_knowledge_base, openai_compatible_llm, insert_into_lightrag, Schema

    llm = openai_compatible_llm("https://api.openai.com/v1", API_KEY, "gpt-4o-mini")
    kb = build_knowledge_base(["./base"], llm=llm,
                              schema=None,          # None = o LLM induz o schema do domínio
                              lang="pt", llm_workers=8)
    await insert_into_lightrag(rag, kb)             # usa rag.ainsert_custom_kg, sem a extração nativa

### Sem LLM

    kb = build_knowledge_base(["./base"], spacy_model="pt_core_news_sm",
                              schema=Schema(type_hints={r"^NF-e": "DocumentoFiscal"},
                                            glossary={"Simples Nacional": "RegimeTributario"}))

Tabelas e planilhas rendem o mesmo nos dois modos, porque não passam por LLM. O texto corrido rende
bem menos relações no modo offline.

### Vários documentos sobre o mesmo assunto

    from kg_consolidate import llm_judge

    kb = build_knowledge_base(["./base"], llm=llm,
                              judge=llm_judge(llm),      # confirma fusões duvidosas
                              embed=minha_funcao_embed)  # opcional: candidatos por significado
    kb.report["consolidacao"]   # fusões (com motivo e sinais), recusados, bloqueados, sugestões
    kb.report["divergencias"]   # mesmo atributo com valores diferentes entre documentos

- Sem `judge`, só se funde o que a fonte declara ("X, também chamado de Y"). O resto fica em
  `nao_julgados` como sugestão.
- Pares que a fonte mostra serem distintos nunca chegam ao juiz: linhas diferentes da mesma tabela,
  dois nomes ligados por uma relação, números diferentes no nome.
- A descrição de uma entidade citada em vários documentos traz um trecho por documento, e os
  atributos trazem a origem de cada valor.

### Figuras, gráficos e diagramas

    from kg_compiler import openai_compatible_vision

    vision = openai_compatible_vision("https://api.openai.com/v1", API_KEY, "gpt-4o")
    kb = build_knowledge_base(["./base"], llm=llm, vision=vision, ocr_lang="por")
    kb.report["visao"]          # por figura: tabelas, ligações, quanto o OCR confirma, valores estimados

- De onde saem as figuras: imagens e desenhos vetoriais em PDF, imagens embutidas em DOCX e XLSX,
  e arquivos de imagem soltos.
- Tudo que vem de figura fica com origem `vision` e aponta para o arquivo e a página. Valor estimado
  pelo eixo vem com "~".
- `vision_requires_confirmation=True` é o modo estrito: o que só o modelo de visão leu, e nem o OCR nem
  outro trecho da base confirma, é descartado.

## Medir a qualidade de um grafo

**Cobertura contra um gabarito** (entidades com nó, entidades partidas ou misturadas, relações
esperadas, perguntas, nós de ruído). Aceita várias bases para comparar lado a lado:

    python medir.py gabarito\escrava_isaura.json out\a\knowledge_base.json out\b\knowledge_base.json --detalhes

**Precisão por amostragem.** Sorteia relações com o trecho de origem; uma pessoa (ou outro modelo)
julga cada uma como `certa`, `errada` ou `duvidosa`; o script calcula a precisão com intervalo de 95%:

    python medir_precisao.py amostra   out\a\knowledge_base.json amostra.json --n 100
    python medir_precisao.py resultado amostra.json julgamentos.json

O formato do gabarito está em `gabarito/escrava_isaura.json`: entidades com seus nomes, relações
esperadas e perguntas, cada item com um trecho literal do documento.

## Falhas do LLM e arquivos grandes

- Erro de rede ou resposta sem JSON em um trecho não derruba a compilação: o trecho fica sem extração
  e aparece em `kb.report["falhas_de_llm"]` e `kb.report["erros_de_llm"]`. Se a chamada falhar em 5
  trechos seguidos (chave inválida, serviço fora), a compilação para com o último erro.
- `openai_compatible_llm` e `openai_compatible_vision` repetem a chamada com espera crescente em 429,
  5xx, tempo esgotado e queda de conexão.
- Tabela maior que `max_table_chars` (padrão 6000) é dividida em partes, cada uma com a legenda e o
  cabeçalho. A evidência de cada linha continua apontando para a posição na tabela original.
- Em PDF, linha curta na borda da página com número de página só é removida se o resto do texto se
  repete em outra página. O que sai por essa regra fica em `kb.report["linhas_de_borda_removidas"]`.

## Limitações conhecidas

- O registro é gravado em disco, mas ainda não é reaproveitado entre execuções: cada compilação
  recomeça do zero.
- O portão de palavras comuns é uma decisão do modelo e pode variar entre execuções.
- Com `--registro`, figuras ficam de fora.
- Os predicados das relações são livres: o mesmo fato pode sair como `ama`, `amor` ou `afeto_por`.
- Os gabaritos não foram revisados por uma pessoa, e falta medir um manual técnico e um contrato reais.

## Roteiro

`docs/projeto_extracao_por_perfis.md` descreve o projeto em seis fases. Estão feitas a fase 0
(gabarito e medição) e a fase 1 (registro de entidades). As próximas são perfis por tipo de documento
com roteador, portões de qualidade com laço de cobertura e modo incremental.

## Arquivos

| Arquivo | O que é |
|---|---|
| `kg_compiler.py` | Parsers, extração trecho a trecho, validação, resolução de entidades e adaptadores de saída |
| `kg_registry.py` | Extração com registro de entidades (menções, registro, extração com a fatia do registro) |
| `kg_consolidate.py` | Consolidação entre documentos: candidatos, travas, juiz, divergências |
| `kg_viz.py` | `export_html(kb, "grafo.html")`: página interativa do grafo |
| `run_openrouter.py` | Linha de comando: compila com um modelo do OpenRouter e grava todos os formatos |
| `medir.py`, `medir_precisao.py` | Medição de cobertura contra gabarito e de precisão por amostragem |
| `gabarito/` | Gabaritos de *A Escrava Isaura* e do corpus Ponto Certo, e a linha de base medida |
| `corpus_ponto_certo/` | Corpus sintético de negócio: regulamento, FAQ, planilha e ata |
| `corpus_visao/`, `make_corpus_visao.py` | Corpus sintético do teste de visão |
| `test_robustez.py`, `test_registro.py` | Testes sem chave de API e só com a biblioteca padrão e o próprio projeto |
| `test_kg_compiler.py`, `test_multidoc.py`, `test_visao.py`, `test_regression.py`, `run_test.py` | Testes do pipeline original, com respostas de LLM gravadas (`llm_replay.py`) |
| `lightrag_check.py` | Insere em um LightRAG real e consulta o contexto |
| `kg_compiler_v1.py` | Versão anterior do pipeline, usada como braço "antes" nos testes |
| `resultado_multidoc/`, `resultado_visao/` | Saídas dos testes com corpus sintético |
| `docs/` | Documento de projeto, com o histórico das medições |

`run_test.py` e `test_regression.py` usam uma amostra de um Redpaper da IBM e as saídas de uma versão
anterior (`resultado/` e `baseline/`). Essas pastas têm texto de terceiros e não estão no
repositório; sem elas, esses dois testes não rodam.

## Nota sobre os testes

Os testes do pipeline original (`run_test.py`, `test_multidoc.py`, `test_visao.py`) rodaram sem chave
de API: as respostas de extração, do juiz e do modelo de visão foram escritas pelo Claude a partir dos
prompts reais e são reproduzidas por `ReplayLLM`. Elas passam pela mesma validação que qualquer LLM
passaria. No teste do LightRAG o embedding é léxico, então ele valida formato e gravação, não a
qualidade semântica da recuperação.

As execuções com LLM real foram feitas com `deepseek/deepseek-v4.1-flash-1017` pelo OpenRouter, em
*A Escrava Isaura* e no corpus Ponto Certo.
