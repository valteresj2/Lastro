"""Testa perfis e roteador com um LLM falso (sem chave de API).

    python test_perfis.py
"""
import json
import re
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).parent))
import kg_perfis as pf  # noqa: E402
import kg_registry as reg  # noqa: E402

results = []


def check(name: str, ok: bool) -> None:
    results.append(bool(ok))
    print(f"{'ok    ' if ok else 'FALHOU'} {name}")


# ----------------------------------------------------------------- perfis como dado
profiles = pf.load_profiles()
check("perfis da pasta são carregados, mais o genérico",
      set(profiles) >= {"generico", "narrativo", "tecnico", "negocio"})
check("todo tipo de perfil aponta para a ontologia de topo",
      all(top in pf.TOP_TYPES for p in profiles.values() for top in p.tipos_de_entidade.values()))
check("tipo do perfil vira tipo de topo", profiles["narrativo"].top("personagem") == "Pessoa"
      and profiles["tecnico"].top("Comando") == "Conceito" and profiles["negocio"].top("inventado") == "Outro")
check("perfil genérico não acrescenta regra nem vocabulário",
      pf.GENERIC.mention_rules() == "" and pf.GENERIC.predicate_rule() == ""
      and pf.GENERIC.types_text() == ", ".join(pf.TOP_TYPES) and "a) relações entre pessoas" in pf.GENERIC.focus_text())
with tempfile.TemporaryDirectory() as tmp:
    (Path(tmp) / "ruim.json").write_text('{"id": "x", "tipos_de_entidade": {"Coisa": "Bicho"}}', encoding="utf-8")
    try:
        pf.load_profiles(tmp)
        check("perfil com tipo fora da ontologia é recusado", False)
    except ValueError:
        check("perfil com tipo fora da ontologia é recusado", True)

# ----------------------------------------------------------------- roteador
text = [SimpleNamespace(kind="text", text="Capítulo um. Era uma vez.", heading_path=["Um"])]
calls = []


def answer(value):
    def ask(prompt):
        calls.append(prompt)
        return value
    return ask


r = pf.route("livro.md", text, answer({"perfil": "narrativo", "confianca": 0.9}), profiles)
check("roteador escolhe o perfil e mostra os perfis ao modelo", r["perfil"] == "narrativo"
      and "- tecnico:" in calls[-1] and "- generico:" not in calls[-1] and "Era uma vez" in calls[-1])
check("confiança baixa cai no genérico",
      pf.route("x", text, answer({"perfil": "tecnico", "confianca": 0.3}), profiles)["perfil"] == "generico")
check("perfil que não existe cai no genérico",
      pf.route("x", text, answer({"perfil": "juridico", "confianca": 0.9}), profiles)["perfil"] == "generico")
check("falha do LLM cai no genérico", pf.route("x", text, answer(None), profiles)["perfil"] == "generico")
n = len(calls)
only_table = [SimpleNamespace(kind="table", text="", heading_path=[])]
check("planilha sem texto não gasta chamada do roteador",
      pf.route("x.xlsx", only_table, answer({}), profiles)["perfil"] == "generico" and len(calls) == n)

# ----------------------------------------------------------------- pipeline com perfil
seen = []


def fake_llm(prompt: str) -> str:
    seen.append(prompt)
    if prompt.startswith("Escolha o perfil"):
        return json.dumps({"perfil": "narrativo" if "conto.md" in prompt else "tecnico", "confianca": 0.9})
    if prompt.startswith("Liste as entidades"):
        if "Miguel" in prompt.split('Trecho:\n"""')[1]:
            return json.dumps({"entidades": [{"nome": "Miguel", "tipo": "Personagem", "outros_nomes": [], "frase": ""},
                                             {"nome": "Recife", "tipo": "Lugar", "outros_nomes": [], "frase": ""}]})
        return json.dumps({"entidades": [{"nome": "Servidor A", "tipo": "Componente", "outros_nomes": [], "frase": ""},
                                         {"nome": "Banco B", "tipo": "Componente", "outros_nomes": [], "frase": ""}]})
    if prompt.startswith(("Classifique", "Dois nomes", "Escreva", "Releia o trecho")):
        return "{}"
    if prompt.startswith("Relações extraídas"):                  # "conversa_com" não é nenhum do vocabulário
        return json.dumps({"itens": [{"n": 1, "canonico": None}]})
    ids = dict((name, rid) for rid, name in re.findall(r"^(E\w{6}) \| ([^|]+?) \|", prompt, flags=re.M))
    if "Miguel" in prompt.split('Trecho:\n"""')[1]:
        rel = {"source": {"mencao": "Miguel", "id": ids["Miguel"]}, "target": {"mencao": "Recife", "id": ids["Recife"]},
               "predicate": "mora_em", "evidence": "Miguel mora no Recife", "confidence": 0.9}
    else:
        rel = {"source": {"mencao": "Servidor A", "id": ids["Servidor A"]},
               "target": {"mencao": "Banco B", "id": ids["Banco B"]},
               "predicate": "conversa com", "evidence": "O Servidor A depende do Banco B", "confidence": 0.9}
    return json.dumps({"relations": [rel], "attributes": []})


with tempfile.TemporaryDirectory() as tmp:
    (Path(tmp) / "conto.md").write_text("# Um\n\nMiguel mora no Recife desde menino.\n", encoding="utf-8")
    (Path(tmp) / "manual.md").write_text("# Instalação\n\nO Servidor A depende do Banco B para iniciar.\n",
                                         encoding="utf-8")
    kb = reg.build_with_registry([tmp], fake_llm, workers=1, profile="auto")
    seen_auto = list(seen)
    try:
        reg.build_with_registry([tmp], fake_llm, workers=1, profile="nao_existe")
        check("perfil desconhecido na chamada é erro", False)
    except ValueError:
        check("perfil desconhecido na chamada é erro", True)
    seen.clear()
    reg.build_with_registry([tmp], fake_llm, workers=1)
    seen_generic = list(seen)

perfis = kb.report["perfis"]
check("cada documento recebe o seu perfil",
      perfis["conto.md"]["perfil"] == "narrativo" and perfis["manual.md"]["perfil"] == "tecnico")
mention = {("Miguel" in p): p for p in seen_auto if p.startswith("Liste as entidades")}
check("prompt de menções usa os tipos e as definições do perfil do documento",
      "Personagem" in mention[True] and "Componente" not in mention[True]
      and "Componente" in mention[False] and "Neste tipo de documento, entidade é" in mention[False])
extract = {("Miguel" in p.split('Trecho:\n"""')[1]): p for p in seen_auto if p.startswith("Você extrai")}
check("papel é entidade só no perfil que diz isso",
      "cargo ou tratamento" in mention[True] and "cargo ou tratamento" not in mention[False]
      and "Papel ou cargo a que o" in mention[False]
      and profiles["tecnico"].gate_rules() != "" and profiles["narrativo"].gate_rules() == "")
check("prompt de extração usa o foco e os predicados do perfil",
      "foge_de" in extract[True] and "depende_de" in extract[False] and "depende_de" not in extract[True])
check("tipo do perfil é gravado como tipo de topo",
      kb.entities["Miguel"].type == "Pessoa" and kb.entities["Servidor A"].type == "Produto")
check("relatório mede o uso do vocabulário do perfil",
      kb.report["predicados"] == {"relacoes_de_texto": 2, "predicados_distintos": 2,
                                  "no_vocabulario_do_perfil_pct": 50.0, "normalizados": {}})
check("uma chamada de roteador por documento", kb.report["chamadas_ao_llm_por_passo"]["roteador"] == 2)
check("sem perfil, nenhum prompt muda e o roteador não é chamado",
      not any(p.startswith("Escolha o perfil") for p in seen_generic)
      and not any("Neste tipo de documento" in p or "use de preferência" in p for p in seen_generic))
print(f"\n{sum(results)}/{len(results)} verificações passaram")
sys.exit(0 if all(results) else 1)
