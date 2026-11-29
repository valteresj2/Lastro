"""
kg_perfis.py — perfis de extração e roteador (fase 2 do projeto em docs/projeto_extracao_por_perfis.md).

Um perfil é dado, não código: um arquivo JSON em perfis/ que diz, para uma família de documentos,
quais tipos de entidade existem (cada um apontando para a ontologia de topo), o que conta como
entidade e como outro nome, que relações procurar e que predicados preferir. O pipeline do
kg_registry é o mesmo para todos; só o texto dos prompts muda.

O roteador escolhe o perfil de cada documento com uma chamada ao LLM, a partir de uma amostra. Com
confiança baixa, resposta inválida ou falha, vale o perfil genérico, que reproduz os prompts
anteriores à fase 2.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable

TOP_TYPES = ["Pessoa", "Organização", "Lugar", "Evento", "Documento", "Produto", "Conceito", "Regra",
             "Valor", "Outro"]
PROFILES_DIR = Path(__file__).parent / "perfis"
MIN_CONFIDENCE = 0.6

_GENERIC_FOCUS = """- Extraia:
  a) relações entre pessoas e organizações: parentesco, posse, afeto, conflito, hierarquia, negócio;
  b) relações de lugar: onde alguém ou algo está, mora, fica, nasce, vai, de onde vem ou foge;
  c) participação em eventos e uso, autoria ou destino de documentos e objetos.
"""

ROUTER_PROMPT = """Escolha o perfil de extração mais adequado para o documento abaixo.

Perfis:
{profiles}

Responda apenas com JSON: {{"perfil": "<id de um perfil>", "confianca": 0.0}}
Use confiança menor que 0.6 quando o documento não se parecer com nenhum dos perfis.

Documento: {doc}
Conteúdo: {n_text} trechos de texto, {n_table} tabelas
Títulos: {headings}
Início do texto:
\"\"\"{sample}\"\"\"
"""


@dataclass
class Profile:
    id: str
    descricao: str = ""
    familia: str = ""
    versao: int = 1
    tipos_de_entidade: dict[str, str] = field(default_factory=dict)    # tipo do perfil -> ontologia de topo
    tipos_de_relacao: list[str] = field(default_factory=list)          # predicados preferidos
    entidade_e: str = ""
    apelido_e: str = ""
    foco: list[str] = field(default_factory=list)                      # o que o extrator deve procurar
    papeis_sao_entidades: bool = False     # "administrador", "CONTRATADA": papel com tarefas ou obrigações
    exemplos: list = field(default_factory=list)

    def signature(self) -> str:
        """Impressão digital do conteúdo: resposta guardada com outro perfil não é reaproveitada."""
        return hashlib.sha1(json.dumps(asdict(self), sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:12]

    def types_text(self) -> str:
        return ", ".join(self.tipos_de_entidade or TOP_TYPES)

    def top(self, name: str) -> str:
        """Tipo devolvido pelo modelo -> ontologia de topo."""
        name = (name or "").strip()
        if name in TOP_TYPES:
            return name
        for t, top in self.tipos_de_entidade.items():
            if t.casefold() == name.casefold():
                return top if top in TOP_TYPES else "Outro"
        return "Outro"

    def mention_rules(self) -> str:
        lines = []
        if self.entidade_e:
            lines.append(f"- Neste tipo de documento, entidade é: {self.entidade_e}")
        if self.apelido_e:
            lines.append(f"- Neste tipo de documento, outro nome é: {self.apelido_e}")
        return "".join(line + "\n" for line in lines)

    def people_rule(self) -> str:
        """Quem não listar na coleta de menções."""
        if not self.papeis_sao_entidades:
            return ("- Não liste pessoa citada só por parentesco, cargo ou tratamento (\"o pai\", \"o senhor\", "
                    "\"a moça\"), nem\n  pronomes.\n")
        return ("- Não liste pronomes nem pessoa citada só por parentesco ou tratamento. Papel ou cargo a que o\n"
                "  documento atribui tarefas, direitos ou obrigações (\"administrador\", \"operador\", "
                "\"CONTRATADA\") é entidade.\n")

    def gate_rules(self) -> str:
        """Regra a mais para o portão de palavras comuns do registro."""
        if not self.papeis_sao_entidades:
            return ""
        return ("Nestes documentos, papel ou cargo a que se atribuem tarefas, direitos ou obrigações "
                "(\"administrador\", \"operador\", \"locatário\") é \"especifica\", não \"generica\".\n")

    def focus_text(self) -> str:
        if not self.foco:
            return _GENERIC_FOCUS
        letters = "abcdefghij"
        return "- Extraia:\n" + "".join(f"  {letters[i]}) {item};\n" for i, item in enumerate(self.foco[:10]))

    def predicate_rule(self) -> str:
        if not self.tipos_de_relacao:
            return ""
        return ("- \"predicate\": use de preferência um destes: " + ", ".join(self.tipos_de_relacao)
                + ". Se nenhum servir, use um verbo curto.\n")


GENERIC = Profile("generico", "Qualquer documento; usado quando nenhum perfil serve.", "generico")


def load_profiles(folder: str | Path | None = None) -> dict[str, Profile]:
    """Perfis da pasta, mais o genérico. Arquivo inválido é erro: perfil é dado versionado."""
    profiles = {GENERIC.id: GENERIC}
    folder = Path(folder) if folder else PROFILES_DIR
    for path in sorted(folder.glob("*.json")) if folder.is_dir() else []:
        data = json.loads(path.read_text(encoding="utf-8"))
        unknown = set(data) - set(Profile.__dataclass_fields__)
        if unknown or "id" not in data:
            raise ValueError(f"{path.name}: campos desconhecidos {sorted(unknown)} ou perfil sem id")
        bad = {t: top for t, top in data.get("tipos_de_entidade", {}).items() if top not in TOP_TYPES}
        if bad:
            raise ValueError(f"{path.name}: tipos fora da ontologia de topo: {bad}")
        profiles[data["id"]] = Profile(**data)
    return profiles


def route(doc: str, chunks: list, ask: Callable[[str], dict | None], profiles: dict[str, Profile]) -> dict:
    """Escolhe o perfil de um documento. `ask` recebe o prompt e devolve o JSON já lido, ou None."""
    text = [c for c in chunks if c.kind == "text"]
    choices = {pid: p for pid, p in profiles.items() if pid != GENERIC.id}
    if not text or not choices:
        return {"perfil": GENERIC.id, "confianca": None,
                "motivo": "sem trecho de texto" if choices else "nenhum perfil na pasta"}
    headings = list(dict.fromkeys(" › ".join(c.heading_path) for c in text if c.heading_path))[:15]
    sample = "\n\n".join(c.text for c in text)[:1500]
    prompt = ROUTER_PROMPT.format(
        profiles="\n".join(f"- {p.id}: {p.descricao}" for p in choices.values()), doc=doc,
        n_text=len(text), n_table=sum(c.kind == "table" for c in chunks),
        headings=" | ".join(headings) or "(nenhum)", sample=sample)
    data = ask(prompt) or {}
    chosen = str(data.get("perfil") or "").strip()
    try:
        confidence = float(data.get("confianca"))
    except (TypeError, ValueError):
        confidence = 0.0
    if chosen not in choices:
        return {"perfil": GENERIC.id, "confianca": confidence, "motivo": f"resposta inválida do roteador: {chosen!r}"}
    if confidence < MIN_CONFIDENCE:
        return {"perfil": GENERIC.id, "confianca": confidence, "motivo": f"confiança baixa para {chosen}"}
    return {"perfil": chosen, "confianca": confidence, "motivo": "escolhido pelo roteador"}
