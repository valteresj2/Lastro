"""Mede a precisão das relações de uma base por amostragem (só biblioteca padrão).

    python medir_precisao.py amostra   out/x/knowledge_base.json amostra.json [--n 100] [--semente 7]
    python medir_precisao.py resultado amostra.json julgamentos.json [--json resultado.json]

`amostra` sorteia pares (relação, evidência), na proporção de cada método de extração, e grava cada
um com o trecho de origem. Quem julga (uma pessoa ou outro modelo) lê o trecho e grava em
julgamentos.json uma lista de {"id": 1, "veredito": "certa" | "errada" | "duvidosa", "motivo": "..."}:

  certa    : o trecho afirma ou deixa claro o fato entre ESSAS duas entidades, no sentido indicado;
  errada   : uma ponta é a entidade errada, o sentido está invertido, ou o trecho não sustenta o fato;
  duvidosa : não dá para decidir só com o trecho.

`resultado` calcula a precisão geral e por método, com intervalo de confiança de 95% (Wilson).
As duvidosas ficam fora da conta e são informadas à parte.
"""
import argparse
import json
import math
import random
from collections import Counter, defaultdict
from pathlib import Path


def sample(kb: dict, n: int, seed: int) -> list[dict]:
    chunks = {c["id"]: c for c in kb["chunks"]}
    ents = {e["name"]: e for e in kb["entities"]}
    units = defaultdict(list)                                    # método -> (relação, proveniência)
    for r in kb["relations"]:
        for p in r.get("provenance", []):
            if p.get("chunk_id") in chunks:
                units[p.get("method", "?")].append((r, p))
    total = sum(len(u) for u in units.values())
    rng = random.Random(seed)
    picked = []
    for method, items in sorted(units.items()):
        k = min(len(items), max(1, round(n * len(items) / total)))
        picked += [(method, r, p) for r, p in rng.sample(items, k)]
    rng.shuffle(picked)

    def about(name: str) -> dict:
        e = ents.get(name, {})
        return {"nome": name, "tipo": e.get("type", ""), "outros_nomes": e.get("aliases", [])[:6],
                "descricao": e.get("description", "")[:300]}

    out = []
    for i, (method, r, p) in enumerate(picked[:n], 1):
        c = chunks[p["chunk_id"]]
        out.append({"id": i, "metodo": method, "origem": about(r["src"]), "predicado": r["predicate"],
                    "destino": about(r["tgt"]), "descricao": r.get("description", ""),
                    "evidencia": p.get("evidence", ""), "documento": c["doc"],
                    "secoes": c.get("heading_path", []), "pagina": p.get("page"), "chunk_id": c["id"],
                    "trecho": c.get("text") or json.dumps(c.get("rows"), ensure_ascii=False)})
    return out


def wilson(ok: int, n: int, z: float = 1.96) -> tuple[float, float]:
    if not n:
        return 0.0, 0.0
    p = ok / n
    d = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / d
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return max(0.0, centre - half), min(1.0, centre + half)


def result(items: list[dict], verdicts: list[dict]) -> dict:
    by_id = {int(v["id"]): v for v in verdicts}
    count: dict[str, Counter] = defaultdict(Counter)
    wrong = []
    for it in items:
        v = by_id.get(it["id"])
        verdict = str((v or {}).get("veredito") or "sem_julgamento").strip().lower()
        for group in ("geral", it["metodo"]):
            count[group][verdict] += 1
        if verdict == "errada":
            wrong.append({"id": it["id"], "metodo": it["metodo"], "motivo": v.get("motivo", ""),
                          "relacao": f"{it['origem']['nome']} --{it['predicado']}--> {it['destino']['nome']}"})
    out = {}
    for group, c in count.items():
        judged = c["certa"] + c["errada"]
        low, high = wilson(c["certa"], judged)
        out[group] = {"certas": c["certa"], "erradas": c["errada"], "duvidosas": c["duvidosa"],
                      "sem_julgamento": c["sem_julgamento"],
                      "precisao_pct": round(100 * c["certa"] / judged, 1) if judged else None,
                      "intervalo_95_pct": [round(100 * low, 1), round(100 * high, 1)]}
    return {"grupos": out, "erradas": wrong}


def main() -> None:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("amostra")
    a.add_argument("base")
    a.add_argument("saida")
    a.add_argument("--n", type=int, default=100)
    a.add_argument("--semente", type=int, default=7)
    r = sub.add_parser("resultado")
    r.add_argument("amostra")
    r.add_argument("julgamentos")
    r.add_argument("--json")
    args = ap.parse_args()
    if args.cmd == "amostra":
        items = sample(json.loads(Path(args.base).read_text(encoding="utf-8")), args.n, args.semente)
        Path(args.saida).write_text(json.dumps(items, ensure_ascii=False, indent=1), encoding="utf-8")
        print(f"{len(items)} itens em {args.saida}:", dict(Counter(i["metodo"] for i in items)))
        return
    res = result(json.loads(Path(args.amostra).read_text(encoding="utf-8")),
                 json.loads(Path(args.julgamentos).read_text(encoding="utf-8")))
    for group, g in res["grupos"].items():
        print(f"{group:10s} precisão {g['precisao_pct']}%  (IC 95%: {g['intervalo_95_pct'][0]} a "
              f"{g['intervalo_95_pct'][1]})  certas {g['certas']}  erradas {g['erradas']}  "
              f"duvidosas {g['duvidosas']}  sem julgamento {g['sem_julgamento']}")
    for w in res["erradas"]:
        print(f"  errada #{w['id']} [{w['metodo']}] {w['relacao']}: {w['motivo']}")
    if args.json:
        Path(args.json).write_text(json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")


if __name__ == "__main__":
    main()
