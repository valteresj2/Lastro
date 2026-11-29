"""
kg_estado.py — o que uma base guarda entre execuções (arquivo registro.json da pasta de saída).

  entradas   : o registro de entidades da última compilação (para leitura; não é reaproveitado).
  decisoes   : o que o LLM já decidiu sobre o registro — pares julgados, entradas do portão, resumos,
               predicados normalizados e pares julgados na consolidação. Decisão gravada não é
               perguntada de novo: o mesmo documento dá o mesmo grafo.
  correcoes  : o que uma pessoa mandou fazer diferente. Valem mais que qualquer decisão do LLM.
                 separar   [["A", "B"], ...]  nunca fundir estes dois nomes
                 unir      [["A", "B"], ...]  fundir sempre
                 manter    ["A", ...]         não descartar como palavra comum
                 descartar ["A", ...]         tirar do registro
  documentos : por documento, a impressão digital do arquivo, os trechos, as menções coletadas e a
               resposta da extração de cada trecho. Documento que não mudou não volta ao LLM, e
               documento que não foi passado nesta execução continua na base.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

VERSION = 2
DECISIONS = ("juiz", "portao", "resumos", "predicados", "consolidacao")
CORRECTIONS = ("separar", "unir", "manter", "descartar")


def empty() -> dict:
    return {"versao": VERSION, "entradas": [], "decisoes": {k: {} for k in DECISIONS},
            "correcoes": {k: [] for k in CORRECTIONS}, "documentos": {}}


def load(path: str | Path | None) -> dict:
    """Estado gravado, ou um estado vazio se o arquivo não existe ou é de formato anterior."""
    state = empty()
    if path and Path(path).exists():
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        if isinstance(data, dict) and data.get("versao") == VERSION:
            state["entradas"] = data.get("entradas", [])
            state["documentos"] = data.get("documentos", {})
            for k in DECISIONS:
                state["decisoes"][k] = dict(data.get("decisoes", {}).get(k, {}))
            for k in CORRECTIONS:
                state["correcoes"][k] = list(data.get("correcoes", {}).get(k, []))
    return state


def save(state: dict, path: str | Path) -> None:
    tmp = Path(str(path) + ".tmp")                               # troca atômica: queda no meio não corrompe
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def file_hash(path: str | Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def text_hash(*parts: str) -> str:
    return hashlib.sha1("\n".join(parts).encode()).hexdigest()[:16]


def add_correction(state: dict, kind: str, *names: str) -> bool:
    """Acrescenta uma correção. Devolve False se ela já estava lá."""
    if kind not in CORRECTIONS:
        raise ValueError(f"Correção desconhecida: {kind}. Use uma de {CORRECTIONS}.")
    pair = kind in ("separar", "unir")
    if pair and len(names) != 2 or not pair and len(names) != 1 or not all(n.strip() for n in names):
        raise ValueError(f"'{kind}' pede {'dois nomes' if pair else 'um nome'}.")
    item = sorted(n.strip() for n in names) if pair else names[0].strip()
    undo = {"separar": "unir", "unir": "separar", "manter": "descartar", "descartar": "manter"}[kind]
    if item in state["correcoes"][undo]:                         # a correção contrária deixa de valer
        state["correcoes"][undo].remove(item)
    if item in state["correcoes"][kind]:
        return False
    state["correcoes"][kind].append(item)
    return True
