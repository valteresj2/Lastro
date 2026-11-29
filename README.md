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
    python test_perfis.py
    python test_estado.py

## Uso rápido: linha de comando

`run_openrouter.py` compila um arquivo ou uma pasta com um modelo do [OpenRouter](https://openrouter.ai)
e grava o grafo em todos os formatos. A chave vem da variável de ambiente, nunca do código:

    $env:OPENROUTER_API_KEY = "sk-or-..."          # Linux/macOS: export OPENROUTER_API_KEY=...
    python run_openrouter.py livro.pdf --saida out\livro --titulo "Grafo do livro" --foco "Personagem"

A extração com registro de entidades é o padrão. A pasta de saída guarda o estado da base: rodar de
novo com um arquivo a mais processa só o arquivo novo.

    python run_openrouter.py novo.pdf --saida out\livro                                 # no dia seguinte
    python run_openrouter.py --saida out\livro --separar "Campos" "fazenda de Campos"   # desfaz uma fusão

| Opção | O que faz |
|---|---|
| `caminhos` | Arquivos ou pastas. Sem nenhum, recompila do estado gravado em `--saida` |
| `--saida` | Pasta da base (padrão `out`) |
| `--perfil` | `auto` (padrão; um roteador escolhe o perfil de cada documento), `generico`, ou o id de um perfil de `perfis/` |
| `--visao` | Lê gráficos e diagramas com um modelo multimodal |
| `--titulo`, `--foco` | Título da página HTML e entidade em destaque |
| `--sem-juiz` | Não consolida nomes diferentes da mesma entidade |
| `--separar A B`, `--unir A B` | Correção manual: nunca fundir, ou fundir sempre, estes dois nomes |
| `--manter NOME`, `--descartar NOME` | Correção manual: não descartar como palavra comum, ou tirar do registro |
| `--remover DOCUMENTO` | Tira um documento da base |
| `--refazer` | Ignora o estado e processa tudo de novo (as correções continuam valendo) |
| `--classico` | Usa o extrator anterior, um trecho por vez, sem registro |

Variáveis de ambiente: `OPENROUTER_MODEL` (padrão `deepseek/deepseek-v4.1-flash-1017`),
`OPENROUTER_MODEL_MENCOES` (modelo mais barato só para a coleta de menções), `OPENROUTER_MODEL_VISAO`
(modelo usado com `--visao`) e `OPENROUTER_WORKERS` (chamadas simultâneas, padrão 8).

O que fica na pasta de saída:

| Arquivo | Conteúdo |
|---|---|
| `grafo.html` | Página interativa: toque em um nó para ver o trecho que sustenta cada relação |
| `knowledge_base.json` | Trechos, entidades, relações, proveniência e relatório de qualidade |
| `lightrag_custom_kg.json` | Payload para `rag.ainsert_custom_kg` do LightRAG |
| `graph.graphml` | Para Gephi, yEd, NetworkX |
| `registro.json` | O estado da base: registro de entidades, decisões já tomadas, correções manuais e o que cada documento rendeu |
| `cache_llm.json` | Respostas do modelo: rodar de novo não repete chamadas já pagas |

## Gateway: página de governança e API de consulta

`lastro_gateway.py` sobe uma página para administrar bases de conhecimento e uma API para outras
plataformas consultarem cada base. Sem banco de dados, só usa a biblioteca padrão.

    $env:OPENROUTER_API_KEY = "sk-or-..."
    python lastro_gateway.py                  # http://127.0.0.1:8765

As variáveis também podem ficar em um arquivo `.env` ao lado do `lastro_gateway.py` (uma `NOME=valor`
por linha; o git ignora esse arquivo). O que já estiver no ambiente vale mais.

- **Space:** uma base com nome. Guarda os documentos, o grafo, o histórico e as chaves de acesso, em
  `spaces/<id>/`.
- **Fontes:** arquivos (arrastar ou escolher) e texto colado. Ao criar o space já com documentos, a
  base é compilada e o grafo é gerado. "Atualizar a base" processa só o que é novo ou mudou; remover
  um documento o tira do grafo na atualização seguinte.
- **Progresso:** enquanto a base é compilada, o space mostra o percentual, a etapa em curso ("Coletando
  as entidades citadas (120 de 319)") e os documentos que estão sendo transformados. O percentual é
  uma estimativa pelas etapas da compilação, com pesos fixos; não é uma previsão de tempo. Em Python,
  `compilar(..., progresso=funcao)` entrega os mesmos avanços. Na leitura de um PDF o leitor não informa
  a página em que está, então o avanço dessa etapa é estimado pelo tempo decorrido (0,6 s por página,
  medido em um livro de 258 páginas nesta máquina) e para em 95% da etapa até a leitura terminar.
- **Grafo:** a página interativa do space, com o trecho que sustenta cada relação.
- **Gateway:** o endereço do space e as chaves. A chave aparece uma vez e só o hash fica em disco;
  cada chave tem rótulo, contagem de uso e pode ser revogada.
- **Governança:** resultado da última compilação, portões de qualidade por documento, fusões de
  entidades, correções manuais e a trilha de auditoria (quem enviou o quê, cada compilação, cada
  chave, cada consulta).

Consulta de outra plataforma:

    curl -H "Authorization: Bearer SUA_CHAVE" "http://127.0.0.1:8765/v1/spaces/<id>/search?q=prazo+de+validade"

| Rota (`/v1/spaces/<id>`) | Devolve |
|---|---|
| `GET /search?q=...&limit=8` | Entidades, relações com o trecho e o documento de origem, e trechos |
| `GET /entities/<nome>` | Uma entidade com atributos, relações e fontes |
| `GET /graph` | Todas as entidades e relações, com proveniência |
| `GET /lightrag` | Payload para `ainsert_custom_kg` do LightRAG |

**Login e papéis.** O primeiro acesso à página cria o administrador; ele cria os outros usuários. Em
cada space, um usuário é:

| Papel | Pode |
|---|---|
| leitor | Ver documentos, grafo, resultado das compilações e trilha de auditoria |
| editor | O mesmo, mais enviar e remover documentos, atualizar a base e gravar correções |
| dono | O mesmo, mais emitir e revogar chaves, definir os membros e excluir o space |

Quem cria um space vira dono dele. O administrador tem papel de dono em todos e é o único que
gerencia usuários. Quem não é membro de um space não o vê. A senha fica gravada como hash scrypt com
sal; a sessão é um cookie `HttpOnly` e `SameSite=Strict` que dura 12 horas; cinco senhas erradas
travam o usuário por um minuto; trocar a senha encerra as outras sessões; e a trilha de auditoria
registra o usuário de cada ação.

### Banco de dados: PostgreSQL (opcional)

Sem `DATABASE_URL`, o gateway guarda tudo em arquivos dentro de `spaces/`. Com ela, passa a usar
PostgreSQL (`lastro_db.py`, que pede `pip install "psycopg[binary,pool]"`):

    # .env
    LASTRO_DB_PASSWORD=uma-senha-longa
    LASTRO_DB_PORT=5433
    DATABASE_URL=postgresql://lastro:uma-senha-longa@127.0.0.1:5433/lastro

    docker compose up -d              # sobe o Postgres do docker-compose.yml (imagem com pgvector)
    python lastro_db.py migrar        # copia para o banco o que estava em arquivos
    python lastro_gateway.py

| Onde | O que fica |
|---|---|
| Postgres, esquema `lastro` | Usuários, tokens, sessões, spaces, membros, chaves, auditoria e o grafo de cada space (`entidades`, `relacoes`, `trechos`) |
| Pasta `spaces/<id>/` | Os arquivos enviados (`docs/`) e as saídas da compilação (`base/`: estado entre execuções, JSON, GraphML, página do grafo) |

O que muda com o banco:

- **Busca:** `/search` e `consultar_space` usam a busca de texto do Postgres, com índice e com o radical
  da língua ("categorias" acha "categoria"), no lugar da comparação de palavras em memória. A língua
  vem de `LASTRO_DB_IDIOMA` (padrão `portuguese`). Continua sendo busca por palavras: a imagem traz o
  pgvector, mas o Lastro ainda não grava vetores.
- **Sessões:** ficam no banco, então reiniciar o gateway não desconecta ninguém.
- **Grafo:** a cada compilação o grafo do space é trocado no banco em uma só transação.

A migração pode rodar de novo: atualiza usuários e spaces, recarrega os grafos e só copia a auditoria
de um space que ainda não tem nenhuma no banco. Ela não apaga os arquivos de origem
(`space.json`, `auditoria.jsonl`, `_sistema/usuarios.json`); com o banco ligado o gateway deixa de
lê-los. Se o banco estiver fora do ar, o gateway não inicia, em vez de voltar aos arquivos em silêncio.

Limites: as travas de compilação e de gravação continuam dentro do processo, então ainda é um gateway
por banco, não vários. O estado da compilação (`registro.json`) e os documentos continuam em disco:
o backup precisa do banco e da pasta `spaces/`. Medido só no corpus de demonstração (17 entidades, 21
relações, 10 trechos), com 2 a 5 ms por consulta; não foi medido com grafos grandes.

### Servidor MCP: Claude, ChatGPT e outros assistentes

O gateway é também um servidor [MCP](https://modelcontextprotocol.io) em `/mcp` (transporte HTTP).
Com ele, um assistente lista os spaces, consulta um deles para responder a uma pergunta, cria spaces
e acrescenta conhecimento.

| Ferramenta | O que faz | Papel mínimo |
|---|---|---|
| `listar_spaces` | Lista os spaces a que o usuário tem acesso | — |
| `consultar_space` | Busca o que responde a uma pergunta, com o documento e o trecho de origem | leitor |
| `ver_entidade` | Mostra uma entidade com atributos, relações e fontes | leitor |
| `status_do_space` | Documentos e situação da base | leitor |
| `criar_space` | Cria um space novo; quem cria vira dono | — |
| `adicionar_conhecimento` | Grava um documento de texto no space e atualiza a base | editor |
| `atualizar_base` | Compila de novo o que mudou | editor |

A resposta é escrita pelo próprio assistente, a partir do que `consultar_space` devolve; o gateway não
chama um modelo para responder. Dois tipos de credencial:

- **Token pessoal** (`lastro_pat_...`, gerado em "Conectar por MCP" na página): age com os papéis do
  usuário em cada space.
- **Chave de acesso de um space** (aba Gateway): só as ferramentas de consulta, só naquele space.

Claude Code:

    claude mcp add --transport http lastro http://127.0.0.1:8765/mcp --header "Authorization: Bearer SEU_TOKEN"

Claude Desktop e outros clientes que iniciam um programa local usam a ponte `lastro_mcp.py`, que
repassa as mensagens ao gateway (ele precisa estar no ar):

    {"mcpServers": {"lastro": {"command": "python", "args": ["C:/caminho/Lastro/lastro_mcp.py"],
      "env": {"LASTRO_MCP_TOKEN": "SEU_TOKEN", "LASTRO_URL": "http://127.0.0.1:8765"}}}}

ChatGPT e Claude na web chamam o servidor pela internet: é preciso publicar o gateway em um endereço
HTTPS (proxy ou túnel). Quando o conector não deixa informar um cabeçalho, o token pode ir no fim do
endereço, `https://seu-dominio/mcp/SEU_TOKEN`; nesse formato ele aparece em históricos e registros de
acesso, então prefira a chave de um space, que só consulta.

O que não foi verificado: o servidor foi testado com chamadas JSON-RPC diretas e com a ponte stdio,
não com os aplicativos do Claude e do ChatGPT. Ele não implementa OAuth, que alguns conectores
exigem, nem o fluxo SSE do transporte; e, pelo MCP, só entra texto (arquivos entram pela página).
O que um assistente grava com `adicionar_conhecimento` vai para a base como qualquer documento: dê
token de editor só a quem pode alterar o space, e confira a trilha de auditoria, que marca o canal
`mcp`.

Limites desta versão:

- O servidor fala HTTP puro e escuta só em `127.0.0.1`. Para expor na rede, ponha na frente um proxy
  com HTTPS que envie `X-Forwarded-Proto: https` (o cookie passa a ser `Secure`). Sem HTTPS, senha e
  sessão trafegam em claro.
- Sem banco, as sessões ficam em memória: reiniciar o servidor desconecta todo mundo.
- Não há recuperação de senha por e-mail, segundo fator nem login por provedor externo (SSO). Quem
  esquece a senha pede ao administrador uma nova; se o único administrador esquecer a dele, é
  preciso apagar `spaces/_sistema/usuarios.json` (ou as linhas da tabela `usuarios`) e refazer o
  primeiro acesso.
- Até o primeiro acesso ser feito, qualquer pessoa que alcance a página pode criar o administrador.
- As chaves da API não têm validade, escopo por rota nem limite de requisições.
- A busca é por palavras, sem embeddings. Os únicos canais de entrada são arquivo e texto colado.

## Uso em Python

Qualquer função `prompt -> texto` serve como LLM. `openai_compatible_llm` cobre os serviços com API
no formato da OpenAI.

### A entrada única: `lastro.compilar`

    from kg_compiler import openai_compatible_llm, to_lightrag_custom_kg
    from lastro import compilar, corrigir, exportar

    llm = openai_compatible_llm("https://openrouter.ai/api/v1", API_KEY, "deepseek/deepseek-v4.1-flash-1017")

    kb = compilar(["./documentos"], llm=llm, saida="out/base")     # registro, perfis e consolidação
    print(kb.report)                    # rejeições, órfãs, cobertura, decisões do registro, chamadas por passo
    exportar(kb, "out/base", titulo="Minha base")                  # JSON, LightRAG, GraphML e página HTML
    payload = to_lightrag_custom_kg(kb, lang="pt")

`compilar` escolhe o modo: com `llm`, a extração com registro de entidades; sem `llm`, o modo offline
com spaCy. `modo="classico"` usa o extrator anterior, um trecho por vez. As funções de cada módulo
(`kg_registry.build_with_registry`, `kg_compiler.build_knowledge_base`) continuam disponíveis.

### Base que cresce: estado, correções e ingestão diária

Com `saida`, a base guarda em `registro.json` o que já foi feito, e a compilação seguinte parte dali.

    kb = compilar(["novo_contrato.pdf"], llm=llm, saida="out/base")   # só o arquivo novo vai ao modelo
    kb.report["ingestao"]                   # novos, alterados, sem mudança, mantidos do estado
    kb.report["chamadas_ao_llm_por_passo"]  # o que foi pago nesta execução
    kb.report["reaproveitado_do_estado"]    # o que veio da execução anterior

- **Só o que mudou volta ao modelo.** Arquivo com o mesmo conteúdo não é lido de novo, e os
  documentos de execuções anteriores continuam na base mesmo sem serem passados. A entidade de um
  arquivo novo é reconhecida como a mesma dos arquivos antigos, porque o registro é um só.
- **Mesmo documento, mesmo grafo.** As decisões do juiz e do portão ficam gravadas e não são
  perguntadas de novo. Sem isso, o modelo podia manter uma palavra em uma execução e descartar na
  seguinte.
- **Fusão errada se desfaz sem recompilar tudo.** As fusões ficam em `kb.report["registro"]` e em
  `kb.report["consolidacao"]`. Para desfazer uma:

      corrigir("out/base", "separar", "Campos", "fazenda de Campos")
      kb = compilar([], llm=llm, saida="out/base")      # recompila do estado, sem os arquivos

  Só os trechos que apontavam para a entidade desfeita são extraídos de novo. As outras correções
  são `unir`, `manter` (não descartar como palavra comum) e `descartar`. Correção manual vale mais
  que qualquer decisão do modelo e sobrevive a `refazer=True`.
- **Laço de cobertura.** Entidade que ficou sem nenhuma ligação volta ao modelo, com a pergunta
  dirigida a ela, nos trechos em que foi citada. O teto é 20% das chamadas do documento
  (`laco=0.2`; `laco=0` ou `--sem-laco` desliga). O resultado fica em
  `kb.report["laco_de_cobertura"]`.
- **Portões de qualidade.** `kb.report["portoes"]` traz, por documento, taxa de rejeição, relações
  por trecho, entidades sem ligação e trechos sem entidade; o que não passa vai para
  `kb.report["documentos_para_revisao"]`. Os limites são provisórios.
- **Modelo mais barato na coleta de menções:** `compilar(..., llm_mencoes=outro_llm)`. É o passo com
  mais chamadas e o mais simples.

No corpus Ponto Certo, compilar três documentos e acrescentar o quarto no dia seguinte fez 13
chamadas ao modelo no segundo dia, contra 30 da compilação dos quatro de uma vez (sem contar o juiz
da consolidação final). Os dois grafos
cobrem o gabarito do mesmo jeito, mas não são idênticos (16 entidades e 18 relações contra 17 e 21):
as decisões tomadas no primeiro dia são mantidas, e os trechos antigos não são lidos de novo.

Como funciona, em três passos:

1. **Coleta de menções:** por trecho, só os nomes das entidades.
2. **Registro:** os nomes são agrupados em entidades do documento inteiro, cada uma com um resumo. Um
   juiz decide os pares em que um nome contém o outro; um portão descarta palavras comuns.
3. **Extração:** cada trecho é lido junto com a fatia relevante do registro. Cada ponta de uma
   relação é uma menção literal do trecho mais o id da entidade, o que permite ligar "o pai" a Miguel
   sem inventar texto. Relação ligada por descrição recebe confiança menor e fica marcada.

Tabelas não passam por LLM: linhas e células entram no mesmo registro. Figuras também entram: com
`visao=`, a descrição que o modelo de visão escreve é lida como texto e as setas de um diagrama viram
relações com origem `vision`; sem ele, a figura só é ligada às entidades que o OCR dela cita.

Depois da extração, os predicados que saíram fora do vocabulário do perfil são comparados com ele uma
vez ("vive_em" vira "mora_em"); o que não tem equivalente fica como saiu. O mapa fica em
`kb.report["predicados"]["normalizados"]`.

### Perfis por tipo de documento

Um romance, um manual e um contrato pedem coisas diferentes do extrator. Em vez de um prompt para
cada caso, o Lastro usa **perfis**: arquivos JSON em `perfis/` que dizem quais tipos de entidade
existem, o que conta como entidade, que relações procurar e que predicados preferir. O código é o
mesmo para todos.

    kb = compilar(["./base"], llm=llm, perfil="auto")      # padrão: o roteador escolhe por documento
    kb = compilar(["./base"], llm=llm, perfil="tecnico")   # força um perfil
    kb.report["perfis"]        # perfil e confiança de cada documento
    kb.report["predicados"]    # quantas relações usam o vocabulário do perfil

Vêm três perfis: `narrativo`, `tecnico` e `negocio`. Para criar outro, copie um deles, ajuste os
campos e salve em `perfis/` com um `id` novo; todo tipo de entidade precisa apontar para um tipo da
ontologia de topo (Pessoa, Organização, Lugar, Evento, Documento, Produto, Conceito, Regra, Valor,
Outro). Quando o roteador não tem confiança, vale o perfil genérico.

Medido em documentos sintéticos, o perfil elevou as relações esperadas de 5/9 para 8/9 em um manual
técnico e de 5/6 para 6/6 em um contrato. No romance a cobertura ficou igual; o ganho ali foi só a
consistência dos predicados.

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
- PDF com páginas fora de ordem: se as páginas têm número impresso, voltam à ordem de leitura (a
  página do arquivo continua na proveniência). Sem número, quando os títulos numerados estão fora de
  sequência, cada página é lida sozinha e só leva o título que está nela, em vez de herdar o capítulo
  da página anterior do arquivo. O que foi feito fica em `kb.report["ordem_das_paginas"]`.
- Arquivo corrompido não derruba os outros: fica em `kb.report["ingestao"]["falharam"]`.

## Limitações conhecidas

- A base incremental não é idêntica à compilada de uma vez: as decisões já tomadas são mantidas e os
  trechos antigos só são extraídos de novo quando citam uma entidade nova ou apontam para uma
  entidade que foi partida. Use `--refazer` para recompilar tudo.
- Páginas fora de ordem e sem número impresso não voltam à ordem de leitura; elas só deixam de herdar
  o título errado.
- A normalização de predicados é uma decisão do modelo, gravada na primeira vez. Nos testes pequenos
  ela fez poucas trocas, algumas discutíveis; o efeito em um documento grande não foi medido.
- Figuras no caminho do registro foram testadas só com um modelo de visão simulado, e o modo estrito
  (`vision_requires_confirmation`) existe apenas no modo clássico.
- O modelo mais barato para a coleta de menções é uma opção; nenhum foi comparado.
- O laço de cobertura não foi medido com um modelo real: não se sabe quantas entidades ele liga nem
  a precisão das relações que acrescenta. Os limites dos portões não foram calibrados.
- Os gabaritos não foram revisados por uma pessoa, e falta medir um manual técnico e um contrato reais.

## Roteiro

`docs/projeto_extracao_por_perfis.md` descreve o projeto em seis fases. Estão feitas a fase 0
(gabarito e medição), a fase 1 (registro de entidades), a fase 2 (perfis e roteador) e a fase 4
(modo incremental e estado entre execuções). A fase 3, portões de qualidade com laço de cobertura,
está implementada e testada com LLM simulado, mas ainda não foi medida com um modelo real.

## Arquivos

| Arquivo | O que é |
|---|---|
| `kg_compiler.py` | Parsers, extração trecho a trecho, validação, resolução de entidades e adaptadores de saída |
| `kg_registry.py` | Extração com registro de entidades (menções, registro, extração com a fatia do registro) |
| `lastro.py` | A entrada única: `compilar`, `corrigir` e `exportar` |
| `lastro_gateway.py`, `gateway_ui.html`, `test_gateway.py` | Gateway: página de governança dos spaces, API de consulta com chave, servidor MCP e os testes |
| `lastro_mcp.py` | Ponte stdio para clientes MCP que iniciam um programa local |
| `lastro_db.py`, `docker-compose.yml` | Armazenamento do gateway em PostgreSQL: esquema, busca de texto, migração a partir dos arquivos e o contêiner do banco |
| `kg_estado.py` | O estado da base entre execuções: decisões, correções manuais e o que cada documento rendeu |
| `kg_perfis.py`, `perfis/` | Perfis de extração por tipo de documento e o roteador que escolhe um para cada arquivo |
| `corpus_fase2/` | Manual técnico e contrato sintéticos usados para medir os perfis |
| `kg_consolidate.py` | Consolidação entre documentos: candidatos, travas, juiz, divergências |
| `kg_viz.py` | `export_html(kb, "grafo.html")`: página interativa do grafo |
| `run_openrouter.py` | Linha de comando: compila com um modelo do OpenRouter e grava todos os formatos |
| `medir.py`, `medir_precisao.py` | Medição de cobertura contra gabarito e de precisão por amostragem |
| `gabarito/` | Gabaritos de *A Escrava Isaura* e do corpus Ponto Certo, e a linha de base medida |
| `corpus_ponto_certo/` | Corpus sintético de negócio: regulamento, FAQ, planilha e ata |
| `corpus_visao/`, `make_corpus_visao.py` | Corpus sintético do teste de visão |
| `test_robustez.py`, `test_registro.py`, `test_perfis.py`, `test_estado.py` | Testes sem chave de API e só com a biblioteca padrão e o próprio projeto |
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
