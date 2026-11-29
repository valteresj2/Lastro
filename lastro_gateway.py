"""
lastro_gateway.py — gateway de bases de conhecimento: página de governança e API de consulta.

    $env:OPENROUTER_API_KEY = "sk-or-..."
    python lastro_gateway.py                 # abre em http://127.0.0.1:8765

Um *space* é uma base com nome: os documentos enviados, o grafo compilado pelo Lastro, o histórico
do que foi feito e as chaves de acesso. A página (/) cria spaces, recebe arquivos ou texto colado,
compila, mostra o grafo e emite chaves. A API (/v1/spaces/<id>/...) entrega o conhecimento do space a
outra plataforma, com a chave no cabeçalho `Authorization: Bearer <chave>`.

Servidor MCP em /mcp (transporte HTTP, JSON-RPC): assistentes como Claude e ChatGPT listam, consultam
e criam spaces e acrescentam conhecimento, com um token pessoal (os papéis do usuário) ou com a chave
de um space (só consulta). Para clientes que só falam stdio, use lastro_mcp.py.

Sem banco, só biblioteca padrão. A página pede login: o primeiro acesso cria o administrador, que cria os outros
usuários; cada space tem donos, editores e leitores. O servidor escuta em 127.0.0.1 e fala HTTP puro:
para expor na rede, ponha um proxy com HTTPS na frente (ele deve mandar X-Forwarded-Proto: https).

Variáveis de ambiente: OPENROUTER_API_KEY, OPENROUTER_MODEL, OPENROUTER_WORKERS, LASTRO_SPACES (pasta
dos spaces, padrão ./spaces), LASTRO_PORT, LASTRO_HOST. Ao iniciar, o gateway também lê um arquivo .env
ao lado deste (NOME=valor por linha, fora do git); o que já estiver no ambiente vale mais.

Com DATABASE_URL, usuários, sessões, spaces, chaves, auditoria e o grafo ficam no PostgreSQL e a busca
passa a ser a de texto do banco (ver lastro_db.py); os arquivos enviados e as saídas da compilação
continuam na pasta do space.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import sys
import threading
import time
import unicodedata
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

sys.path.insert(0, str(Path(__file__).parent))
from kg_compiler import PARSERS, openai_compatible_llm  # noqa: E402
from kg_estado import load as load_state  # noqa: E402
from lastro import STATE_FILE, compilar, corrigir, exportar  # noqa: E402
from lastro_db import connect as connect_database, load_env  # noqa: E402

ROOT = Path(os.environ.get("LASTRO_SPACES", Path(__file__).parent / "spaces"))
UI_FILE = Path(__file__).parent / "gateway_ui.html"
MODEL = os.environ.get("OPENROUTER_MODEL", "deepseek/deepseek-v4.1-flash-1017")
MAX_UPLOAD = 100 * 1024 * 1024
_STOP = {"de", "da", "do", "das", "dos", "que", "com", "para", "por", "uma", "um", "the", "and", "qual", "quais",
         "quem", "como", "onde", "quando", "sobre", "seu", "sua", "nos", "nas", "aos", "foi", "sao", "esta"}
_locks: dict[str, threading.Lock] = {}
_io = threading.RLock()                                         # ler-alterar-gravar o space.json, um por vez
_kb_cache: dict[str, tuple[float, dict]] = {}
_progress: dict[str, dict] = {}                                  # space -> avanço da compilação em curso
_db = None                                                      # lastro_db.Database, ou None: só arquivos


def use_database() -> bool:
    """Liga o armazenamento ao Postgres de DATABASE_URL (ver lastro_db.py). Sem a variável, fica em arquivos."""
    global _db
    _db = connect_database()
    return _db is not None


def make_llm():
    """Função prompt -> texto usada nas compilações. Trocável nos testes."""
    key = os.environ.get("OPENROUTER_API_KEY")
    if not key:
        raise RuntimeError("Defina a variável de ambiente OPENROUTER_API_KEY antes de iniciar o gateway.")
    return openai_compatible_llm("https://openrouter.ai/api/v1", key, MODEL)


class Refused(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


# --------------------------------------------------------------------------- #
# Usuários, senhas e sessões
#   - usuários em <spaces>/_sistema/usuarios.json; a senha fica como hash scrypt com sal;
#   - sessão: token aleatório em cookie HttpOnly e SameSite=Strict; o servidor guarda só o hash, em
#     memória (reiniciar o servidor encerra as sessões);
#   - papéis por space: leitor (vê), editor (envia, remove, compila, corrige), dono (chaves, membros,
#     exclusão). Administrador gerencia usuários e tem papel de dono em todos os spaces.
# --------------------------------------------------------------------------- #
ROLES = ("leitor", "editor", "dono")
SESSION_SECONDS = 12 * 3600
MIN_PASSWORD = 10
_sessions: dict[str, dict] = {}
_failures: dict[str, list[float]] = {}
_ctx = threading.local()                                        # quem está fazendo a requisição atual


def _users_file() -> Path:
    return ROOT / "_sistema" / "usuarios.json"


def load_users() -> dict:
    if _db:
        return _db.load_users()
    path = _users_file()
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def save_users(users: dict) -> None:
    if _db:
        return _db.save_users(users)
    path = _users_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(users, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def _session_put(digest: str, username: str) -> None:
    expires = time.time() + SESSION_SECONDS
    if _db:
        return _db.put_session(digest, username, expires)
    _sessions[digest] = {"usuario": username, "expira": expires}


def _session_get(digest: str) -> dict | None:
    return _db.get_session(digest) if _db else _sessions.get(digest)


def _session_drop(digest: str) -> None:
    _db.drop_session(digest) if _db else _sessions.pop(digest, None)


def _session_drop_user(username: str) -> None:
    if _db:
        return _db.drop_user_sessions(username)
    for token in [t for t, s in _sessions.items() if s["usuario"] == username]:
        _sessions.pop(token, None)


def _hash_password(password: str, salt: str | None = None) -> dict:
    salt = salt or secrets.token_hex(16)
    digest = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=2 ** 14, r=8, p=1, dklen=32)
    return {"sal": salt, "hash": digest.hex()}


def _valid_password(password) -> str:
    if not isinstance(password, str) or len(password) < MIN_PASSWORD:
        raise Refused(400, f"A senha precisa ter ao menos {MIN_PASSWORD} caracteres.")
    return password


def public_user(username: str, u: dict) -> dict:
    return {"usuario": username, "nome": u.get("nome", ""), "admin": bool(u.get("admin")), "criado_em": u.get("criado_em")}


def create_user(username: str, name: str, password: str, admin: bool = False) -> dict:
    username = str(username or "").strip().lower()
    if not re.fullmatch(r"[a-z0-9][a-z0-9._@-]{2,59}", username):
        raise Refused(400, "O usuário precisa ter de 3 a 60 caracteres: letras, números, ponto, hífen, _ ou @.")
    with _io:
        users = load_users()
        if username in users:
            raise Refused(409, f"Já existe o usuário '{username}'.")
        users[username] = {"nome": " ".join(str(name or "").split())[:80] or username, "admin": bool(admin),
                           "senha": _hash_password(_valid_password(password)), "criado_em": _now()}
        save_users(users)
    return public_user(username, users[username])


def set_password(username: str, password: str) -> None:
    with _io:
        users = load_users()
        if username not in users:
            raise Refused(404, "Usuário não encontrado.")
        users[username]["senha"] = _hash_password(_valid_password(password))
        save_users(users)
    _session_drop_user(username)                                 # senha trocada encerra as sessões abertas


def delete_user(username: str, by: str) -> None:
    with _io:
        users = load_users()
        if username not in users:
            raise Refused(404, "Usuário não encontrado.")
        if username == by:
            raise Refused(400, "Você não pode excluir o próprio usuário.")
        del users[username]
        _session_drop_user(username)
        save_users(users)
        for s in all_spaces():                                   # sai de todos os spaces
            if username in s.get("membros", {}):
                del s["membros"][username]
                write_space(s)


def login(username: str, password: str, origin: str = "") -> str:
    """Confere a senha e devolve o token da sessão. Cinco erros seguidos travam o usuário por um minuto."""
    username = str(username or "").strip().lower()
    recent = [t for t in _failures.get(username, []) if time.time() - t < 60]
    if len(recent) >= 5:
        raise Refused(429, "Muitas tentativas. Espere um minuto e tente de novo.")
    user = load_users().get(username)
    stored = (user or {}).get("senha") or _hash_password("senha-que-nao-existe", "00" * 16)   # mesmo custo sem usuário
    ok = hmac.compare_digest(_hash_password(str(password or ""), stored["sal"])["hash"], stored["hash"]) and bool(user)
    if not ok:
        _failures[username] = recent + [time.time()]
        raise Refused(401, "Usuário ou senha incorretos.")
    _failures.pop(username, None)
    token = secrets.token_urlsafe(32)
    _session_put(hashlib.sha256(token.encode()).hexdigest(), username)
    return token


def session_user(cookie_header: str | None) -> dict | None:
    """O usuário da sessão no cookie, ou None."""
    match = re.search(r"(?:^|;\s*)lastro_sessao=([A-Za-z0-9_-]+)", cookie_header or "")
    if not match:
        return None
    digest = hashlib.sha256(match.group(1).encode()).hexdigest()
    session = _session_get(digest)
    if not session or session["expira"] < time.time():
        _session_drop(digest)
        return None
    user = load_users().get(session["usuario"])
    return public_user(session["usuario"], user) if user else None


def logout(cookie_header: str | None) -> None:
    match = re.search(r"(?:^|;\s*)lastro_sessao=([A-Za-z0-9_-]+)", cookie_header or "")
    if match:
        _session_drop(hashlib.sha256(match.group(1).encode()).hexdigest())


def role_of(space: dict, user: dict | None) -> str | None:
    if not user:
        return None
    return "dono" if user["admin"] else space.get("membros", {}).get(user["usuario"])


def require_role(sid: str, user: dict | None, minimum: str) -> str:
    """O papel do usuário no space, ou 404/403. Quem não é membro nem fica sabendo que o space existe."""
    role = role_of(read_space(sid), user)
    if role is None:
        raise Refused(404, "Space não encontrado.")
    if ROLES.index(role) < ROLES.index(minimum):
        raise Refused(403, f"Esta ação pede o papel de {minimum}; o seu papel neste space é {role}.")
    return role


def set_member(sid: str, username: str, role: str | None) -> None:
    """Define o papel de um usuário no space, ou o tira (role=None). O space nunca fica sem dono."""
    username = str(username or "").strip().lower()
    with _io:
        space = read_space(sid)
        members = space.setdefault("membros", {})
        had_owner = "dono" in members.values()                   # space antigo, só com administradores, não tem
        if role is None:
            if username not in members:
                raise Refused(404, "Este usuário não é membro do space.")
            del members[username]
        else:
            if role not in ROLES:
                raise Refused(400, f"Papel desconhecido: {role}. Use um de {', '.join(ROLES)}.")
            if username not in load_users():
                raise Refused(404, f"Usuário '{username}' não existe.")
            members[username] = role
        if had_owner and "dono" not in members.values():
            raise Refused(400, "O space precisa ter ao menos um dono.")
        write_space(space)
    audit(sid, "membro_removido" if role is None else "membro_definido", membro=username, **({"papel": role} if role else {}))


# --------------------------------------------------------------------------- #
# Spaces: a pasta spaces/<id>/ guarda docs/ e base/; a ficha do space e a auditoria ficam em
# space.json e auditoria.jsonl, ou no Postgres quando há DATABASE_URL
# --------------------------------------------------------------------------- #


def _plain(text: str) -> str:
    text = unicodedata.normalize("NFD", str(text).casefold())
    return "".join(ch for ch in text if unicodedata.category(ch) != "Mn")


def _slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", _plain(name)).strip("-")[:48]


def space_dir(sid: str) -> Path:
    if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", sid or ""):
        raise Refused(404, "Space não encontrado.")
    path = ROOT / sid
    if not (_db.space_exists(sid) if _db else (path / "space.json").exists()):
        raise Refused(404, "Space não encontrado.")
    return path


def read_space(sid: str) -> dict:
    path = space_dir(sid)
    if _db:
        space = _db.read_space(sid)
        if space is None:
            raise Refused(404, "Space não encontrado.")
        return space
    return json.loads((path / "space.json").read_text(encoding="utf-8"))


def all_spaces() -> list[dict]:
    if _db:
        return [s for s in map(_db.read_space, _db.space_ids()) if s]
    return [json.loads(p.read_text(encoding="utf-8")) for p in sorted(ROOT.glob("*/space.json"))] if ROOT.exists() else []


def write_space(space: dict) -> None:
    if _db:
        return _db.write_space(space)
    path = ROOT / space["id"] / "space.json"
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(space, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def audit(sid: str, action: str, **details) -> None:
    """Trilha de auditoria: uma linha por ação, só acrescentada."""
    details.setdefault("usuario", getattr(_ctx, "user", None) or "sistema")
    if getattr(_ctx, "via", None):
        details.setdefault("canal", _ctx.via)
    record = {"quando": _now(), "acao": action, **details}
    if _db:
        return _db.audit(sid, record)
    with (ROOT / sid / "auditoria.jsonl").open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")


def read_audit(sid: str, limit: int = 200) -> list[dict]:
    if _db:
        return _db.read_audit(sid, limit)
    path = ROOT / sid / "auditoria.jsonl"
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    return [json.loads(x) for x in lines[-limit:]][::-1]


def create_space(name: str, profile: str = "auto", description: str = "", owner: str | None = None) -> dict:
    name = " ".join(str(name or "").split())
    if not 2 <= len(name) <= 80:
        raise Refused(400, "O nome do space precisa ter de 2 a 80 caracteres.")
    sid = _slug(name)
    if not sid or sid.startswith("_"):
        raise Refused(400, "O nome precisa ter letras ou números.")
    if (_db.space_exists(sid) if _db else (ROOT / sid).exists()):
        raise Refused(409, f"Já existe um space com o nome '{name}'.")
    (ROOT / sid / "docs").mkdir(parents=True, exist_ok=True)
    (ROOT / sid / "base").mkdir(exist_ok=True)
    space = {"id": sid, "nome": name, "descricao": str(description or "")[:400], "perfil": profile or "auto",
             "criado_em": _now(), "status": "vazio", "mensagem": "", "chaves": [], "ultimo": {},
             "membros": {owner: "dono"} if owner else {}}
    write_space(space)
    audit(sid, "space_criado", nome=name, perfil=space["perfil"])
    return space


def list_spaces(user: dict | None = None) -> list[dict]:
    """Os spaces em que o usuário tem papel (sem usuário: todos, para uso em scripts)."""
    out = []
    for s in all_spaces():
        role = role_of(s, user) if user else "dono"
        if role is None:
            continue
        docs = ROOT / s["id"] / "docs"
        out.append({k: s.get(k) for k in ("id", "nome", "descricao", "status", "criado_em", "ultimo")}
                   | {"documentos": sum(1 for f in docs.iterdir() if f.is_file()) if docs.is_dir() else 0, "papel": role,
                      "pct": (_progress.get(s["id"]) or {}).get("pct") if s.get("status") == "compilando" else None})
    return out


def safe_name(name: str) -> str:
    name = Path(unquote(name).replace("\\", "/")).name.strip()
    if not name or name.startswith(".") or Path(name).suffix.lower() not in PARSERS:
        raise Refused(400, f"Tipo de arquivo não aceito: {name or '(sem nome)'}. Aceitos: {', '.join(sorted(PARSERS))}")
    return name


def documents(sid: str) -> list[dict]:
    """Arquivos do space e a situação de cada um em relação à base compilada."""
    root = space_dir(sid)
    state = load_state(root / "base" / STATE_FILE)["documentos"]
    docs = []
    for f in sorted((root / "docs").iterdir()):
        if not f.is_file():
            continue
        digest = hashlib.sha256(f.read_bytes()).hexdigest()
        rec = state.get(f.name)
        docs.append({"nome": f.name, "bytes": f.stat().st_size, "sha256": digest,
                     "enviado_em": datetime.fromtimestamp(f.stat().st_mtime).isoformat(timespec="seconds"),
                     "situacao": "na base" if rec and rec.get("sha256") == digest else
                     "alterado, aguardando compilação" if rec else "novo, aguardando compilação",
                     "perfil": ((rec or {}).get("perfil") or {}).get("perfil"),
                     "trechos": len((rec or {}).get("chunks", []))})
    present = {d["nome"] for d in docs}
    docs += [{"nome": n, "situacao": "removido, sai na próxima compilação", "bytes": 0} for n in state if n not in present]
    return docs


def save_file(sid: str, name: str, data: bytes, channel: str = "arquivo") -> dict:
    root, name = space_dir(sid), safe_name(name)
    if not data:
        raise Refused(400, "Arquivo vazio.")
    target = root / "docs" / name
    replaced = target.exists()
    target.write_bytes(data)
    digest = hashlib.sha256(data).hexdigest()
    audit(sid, "documento_substituido" if replaced else "documento_adicionado", documento=name, bytes=len(data),
          sha256=digest, canal=channel)
    return {"nome": name, "bytes": len(data), "sha256": digest, "substituiu": replaced}


def remove_file(sid: str, name: str) -> None:
    target = space_dir(sid) / "docs" / safe_name(name)
    if not target.exists():
        raise Refused(404, "Documento não encontrado.")
    target.unlink()
    audit(sid, "documento_removido", documento=target.name)


# --------------------------------------------------------------------------- #
# Compilação (uma por vez em cada space, em segundo plano)
# --------------------------------------------------------------------------- #
def start_compile(sid: str, redo: bool = False, wait: bool = False) -> None:
    root = space_dir(sid)
    lock = _locks.setdefault(sid, threading.Lock())
    if not lock.acquire(blocking=False):
        raise Refused(409, "Este space já está sendo compilado.")
    try:
        if not any(f.is_file() for f in (root / "docs").iterdir()) and not load_state(root / "base" / STATE_FILE)["documentos"]:
            raise Refused(400, "Adicione ao menos um documento antes de compilar.")
        with _io:
            space = read_space(sid)
            space.update(status="compilando", mensagem="", iniciado_em=_now())
            write_space(space)
    except Exception:
        lock.release()
        raise

    who = getattr(_ctx, "user", None)
    _progress[sid] = {"pct": 0.0, "etapa": "leitura", "descricao": "Preparando", "feito": 0, "total": 0,
                      "documentos": [], "iniciado_em": _now()}

    def run() -> None:
        _ctx.user = who                                          # a auditoria da compilação leva quem a pediu
        t0 = time.time()
        space, changes = read_space(sid), {}
        try:
            present = {f.name for f in (root / "docs").iterdir() if f.is_file()}
            gone = [n for n in load_state(root / "base" / STATE_FILE)["documentos"] if n not in present]
            state = load_state(root / "base" / STATE_FILE)["documentos"]
            pending = sorted(n for n in present if hashlib.sha256((root / "docs" / n).read_bytes()).hexdigest()
                             != (state.get(n) or {}).get("sha256"))
            _progress[sid].update(documentos=pending if not redo else sorted(present))

            def on_progress(event: dict) -> None:
                _progress[sid].update(event, atualizado_em=_now())

            kb = compilar([root / "docs"], llm=make_llm(), saida=root / "base", perfil=space.get("perfil", "auto"),
                          remover=gone, refazer=redo, workers=int(os.environ.get("OPENROUTER_WORKERS", "8")),
                          progresso=on_progress)
            kb.report["segundos"], kb.report["modelo"] = round(time.time() - t0, 1), MODEL
            exportar(kb, root / "base", titulo=space["nome"],
                     subtitulo=f"{len(kb.entities)} entidades e {len(kb.relations)} relações. Toque em um nó para "
                               "ver o trecho que sustenta cada relação.")
            if _db:
                _db.sync_knowledge(sid, json.loads((root / "base" / "knowledge_base.json").read_text(encoding="utf-8")))
            r = kb.report
            summary = {"quando": _now(), "entidades": len(kb.entities), "relacoes": len(kb.relations),
                       "trechos": len(kb.chunks), "segundos": r["segundos"], "modelo": MODEL,
                       "chamadas_ao_llm": sum(r.get("chamadas_ao_llm_por_passo", {}).values()),
                       "ingestao": r.get("ingestao", {}), "perfis": r.get("perfis", {}),
                       "portoes": r.get("portoes", {}), "documentos_para_revisao": r.get("documentos_para_revisao", []),
                       "laco_de_cobertura": r.get("laco_de_cobertura", {}), "rejeicoes": r.get("rejeicoes", {}),
                       "falhas_de_llm": r.get("falhas_de_llm", 0),
                       "fusoes": {"juiz": r.get("registro", {}).get("fusoes_pelo_juiz", []),
                                  "portao": r.get("registro", {}).get("fusoes_pelo_portao", []),
                                  "consolidacao": [f["par"] for f in (r.get("consolidacao") or {}).get("fusoes", [])]},
                       "correcoes_aplicadas": r.get("registro", {}).get("correcoes_aplicadas", [])}
            _progress[sid].update(pct=100.0, descricao="Concluído")
            failed = summary["falhas_de_llm"]
            changes = {"status": "pronto", "ultimo": summary,
                       "mensagem": f"{failed} chamada(s) ao modelo falharam: a base está incompleta. Atualize a base "
                                   "para tentar de novo só o que faltou." if failed else ""}
            audit(sid, "compilacao", refazer=redo, **{k: summary[k] for k in (
                "entidades", "relacoes", "segundos", "chamadas_ao_llm", "ingestao", "documentos_para_revisao", "modelo")})
        except Exception as exc:                                 # o space fica com a base anterior, se houver
            changes = {"status": "erro", "mensagem": f"{type(exc).__name__}: {exc}"[:600]}
            audit(sid, "compilacao_falhou", erro=changes["mensagem"])
        finally:
            _progress.pop(sid, None)
            with _io:                                            # chaves criadas durante a compilação ficam
                fresh = read_space(sid)
                fresh.update(changes)
                write_space(fresh)
            lock.release()

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    if wait:
        thread.join()


# --------------------------------------------------------------------------- #
# Chaves de acesso: só o hash fica em disco; a chave aparece uma vez
# --------------------------------------------------------------------------- #
def new_key(sid: str, label: str = "") -> dict:
    key = "lastro_" + secrets.token_urlsafe(32)
    meta = {"id": secrets.token_hex(4), "rotulo": " ".join(str(label or "").split())[:60] or "sem rótulo",
            "prefixo": key[:13], "hash": hashlib.sha256(key.encode()).hexdigest(), "criada_em": _now(),
            "ultimo_uso": None, "usos": 0}
    with _io:
        space = read_space(sid)
        space["chaves"].append(meta)
        write_space(space)
    audit(sid, "chave_criada", chave=meta["id"], rotulo=meta["rotulo"])
    return {**{k: v for k, v in meta.items() if k != "hash"}, "chave": key}


def revoke_key(sid: str, key_id: str) -> None:
    with _io:
        space = read_space(sid)
        kept = [k for k in space["chaves"] if k["id"] != key_id]
        if len(kept) == len(space["chaves"]):
            raise Refused(404, "Chave não encontrada.")
        space["chaves"] = kept
        write_space(space)
    audit(sid, "chave_revogada", chave=key_id)


def check_key(sid: str, header: str | None) -> dict:
    """Confere `Authorization: Bearer <chave>` contra as chaves do space e conta o uso."""
    token = (header or "").removeprefix("Bearer ").strip()
    digest = hashlib.sha256(token.encode()).hexdigest()
    with _io:
        space = read_space(sid)
        for k in space["chaves"]:
            if token and hmac.compare_digest(k["hash"], digest):
                k["ultimo_uso"], k["usos"] = _now(), k.get("usos", 0) + 1
                write_space(space)
                return k
    raise Refused(401, "Chave de acesso ausente ou inválida para este space.")


# --------------------------------------------------------------------------- #
# Consulta ao conhecimento de um space
# --------------------------------------------------------------------------- #
def knowledge(sid: str) -> dict:
    path = space_dir(sid) / "base" / "knowledge_base.json"
    if not path.exists():
        raise Refused(409, "Este space ainda não tem uma base compilada.")
    mtime = path.stat().st_mtime
    if _kb_cache.get(sid, (0, None))[0] != mtime:
        _kb_cache[sid] = (mtime, json.loads(path.read_text(encoding="utf-8")))
    return _kb_cache[sid][1]


def _terms(text: str) -> set:
    return {w for w in re.findall(r"[a-z0-9]+", _plain(text)) if len(w) >= 3 and w not in _STOP}


def _sources(item: dict, n: int = 3) -> list[dict]:
    return [{"documento": p["doc"], "pagina": p.get("page"), "trecho": p.get("evidence", ""), "origem": p.get("method")}
            for p in item.get("provenance", [])[:n]]


def search(sid: str, query: str, limit: int = 8) -> dict:
    """Busca por palavras: entidades, relações com o trecho que as sustenta e trechos dos documentos.
    É recuperação léxica, sem embeddings."""
    terms = _terms(query)
    if not terms:
        raise Refused(400, "Informe a consulta no parâmetro q.")
    limit = max(1, min(int(limit), 50))
    if _db:                                                      # busca de texto do Postgres
        space_dir(sid)
        if not _db.has_knowledge(sid):
            raise Refused(409, "Este space ainda não tem uma base compilada.")
        return _answer(query, *_db.search(sid, sorted(terms), limit))
    kb = knowledge(sid)
    scored = []
    for e in kb["entities"]:
        names = _terms(" ".join([e["name"]] + e.get("aliases", [])))
        score = 3 * len(terms & names) + len(terms & _terms(e.get("description", "")))
        if score:
            scored.append((score, e))
    scored.sort(key=lambda x: (-x[0], x[1]["name"]))
    top = [e for _, e in scored[:limit]]
    names = {e["name"] for e in top}
    rels = []
    for r in kb["relations"]:
        text = " ".join([r["src"], r["predicate"], r["tgt"], r.get("description", "")]
                        + [p.get("evidence", "") for p in r.get("provenance", [])])
        score = len(terms & _terms(text)) + 2 * (r["src"] in names) + 2 * (r["tgt"] in names)
        if score >= 2:
            rels.append((score, r))
    rels.sort(key=lambda x: (-x[0], -x[1].get("confidence", 0)))
    chunks = sorted(((len(terms & _terms(c["text"])), c) for c in kb["chunks"]), key=lambda x: -x[0])
    return _answer(query, top, [r for _, r in rels[:limit * 2]], [c for s, c in chunks[:limit] if s])


def _answer(query: str, top: list[dict], rels: list[dict], chunks: list[dict]) -> dict:
    return {
        "consulta": query,
        "entidades": [{"nome": e["name"], "tipo": e["type"], "descricao": e.get("description", ""),
                       "outros_nomes": e.get("aliases", []), "atributos": e.get("attributes", [])[:10],
                       "fontes": _sources(e)} for e in top],
        "relacoes": [{"origem": r["src"], "predicado": r["predicate"], "destino": r["tgt"],
                      "descricao": r.get("description", ""), "confianca": r.get("confidence"),
                      "fontes": _sources(r)} for r in rels],
        "trechos": [{"documento": c["doc"], "paginas": c.get("pages", []), "secao": c.get("heading_path", []),
                     "texto": c["text"]} for c in chunks],
    }


def entity(sid: str, name: str) -> dict:
    if _db:
        space_dir(sid)
        if not _db.has_knowledge(sid):
            raise Refused(409, "Este space ainda não tem uma base compilada.")
        found = _db.entity(sid, name)
    else:
        kb, key = knowledge(sid), _plain(name)
        found = next(((e, [r for r in kb["relations"] if e["name"] in (r["src"], r["tgt"])]) for e in kb["entities"]
                      if key in {_plain(e["name"])} | {_plain(a) for a in e.get("aliases", [])}), None)
    if not found:
        raise Refused(404, "Entidade não encontrada neste space.")
    e, rels = found
    return {"nome": e["name"], "tipo": e["type"], "descricao": e.get("description", ""),
            "outros_nomes": e.get("aliases", []), "atributos": e.get("attributes", []), "fontes": _sources(e, 10),
            "relacoes": [{"origem": r["src"], "predicado": r["predicate"], "destino": r["tgt"],
                          "confianca": r.get("confidence"), "fontes": _sources(r)} for r in rels]}


def details(sid: str, base_url: str, user: dict | None = None) -> dict:
    space = read_space(sid)
    role = role_of(space, user) if user else "dono"
    users = load_users()
    return {**{k: v for k, v in space.items() if k not in ("chaves", "membros")},
            "papel": role,
            "progresso": _progress.get(sid) if space.get("status") == "compilando" else None,
            # chaves e membros são assunto do dono
            "chaves": [{k: v for k, v in key.items() if k != "hash"} for key in space["chaves"]] if role == "dono" else [],
            "membros": [{"usuario": u, "nome": users.get(u, {}).get("nome", u), "papel": r}
                        for u, r in sorted(space.get("membros", {}).items())] if role == "dono" else [],
            "documentos": documents(sid), "auditoria": read_audit(sid),
            "correcoes": load_state(ROOT / sid / "base" / STATE_FILE)["correcoes"],
            "tem_grafo": (ROOT / sid / "base" / "grafo.html").exists(),
            "gateway": {"url": f"{base_url}/v1/spaces/{sid}",
                        "rotas": ["GET /search?q=...&limit=8", "GET /entities/<nome>", "GET /graph", "GET /lightrag"]}}


# --------------------------------------------------------------------------- #
# Tokens pessoais: deixam um assistente (Claude, ChatGPT...) agir pelo MCP com os papéis do usuário
# --------------------------------------------------------------------------- #
def new_token(username: str, label: str = "") -> dict:
    token = "lastro_pat_" + secrets.token_urlsafe(32)
    meta = {"id": secrets.token_hex(4), "rotulo": " ".join(str(label or "").split())[:60] or "sem rótulo",
            "prefixo": token[:17], "hash": hashlib.sha256(token.encode()).hexdigest(), "criado_em": _now(),
            "ultimo_uso": None}
    with _io:
        users = load_users()
        if username not in users:
            raise Refused(404, "Usuário não encontrado.")
        users[username].setdefault("tokens", []).append(meta)
        save_users(users)
    return {**{k: v for k, v in meta.items() if k != "hash"}, "token": token}


def list_tokens(username: str) -> list[dict]:
    return [{k: v for k, v in t.items() if k != "hash"} for t in load_users().get(username, {}).get("tokens", [])]


def revoke_token(username: str, token_id: str) -> None:
    with _io:
        users = load_users()
        tokens = users.get(username, {}).get("tokens", [])
        kept = [t for t in tokens if t["id"] != token_id]
        if len(kept) == len(tokens):
            raise Refused(404, "Token não encontrado.")
        users[username]["tokens"] = kept
        save_users(users)


def mcp_principal(token: str | None) -> dict:
    """Quem está falando pelo MCP: um usuário (token pessoal) ou um space (chave de acesso, só leitura)."""
    token = (token or "").strip()
    digest = hashlib.sha256(token.encode()).hexdigest()
    if token.startswith("lastro_pat_"):
        with _io:
            users = load_users()
            for name, u in users.items():
                for t in u.get("tokens", []):
                    if hmac.compare_digest(t["hash"], digest):
                        t["ultimo_uso"] = _now()
                        save_users(users)
                        return {"tipo": "usuario", "usuario": public_user(name, u)}
    elif token:
        for s in all_spaces():
            if any(hmac.compare_digest(k["hash"], digest) for k in s.get("chaves", [])):
                return {"tipo": "chave", "space": s["id"], "chave": check_key(s["id"], "Bearer " + token)}
    raise Refused(401, "Token ausente ou inválido. Use um token pessoal ou a chave de acesso de um space.")


# --------------------------------------------------------------------------- #
# Servidor MCP (Model Context Protocol), transporte HTTP: POST /mcp com JSON-RPC 2.0
# --------------------------------------------------------------------------- #
MCP_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
_SPACE = {"type": "string", "description": "Nome ou id do space, como aparece em listar_spaces."}
MCP_TOOLS = [
    {"name": "listar_spaces", "write": False,
     "description": "Lista as bases de conhecimento (spaces) a que você tem acesso, com a situação de cada uma. "
                    "Use antes de consultar, quando não souber o nome exato do space.",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "consultar_space", "write": False,
     "description": "Busca no space o que responde a uma pergunta: entidades, relações e trechos dos documentos, "
                    "cada item com o documento e o trecho de origem. Responda ao usuário usando só o que vier "
                    "daqui e cite as fontes; se não vier nada sobre o assunto, diga que a base não traz a informação.",
     "inputSchema": {"type": "object", "required": ["space", "pergunta"], "properties": {
         "space": _SPACE, "pergunta": {"type": "string", "description": "A pergunta do usuário, com os termos do assunto."},
         "limite": {"type": "integer", "minimum": 1, "maximum": 20, "description": "Itens por tipo (padrão 8)."}}}},
    {"name": "ver_entidade", "write": False,
     "description": "Mostra uma entidade do space pelo nome: descrição, atributos, todas as relações e as fontes.",
     "inputSchema": {"type": "object", "required": ["space", "nome"], "properties": {
         "space": _SPACE, "nome": {"type": "string"}}}},
    {"name": "status_do_space", "write": False,
     "description": "Situação de um space: documentos, se a base está compilada ou compilando, e o resultado da "
                    "última compilação. Use depois de adicionar conhecimento, para saber quando a base ficou pronta.",
     "inputSchema": {"type": "object", "required": ["space"], "properties": {"space": _SPACE}}},
    {"name": "criar_space", "write": True,
     "description": "Cria um space (base de conhecimento) novo, vazio. Quem cria vira dono dele.",
     "inputSchema": {"type": "object", "required": ["nome"], "properties": {
         "nome": {"type": "string", "description": "Nome do space, de 2 a 80 caracteres."},
         "descricao": {"type": "string"},
         "perfil": {"type": "string", "enum": ["auto", "negocio", "tecnico", "narrativo", "generico"],
                    "description": "Perfil de extração (padrão: auto, escolhido por documento)."}}}},
    {"name": "adicionar_conhecimento", "write": True,
     "description": "Acrescenta um documento de texto ao space e atualiza a base, que passa a incluir o conteúdo "
                    "no grafo. A compilação roda em segundo plano: confira com status_do_space. Envie o texto "
                    "completo e fiel à fonte; não resuma nem reescreva.",
     "inputSchema": {"type": "object", "required": ["space", "titulo", "texto"], "properties": {
         "space": _SPACE, "titulo": {"type": "string", "description": "Título curto; vira o nome do documento."},
         "texto": {"type": "string", "description": "O conteúdo, em texto ou Markdown."},
         "atualizar": {"type": "boolean", "description": "Compilar logo depois de gravar (padrão: true)."}}}},
    {"name": "atualizar_base", "write": True,
     "description": "Compila o space de novo: processa só os documentos novos ou alterados e tira os removidos.",
     "inputSchema": {"type": "object", "required": ["space"], "properties": {"space": _SPACE}}},
]


def _resolve_space(who: dict, value) -> str:
    """Id do space pedido. Com chave de acesso, o space é sempre o da chave."""
    if who["tipo"] == "chave":
        return who["space"]
    wanted = _slug(str(value or ""))
    for s in list_spaces(who["usuario"]):
        if wanted and wanted in (s["id"], _slug(s["nome"])):
            return s["id"]
    raise Refused(404, f"Space '{value}' não encontrado entre os seus. Use listar_spaces para ver os nomes.")


def _need(who: dict, sid: str, minimum: str) -> None:
    if who["tipo"] == "chave":
        if minimum != "leitor":
            raise Refused(403, "Chave de acesso de space só consulta. Para criar ou alterar, use um token pessoal.")
    else:
        require_role(sid, who["usuario"], minimum)


def _where(source: dict) -> str:
    page = f", p. {source['pagina']}" if source.get("pagina") else ""
    return f"[{source['documento']}{page}]"


def _answer_context(sid: str, question: str, limit: int) -> str:
    space, found = read_space(sid), search(sid, question, limit)
    lines = [f"Space: {space['nome']} (última compilação: {space.get('ultimo', {}).get('quando', 'nunca')})",
             f"Pergunta: {question}", "",
             "Responda só com o que está abaixo e cite o documento de cada afirmação. Se a resposta não estiver "
             "aqui, diga que esta base não traz a informação.", ""]
    if not (found["entidades"] or found["relacoes"] or found["trechos"]):
        return "\n".join(lines + ["Nada encontrado neste space para os termos da pergunta. Tente outros termos "
                                  "ou confira o nome da entidade com ver_entidade."])
    if found["entidades"]:
        lines.append("ENTIDADES")
        for e in found["entidades"]:
            also = f" (também: {', '.join(e['outros_nomes'][:4])})" if e["outros_nomes"] else ""
            attrs = "; ".join(f"{a.get('name')}: {a.get('value')}" for a in e["atributos"][:6])
            src = " ".join(dict.fromkeys(_where(s) for s in e["fontes"]))
            lines.append(f"- {e['nome']}{also} · {e['tipo']}: {e['descricao'][:400]}" + (f" | {attrs}" if attrs else "") + f" {src}")
        lines.append("")
    if found["relacoes"]:
        lines.append("RELAÇÕES (origem —predicado→ destino: trecho que sustenta)")
        for r in found["relacoes"]:
            s = r["fontes"][0] if r["fontes"] else {"documento": "?", "trecho": ""}
            lines.append(f"- {r['origem']} —{r['predicado']}→ {r['destino']}: \"{s.get('trecho', '')[:300]}\" {_where(s)}")
        lines.append("")
    if found["trechos"]:
        lines.append("TRECHOS DOS DOCUMENTOS")
        for c in found["trechos"]:
            head = " › ".join([c["documento"]] + c["secao"]) + (f", p. {c['paginas'][0]}" if c["paginas"] else "")
            lines.append(f"[{head}]\n{c['texto'][:1500]}\n")
    return "\n".join(lines)


def mcp_call(who: dict, name: str, args: dict) -> str:
    """Executa uma ferramenta e devolve o texto do resultado. Recusa vira Refused."""
    _ctx.via = "mcp"
    if name == "listar_spaces":
        spaces = [read_space(who["space"])] if who["tipo"] == "chave" else list_spaces(who["usuario"])
        if not spaces:
            return "Você ainda não tem acesso a nenhum space. Crie um com criar_space."
        return "\n".join(f"- {s['nome']} (id: {s['id']}) · {s['status']} · "
                         f"{(s.get('ultimo') or {}).get('entidades', 0)} entidades, "
                         f"{(s.get('ultimo') or {}).get('relacoes', 0)} relações"
                         + (f" · seu papel: {s['papel']}" if s.get("papel") else "") for s in spaces)
    if name == "criar_space":
        if who["tipo"] == "chave":
            raise Refused(403, "Chave de acesso de space só consulta. Para criar um space, use um token pessoal.")
        s = create_space(args.get("nome"), args.get("perfil") or "auto", args.get("descricao") or "",
                         owner=who["usuario"]["usuario"])
        return (f"Space criado: {s['nome']} (id: {s['id']}). Está vazio; use adicionar_conhecimento para incluir "
                "documentos de texto, ou a página do gateway para enviar arquivos.")
    sid = _resolve_space(who, args.get("space"))
    if name == "consultar_space":
        _need(who, sid, "leitor")
        question = str(args.get("pergunta") or "")
        text = _answer_context(sid, question, int(args.get("limite") or 8))
        audit(sid, "consulta", q=question[:200], canal="mcp")
        return text
    if name == "ver_entidade":
        _need(who, sid, "leitor")
        e = entity(sid, str(args.get("nome") or ""))
        lines = [f"{e['nome']} · {e['tipo']}" + (f" (também: {', '.join(e['outros_nomes'][:6])})" if e["outros_nomes"] else ""),
                 e["descricao"], ""]
        lines += [f"- {a.get('name')}: {a.get('value')} [{a.get('doc')}]" for a in e["atributos"][:20]]
        lines += ["", "RELAÇÕES"] + [
            f"- {r['origem']} —{r['predicado']}→ {r['destino']}: \"{(r['fontes'][0].get('trecho', '') if r['fontes'] else '')[:300]}\" "
            + (_where(r["fontes"][0]) if r["fontes"] else "") for r in e["relacoes"][:60]]
        return "\n".join(lines)
    if name == "status_do_space":
        _need(who, sid, "leitor")
        s, last = read_space(sid), read_space(sid).get("ultimo") or {}
        lines = [f"{s['nome']} (id: {sid}) · situação: {s['status']}" + (f" · {s['mensagem']}" if s.get("mensagem") else "")]
        prog = _progress.get(sid) if s["status"] == "compilando" else None
        if prog:
            lines.append(f"Progresso: {prog['pct']:.0f}% · {prog['descricao']}"
                         + (f" ({prog['feito']} de {prog['total']})" if prog.get("total") else ""))
        if last:
            lines.append(f"Última compilação: {last.get('quando')} · {last.get('entidades')} entidades, "
                         f"{last.get('relacoes')} relações, {last.get('chamadas_ao_llm')} chamadas ao modelo"
                         + (f" · para revisão: {', '.join(last['documentos_para_revisao'])}" if last.get("documentos_para_revisao") else ""))
        lines += ["Documentos:"] + [f"- {d['nome']} · {d['situacao']}" for d in documents(sid)]
        return "\n".join(lines)
    if name == "adicionar_conhecimento":
        _need(who, sid, "editor")
        text = str(args.get("texto") or "").strip()
        if len(text) < 20:
            raise Refused(400, "O texto precisa ter ao menos 20 caracteres.")
        title = _slug(str(args.get("titulo") or "")) or "texto-" + datetime.now().strftime("%Y%m%d-%H%M%S")
        saved = save_file(sid, title + ".md", text.encode("utf-8"), channel="mcp")
        note = ""
        if args.get("atualizar", True):
            try:
                start_compile(sid)
                note = " A base está sendo atualizada em segundo plano; confira com status_do_space."
            except Refused as exc:
                note = f" A base não foi atualizada agora: {exc} Use atualizar_base depois."
        return (f"Documento {'substituído' if saved['substituiu'] else 'gravado'}: {saved['nome']} "
                f"({saved['bytes']} bytes).{note}")
    if name == "atualizar_base":
        _need(who, sid, "editor")
        start_compile(sid)
        return "Compilação iniciada em segundo plano. Confira com status_do_space."
    raise Refused(404, f"Ferramenta desconhecida: {name}")


def mcp_handle(message, who: dict):
    """Uma mensagem JSON-RPC do MCP. Devolve a resposta, ou None para notificações."""
    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0" or not isinstance(message.get("method"), str):
        return {"jsonrpc": "2.0", "id": message.get("id") if isinstance(message, dict) else None,
                "error": {"code": -32600, "message": "Requisição JSON-RPC inválida."}}
    method, params, mid = message["method"], message.get("params") or {}, message.get("id")
    if "id" not in message:                                      # notificação (ex.: notifications/initialized)
        return None

    def ok(result: dict) -> dict:
        return {"jsonrpc": "2.0", "id": mid, "result": result}

    if method == "initialize":
        asked = params.get("protocolVersion")
        return ok({"protocolVersion": asked if asked in MCP_VERSIONS else MCP_VERSIONS[0],
                   "capabilities": {"tools": {"listChanged": False}},
                   "serverInfo": {"name": "lastro-gateway", "title": "Lastro Gateway", "version": "0.1.0"},
                   "instructions": "Bases de conhecimento (spaces) compiladas de documentos, com a fonte de cada "
                                   "fato. Para responder a uma pergunta, chame consultar_space e cite os documentos "
                                   "devolvidos. Não responda de memória o que deveria vir do space."})
    if method == "ping":
        return ok({})
    if method == "tools/list":
        read_only = who["tipo"] == "chave"
        return ok({"tools": [{"name": t["name"], "description": t["description"], "inputSchema": t["inputSchema"],
                              "annotations": {"readOnlyHint": not t["write"], "destructiveHint": False,
                                              "openWorldHint": False}}
                             for t in MCP_TOOLS if not (read_only and t["write"])]})
    if method == "tools/call":
        args = params.get("arguments") or {}
        try:
            if not isinstance(args, dict):
                raise Refused(400, "Os argumentos precisam ser um objeto.")
            text, failed = mcp_call(who, str(params.get("name")), args), False
        except Refused as exc:                                   # erro da ferramenta: o modelo lê e se corrige
            text, failed = str(exc), True
        except Exception as exc:
            text, failed = f"Erro interno: {type(exc).__name__}: {exc}"[:300], True
        return ok({"content": [{"type": "text", "text": text}], "isError": failed})
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"Método desconhecido: {method}"}}


# --------------------------------------------------------------------------- #
# HTTP
# --------------------------------------------------------------------------- #
class Handler(BaseHTTPRequestHandler):
    server_version = "LastroGateway/0.1"

    def log_message(self, *args) -> None:                        # sem log por requisição no terminal
        pass

    def _send(self, status: int, body, content_type: str = "application/json; charset=utf-8",
              headers: dict | None = None) -> None:
        data = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "SAMEORIGIN")
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(data)

    def _body(self) -> bytes:
        size = int(self.headers.get("Content-Length") or 0)
        if size > MAX_UPLOAD:
            raise Refused(413, f"Arquivo maior que {MAX_UPLOAD // (1024 * 1024)} MB.")
        return self.rfile.read(size) if size else b""

    def _json(self) -> dict:
        try:
            data = json.loads(self._body() or b"{}")
        except ValueError:
            raise Refused(400, "Corpo da requisição não é JSON válido.")
        if not isinstance(data, dict):
            raise Refused(400, "O corpo precisa ser um objeto JSON.")
        return data

    def _admin_guard(self) -> None:
        """A administração só aceita a própria página: outro site aberto no navegador não consegue
        mandar o cabeçalho X-Lastro nem ter a mesma origem."""
        origin, host = self.headers.get("Origin"), self.headers.get("Host", "")
        if origin and urlparse(origin).netloc != host:
            raise Refused(403, "Origem não permitida.")
        if self.command != "GET" and self.headers.get("X-Lastro") != "1":
            raise Refused(403, "Requisição de administração sem o cabeçalho X-Lastro.")

    def _cookie(self, token: str) -> dict:
        secure = "; Secure" if self.headers.get("X-Forwarded-Proto") == "https" else ""
        age = SESSION_SECONDS if token else 0
        return {"Set-Cookie": f"lastro_sessao={token}; Path=/; HttpOnly; SameSite=Strict; Max-Age={age}{secure}"}

    def _mcp(self, path_token: str | None) -> None:
        """Transporte HTTP do MCP: cada POST traz uma mensagem JSON-RPC e recebe a resposta em JSON.
        O token vem no cabeçalho Authorization ou, para clientes que não mandam cabeçalho, no caminho."""
        if self.command != "POST":                               # sem fluxo SSE iniciado pelo servidor
            return self._send(405, {"erro": "Use POST."}, headers={"Allow": "POST"})
        try:
            who = mcp_principal(path_token or (self.headers.get("Authorization") or "").removeprefix("Bearer "))
        except Refused as exc:
            return self._send(401, {"erro": str(exc)}, headers={"WWW-Authenticate": 'Bearer realm="lastro"'})
        _ctx.user = who["usuario"]["usuario"] if who["tipo"] == "usuario" else "chave:" + who["chave"]["id"]
        try:
            message = json.loads(self._body() or b"null")
        except ValueError:
            return self._send(400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "JSON inválido."}})
        if isinstance(message, list):
            answers = [a for a in (mcp_handle(m, who) for m in message) if a is not None]
            return self._send(200, answers) if answers else self._send(202, b"")
        answer = mcp_handle(message, who)
        return self._send(200, answer) if answer is not None else self._send(202, b"")

    def _route(self) -> None:
        url = urlparse(self.path)
        parts = [unquote(p) for p in url.path.split("/") if p]
        query = {k: v[0] for k, v in parse_qs(url.query).items()}
        method = self.command
        base_url = f"http://{self.headers.get('Host', 'localhost')}"
        _ctx.user = _ctx.via = None
        if parts[:1] == ["mcp"] and len(parts) <= 2:
            return self._mcp(parts[1] if len(parts) == 2 else None)
        if not parts and method == "GET":
            return self._send(200, UI_FILE.read_bytes(), "text/html; charset=utf-8")

        if parts[:1] == ["v1"] and len(parts) >= 3 and parts[1] == "spaces" and method == "GET":   # gateway
            sid, rest = parts[2], parts[3:]
            space_dir(sid)
            key = check_key(sid, self.headers.get("Authorization"))
            _ctx.user = "chave:" + key["id"]
            if not rest:
                s = read_space(sid)
                return self._send(200, {"id": sid, "nome": s["nome"], "status": s["status"], "ultimo": s["ultimo"]})
            if rest == ["search"]:
                result = search(sid, query.get("q", ""), int(query.get("limit", 8) or 8))
                audit(sid, "consulta", chave=key["id"], q=query.get("q", "")[:200],
                      entidades=len(result["entidades"]), relacoes=len(result["relacoes"]))
                return self._send(200, result)
            if rest[:1] == ["entities"] and len(rest) == 2:
                return self._send(200, entity(sid, rest[1]))
            if rest == ["graph"]:
                kb = knowledge(sid)
                return self._send(200, {"entidades": kb["entities"], "relacoes": kb["relations"]})
            if rest == ["lightrag"]:
                path = space_dir(sid) / "base" / "lightrag_custom_kg.json"
                if not path.exists():
                    raise Refused(409, "Este space ainda não tem uma base compilada.")
                return self._send(200, path.read_bytes())
            raise Refused(404, "Rota desconhecida.")

        user = session_user(self.headers.get("Cookie"))
        _ctx.user = user["usuario"] if user else None
        if parts[:2] == ["ui", "spaces"] and len(parts) == 4 and parts[3] == "grafo" and method == "GET":
            if not user:
                raise Refused(401, "Entre com o seu usuário.")
            space_dir(parts[2])
            require_role(parts[2], user, "leitor")
            path = space_dir(parts[2]) / "base" / "grafo.html"
            if not path.exists():
                raise Refused(404, "Este space ainda não tem grafo.")
            return self._send(200, path.read_bytes(), "text/html; charset=utf-8")

        if parts[:2] != ["ui", "api"]:
            raise Refused(404, "Rota desconhecida.")
        self._admin_guard()
        rest = parts[2:]

        # ---- sessão: estas rotas não pedem login
        if rest == ["session"] and method == "GET":
            return self._send(200, {"configurado": bool(load_users()), "usuario": user, "senha_minima": MIN_PASSWORD})
        if rest == ["setup"] and method == "POST":               # primeiro acesso: cria o administrador
            if load_users():
                raise Refused(409, "O gateway já tem um administrador. Entre com o seu usuário.")
            data = self._json()
            created = create_user(data.get("usuario"), data.get("nome"), data.get("senha"), admin=True)
            return self._send(201, {"usuario": created}, headers=self._cookie(login(created["usuario"], data.get("senha"))))
        if rest == ["login"] and method == "POST":
            data = self._json()
            token = login(data.get("usuario"), data.get("senha"))
            return self._send(200, {"usuario": session_user("lastro_sessao=" + token)}, headers=self._cookie(token))
        if rest == ["logout"] and method == "POST":
            logout(self.headers.get("Cookie"))
            return self._send(200, {"saiu": True}, headers=self._cookie(""))
        if not user:
            raise Refused(401, "Entre com o seu usuário.")

        # ---- conta e usuários
        if rest == ["password"] and method == "POST":
            data = self._json()
            login(user["usuario"], data.get("atual"))            # confere a senha atual
            set_password(user["usuario"], data.get("nova"))
            return self._send(200, {"trocada": True}, headers=self._cookie(login(user["usuario"], data.get("nova"))))
        if rest == ["tokens"] and method == "GET":
            return self._send(200, {"tokens": list_tokens(user["usuario"]), "url": base_url + "/mcp"})
        if rest == ["tokens"] and method == "POST":
            return self._send(201, new_token(user["usuario"], self._json().get("rotulo", "")))
        if rest[:1] == ["tokens"] and len(rest) == 2 and method == "DELETE":
            revoke_token(user["usuario"], rest[1])
            return self._send(200, {"revogado": rest[1]})
        if rest[:1] == ["users"]:
            if not user["admin"]:
                raise Refused(403, "Só o administrador gerencia usuários.")
            if rest == ["users"] and method == "GET":
                return self._send(200, {"usuarios": [public_user(n, u) for n, u in sorted(load_users().items())]})
            if rest == ["users"] and method == "POST":
                data = self._json()
                return self._send(201, create_user(data.get("usuario"), data.get("nome"), data.get("senha"),
                                                   admin=bool(data.get("admin"))))
            if len(rest) == 2 and method == "DELETE":
                delete_user(rest[1].lower(), by=user["usuario"])
                return self._send(200, {"removido": rest[1]})
            if len(rest) == 3 and rest[2] == "password" and method == "POST":
                set_password(rest[1].lower(), self._json().get("nova"))
                return self._send(200, {"trocada": True})
            raise Refused(404, "Rota desconhecida.")

        # ---- spaces
        if rest == ["spaces"]:
            if method == "GET":
                return self._send(200, {"spaces": list_spaces(user), "modelo": MODEL,
                                        "llm_configurado": bool(os.environ.get("OPENROUTER_API_KEY")),
                                        "tipos": sorted(PARSERS)})
            if method == "POST":
                data = self._json()
                return self._send(201, create_space(data.get("nome"), data.get("perfil", "auto"),
                                                    data.get("descricao", ""), owner=user["usuario"]))
        if len(rest) >= 2 and rest[0] == "spaces":
            sid, tail = rest[1], rest[2:]
            space_dir(sid)

            def need(minimum: str) -> None:
                require_role(sid, user, minimum)

            if not tail:
                if method == "GET":
                    need("leitor")
                    return self._send(200, details(sid, base_url, user))
                if method == "DELETE":
                    need("dono")
                    root = space_dir(sid)
                    if _locks.get(sid) and _locks[sid].locked():
                        raise Refused(409, "Este space está sendo compilado.")
                    if _db:
                        _db.delete_space(sid)
                    shutil.rmtree(root, ignore_errors=bool(_db))
                    _kb_cache.pop(sid, None)
                    return self._send(200, {"removido": sid})
            if tail[:1] == ["files"] and len(tail) == 2:
                need("editor")
                if method == "PUT":
                    return self._send(201, save_file(sid, tail[1], self._body()))
                if method == "DELETE":
                    remove_file(sid, tail[1])
                    return self._send(200, {"removido": tail[1]})
            if tail == ["text"] and method == "POST":
                need("editor")
                data = self._json()
                title = _slug(str(data.get("titulo") or "")) or "texto-" + datetime.now().strftime("%Y%m%d-%H%M%S")
                text = str(data.get("texto") or "").strip()
                if len(text) < 20:
                    raise Refused(400, "O texto precisa ter ao menos 20 caracteres.")
                return self._send(201, save_file(sid, title + ".md", text.encode("utf-8"), channel="texto colado"))
            if tail == ["compile"] and method == "POST":
                need("editor")
                start_compile(sid, redo=bool(self._json().get("refazer")))
                return self._send(202, {"status": "compilando"})
            if tail == ["keys"] and method == "POST":
                need("dono")
                return self._send(201, new_key(sid, self._json().get("rotulo", "")))
            if tail[:1] == ["keys"] and len(tail) == 2 and method == "DELETE":
                need("dono")
                revoke_key(sid, tail[1])
                return self._send(200, {"revogada": tail[1]})
            if tail == ["members"] and method == "POST":
                need("dono")
                data = self._json()
                set_member(sid, data.get("usuario"), str(data.get("papel")))
                return self._send(201, {"definido": True})
            if tail[:1] == ["members"] and len(tail) == 2 and method == "DELETE":
                need("dono")
                set_member(sid, tail[1], None)
                return self._send(200, {"removido": tail[1]})
            if tail == ["corrections"] and method == "POST":
                need("editor")
                data = self._json()
                names = [str(n) for n in data.get("nomes", [])]
                try:
                    new = corrigir(ROOT / sid / "base", str(data.get("tipo")), *names)
                except ValueError as exc:
                    raise Refused(400, str(exc))
                audit(sid, "correcao", tipo=data.get("tipo"), nomes=names, nova=new)
                return self._send(201, {"gravada": new})
        raise Refused(404, "Rota desconhecida.")

    def _handle(self) -> None:
        try:
            self._route()
        except Refused as exc:
            self._send(exc.status, {"erro": str(exc)})
        except Exception as exc:                                 # erro inesperado não derruba o servidor
            self._send(500, {"erro": f"{type(exc).__name__}: {exc}"[:300]})

    do_GET = do_POST = do_PUT = do_DELETE = _handle


def serve(host: str = "127.0.0.1", port: int = 8765) -> ThreadingHTTPServer:
    ROOT.mkdir(parents=True, exist_ok=True)
    for s in all_spaces():                                       # compilação interrompida por queda do servidor
        if s.get("status") == "compilando":
            s.update(status="erro", mensagem="A compilação foi interrompida porque o servidor parou.")
            write_space(s)
    return ThreadingHTTPServer((host, port), Handler)


if __name__ == "__main__":
    load_env(Path(__file__).parent / ".env")
    ROOT = Path(os.environ.get("LASTRO_SPACES", ROOT))
    MODEL = os.environ.get("OPENROUTER_MODEL", MODEL)
    try:
        stored = f"Postgres, esquema {_db.schema}" if use_database() else "arquivos"
    except Exception as exc:                                     # banco fora do ar: não cai para arquivos em silêncio
        sys.exit(f"Não consegui conectar ao Postgres de DATABASE_URL ({type(exc).__name__}: {exc}). "
                 "Suba o banco com `docker compose up -d` ou tire DATABASE_URL para usar só arquivos.")
    server = serve(os.environ.get("LASTRO_HOST", "127.0.0.1"), int(os.environ.get("LASTRO_PORT", "8765")))
    print(f"Lastro Gateway em http://{server.server_address[0]}:{server.server_address[1]}  (spaces em {ROOT}; "
          f"dados do gateway em {stored})")
    if not os.environ.get("OPENROUTER_API_KEY"):
        print("Aviso: OPENROUTER_API_KEY não está definida; as compilações vão falhar até ela ser definida.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
