# Projeto: extração por perfis, com registro global de entidades

Situação: proposta, nada implementado. Escrito em 28/11/2026.

## 1. Resumo

Hoje a extração de texto é uma chamada de LLM por trecho, com um prompt único para qualquer documento.
A proposta troca isso por um pipeline fixo de passos especializados, em que tudo o que depende do
domínio fica num **perfil** (um arquivo de dados) e a identidade das entidades fica num **registro**
persistente por coleção. O validador contra a fonte continua sendo o árbitro final.

O objetivo é receber livros, documentação técnica e documentos de negócio no dia a dia sem editar
prompt nem código a cada tipo novo, e sem trocar precisão por cobertura.

## 2. O problema, com os números que temos

Primeira execução com LLM real: "A Escrava Isaura", 258 páginas, 268 trechos,
`deepseek/deepseek-v4.1-flash-1017` via OpenRouter.

| | Prompt permissivo | Prompt restritivo |
|---|---|---|
| Entidades | 251 | 83 |
| Relações | 432 | 166 |
| Entidades sem relação | 41,8% | 54,2% |
| Maior componente | 135 | 35 |
| Nós genéricos ("pai" com 58 ligações) | sim | não |
| Isaura e Elvira no mesmo nó | não | sim |

As duas rodadas erraram em direções opostas pelo mesmo motivo: a chamada vê só um trecho de até
1.400 caracteres e precisa, sozinha, achar entidades, decidir a quem "o pai" se refere, extrair
relações e escolher apelidos. A informação que falta para resolver "o pai" está em outro trecho.
Nenhuma redação de prompt resolve isso.

Outros limites do desenho atual que este projeto ataca:

- **Regras de domínio no código:** o prompt e as heurísticas foram escritos pensando num manual
  técnico; um romance mostrou cinco defeitos novos.
- **Sem modo incremental:** acrescentar um arquivo exige recompilar tudo.
- **Ajuste às cegas:** não há gabarito; a perda de cobertura da segunda rodada só apareceu na contagem.
- **Consolidação lenta:** levou a maior parte dos 16 minutos da primeira rodada, com 251 entidades.

## 3. Objetivos e o que fica de fora

Objetivos:

1. Um documento de tipo novo entra sem mudança de código.
2. Referência genérica ("o pai", "a empresa", "o sistema") é ligada à entidade certa quando o corpus
   permite, e fica marcada como não resolvida quando não permite. Nunca vira nó genérico, nunca some.
3. Acrescentar documentos a uma coleção não recompila os anteriores.
4. Cada mudança no pipeline é medida contra um gabarito.
5. Toda afirmação do grafo continua apontando para arquivo, página e trecho literal.

Fora do escopo:

- Agentes autônomos conversando livremente. Os passos com LLM propõem; a ordem e o orçamento são fixos.
- Trocar o parser de PDF, a extração de tabelas ou a etapa de visão.
- Qualidade da recuperação dentro do LightRAG (o projeto entrega o grafo; a medição de respostas usa
  o LightRAG como está).

## 4. Visão geral

```
arquivo novo
   │
   ▼
parsing e chunking ─────────────── (como hoje: kg_compiler.py)
   │
   ▼
1. roteador ───────► escolhe um perfil na biblioteca, ou manda induzir um
   │
   ▼
2. coleta de menções ─► por trecho, barata: só nomes e descrições, com o trecho literal
   │
   ▼
3. registro ────────► agrupa menções em entidades; resolve contra o registro da coleção
   │
   ▼
4. extratores ──────► por trecho, com a fatia do registro; os que o perfil ligar, em paralelo
   │
   ▼
validador contra a fonte ───────── (como hoje, estendido para menções)
   │
   ▼
5. portões de qualidade ─► métricas; se ruins, laço de cobertura com orçamento fixo
   │
   ▼
KnowledgeBase da coleção ► adaptadores (LightRAG, GraphML, Neo4j, JSON)
```

Tabelas e figuras seguem o caminho atual (`TableExtractor`, `apply_vision`) e entram no registro pelo
passo 3, como qualquer outra menção.

## 5. O que é fixo e o que é dado

**Fixo, igual para qualquer documento:**

- o modelo de dados (seção 6);
- o validador: nome da menção e evidência precisam estar literalmente no trecho;
- as métricas de qualidade e os limites dos portões;
- a ordem dos passos e o orçamento de chamadas.

**Dado, guardado no perfil:**

- tipos de entidade e de relação do domínio, cada um mapeado para a ontologia de topo;
- o que conta como entidade e o que conta como apelido naquele tipo de documento;
- quais extratores rodar;
- exemplos de extração.

## 6. Modelo de dados

Acréscimos ao que existe em `kg_compiler.py`:

```python
@dataclass
class Mention:                 # novo: uma citação no texto, antes de saber quem é
    text: str                  # como está no trecho ("o pai", "Miguel", "siô Miguel")
    kind: str                  # name | description | pronoun
    chunk_id: str
    evidence: str              # frase literal
    entity_id: str | None      # preenchido pelo registro; None = não resolvida
    resolved_by: str = ""      # literal | registry | judge

@dataclass
class RegistryEntry:           # novo: uma entidade da coleção
    id: str                    # estável entre execuções
    name: str                  # nome canônico
    names: list[str]           # nomes próprios e apelidos exclusivos
    top_type: str              # ontologia de topo
    type: str                  # tipo do perfil
    summary: str               # duas ou três frases, para dar contexto aos extratores
    docs: list[str]
```

`Entity` e `Relation` não mudam. Uma relação passa a guardar, na proveniência, a menção que a
sustenta. A diferença essencial em relação a hoje: o validador exige que a **menção** esteja no
trecho, não que o **nome canônico** esteja. É isso que permite ligar "o pai" a Miguel sem inventar
texto.

**Ontologia de topo** (fixa, pequena): Pessoa, Organização, Lugar, Documento, Evento, Conceito,
Regra, Valor, Produto, Outro. Todo tipo de perfil aponta para uma delas, para que o grafo de várias
coleções continue consultável.

## 7. Perfil

Um arquivo por perfil em `perfis/`, versionado no git e editável à mão.

```yaml
id: narrativo-ficcao
versao: 1
familia: narrativo
descricao: Romances e contos; personagens, lugares e acontecimentos.
tipos_de_entidade:
  Personagem: Pessoa
  Lugar: Lugar
  Acontecimento: Evento
  Objeto: Outro
tipos_de_relacao: [parente_de, senhor_de, ama, persegue, mora_em, viaja_para, participa_de]
entidade_e: Quem ou o que tem nome próprio ou papel recorrente na história.
apelido_e: Outro nome próprio, nome falso ou apelido exclusivo. Nunca tratamento ou parentesco.
extratores: [relacoes_entre_pessoas, lugares_e_eventos, atributos]
exemplos: []        # preenchido com extrações validadas
```

Famílias iniciais: `narrativo`, `tecnico`, `negocio`. Um perfil novo é induzido por LLM a partir de
uma amostra (extensão do `induce_schema` atual) e fica marcado como `rascunho` até alguém revisar ou
até passar nos portões em três documentos.

## 8. Os passos

### 8.1 Roteador

- **Entrada:** amostra do documento (títulos, primeiros trechos, proporção de tabelas e diálogos).
- **Saída:** id de um perfil, com confiança; ou pedido de indução.
- **Granularidade:** por documento. Por seção só quando o documento tem partes de famílias diferentes
  (um relatório com anexo contratual).
- **Modelo:** barato. Uma chamada por documento.
- **Falha:** confiança baixa usa o perfil genérico (o prompt atual) e marca o documento para revisão.

### 8.2 Coleta de menções

- Uma chamada por trecho, pedindo só a lista de menções com tipo e frase literal. Sem relações.
- Prompt curto e igual para todos os perfis, a não ser pelas definições `entidade_e` e `apelido_e`.
- Passa pelo validador: menção que não está no trecho é rejeitada.

### 8.3 Registro

- Agrupa as menções do tipo `name` em entidades, usando o que já existe: chave normalizada, siglas,
  similaridade com trava de dígitos, apelido não ambíguo, e o juiz para os casos duvidosos.
- Resolve cada entidade nova contra o registro da coleção: mesma chave ou juiz. Só então cria entrada.
- Gera o `summary` de cada entidade com uma chamada, a partir das frases de evidência.
- Menções `description` e `pronoun` não são resolvidas aqui; ficam para o passo 4, que tem o trecho.
- **Persistência:** `colecoes/<nome>/registro.json`. O escopo por coleção impede que entidades de
  domínios diferentes com o mesmo nome se misturem.

### 8.4 Extratores especializados

- Cada trecho recebe: o texto, as definições do perfil e a **fatia do registro** (entidades cujos
  nomes aparecem no trecho, mais as mais citadas do documento, até um limite de tamanho).
- O extrator devolve relações e atributos em que cada ponta é `{mencao, entity_id}`. Para uma menção
  genérica, ele escolhe um `entity_id` da fatia ou devolve `null`.
- Catálogo inicial:

| Extrator | Para que serve | Famílias |
|---|---|---|
| `relacoes_entre_pessoas` | parentesco, posse, afeto, conflito, hierarquia | narrativo, negócio |
| `lugares_e_eventos` | onde e quando; quem participa | narrativo, negócio |
| `definicoes_e_termos` | "X é...", siglas, sinônimos | técnico |
| `procedimentos` | passos, pré-requisitos, quem executa | técnico |
| `obrigacoes_e_prazos` | quem deve o quê, até quando, sob que condição | negócio |
| `atributos` | valores, datas, limites | todas |

- Os extratores de um trecho rodam em paralelo (`llm_workers` já existe).
- Menção resolvida por `registry` fica com confiança menor que a resolvida por nome literal, e o
  relatório mostra a proporção de cada uma.

### 8.5 Portões de qualidade e laço de cobertura

Métricas por documento, todas já calculáveis com o relatório atual ou com pouco acréscimo:

| Métrica | Sinal de problema |
|---|---|
| Taxa de rejeição do validador | alta: o modelo está inventando |
| Relações por trecho de texto | baixa: cobertura ruim |
| Entidades do registro sem relação | alta: extratores não cobrem o tipo |
| Menções genéricas não resolvidas | alta: registro pobre ou fatia mal escolhida |
| Trechos sem nenhuma entidade | alta: perfil errado |

Os limites são calibrados com o gabarito, não escolhidos de antemão.

Quando um portão falha, o orquestrador redespacha chamadas dirigidas, por exemplo: "Recife aparece em
12 trechos e não tem ligação; extraia só relações de Recife nesses trechos". Orçamento: no máximo 20%
das chamadas do documento. Se continuar ruim, o documento é marcado para revisão e o perfil ganha um
ponto de reprovação; três pontos devolvem o perfil a `rascunho`.

## 9. Modo incremental

- O cache por trecho (impressão digital de trecho + perfil + versão do passo) evita repetir chamadas.
- Um documento novo roda os passos 1 a 5 só para os seus trechos, contra o registro existente.
- A consolidação atual (`kg_consolidate.py`) deixa de comparar tudo com tudo: o registro já faz a
  resolução na entrada. Ela fica como verificação periódica da coleção inteira.
- Remover ou trocar um documento apaga as menções dele; entidade do registro sem nenhuma menção sai.

## 10. Medição

Sem gabarito, este projeto repete o ajuste às cegas. Por isso a medição vem antes do código novo.

- **Gabarito por família**, não por documento. Para cada uma das três famílias, um documento de
  referência com:
  - cerca de 40 perguntas com resposta e trecho de origem;
  - a lista das entidades principais com seus nomes alternativos;
  - cerca de 50 relações esperadas entre elas.
- As perguntas são geradas por um modelo mais forte e conferidas por uma pessoa por amostragem.
- **Medidas:** precisão e cobertura das relações esperadas; pureza das entidades (nenhum nó junta duas
  entidades do gabarito; nenhuma entidade do gabarito está em dois nós); acerto das respostas no
  LightRAG, comparado com a extração nativa do LightRAG sobre o mesmo documento.
- O primeiro documento de referência é "A Escrava Isaura", e as duas rodadas já feitas servem de
  linha de base.

### Linha de base (fase 0, feita em 28/11/2026)

Gabarito em `gabarito/escrava_isaura.json`: 22 entidades, 44 relações e 30 perguntas, cada item com o
trecho literal do livro (o script confere os trechos antes de medir). Escrito pelo Claude e ainda não
revisado por uma pessoa. Medição com `python medir.py`; resultado completo em
`gabarito/linha_de_base_escrava_isaura.json`.

| | Prompt permissivo (`escrava_isaura_v1`) | Prompt restritivo (`escrava_isaura`) |
|---|---|---|
| Entidades / relações no grafo | 251 / 432 | 83 / 166 |
| Entidades do gabarito com nó | 22/22 | 21/22 |
| Entidades partidas em vários nós | 5 | 2 |
| Nós que juntam duas entidades | 0 | 0 |
| Relações esperadas encontradas | 25/44 (57%) | 23/44 (52%) |
| Perguntas cobertas (aproximação) | 22/30 (73%) | 21/30 (70%) |
| Nós de ruído (grau 10 ou mais, fora do gabarito) | 3 | 0 |

O que a medição mostra:

- **O prompt restritivo perdeu pouco do que importa.** Com 62% menos relações, encontra quase as
  mesmas relações esperadas (23 contra 25) e elimina o ruído e três das cinco entidades partidas.
- **O buraco das duas versões é o mesmo: lugares.** O gabarito tem 16 relações que envolvem um lugar
  (Recife, Campos, a fazenda, Santo Antônio, a corte, o Paraíba) e nenhuma das duas versões encontrou
  nenhuma delas. As personagens têm nó, os lugares têm nó, e a ligação entre eles não foi extraída.
  Das 28 relações sem lugar, a versão permissiva encontra 25 e a restritiva 23.
- **Fatos pontuais também faltam:** quantias, o reinado, o documento lido no baile.

Consequência para as fases: a meta da fase 1 passa a ser medida por estes números (relações esperadas
acima de 57%, nenhuma entidade partida, nenhum nó de ruído), e o extrator de lugares e eventos, que
estava na fase 5 como opcional, tem justificativa medida para entrar antes.

Limites da medição: o gabarito não é exaustivo, então mede cobertura e pureza, não a precisão do grafo
inteiro; a coluna de perguntas é uma aproximação pelo grafo, não respostas do LightRAG.

### Resultado da fase 1 (28/11/2026)

`kg_registry.py` (menções, registro por coleção, extrator que recebe a fatia do registro), rodado com
`run_openrouter.py --registro` no mesmo livro e no mesmo modelo. Saída em `out/escrava_isaura_f1/`.

| Medida | Permissivo | Restritivo | Fase 1 |
|---|---|---|---|
| Entidades / relações no grafo | 251 / 432 | 83 / 166 | 266 / 1130 |
| Entidades do gabarito com nó | 22/22 | 21/22 | 22/22 |
| Entidades partidas | 5 | 2 | 3 |
| Nós que juntam duas entidades | 0 | 0 | 0 |
| Relações esperadas encontradas | 25/44 (57%) | 23/44 (52%) | 39/44 (89%) |
| Perguntas cobertas (aproximação) | 22/30 | 21/30 | 27/30 |
| Nós de ruído | 3 | 0 | 8 |
| Chamadas ao modelo | cerca de 270 | cerca de 270 | 634 |

Contra as três metas: relações esperadas acima de 57%, **atingida** (89%); nenhuma entidade partida,
**não atingida** (3); nenhum nó de ruído, **não atingida** (8, pior que a linha de base).

- **O que melhorou.** Das 16 relações de lugar, que estavam em 0, 13 foram encontradas. 615 das 1345
  pontas de relação foram ligadas por descrição ("o pai", "sua senhora", "a rapariga") e nenhum nó
  mistura duas entidades. Isaura e Elvira, o comendador e "pai", a fazenda e seus nomes viraram um nó só.
- **O que piorou.** A coleta de menções registra substantivos comuns: 206 dos 266 nós têm nome em
  minúscula ("casa", "escrava", "salão", "liberdade", "alma", "fugir") e 593 das 1130 relações tocam
  um deles. O prompt de menções não tem a regra que o prompt restritivo tinha.
- **Partidas que restam.** "Leôncio" e "Leôncio Gomes da Fonseca", "Campos" e "vila de Campos",
  "Rio de Janeiro" e "corte". As duas primeiras são contenção de nome que o juiz não fundiu; a
  terceira exige conhecimento que não está no nome.
- **Relações ainda ausentes (5):** a promessa de alforria por dez contos, Campos à margem do Paraíba,
  o anúncio que descreve Isaura, e as duas da chácara em Santo Antônio.

Limites desta medição: a medida de relação aceita qualquer ligação entre as duas entidades, então um
grafo com 2,6 vezes mais relações acerta mais também por densidade; a precisão das 1130 relações não
foi medida. Numa amostra de 30 relações resolvidas por descrição, lidas uma a uma, a maioria confere
com a evidência e algumas não puderam ser confirmadas sem o contexto do capítulo. O custo foi 2,3 vezes
o número de chamadas e 61 minutos de relógio.

Pelo critério de parada, a fase 1 melhorou os números e o projeto segue. Antes da fase 2, dois ajustes
na própria fase 1: a regra contra substantivos comuns na coleta de menções (ou um portão que só mantém
nome comum quando ele tem nome próprio ou é citado em vários capítulos), e o juiz do registro para as
contenções que sobraram.

### Fase 1 com o portão do registro (28/11/2026)

Quatro mudanças em `kg_registry.py`, medidas em `out/escrava_isaura_f1d/`:

1. **Portão do registro.** Cada entrada sem nome próprio (nenhuma palavra com maiúscula ou dígito) é
   classificada pelo modelo, em lotes de 25: palavra comum (descartada), item específico (fica) ou
   outro modo de chamar uma entidade com nome (fundida). Dez chamadas no livro. As decisões ficam no
   relatório, em `registro`.
2. **Guarda contra fusão ambígua.** Palavra contida em dois ou mais nomes diferentes ("casa" em "casa
   de Isaura" e "casa de Álvaro") não é fundida a nenhum; é descartada.
3. **Juiz do registro.** O prompt diz que nome completo e nome curto, ou o nome com e sem a palavra
   de categoria, são a mesma entidade. O par "Campos" e "vila de Campos" nem chegava ao juiz, porque a
   chave do `kg_compiler` tira o plural só da última palavra; a comparação agora ignora o "s" final.
4. **Nome do nó.** O nome próprio vence a descrição mais frequente ("Rio de Janeiro", não "corte").

| Medida | Restritivo | Fase 1 | Fase 1 com portão |
|---|---|---|---|
| Entidades / relações no grafo | 83 / 166 | 266 / 1130 | 138 / 772 |
| Entidades do gabarito com nó | 21/22 | 22/22 | 22/22 |
| Entidades partidas | 2 | 3 | 1 |
| Nós que juntam duas entidades | 0 | 0 | 0 |
| Relações esperadas encontradas | 23/44 (52%) | 39/44 (89%) | 39/44 (89%) |
| Perguntas cobertas (aproximação) | 21/30 | 27/30 | 28/30 |
| Nós de ruído | 0 | 8 | 3 |
| Nós com nome comum | não medido | 206 de 266 | 80 de 138 |

O portão descartou 143 das 236 entradas sem nome próprio e a cobertura ficou igual com 32% menos
relações. O que resta:

- **Entidade partida (1):** "Campos" e "Campos de Goitacases". O juiz recusou; o texto fala do
  município e da vila, e o gabarito trata os dois como um lugar só. É discutível qual está certo.
- **Nós de ruído (3):** "carta", "papel" e "casamento de Leôncio". O terceiro é um erro de fusão: o
  juiz juntou a palavra solta "casamento" a "casamento de Leôncio", e o nó recebe também o casamento
  de Isaura com Belchior. A guarda do item 2 vale para o portão, não para o juiz; estender a ela é o
  próximo ajuste.
- **O portão varia entre execuções.** "carta" foi descartada numa rodada e mantida em outra, e a
  contagem de relações esperadas oscilou entre 39 e 40. Diferenças de um ponto nesta medida são ruído.
- **Precisão ainda não medida.** Numa amostra de 30 relações resolvidas por descrição, 2 ou 3 parecem
  erradas (as do nó "casamento de Leôncio" e uma autoria de carta atribuída a Álvaro).

Custo no livro: 641 chamadas com tudo novo; uma segunda execução sem mudança de código sai do cache.

### Guarda também no juiz (28/11/2026)

Quando o juiz aceita uma palavra comum como igual a um nome que a contém e recusa para outro
("casamento" igual a "casamento de Leôncio", mas não a "casamento de seu filho"), a palavra não nomeia
uma coisa só: não é fundida a nenhum e sai do registro. Quando ele aceita para todos ("fazenda"), a
fusão vale. No livro saíram por essa regra "casamento", "salão" e "sala" (juiz), "casa" e "rio" (portão).

Medição em `out/escrava_isaura_f1e/`: 141 entidades, 775 relações, 22/22 entidades do gabarito,
relações esperadas 40/44 (91%), perguntas 28/30, 1 entidade partida ("Campos" e "Campos de
Goitacases", a mesma de antes), nenhum nó misturando entidades, 1 nó de ruído ("carta", 17 ligações,
que o portão classificou como item específico). A diferença de 39 para 40 relações está dentro da
variação entre rodadas. A precisão das relações continua sem medida.

### Precisão, tabelas e segundo conjunto de teste (29/11/2026)

**Precisão por amostragem.** `medir_precisao.py` sorteia pares (relação, evidência) na proporção de
cada método, grava cada um com o trecho de origem e, depois do julgamento, calcula a precisão com
intervalo de 95%. O julgamento foi feito por dois agentes Claude independentes, um por amostra, que
não conheciam os resultados anteriores. Não é julgamento humano.

| Grafo do livro | Amostra | Certas | Precisão | Intervalo de 95% |
|---|---|---|---|---|
| Prompt restritivo (`out/escrava_isaura`) | 60 | 58 | 96,7% | 88,6 a 99,1 |
| Registro (`out/escrava_isaura_f1e`) | 100 | 96 | 96,0% | 90,2 a 98,4 |
| só relações por nome | 51 | 49 | 96,1% | 86,8 a 98,9 |
| só relações por descrição | 49 | 47 | 95,9% | 86,3 a 98,9 |

O registro multiplicou as relações por 4,7 (166 para 775) sem perda mensurável de precisão, e ligar
uma ponta por descrição ("o pai", "sua senhora") erra tanto quanto ligar por nome. Os quatro erros:
falante trocado em trecho que junta duas cenas (2), nó fundido com outro de nome igual (1), calúnia de
uma personagem tratada como fato (1). Com um critério mais duro, que também reprova predicado vago e
descrição que não bate com o trecho, o agente estimou 89%. As amostras ficam em `out/precisao/`.

**Tabelas no registro.** As tabelas não passam por LLM: o `TableExtractor` do `kg_compiler` lê linhas
e células, e os nomes das linhas e colunas entram no registro como menções. A linha "Banco Litoral" da
planilha e o "Banco Litoral" do texto viram um nó só; célula numérica vira atributo com a coordenada;
célula que é entidade do registro vira relação. Dado de tabela não passa pelo portão de palavras
comuns. Figuras continuam fora deste caminho.

**Consolidação depois do registro.** O registro só compara nomes em que um contém o outro. Nomes sem
palavra em comum ("nível Gold" e "Categoria Ouro") ficam para `kg_consolidate`, que agora roda depois
do registro em `run_openrouter.py --registro` (desligável com `--sem-juiz`). No corpus de negócio ele
fundiu Ouro com Gold e Prata com Silver pelos valores iguais que vieram da planilha e do texto. No
livro fez três fusões, entre elas "Campos" com "Campos de Goitacases", e a medição ficou em 22/22
entidades, nenhuma partida, 40/44 relações, 28/30 perguntas, 1 nó de ruído (`out/escrava_isaura_f1f`).

**Segundo conjunto: Ponto Certo** (`corpus_ponto_certo/`, `gabarito/ponto_certo.json`). Regulamento,
FAQ, planilha e ata de um programa de fidelidade fictício, com nomes diferentes para a mesma coisa.
É o corpus sintético de `test_multidoc.py`: pequeno (8 trechos de texto, 2 tabelas) e escrito por nós.

| Medida | Pipeline antigo | Registro |
|---|---|---|
| Entidades do gabarito com nó | 10/13 | 12/13 |
| Entidades partidas | 1 | 1 |
| Nós que juntam duas entidades | 0 | 0 |
| Relações esperadas encontradas | 6/9 | 5/9 |
| Perguntas cobertas (aproximação) | 11/14 | 12/14 |

Leitura: o registro acha mais entidades e responde às três perguntas que só a planilha responde, mas
aqui não ganha em relações. Dois motivos vistos no grafo: ele cria nós intermediários ("renovação",
"cartão de crédito vinculado ao Programa...") e liga as entidades por meio deles, o que a medida de
ligação direta não conta; e "time de Marketing" não foi fundido a "Diretoria de Marketing" por nenhum
dos dois caminhos. Com 9 relações, cada uma vale 11 pontos: o conjunto serve para achar defeitos, não
para comparar percentuais. O critério da fase 2 (um manual técnico e um contrato reais) continua sem
documento para medir.

### Resultado da fase 2: perfis e roteador (29/11/2026)

**O que foi feito.** `kg_perfis.py` e a pasta `perfis/`, com três perfis escritos à mão
(`narrativo`, `tecnico`, `negocio`) em JSON, não YAML, para não acrescentar dependência. Um perfil
define: tipos de entidade (cada um apontando para a ontologia de topo), predicados preferidos, o que
conta como entidade e como outro nome, o que o extrator deve procurar e se papel ou cargo é entidade.
O pipeline é o mesmo; o perfil só muda o texto dos prompts de menções, do portão e da extração. O
perfil `generico` fica no código e reproduz exatamente os prompts anteriores (conferido: as mesmas
chamadas saem do cache).

O roteador faz uma chamada por documento, com títulos e o início do texto, e devolve um perfil com
confiança. Confiança abaixo de 0,6, perfil inexistente, falha do modelo ou documento sem texto caem no
genérico. Uso: `run_openrouter.py --registro --perfil auto|generico|<id>` (padrão `auto`).

**Roteamento.** Nos sete documentos com texto, o roteador escolheu o perfil esperado, com confiança
entre 0,85 e 0,99: narrativo para o livro, técnico para o manual, negócio para o contrato e para o
regulamento, o FAQ e a ata do Ponto Certo.

**Medição, perfil genérico contra perfil escolhido pelo roteador:**

| Documento | Medida | Genérico | Com perfil |
|---|---|---|---|
| Manual técnico (sintético) | entidades / relações / perguntas | 14/16, 5/9, 5/9 | 16/16, 8/9, 8/9 |
| Contrato (sintético) | entidades / relações / perguntas | 9/10, 5/6, 7/8 | 10/10, 6/6, 8/8 |
| Ponto Certo (sintético) | entidades / relações / perguntas | 13/13, 5/9, 12/14 | 13/13, 8/9, 14/14 |
| | entidades partidas | 1 | 0 |
| A Escrava Isaura | entidades / relações / perguntas | 22/22, 40/44, 28/30 | 22/22, 40/44, 26/30 |
| | relações no grafo | 774 | 555 |
| | predicados distintos | 573 | 235 |

Relações que usam o vocabulário de predicados do perfil: 86% no contrato, 71% no Ponto Certo e no
manual, 39% no livro.

**Leitura.**

- Nos documentos técnicos e de negócio o perfil ganha, e o ganho vem de duas coisas: papéis
  ("administrador de backup", "CONTRATADA") passam a ser entidades, e o foco do extrator aponta para
  dependência, responsabilidade e obrigação em vez de parentesco e lugar.
- No livro o perfil não melhora a cobertura. As relações esperadas ficaram iguais, duas perguntas
  sobre objetos (o piano, a fortuna) deixaram de ser cobertas e o grafo tem 28% menos relações. Não
  foi medido se as relações que saíram eram erradas ou certas. O ganho ali é só a consistência dos
  predicados.
- Critério da fase ("um manual técnico e um contrato passam sem mudança de código"): cumprido no
  sentido do mecanismo, com ressalvas. Os dois documentos são sintéticos, curtos e escritos pelo mesmo
  autor do gabarito. E a opção de papéis foi criada depois de ver o primeiro resultado do manual, em
  que os perfis empatavam com o genérico; parte do ganho é ajuste ao próprio teste.

**Duas mudanças que valem para qualquer perfil:** entidade com nome próprio fica no grafo mesmo sem
relação (antes saía se fosse citada em um trecho só), e `kg_consolidate` preserva os campos novos do
relatório (`perfis`, `predicados`).

**Pendente:** medir com um manual e um contrato reais; medir a precisão com perfil; indução de perfil
novo e exemplos acumulados (fase 5); o perfil é por documento, não por seção.

### Buracos fechados, estabilidade e ingestão diária (29/11/2026)

O que entrou (`kg_estado.py`, `lastro.py`, mudanças em `kg_registry.py`, `kg_compiler.py` e
`kg_consolidate.py`; 31 verificações em `test_estado.py`, com LLM falso):

- **Um caminho só.** `lastro.compilar` é a entrada única e o registro é o padrão; `--classico` mantém o
  extrator anterior.
- **Figuras no registro.** Com modelo de visão, a descrição é lida como texto e as setas viram relações
  com origem `vision`; sem ele, a figura é ligada às entidades que o OCR cita. Testado só com um modelo
  de visão falso sobre `corpus_visao/organograma.png`; o modo estrito (`vision_requires_confirmation`)
  não existe neste caminho.
- **Predicados.** Predicado fora do vocabulário do perfil é comparado com ele uma vez, e a resposta
  fica gravada.
- **Estado (`registro.json`).** Decisões do juiz, do portão, dos resumos, dos predicados e do juiz da
  consolidação; correções manuais (separar, unir, manter, descartar); e, por documento, trechos,
  menções e resposta da extração de cada trecho.
- **Ordem das páginas.** Reordenação pelo número impresso; sem número, páginas isoladas quando os
  títulos numerados estão fora de sequência.
- **Arquivo corrompido** não derruba os outros.

Medido com o modelo real (`deepseek/deepseek-v4.1-flash-1017`):

| Corpus | Medida | Fase 2 | Agora |
|---|---|---|---|
| Ponto Certo, de uma vez | entidades / relações | 17 / 21 | 17 / 21 |
| | relações esperadas, perguntas | 8/9, 14/14 | 8/9, 14/14 |
| | segunda execução | repetia o portão | 0 chamadas, mesmo grafo |
| Ponto Certo, 3 documentos + 1 no dia seguinte | chamadas no segundo dia | — | 13 (contra 30 de uma vez) |
| | entidades / relações | — | 16 / 18 |
| | relações esperadas, perguntas | — | 8/9, 14/14 |
| Manual | relações esperadas, perguntas | 8/9, 8/9 | 8/9, 8/9 |
| Contrato | relações esperadas, perguntas | 6/6, 8/8 | 6/6, 8/8 |

Leitura:

- O incremental não dá o mesmo grafo da compilação de uma vez (16/18 contra 17/21), embora cubra o
  gabarito igual. Motivos: as decisões do primeiro dia são mantidas (o portão descartou "participante"
  quando só havia três documentos) e os trechos antigos não são extraídos de novo, a menos que citem
  uma entidade nova ou apontem para uma entidade que foi partida.
- A normalização de predicados quase não mexeu nos corpora pequenos (um predicado em cada), e duas das
  trocas eram discutíveis ("pontua_em" para "participa_de", "define" para "configura"). O prompt foi
  endurecido depois disso e **não foi medido de novo**. No livro, onde havia 235 predicados distintos,
  o efeito não foi medido.
- Páginas fora de ordem, medido sem LLM contra o PDF em ordem: no PDF embaralhado (páginas soltas, sem
  número impresso), 232 de 264 trechos tinham o capítulo errado e 160 juntavam páginas que não são
  vizinhas. Com as páginas isoladas: 319 trechos, 0 com capítulo errado, 24 com o capítulo certo e 295
  sem capítulo. A ordem de leitura não é recuperada; só deixa de haver contexto falso.
- Reordenação por número impresso: conferida em um PDF de 8 páginas gerado e embaralhado para o teste.

**Não feito:**

- A compilação do livro com as mudanças parou no portão com erro 402 do OpenRouter (créditos). Faltam
  a cobertura do livro com páginas isoladas, o efeito da normalização de predicados e a repetição
  idêntica em um documento grande.
- Modelo mais barato na coleta de menções: a opção existe, mas nenhum modelo foi comparado.
- Regressão completa do Redpaper (`run_test.py` + `test_regression.py`, com a amostra de 18 páginas
  do repositório do Docling e o spaCy instalados): **não reproduz o `baseline/` nesta máquina**, e a
  causa é o ambiente, não o código. O parser dá 39 trechos contra 45 do baseline; o código do último
  commit dá os mesmos 39, idênticos aos de agora. Os trechos que diferem são os de figura: o baseline
  traz texto de OCR ("DATABASE 7 ceto performcometjob...") e aqui não há OCR instalado. Para a
  regressão voltar a valer, é preciso regerar o baseline neste ambiente ou instalar o mesmo OCR.
  O que foi confirmado: (a) as mudanças desta etapa não alteram os trechos do Redpaper; (b) a
  extração refeita a partir dos trechos de `baseline/` continua idêntica (142 entidades, 203
  relações, mesmo payload do LightRAG); (c) a regra de bordas removeu só dois rodapés de capítulo
  ("Chapter 2. Roles and separation of duties 11", "Chapter 4. ... Banking example 77"), anotados no
  relatório, e nenhum rodapé com número de página ficou dentro de um trecho.
- `test_visao.py` não roda neste ambiente (falta `matplotlib`).

### Fase 3: portões de qualidade e laço de cobertura (29/11/2026) — implementada, não medida

O que entrou em `kg_registry.py` (7 verificações a mais em `test_estado.py`, com LLM falso):

- **Laço de cobertura.** Depois da extração e das relações de tabela e figura, cada entidade do
  registro que ficou sem ligação e sem atributo volta ao LLM nos trechos em que foi citada, com um
  prompt dirigido a ela (`FOCUS_PROMPT`). Só entra relação que tenha a entidade-alvo em uma ponta; o
  resto é recusado como `relacao_fora_do_alvo`. A validação é a mesma da extração.
- **Orçamento.** No máximo 20% das chamadas do documento (`coverage_budget`, `--sem-laco` desliga);
  cada entidade é perguntada em até dois trechos, começando pelos trechos com mais entidades soltas.
- **Estado.** A resposta do laço fica gravada por trecho e é reaproveitada enquanto as entidades-alvo
  forem as mesmas.
- **Portões por documento** (`kb.report["portoes"]`): taxa de rejeição, relações por trecho, entidades
  sem ligação e trechos sem entidade. Documento que não passa vai para
  `kb.report["documentos_para_revisao"]`.

Diferenças em relação ao desenho da seção 8.5:

- O laço roda para toda entidade sem ligação, dentro do orçamento, e não só quando um portão falha.
- Os limites dos portões (`GATES`) são provisórios: rejeição acima de 40%, menos de 0,5 relação por
  trecho, mais de 25% de entidades sem ligação, mais de 30% de trechos sem entidade. **Não foram
  calibrados com os gabaritos.**
- "Menções genéricas não resolvidas" continua só no total do relatório, não por documento.
- Pontos de reprovação do perfil e volta a `rascunho` não foram feitos.

**Critério da fase ("queda mensurável de entidades sem relação"): não verificado.** A conta do
OpenRouter segue sem créditos (erro 402). O ponto de partida, nos grafos já compilados: 22 de 133
entidades sem relação no livro (16,5%), 2 de 16 no contrato, 1 de 17 no Ponto Certo e 0 de 40 no
manual. Falta medir quantas o laço liga, quantas das relações novas estão certas (o laço pede uma
relação para uma entidade específica, o que pode induzir o modelo a forçar uma) e o custo real.

## 11. Custo

Estimativa para o livro de 268 trechos:

| Passo | Chamadas | Modelo |
|---|---|---|
| Roteador | 1 | barato |
| Coleta de menções | 264 | barato |
| Registro (juiz e resumos) | cerca de 150 | forte |
| Extratores (3 por trecho) | cerca de 800 | barato |
| Laço de cobertura | até 250 | barato |
| **Total** | **cerca de 1.200 a 1.450** | |

É de quatro a cinco vezes o custo atual (283 chamadas na segunda rodada). O que segura o custo:

- tabelas continuam sem LLM;
- o modelo forte fica só no registro;
- o cache torna reexecuções gratuitas;
- no modo incremental, um documento novo paga só os próprios trechos.

Se a medição mostrar que um único extrator geral com o registro em mãos já atinge a cobertura
desejada, o catálogo de extratores especializados não é implementado, e o custo cai para cerca de
duas vezes e meia o atual (cerca de 680 chamadas).

## 12. Fases

| Fase | Entrega | Critério para seguir |
|---|---|---|
| 0 | Gabarito do livro e script de medição; linha de base das duas rodadas | números reproduzíveis |
| 1 | `Mention`, coleta de menções, registro por coleção, um extrator geral com a fatia do registro | pureza das entidades igual à do prompt restritivo e cobertura igual ou maior que a do permissivo |
| 2 | Perfil como arquivo, três perfis escritos à mão, roteador | um manual técnico e um contrato passam sem mudança de código |
| 3 | Portões de qualidade e laço de cobertura | queda mensurável de entidades sem relação |
| 4 | Modo incremental e cache por passo | acrescentar um documento não refaz chamadas dos anteriores |
| 5 | Extratores especializados, indução de perfil, exemplos acumulados | só se as fases 1 a 3 deixarem cobertura a desejar |

A fase 1 é a que ataca diretamente os dois erros observados no livro. Se ela não melhorar os números
da fase 0, o projeto para ali.

## 13. Riscos

| Risco | Como aparece | O que fazer |
|---|---|---|
| Roteamento errado | documento sai pior que com o prompt genérico | portões desde a fase 2; perfil genérico como reserva |
| Resolução errada pelo registro | "o pai" ligado ao pai errado | confiança menor para esse tipo; pureza medida no gabarito |
| Registro contaminado | uma fusão errada passa a valer para todos os documentos seguintes | toda fusão registrada com motivo; desfazer fusão é uma operação do registro |
| Proliferação de tipos | cada perfil inventa os seus | ontologia de topo obrigatória |
| Custo | quatro a cinco vezes o atual | fase 5 opcional; orçamento fixo do laço |
| Regressão difícil | mais passos com LLM | cache por passo; replays por passo, como os atuais |
| Excesso de engenharia | muitas peças antes de qualquer ganho medido | critério de parada na fase 1 |

## 14. Decisões em aberto

1. **Coleção:** quem define a que coleção um arquivo pertence? Proposta: a pasta de entrada.
2. **Capítulos ou páginas fora de ordem:** a fatia do registro não depende da ordem, mas o caminho de
   seções de um trecho sim. Vale reordenar antes, ou só marcar o documento?
3. **Modelo forte:** qual usar no registro, e com que limite de gasto por documento.
4. **Revisão humana:** quem aprova um perfil em `rascunho`, e onde aparecem os documentos marcados.
5. **Entidades entre coleções:** quando a mesma organização aparece em duas coleções, ligar ou não.
