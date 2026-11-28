"""Mede uma ou mais bases compiladas contra um gabarito.

    python medir.py gabarito/escrava_isaura.json out/a/knowledge_base.json [out/b/knowledge_base.json ...]
                    [--detalhes] [--json resultado.json]

O que mede (só biblioteca padrão):
  entidades  : cada entidade do gabarito tem um nó? está partida em vários? algum nó junta duas?
  relações   : para cada relação esperada, existe alguma relação entre os nós das duas entidades?
               (não compara o predicado, só a existência da ligação)
  perguntas  : aproximação. A pergunta conta como coberta se as entidades dela têm nó, estão ligadas
               diretamente e, quando há palavras-chave, elas aparecem no texto em volta do nó.
               Não substitui medir as respostas no LightRAG.
  ruído      : nós muito ligados que não correspondem a nenhuma entidade do gabarito ("pai", "escrava").

Antes de medir, confere o próprio gabarito: todo trecho citado precisa existir no texto da base.
"""
import argparse
import json
import re
import sys
import unicodedata
from collections import Counter, defaultdict
from pathlib import Path

TREATMENT = {"senhor", "senhora", "sr", "sra", "d", "dona", "dom", "dr", "dra", "doutor", "doutora",
             "sinha", "sinho", "sio", "nhonho", "o", "a", "os", "as", "the", "mr", "mrs", "ms"}
NOISE_DEGREE = 10


def plain(text: str) -> str:
    text = unicodedata.normalize("NFD", text.casefold())
    text = "".join(ch for ch in text if unicodedata.category(ch) != "Mn")
    return re.sub(r"[^a-z0-9]+", " ", text).strip()


def name_key(name: str) -> str:
    words = plain(name).split()
    while len(words) > 1 and words[0] in TREATMENT:
        words = words[1:]
    return " ".join(words)


def check_gold(gold: dict, kb: dict) -> list[str]:
    """Trechos do gabarito que não aparecem no texto da base."""
    text = plain(" ".join(c["text"] for c in kb["chunks"]))
    ids = {e["id"] for e in gold["entidades"]}
    problems = []
    for kind in ("relacoes", "perguntas"):
        for i, item in enumerate(gold[kind], 1):
            if plain(item["trecho"]) not in text:
                problems.append(f"{kind} {i}: trecho não encontrado: {item['trecho'][:70]}")
            for ref in ([item["a"], item["b"]] if kind == "relacoes" else item["entidades"]):
                if ref not in ids:
                    problems.append(f"{kind} {i}: entidade desconhecida: {ref}")
    return problems


def measure(gold: dict, kb: dict) -> dict:
    forms: dict[str, set] = defaultdict(set)                     # nome normalizado -> nós
    for e in kb["entities"]:
        for f in [e["name"]] + e.get("aliases", []):
            if name_key(f):
                forms[name_key(f)].add(e["name"])
    nodes_of = {g["id"]: set().union(*(forms.get(name_key(n), set()) for n in g["nomes"]))
                for g in gold["entidades"]}
    gold_of: dict[str, set] = defaultdict(set)
    for gid, nodes in nodes_of.items():
        for n in nodes:
            gold_of[n].add(gid)

    adj: dict[str, set] = defaultdict(set)
    around: dict[str, list[str]] = defaultdict(list)             # texto em volta de cada nó
    degree: Counter = Counter()
    for e in kb["entities"]:
        around[e["name"]] += [e.get("description", ""), " ".join(e.get("aliases", [])),
                              " ".join(str(a.get("value", "")) for a in e.get("attributes", [])),
                              " ".join(p.get("evidence", "") for p in e.get("provenance", []))]
    for r in kb["relations"]:
        adj[r["src"]].add(r["tgt"])
        adj[r["tgt"]].add(r["src"])
        degree[r["src"]] += 1
        degree[r["tgt"]] += 1
        text = r.get("description", "") + " " + " ".join(p.get("evidence", "") for p in r.get("provenance", []))
        around[r["src"]].append(text)
        around[r["tgt"]].append(text)

    def linked(a: str, b: str) -> bool:
        return any(y in adj[x] for x in nodes_of[a] for y in nodes_of[b] if x != y)

    missing = [g["nome"] for g in gold["entidades"] if not nodes_of[g["id"]]]
    split = {g["nome"]: sorted(nodes_of[g["id"]]) for g in gold["entidades"] if len(nodes_of[g["id"]]) > 1}
    impure = {n: sorted(g) for n, g in gold_of.items() if len(g) > 1}
    rel_miss = [r["fato"] for r in gold["relacoes"] if not linked(r["a"], r["b"])]
    q_miss = []
    for q in gold["perguntas"]:
        ents = q["entidades"]
        ok = all(nodes_of[e] for e in ents) and all(linked(ents[0], e) for e in ents[1:])
        if ok and q.get("palavras"):
            text = plain(" ".join(t for n in nodes_of[ents[0]] for t in around[n]))
            ok = all(plain(w) in text for w in q["palavras"])
        if not ok:
            q_miss.append(q["pergunta"])
    noise = sorted(((n, d) for n, d in degree.items() if d >= NOISE_DEGREE and n not in gold_of),
                   key=lambda x: -x[1])
    n_e, n_r, n_q = len(gold["entidades"]), len(gold["relacoes"]), len(gold["perguntas"])
    return {
        "entidades_no_grafo": len(kb["entities"]), "relacoes_no_grafo": len(kb["relations"]),
        "entidades_encontradas": n_e - len(missing), "entidades_do_gabarito": n_e,
        "entidades_ausentes": missing, "entidades_partidas": split, "nos_que_juntam_duas": impure,
        "relacoes_encontradas": n_r - len(rel_miss), "relacoes_do_gabarito": n_r, "relacoes_ausentes": rel_miss,
        "perguntas_cobertas": n_q - len(q_miss), "perguntas_do_gabarito": n_q, "perguntas_nao_cobertas": q_miss,
        "nos_de_ruido": noise,
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("gabarito")
    ap.add_argument("bases", nargs="+")
    ap.add_argument("--detalhes", action="store_true", help="lista o que faltou em cada base")
    ap.add_argument("--json", help="grava o resultado completo neste arquivo")
    args = ap.parse_args()
    gold = json.loads(Path(args.gabarito).read_text(encoding="utf-8"))
    results = {}
    for path in args.bases:
        kb = json.loads(Path(path).read_text(encoding="utf-8"))
        label = Path(path).parent.name or Path(path).stem
        problems = check_gold(gold, kb)
        if problems:
            print(f"GABARITO NÃO CONFERE com o texto de {label}:")
            for p in problems:
                print("  ", p)
            sys.exit(2)
        results[label] = measure(gold, kb)

    def pct(a: int, b: int) -> str:
        return f"{a}/{b} ({100 * a / max(1, b):.0f}%)"

    rows = [
        ("Entidades no grafo", lambda r: r["entidades_no_grafo"]),
        ("Relações no grafo", lambda r: r["relacoes_no_grafo"]),
        ("Entidades do gabarito com nó", lambda r: pct(r["entidades_encontradas"], r["entidades_do_gabarito"])),
        ("Entidades partidas em vários nós", lambda r: len(r["entidades_partidas"])),
        ("Nós que juntam duas entidades", lambda r: len(r["nos_que_juntam_duas"])),
        ("Relações esperadas encontradas", lambda r: pct(r["relacoes_encontradas"], r["relacoes_do_gabarito"])),
        ("Perguntas cobertas (aproximação)", lambda r: pct(r["perguntas_cobertas"], r["perguntas_do_gabarito"])),
        (f"Nós de ruído (grau >= {NOISE_DEGREE}, fora do gabarito)", lambda r: len(r["nos_de_ruido"])),
    ]
    width = max(len(name) for name, _ in rows)
    print(" " * width, *(f"{label:>22s}" for label in results))
    for name, get in rows:
        print(f"{name:{width}s}", *(f"{str(get(r)):>22s}" for r in results.values()))
    if args.detalhes:
        for label, r in results.items():
            print(f"\n== {label} ==")
            for key in ("entidades_ausentes", "entidades_partidas", "nos_que_juntam_duas", "nos_de_ruido",
                        "relacoes_ausentes", "perguntas_nao_cobertas"):
                print(f"{key}: {json.dumps(r[key], ensure_ascii=False)}")
    if args.json:
        Path(args.json).write_text(json.dumps(results, ensure_ascii=False, indent=1), encoding="utf-8")


if __name__ == "__main__":
    main()
