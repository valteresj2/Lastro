"""Testa kg_registry com um LLM falso (só biblioteca padrão, sem chave de API).

    python test_registro.py
"""
import json
import re
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import kg_registry as reg  # noqa: E402

DOC = """# Um

Miguel era feitor da fazenda e pai de Isaura. No Recife, Miguel usava o nome de Anselmo.

# Dois

O pai chegou cedo ao Recife com a filha, e ali ficou. Leôncio escreveu uma longa carta ao sogro.

# Três

Na capital houve um baile. Havia tristeza na alma de Isaura.

# Quatro

Houve festa na casa de Miguel e na casa de Leôncio. A casa era grande.
A sala de Miguel e a sala de Leôncio estavam cheias, e a sala brilhava.
"""


def fake_llm(prompt: str) -> str:
    text = prompt.split('Trecho:\n"""', 1)[1].rsplit('"""', 1)[0] if 'Trecho:\n"""' in prompt else ""
    if prompt.startswith("Liste as entidades"):
        if "feitor" in text:
            ents = [{"nome": "Miguel", "tipo": "Pessoa", "outros_nomes": ["Anselmo", "pai de todos"],
                     "frase": "Miguel era feitor da fazenda e pai de Isaura"},
                    {"nome": "Isaura", "tipo": "Pessoa", "outros_nomes": "", "frase": ""},
                    {"nome": "Recife", "tipo": "Lugar", "outros_nomes": [], "frase": "No Recife"},
                    {"nome": "Álvaro", "tipo": "Pessoa", "outros_nomes": [], "frase": "inventado"}]
        elif "festa" in text:
            ents = [{"nome": n, "tipo": "Lugar", "outros_nomes": [], "frase": ""}
                    for n in ("casa de Miguel", "casa de Leôncio", "casa", "sala de Miguel", "sala de Leôncio", "sala")]
        elif "baile" in text:
            ents = [{"nome": n, "tipo": t, "outros_nomes": [], "frase": ""} for n, t in
                    [("capital", "Lugar"), ("baile", "Evento"), ("alma", "Conceito"), ("Isaura", "Pessoa")]]
        else:
            ents = [{"nome": "Recife", "tipo": "Lugar", "outros_nomes": [], "frase": ""},
                    {"nome": "Leôncio", "tipo": "Pessoa", "outros_nomes": [], "frase": ""}]
        return json.dumps({"entidades": ents})
    if prompt.startswith("Classifique entradas"):
        code = dict((name, c) for c, name in re.findall(r"^(N\d+) \| (\w+)", prompt, flags=re.M))
        kinds = {"capital": ("mesma", code["Recife"]), "baile": ("especifica", ""), "alma": ("generica", ""),
                 "casa": ("mesma", code["casa"])}
        return json.dumps({"itens": [{"n": int(n), "classe": kinds[w][0], "id": kinds[w][1]}
                                     for n, w in re.findall(r"^(\d+)\. (\w+) \(", prompt, flags=re.M)]})
    if "festa" in text or prompt.startswith("Releia o trecho"):  # o laço de cobertura não acha nada aqui
        return '{"relations": [], "attributes": []}'
    if "baile" in text:
        ids = dict((name, rid) for rid, name in re.findall(r"^(E\w{6}) \| (\w+)", prompt, flags=re.M))
        return json.dumps({"attributes": [], "relations": [
            {"source": {"mencao": "baile", "id": ids["baile"]}, "target": {"mencao": "capital", "id": ids["Recife"]},
             "predicate": "ocorre em", "evidence": "Na capital houve um baile", "confidence": 0.9},
            {"source": {"mencao": "Isaura", "id": ids["Isaura"]}, "target": {"mencao": "alma", "id": ""},
             "predicate": "sente", "evidence": "Havia tristeza na alma de Isaura", "confidence": 0.9}]})
    if prompt.startswith("Escreva em até duas frases"):
        return '{"resumo": "resumo de teste"}'
    if prompt.startswith("Dois nomes"):                          # o juiz erra: "sala" seria a "sala de Miguel"
        pair = set(re.findall(r"^[AB]: (.+) \(\w+\)$", prompt, flags=re.M))
        return json.dumps({"same": pair == {"sala", "sala de Miguel"}})
    ids = dict((name, rid) for rid, name in re.findall(r"^(E\w{6}) \| (\w+)", prompt, flags=re.M))
    if "feitor" in text:
        rels = [{"source": {"mencao": "Miguel", "id": ids["Miguel"]}, "target": {"mencao": "Isaura", "id": ids["Isaura"]},
                 "predicate": "pai de", "evidence": "Miguel era feitor da fazenda e pai de Isaura", "confidence": 0.9},
                # o modelo erra o id, mas a menção é um nome do registro: vale o nome
                {"source": {"mencao": "Anselmo", "id": ids["Isaura"]}, "target": {"mencao": "Recife", "id": ids["Recife"]},
                 "predicate": "usa nome em", "evidence": "No Recife, Miguel usava o nome de Anselmo", "confidence": 0.8}]
        return json.dumps({"relations": rels, "attributes": [
            {"entity": {"mencao": "Miguel", "id": ids["Miguel"]}, "name": "cargo", "value": "feitor", "evidence": ""}]})
    rels = [{"source": {"mencao": "O pai", "id": ids["Miguel"]}, "target": {"mencao": "Recife", "id": ids["Recife"]},
             "predicate": "chega a", "evidence": "O pai chegou cedo ao Recife com a filha", "confidence": 0.9},
            {"source": {"mencao": "o tio", "id": ids["Miguel"]}, "target": {"mencao": "Recife", "id": ids["Recife"]},
             "predicate": "mora em", "evidence": "O pai chegou cedo ao Recife com a filha", "confidence": 0.9},
            {"source": {"mencao": "a filha", "id": "E999999"}, "target": {"mencao": "Recife", "id": ids["Recife"]},
             "predicate": "chega a", "evidence": "O pai chegou cedo ao Recife com a filha", "confidence": 0.9},
            {"source": {"mencao": "Leôncio", "id": ids["Leôncio"]}, "target": {"mencao": "sogro", "id": ""},
             "predicate": "escreve a", "evidence": "Leôncio escreveu uma longa carta ao sogro", "confidence": 0.9},
            {"source": {"mencao": "Leôncio", "id": ids["Leôncio"]}, "target": {"mencao": "Recife", "id": ids["Recife"]},
             "predicate": "odeia", "evidence": "isto não está no trecho de jeito nenhum", "confidence": 0.9}]
    return json.dumps({"relations": rels, "attributes": []})


results = []


def check(name: str, ok: bool) -> None:
    results.append(bool(ok))
    print(f"{'ok    ' if ok else 'FALHOU'} {name}")


check("chave de registro ignora o tratamento", reg.reg_key("D. Elvira") == reg.reg_key("Elvira")
      and reg.reg_key("Senhor Álvaro") == reg.reg_key("Álvaro") and reg.reg_key("Dr. Geraldo") == "geraldo")
check("nome no plural casa com o mesmo nome dentro de outro",
      reg._tokens(reg.reg_key("Campos")) <= reg._tokens(reg.reg_key("vila de Campos")))
check("nome próprio é reconhecido", reg._is_proper("fazenda de Leôncio") and reg._is_proper("art. 31")
      and not reg._is_proper("corte"))
with tempfile.TemporaryDirectory() as tmp:
    doc = Path(tmp) / "livro.md"
    doc.write_text(DOC, encoding="utf-8")
    sheet = Path(tmp) / "pessoas.csv"                            # tabela: sem LLM, mesmas entidades do texto
    sheet.write_text("Pessoa,Cidade,Idade\nMiguel,Recife,60\nRosa,Campos,20\n", encoding="utf-8")
    kb = reg.build_with_registry([doc, sheet], fake_llm, workers=2, registry_path=Path(tmp) / "registro.json")
    saved = json.loads((Path(tmp) / "registro.json").read_text(encoding="utf-8"))["entradas"]
rel = {(r.src, r.predicate, r.tgt): r for r in kb.relations}
rej = kb.report["rejeicoes"]
check("nome inventado não entra no registro", "Álvaro" not in kb.entities and rej.get("mencao_fora_da_fonte", 0) >= 1)
check("outro nome declarado vira o mesmo registro", "Anselmo" in kb.entities["Miguel"].aliases
      and "Anselmo" not in kb.entities)
check("outro nome que não está no trecho é recusado", "pai de todos" not in kb.entities["Miguel"].aliases)
check("relação por nome", ("Miguel", "pai_de", "Isaura") in rel)
check("menção que é nome do registro vence o id errado", ("Miguel", "usa_nome_em", "Recife") in rel)
by_desc = rel.get(("Miguel", "chega_a", "Recife"))
check("'O pai' é ligado a Miguel pelo registro", by_desc is not None and by_desc.provenance[0].method == "registry")
check("relação por descrição tem confiança menor", by_desc is not None and by_desc.confidence < 0.9)
check("menção que não está no trecho é recusada", ("Miguel", "mora_em", "Recife") not in rel)
check("id fora do registro é recusado", rej.get("id_fora_do_registro") == 1 and "Isaura" not in
      {r.src for r in kb.relations if r.predicate == "chega_a"})
check("menção sem id fica como não resolvida", rej.get("mencao_nao_resolvida") == 2)
check("palavra comum é barrada pelo portão", "alma" not in kb.entities
      and kb.report["registro"]["descartadas_por_serem_genericas"] == ["alma"])
check("palavra contida em dois nomes diferentes não é fundida a nenhum",
      "casa" in kb.report["registro"]["descartadas_por_fusao_ambigua"]
      and not any("casa" in e["names"] for e in saved))
check("juiz que aceita um nome e recusa outro para a mesma palavra não funde nenhum",
      "sala" in kb.report["registro"]["descartadas_por_fusao_ambigua"]
      and not any("sala" in e["names"] for e in saved)
      and {"sala de Miguel", "sala de Leôncio"} <= {e["name"] for e in saved})
check("item específico sem nome próprio fica", "baile" in kb.entities)
check("descrição que é a mesma entidade vira outro nome dela", "capital" in kb.entities["Recife"].aliases
      and ("baile", "ocorre_em", "Recife") in rel)
check("evidência inventada é recusada", rej.get("relacao_evidencia_nao_encontrada") == 1)
check("atributo com valor literal entra", any(a["value"] == "feitor" for a in kb.entities["Miguel"].attributes))
miguel = kb.entities["Miguel"]
check("linha de tabela e nome do texto viram o mesmo nó", {p.method for p in miguel.provenance} >= {"llm", "table"}
      and sum(e.name == "Miguel" for e in kb.entities.values()) == 1)
check("célula numérica vira atributo com a coordenada",
      any(a["name"] == "idade" and a["value"] == "60" and a["method"] == "table" and "row 2" in a["evidence"]
          for a in miguel.attributes))
check("célula que é entidade do registro vira relação",
      ("Miguel", "cidade", "Recife") in rel and rel[("Miguel", "cidade", "Recife")].provenance[0].method == "table")
check("célula que não é entidade não vira nó nem relação", "Campos" not in kb.entities
      and not any(r.src == "Rosa" and r.predicate == "cidade" for r in kb.relations))
check("linha só da tabela entra no grafo", "Rosa" in kb.entities and kb.report["tabelas"]["trechos"] == 1)
check("registro gravado em disco", {e["name"] for e in saved} >= {"Miguel", "Isaura", "Recife", "Leôncio"})
check("relatório separa relações por nome e por descrição",
      kb.report["como_as_relacoes_foram_resolvidas"].get("relacao_por_descricao") == 1)
print(f"\n{sum(results)}/{len(results)} verificações passaram")
sys.exit(0 if all(results) else 1)
