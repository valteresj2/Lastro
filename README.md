# kg_compiler

Compila PDF, DOCX, XLSX/CSV, TXT/MD e imagens em um grafo de conhecimento auditável
(toda entidade e relação aponta para arquivo, página e trecho de origem) e exporta para
LightRAG, GraphML, CSV do Neo4j e JSON.

## Instalação

    pip install pymupdf4llm python-docx openpyxl rapidfuzz networkx pytesseract pillow
    pip install spacy && python -m spacy download pt_core_news_sm   # só para o modo offline
    pip install lightrag-hku                                        # só para inserir no LightRAG

O pymupdf4llm é AGPL. Para uso comercial fechado, troque `PARSERS[".pdf"]` por outro parser que
devolva Markdown (Docling, MinerU) e passe o resultado por `markdown_to_blocks`.

## Uso com LLM (recomendado)

    from kg_compiler import build_knowledge_base, openai_compatible_llm, insert_into_lightrag, Schema

    llm = openai_compatible_llm("https://api.openai.com/v1", API_KEY, "gpt-4o-mini")   # ou qualquer prompt -> str
    kb = build_knowledge_base(["./base"], llm=llm,
                              schema=None,          # None = o LLM induz o schema do domínio
                              lang="pt")
    print(kb.report)                                # órfãs, rejeições, cobertura, trechos ilegíveis
    kb.to_json("knowledge_base.json")

    await insert_into_lightrag(rag, kb)             # usa rag.ainsert_custom_kg, sem a extração nativa

Para corpus grande, `llm_workers=8` faz as chamadas de extração em paralelo.

### OpenRouter

`run_openrouter.py` compila arquivos com um modelo do OpenRouter e gera `grafo.html`, o JSON, o
payload do LightRAG e o GraphML. A chave vem da variável de ambiente, nunca do código:

    $env:OPENROUTER_API_KEY = "sk-or-..."
    python run_openrouter.py livro.pdf --saida out\livro --titulo "Grafo do livro" --foco "Personagem"

O modelo padrão é `deepseek/deepseek-v4.1-flash-1017` (troque com `OPENROUTER_MODEL`). As respostas
ficam em `<saida>/cache_llm.json`, então rodar de novo não repete as chamadas já pagas.

## Uso offline (sem LLM)

    kb = build_knowledge_base(["./base"], spacy_model="pt_core_news_sm",
                              schema=Schema(type_hints={r"^NF-e": "DocumentoFiscal"},
                                            glossary={"Simples Nacional": "RegimeTributario"}))

Tabelas e planilhas rendem o mesmo nos dois modos, porque não passam por LLM. O texto corrido rende
bem menos relações no modo offline.

## Vários documentos sobre o mesmo assunto

Quando arquivos diferentes (ou trechos soltos do mesmo arquivo) falam da mesma coisa com nomes
diferentes, ligue a consolidação:

    from kg_consolidate import llm_judge

    kb = build_knowledge_base(["./base"], llm=llm,
                              judge=llm_judge(llm),      # confirma fusões duvidosas
                              embed=minha_funcao_embed)  # opcional: candidatos por significado
    kb.report["consolidacao"]   # fusões (com motivo e sinais), recusados, bloqueados, sugestões
    kb.report["divergencias"]   # mesmo atributo com valores diferentes entre documentos

- Sem `judge`, só se funde o que a fonte declara ("X, também chamado de Y"; nome qualificado pelo
  tipo da coluna). O resto fica em `nao_julgados` como sugestão.
- Pares que a fonte mostra serem distintos nunca chegam ao juiz: linhas diferentes da mesma tabela,
  dois nomes ligados por uma relação, números diferentes no nome.
- A descrição de uma entidade citada em vários documentos traz um trecho por documento, e os
  atributos trazem a origem de cada valor. Valores conflitantes ficam lado a lado, sinalizados.
- Sem `consolidate`, `judge` ou `embed`, nada disso roda. `test_regression.py` confere que o
  resultado do Redpaper continua idêntico ao da versão anterior.

## Figuras, gráficos e diagramas

Passe uma função de visão para que cada figura seja lida por um modelo multimodal:

    from kg_compiler import openai_compatible_vision

    vision = openai_compatible_vision("https://api.openai.com/v1", API_KEY, "gpt-4o")
    kb = build_knowledge_base(["./base"], llm=llm, vision=vision, ocr_lang="por")
    kb.report["visao"]          # por figura: tabelas, ligações, quanto o OCR confirma, valores estimados

- De onde saem as figuras: imagens e desenhos vetoriais em PDF, imagens embutidas em DOCX e XLSX,
  e arquivos de imagem soltos. Gráficos nativos do Excel não são lidos (os dados já entram como tabela).
- O modelo devolve Markdown (ver `VISION_PROMPT`): tabela de dados para gráficos e linhas
  "Origem -> Destino: rótulo" para diagramas. Tabela e ligações entram no grafo sem outro LLM.
- Tudo que vem de figura fica com origem `vision` e aponta para o arquivo e a página.
- Valor estimado pelo eixo vem com "~". O OCR da mesma imagem é guardado como leitura independente.
- `vision_requires_confirmation=True` é o modo estrito: o que só o modelo de visão leu, e nem o OCR nem
  outro trecho da base confirma, é descartado. Barra invenção, mas perde dado quando o OCR é ruim.
- Qualquer função `(imagem_png: bytes, contexto: str) -> str` serve como `vision`.

## Falhas do LLM e arquivos grandes

- Erro de rede ou resposta sem JSON em um chunk não derruba a compilação: o chunk fica sem extração e
  aparece em `kb.report["falhas_de_llm"]` e `kb.report["erros_de_llm"]`. Se a chamada falhar em 5 chunks
  seguidos (chave inválida, serviço fora), a compilação para com o último erro.
- `openai_compatible_llm` e `openai_compatible_vision` repetem a chamada com espera crescente em 429,
  5xx, tempo esgotado e queda de conexão.
- Se a indução de schema falhar, a compilação segue com o schema padrão e avisa em
  `kb.report["falha_ao_induzir_schema"]`.
- Tabela maior que `max_table_chars` (padrão 6000) é dividida em partes, cada uma com a legenda e o
  cabeçalho. A evidência de cada linha continua apontando para a posição na tabela original.
- Em PDF, linha curta na borda da página com número de página só é removida se o resto do texto se
  repete em outra página, é aviso de direitos autorais ou não termina como frase. O que sai por essa
  regra fica em `kb.report["linhas_de_borda_removidas"]`.

## Próxima arquitetura

`docs/projeto_extracao_por_perfis.md` descreve a proposta de extração por perfis, com registro global
de entidades por coleção. É um projeto; nada dele está implementado.

## Arquivos

| Arquivo | O que é |
|---|---|
| `kg_compiler.py` | O pipeline e os adaptadores |
| `kg_consolidate.py` | Consolidação entre documentos: candidatos, travas, juiz, divergências |
| `kg_viz.py` | `export_html(kb, "grafo.html")`: página interativa do grafo |
| `run_openrouter.py` | Compila com um modelo do OpenRouter (chamadas em paralelo, cache em disco) e gera o HTML |
| `run_test.py` | Teste com o Redpaper REDP-5110 da IBM (amostra de 18 páginas do repositório do Docling) |
| `llm_replay.py` | Respostas de extração usadas no teste (ver nota abaixo) |
| `test_kg_compiler.py` | Validação contra alucinação, resolução de entidades e parsers por formato |
| `test_multidoc.py` | Mesmo assunto em 4 documentos (md, txt, xlsx, docx) com gabarito; `--lightrag` compara a recuperação |
| `test_visao.py` | Gráficos e diagramas em PDF, DOCX e PNG com gabarito; inclui um modelo que inventa |
| `make_corpus_visao.py` | Gera o corpus do teste de visão (também em `corpus_visao/`) |
| `medir.py` + `gabarito/` | Mede uma base compilada contra um gabarito (entidades, relações esperadas, perguntas, ruído) |
| `medir_precisao.py` | Sorteia relações com o trecho de origem para julgamento e calcula a precisão com intervalo de 95% |
| `kg_registry.py` + `test_registro.py` | Extração com registro de entidades (menções, registro, extração com a fatia do registro); tabelas entram sem LLM. Uso: `run_openrouter.py --registro` |
| `corpus_ponto_certo/` | Corpus sintético de negócio (regulamento, FAQ, planilha, ata) medido por `gabarito/ponto_certo.json` |
| `test_robustez.py` | Erros de rede e respostas fora do formato do LLM, tabelas grandes, linhas na borda da página (só biblioteca padrão) |
| `test_regression.py` | Compara o resultado do Redpaper com `baseline/` (versão anterior) |
| `kg_compiler_v1.py` | Versão anterior do pipeline, usada como braço "antes" no teste |
| `lightrag_check.py` | Insere em um LightRAG real e consulta o contexto |
| `resultado/` | Saídas do teste do Redpaper: JSON, payload do LightRAG, GraphML, CSV do Neo4j |
| `resultado_multidoc/` | Saídas do teste multi-documento: antes, depois, comparação, grafo |
| `resultado_visao/` | Saídas do teste de visão: com e sem visão, comparação, grafo |
| `baseline/` | Saídas da versão anterior, para a regressão |

## Nota sobre o teste

O ambiente de teste não tinha chave de API. No modo LLM, as respostas de extração foram escritas
pelo Claude a partir dos prompts reais do pipeline e reproduzidas por `ReplayLLM`. Elas passam pela
mesma validação e resolução que qualquer LLM passaria. `openai_compatible_llm` não foi executado
contra um endpoint real. No teste do LightRAG o embedding é léxico (hashing de n-gramas) e as
palavras-chave da consulta são passadas prontas, então ele valida formato, gravação e ligação
entidade–chunk, não a qualidade semântica da recuperação.

O corpus do teste multi-documento é sintético, escrito para o teste, e o juiz de fusão também é um
replay de respostas do Claude aos prompts reais. O caminho de embeddings rodou só com um vetor
léxico; similaridade semântica real não foi medida.

No teste de visão, as descrições das figuras foram escritas pelo Claude olhando as imagens que o
pipeline recortou. `openai_compatible_vision` não foi executado contra um endpoint real.
