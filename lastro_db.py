"""
lastro_db.py — armazenamento do Lastro Gateway em PostgreSQL.

    docker compose up -d                     # sobe o Postgres (docker-compose.yml)
    python lastro_db.py migrar               # copia para o banco o que hoje está em arquivos
    python lastro_db.py status               # contagem por tabela

Com DATABASE_URL definida (no ambiente ou no .env), o gateway guarda no banco os usuários, tokens,
sessões, spaces, membros, chaves, a auditoria e o grafo compilado (entidades, relações e trechos), e a
busca passa a ser a de texto do próprio Postgres. Continuam em disco, na pasta do space: os arquivos
enviados (docs/) e as saídas da compilação (base/: estado entre execuções, JSON, GraphML, HTML).

Sem DATABASE_URL o gateway segue só com arquivos, como antes.

Variáveis: DATABASE_URL (postgresql://usuario:senha@host:porta/banco), LASTRO_DB_SCHEMA (padrão
"lastro"), LASTRO_DB_IDIOMA (configuração de busca de texto do Postgres, padrão "portuguese").
Dependência: psycopg[binary,pool].
"""
from __future__ import annotations

import atexit
import json
import os
import re
import sys
import unicodedata
from datetime import datetime
from pathlib import Path

TABLES = ("usuarios", "tokens", "sessoes", "spaces", "membros", "chaves", "auditoria", "entidades", "relacoes", "trechos")

SCHEMA = """
CREATE TABLE IF NOT EXISTS usuarios (
    usuario     text PRIMARY KEY,
    nome        text NOT NULL DEFAULT '',
    admin       boolean NOT NULL DEFAULT false,
    senha_sal   text NOT NULL,
    senha_hash  text NOT NULL,
    criado_em   timestamp
);
CREATE TABLE IF NOT EXISTS tokens (
    n           bigserial PRIMARY KEY,
    usuario     text NOT NULL REFERENCES usuarios ON DELETE CASCADE,
    id          text NOT NULL,
    rotulo      text NOT NULL DEFAULT '',
    prefixo     text NOT NULL DEFAULT '',
    hash        text NOT NULL,
    criado_em   timestamp,
    ultimo_uso  timestamp
);
CREATE INDEX IF NOT EXISTS tokens_hash ON tokens (hash);
CREATE TABLE IF NOT EXISTS sessoes (
    hash        text PRIMARY KEY,
    usuario     text NOT NULL REFERENCES usuarios ON DELETE CASCADE,
    expira      double precision NOT NULL
);
CREATE TABLE IF NOT EXISTS spaces (
    id          text PRIMARY KEY,
    nome        text NOT NULL,
    descricao   text NOT NULL DEFAULT '',
    perfil      text NOT NULL DEFAULT 'auto',
    criado_em   timestamp,
    status      text NOT NULL DEFAULT 'vazio',
    mensagem    text NOT NULL DEFAULT '',
    iniciado_em timestamp,
    ultimo      jsonb NOT NULL DEFAULT '{}',
    extra       jsonb NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS membros (
    space       text NOT NULL REFERENCES spaces ON DELETE CASCADE,
    usuario     text NOT NULL,
    papel       text NOT NULL,
    PRIMARY KEY (space, usuario)
);
CREATE TABLE IF NOT EXISTS chaves (
    n           bigserial PRIMARY KEY,
    space       text NOT NULL REFERENCES spaces ON DELETE CASCADE,
    id          text NOT NULL,
    rotulo      text NOT NULL DEFAULT '',
    prefixo     text NOT NULL DEFAULT '',
    hash        text NOT NULL,
    criada_em   timestamp,
    ultimo_uso  timestamp,
    usos        integer NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS chaves_space ON chaves (space);
CREATE INDEX IF NOT EXISTS chaves_hash ON chaves (hash);
CREATE TABLE IF NOT EXISTS auditoria (
    n           bigserial PRIMARY KEY,
    space       text NOT NULL REFERENCES spaces ON DELETE CASCADE,
    quando      timestamp NOT NULL,
    acao        text NOT NULL,
    usuario     text,
    detalhes    jsonb NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS auditoria_space ON auditoria (space, n DESC);
CREATE TABLE IF NOT EXISTS entidades (
    n           bigserial PRIMARY KEY,
    space       text NOT NULL REFERENCES spaces ON DELETE CASCADE,
    nome        text NOT NULL,
    tipo        text,
    nomes       text[] NOT NULL,            -- nome e outros nomes, sem acento e em minúsculas
    dados       jsonb NOT NULL,             -- a entidade como a compilação entregou
    busca       tsvector NOT NULL
);
CREATE INDEX IF NOT EXISTS entidades_space ON entidades (space, nome);
CREATE INDEX IF NOT EXISTS entidades_nomes ON entidades USING gin (nomes);
CREATE INDEX IF NOT EXISTS entidades_busca ON entidades USING gin (busca);
CREATE TABLE IF NOT EXISTS relacoes (
    n           bigserial PRIMARY KEY,
    space       text NOT NULL REFERENCES spaces ON DELETE CASCADE,
    origem      text NOT NULL,
    predicado   text NOT NULL,
    destino     text NOT NULL,
    confianca   real,
    dados       jsonb NOT NULL,
    busca       tsvector NOT NULL
);
CREATE INDEX IF NOT EXISTS relacoes_origem ON relacoes (space, origem);
CREATE INDEX IF NOT EXISTS relacoes_destino ON relacoes (space, destino);
CREATE INDEX IF NOT EXISTS relacoes_busca ON relacoes USING gin (busca);
CREATE TABLE IF NOT EXISTS trechos (
    n           bigserial PRIMARY KEY,
    space       text NOT NULL REFERENCES spaces ON DELETE CASCADE,
    documento   text,
    dados       jsonb NOT NULL,
    busca       tsvector NOT NULL
);
CREATE INDEX IF NOT EXISTS trechos_space ON trechos (space);
CREATE INDEX IF NOT EXISTS trechos_busca ON trechos USING gin (busca);
"""

_SPACE_COLUMNS = ("id", "nome", "descricao", "perfil", "criado_em", "status", "mensagem", "iniciado_em", "ultimo",
                  "chaves", "membros")


def load_env(path: Path) -> list[str]:
    """Lê NOME=valor de um arquivo .env; o que já está no ambiente vale mais. Devolve os nomes lidos."""
    names = []
    if path.is_file():
        for line in path.read_text(encoding="utf-8-sig").splitlines():
            name, sep, value = line.strip().partition("=")
            if sep and name and not name.startswith("#"):
                names.append(name.strip())
                os.environ.setdefault(name.strip(), value.strip().strip("\"'"))
    return names


def plain(text) -> str:
    """Minúsculas e sem acento: a forma em que o texto é indexado e consultado."""
    text = unicodedata.normalize("NFD", str(text or "").casefold())
    return "".join(ch for ch in text if unicodedata.category(ch) != "Mn")


def _ts(value):
    return datetime.fromisoformat(value) if value else None


def _iso(value):
    return value.isoformat(timespec="seconds") if value else None


class Database:
    def __init__(self, url: str, schema: str = "lastro", language: str = "portuguese"):
        from psycopg.rows import dict_row
        from psycopg.types.json import Jsonb
        from psycopg_pool import ConnectionPool

        for label, value in (("LASTRO_DB_SCHEMA", schema), ("LASTRO_DB_IDIOMA", language)):
            if not re.fullmatch(r"[a-z_][a-z0-9_]{0,62}", value or ""):
                raise ValueError(f"{label} inválido: use letras minúsculas, números e _.")
        self.schema, self.language, self._json = schema, language, Jsonb

        def configure(conn) -> None:
            conn.execute(f'SET search_path TO "{schema}"')

        self.pool = ConnectionPool(url, min_size=1, max_size=10, open=False, configure=configure,
                                   kwargs={"autocommit": True, "row_factory": dict_row})
        self.pool.open(wait=True, timeout=15)
        atexit.register(self.pool.close)
        with self.pool.connection() as c:
            c.execute(f'CREATE SCHEMA IF NOT EXISTS "{schema}"')
            c.execute(SCHEMA)

    def close(self) -> None:
        self.pool.close()

    def drop_schema(self) -> None:
        """Apaga o esquema inteiro. Só para esquemas de teste."""
        with self.pool.connection() as c:
            c.execute(f'DROP SCHEMA IF EXISTS "{self.schema}" CASCADE')

    def counts(self) -> dict:
        with self.pool.connection() as c:
            return {t: c.execute(f"SELECT count(*) AS n FROM {t}").fetchone()["n"] for t in TABLES}

    # ---- usuários e tokens (o gateway lê e grava o conjunto inteiro, como fazia com o arquivo)
    def load_users(self) -> dict:
        with self.pool.connection() as c:
            users = {r["usuario"]: {"nome": r["nome"], "admin": r["admin"], "criado_em": _iso(r["criado_em"]),
                                    "senha": {"sal": r["senha_sal"], "hash": r["senha_hash"]}}
                     for r in c.execute("SELECT * FROM usuarios ORDER BY usuario")}
            for t in c.execute("SELECT * FROM tokens ORDER BY n"):
                users[t["usuario"]].setdefault("tokens", []).append(
                    {"id": t["id"], "rotulo": t["rotulo"], "prefixo": t["prefixo"], "hash": t["hash"],
                     "criado_em": _iso(t["criado_em"]), "ultimo_uso": _iso(t["ultimo_uso"])})
        return users

    def save_users(self, users: dict) -> None:
        with self.pool.connection() as c, c.transaction():
            c.execute("DELETE FROM usuarios WHERE NOT (usuario = ANY(%s))", (list(users),))
            c.execute("DELETE FROM tokens")
            for name, u in users.items():
                c.execute("""INSERT INTO usuarios (usuario, nome, admin, senha_sal, senha_hash, criado_em)
                             VALUES (%s, %s, %s, %s, %s, %s)
                             ON CONFLICT (usuario) DO UPDATE SET nome = EXCLUDED.nome, admin = EXCLUDED.admin,
                                 senha_sal = EXCLUDED.senha_sal, senha_hash = EXCLUDED.senha_hash""",
                          (name, u.get("nome", ""), bool(u.get("admin")), u["senha"]["sal"], u["senha"]["hash"],
                           _ts(u.get("criado_em"))))
                for t in u.get("tokens", []):
                    c.execute("""INSERT INTO tokens (usuario, id, rotulo, prefixo, hash, criado_em, ultimo_uso)
                                 VALUES (%s, %s, %s, %s, %s, %s, %s)""",
                              (name, t["id"], t.get("rotulo", ""), t.get("prefixo", ""), t["hash"],
                               _ts(t.get("criado_em")), _ts(t.get("ultimo_uso"))))

    # ---- sessões: no banco elas sobrevivem ao reinício do servidor
    def put_session(self, digest: str, username: str, expires: float) -> None:
        with self.pool.connection() as c:
            c.execute("DELETE FROM sessoes WHERE expira < extract(epoch FROM now())")
            c.execute("INSERT INTO sessoes (hash, usuario, expira) VALUES (%s, %s, %s)", (digest, username, expires))

    def get_session(self, digest: str) -> dict | None:
        with self.pool.connection() as c:
            return c.execute("SELECT usuario, expira FROM sessoes WHERE hash = %s", (digest,)).fetchone()

    def drop_session(self, digest: str) -> None:
        with self.pool.connection() as c:
            c.execute("DELETE FROM sessoes WHERE hash = %s", (digest,))

    def drop_user_sessions(self, username: str) -> None:
        with self.pool.connection() as c:
            c.execute("DELETE FROM sessoes WHERE usuario = %s", (username,))

    # ---- spaces, com as chaves e os membros
    def space_exists(self, sid: str) -> bool:
        with self.pool.connection() as c:
            return c.execute("SELECT 1 AS x FROM spaces WHERE id = %s", (sid,)).fetchone() is not None

    def space_ids(self) -> list[str]:
        with self.pool.connection() as c:
            return [r["id"] for r in c.execute("SELECT id FROM spaces ORDER BY id")]

    def read_space(self, sid: str) -> dict | None:
        with self.pool.connection() as c:
            row = c.execute("SELECT * FROM spaces WHERE id = %s", (sid,)).fetchone()
            if not row:
                return None
            keys = c.execute("SELECT * FROM chaves WHERE space = %s ORDER BY n", (sid,)).fetchall()
            members = c.execute("SELECT usuario, papel FROM membros WHERE space = %s", (sid,)).fetchall()
        space = {"id": row["id"], "nome": row["nome"], "descricao": row["descricao"], "perfil": row["perfil"],
                 "criado_em": _iso(row["criado_em"]), "status": row["status"], "mensagem": row["mensagem"],
                 "chaves": [{"id": k["id"], "rotulo": k["rotulo"], "prefixo": k["prefixo"], "hash": k["hash"],
                             "criada_em": _iso(k["criada_em"]), "ultimo_uso": _iso(k["ultimo_uso"]), "usos": k["usos"]}
                            for k in keys],
                 "ultimo": row["ultimo"] or {}, "membros": {m["usuario"]: m["papel"] for m in members}}
        if row["iniciado_em"]:
            space["iniciado_em"] = _iso(row["iniciado_em"])
        return {**(row["extra"] or {}), **space}

    def write_space(self, space: dict) -> None:
        sid = space["id"]
        extra = {k: v for k, v in space.items() if k not in _SPACE_COLUMNS}
        with self.pool.connection() as c, c.transaction():
            c.execute("""INSERT INTO spaces (id, nome, descricao, perfil, criado_em, status, mensagem, iniciado_em, ultimo, extra)
                         VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                         ON CONFLICT (id) DO UPDATE SET nome = EXCLUDED.nome, descricao = EXCLUDED.descricao,
                             perfil = EXCLUDED.perfil, status = EXCLUDED.status, mensagem = EXCLUDED.mensagem,
                             iniciado_em = EXCLUDED.iniciado_em, ultimo = EXCLUDED.ultimo, extra = EXCLUDED.extra""",
                      (sid, space["nome"], space.get("descricao", ""), space.get("perfil", "auto"),
                       _ts(space.get("criado_em")), space.get("status", "vazio"), space.get("mensagem", ""),
                       _ts(space.get("iniciado_em")), self._json(space.get("ultimo") or {}), self._json(extra)))
            c.execute("DELETE FROM chaves WHERE space = %s", (sid,))
            for k in space.get("chaves", []):
                c.execute("""INSERT INTO chaves (space, id, rotulo, prefixo, hash, criada_em, ultimo_uso, usos)
                             VALUES (%s, %s, %s, %s, %s, %s, %s, %s)""",
                          (sid, k["id"], k.get("rotulo", ""), k.get("prefixo", ""), k["hash"], _ts(k.get("criada_em")),
                           _ts(k.get("ultimo_uso")), int(k.get("usos") or 0)))
            c.execute("DELETE FROM membros WHERE space = %s", (sid,))
            for username, role in (space.get("membros") or {}).items():
                c.execute("INSERT INTO membros (space, usuario, papel) VALUES (%s, %s, %s)", (sid, username, role))

    def delete_space(self, sid: str) -> None:
        with self.pool.connection() as c:
            c.execute("DELETE FROM spaces WHERE id = %s", (sid,))

    def space_of_key(self, digest: str) -> str | None:
        with self.pool.connection() as c:
            row = c.execute("SELECT space FROM chaves WHERE hash = %s", (digest,)).fetchone()
        return row["space"] if row else None

    # ---- auditoria: só acrescenta
    def audit(self, sid: str, record: dict) -> None:
        rest = {k: v for k, v in record.items() if k not in ("quando", "acao", "usuario")}
        with self.pool.connection() as c:
            c.execute("INSERT INTO auditoria (space, quando, acao, usuario, detalhes) VALUES (%s, %s, %s, %s, %s)",
                      (sid, _ts(record["quando"]), record["acao"], record.get("usuario"), self._json(rest)))

    def read_audit(self, sid: str, limit: int = 200) -> list[dict]:
        with self.pool.connection() as c:
            rows = c.execute("SELECT * FROM auditoria WHERE space = %s ORDER BY n DESC LIMIT %s", (sid, limit)).fetchall()
        return [{"quando": _iso(r["quando"]), "acao": r["acao"], **(r["detalhes"] or {}),
                 **({"usuario": r["usuario"]} if r["usuario"] is not None else {})} for r in rows]

    def audit_count(self, sid: str) -> int:
        with self.pool.connection() as c:
            return c.execute("SELECT count(*) AS n FROM auditoria WHERE space = %s", (sid,)).fetchone()["n"]

    # ---- grafo compilado e busca
    def sync_knowledge(self, sid: str, kb: dict) -> dict:
        """Troca o grafo do space pelo da última compilação (tudo em uma transação)."""
        vec = f"to_tsvector('{self.language}', %s)"
        with self.pool.connection() as c, c.transaction():
            for table in ("entidades", "relacoes", "trechos"):
                c.execute(f"DELETE FROM {table} WHERE space = %s", (sid,))
            with c.cursor() as cur:
                cur.executemany(
                    f"""INSERT INTO entidades (space, nome, tipo, nomes, dados, busca)
                        VALUES (%s, %s, %s, %s, %s, setweight({vec}, 'A') || setweight({vec}, 'B'))""",
                    [(sid, e["name"], e.get("type"), sorted({plain(n) for n in [e["name"]] + e.get("aliases", [])}),
                      self._json(e), plain(" ".join([e["name"]] + e.get("aliases", []))), plain(e.get("description", "")))
                     for e in kb.get("entities", [])])
                cur.executemany(
                    f"""INSERT INTO relacoes (space, origem, predicado, destino, confianca, dados, busca)
                        VALUES (%s, %s, %s, %s, %s, %s, {vec})""",
                    [(sid, r["src"], r["predicate"], r["tgt"], r.get("confidence"), self._json(r),
                      plain(" ".join([r["src"], r["predicate"].replace("_", " "), r["tgt"], r.get("description", "")]
                                     + [p.get("evidence", "") or "" for p in r.get("provenance", [])])))
                     for r in kb.get("relations", [])])
                cur.executemany(
                    f"INSERT INTO trechos (space, documento, dados, busca) VALUES (%s, %s, %s, {vec})",
                    [(sid, ch.get("doc"), self._json(ch), plain(ch.get("text", ""))) for ch in kb.get("chunks", [])])
        return {"entidades": len(kb.get("entities", [])), "relacoes": len(kb.get("relations", [])),
                "trechos": len(kb.get("chunks", []))}

    def has_knowledge(self, sid: str) -> bool:
        with self.pool.connection() as c:
            return c.execute("SELECT 1 AS x FROM trechos WHERE space = %s LIMIT 1", (sid,)).fetchone() is not None \
                or c.execute("SELECT 1 AS x FROM entidades WHERE space = %s LIMIT 1", (sid,)).fetchone() is not None

    def search(self, sid: str, terms: list[str], limit: int) -> tuple[list[dict], list[dict], list[dict]]:
        """Entidades, relações e trechos que casam com algum dos termos, do mais ao menos relevante.
        Os termos já vêm sem acento; o Postgres aplica o radical da língua (categorias ~ categoria)."""
        words = [t for t in terms if re.fullmatch(r"[a-z0-9]+", t)]
        if not words:
            return [], [], []
        q = f"to_tsquery('{self.language}', %s)"
        query = " | ".join(words)
        with self.pool.connection() as c:
            top = [r["dados"] for r in c.execute(
                f"""SELECT dados FROM entidades WHERE space = %s AND busca @@ {q}
                    ORDER BY ts_rank('{{0.1, 0.2, 0.33, 1.0}}', busca, {q}) DESC, nome LIMIT %s""",
                (sid, query, query, limit))]
            names = [e["name"] for e in top]
            rels = [r["dados"] for r in c.execute(
                f"""SELECT dados FROM relacoes
                    WHERE space = %s AND (origem = ANY(%s) OR destino = ANY(%s) OR busca @@ {q})
                    ORDER BY 2 * (origem = ANY(%s))::int + 2 * (destino = ANY(%s))::int + ts_rank(busca, {q}) DESC,
                             confianca DESC NULLS LAST, n LIMIT %s""",
                (sid, names, names, query, names, names, query, limit * 2))]
            chunks = [r["dados"] for r in c.execute(
                f"SELECT dados FROM trechos WHERE space = %s AND busca @@ {q} ORDER BY ts_rank(busca, {q}) DESC, n LIMIT %s",
                (sid, query, query, limit))]
        return top, rels, chunks

    def entity(self, sid: str, name: str) -> tuple[dict, list[dict]] | None:
        with self.pool.connection() as c:
            row = c.execute("SELECT dados FROM entidades WHERE space = %s AND %s = ANY(nomes) ORDER BY n LIMIT 1",
                            (sid, plain(name))).fetchone()
            if not row:
                return None
            e = row["dados"]
            rels = [r["dados"] for r in c.execute(
                "SELECT dados FROM relacoes WHERE space = %s AND (origem = %s OR destino = %s) ORDER BY n",
                (sid, e["name"], e["name"]))]
        return e, rels


def connect() -> Database | None:
    """O banco configurado em DATABASE_URL, ou None quando o gateway deve usar só arquivos."""
    url = os.environ.get("DATABASE_URL")
    if not url:
        return None
    return Database(url, os.environ.get("LASTRO_DB_SCHEMA", "lastro"), os.environ.get("LASTRO_DB_IDIOMA", "portuguese"))


def migrate(db: Database, root: Path) -> dict:
    """Copia para o banco o que o gateway guardava em arquivos em `root`. Pode rodar de novo: usuários e
    spaces são atualizados, a auditoria só entra em space que ainda não tem nenhuma no banco, e o grafo é
    recarregado. Os arquivos ficam onde estão."""
    done = {"usuarios": 0, "spaces": [], "auditoria": 0, "grafos": {}}
    users_file = root / "_sistema" / "usuarios.json"
    if users_file.exists():
        users = {**db.load_users(), **json.loads(users_file.read_text(encoding="utf-8"))}
        db.save_users(users)
        done["usuarios"] = len(users)
    for path in sorted(root.glob("*/space.json")):
        space = json.loads(path.read_text(encoding="utf-8"))
        space.setdefault("chaves", [])
        if space.get("status") == "compilando":
            space.update(status="erro", mensagem="A compilação foi interrompida porque o servidor parou.")
        db.write_space(space)
        done["spaces"].append(space["id"])
        log = path.parent / "auditoria.jsonl"
        if log.exists() and not db.audit_count(space["id"]):
            for line in log.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    db.audit(space["id"], json.loads(line))
                    done["auditoria"] += 1
        kb_file = path.parent / "base" / "knowledge_base.json"
        if kb_file.exists():
            done["grafos"][space["id"]] = db.sync_knowledge(space["id"], json.loads(kb_file.read_text(encoding="utf-8")))
    return done


if __name__ == "__main__":
    here = Path(__file__).parent
    load_env(here / ".env")
    command = sys.argv[1] if len(sys.argv) > 1 else "status"
    database = connect()
    if database is None:
        sys.exit("Defina DATABASE_URL (no ambiente ou no arquivo .env).")
    if command == "migrar":
        folder = Path(sys.argv[2]) if len(sys.argv) > 2 else Path(os.environ.get("LASTRO_SPACES", here / "spaces"))
        print(json.dumps(migrate(database, folder), ensure_ascii=False, indent=1))
    elif command != "status":
        sys.exit("Use: python lastro_db.py [status | migrar [pasta_dos_spaces]]")
    print(f"esquema {database.schema}:", json.dumps(database.counts(), ensure_ascii=False))
    database.close()
