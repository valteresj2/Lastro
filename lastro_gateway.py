"""
lastro_gateway.py — gateway de bases de conhecimento: página de governança e API de consulta.

    $env:OPENROUTER_API_KEY = "sk-or-..."
    python lastro_gateway.py                 # abre em http://127.0.0.1:8765

Um *space* é uma base com nome: os documentos enviados, o grafo compilado pelo Lastro, o histórico
do que foi feito e as chaves de acesso. A página (/) cria spaces, recebe arquivos ou texto colado,
compila, mostra o grafo e emite chaves. A API (/v1/spaces/<id>/...) entrega o conhecimento do space a
outra plataforma, com a chave no cabeçalho `Authorization: Bearer <chave>`.

Só biblioteca padrão. A página pede login: o primeiro acesso cria o administrador, que cria os outros
usuários; cada space tem donos, editores e leitores. O servidor escuta em 127.0.0.1 e fala HTTP puro:
para expor na rede, ponha um proxy com HTTPS na frente (ele deve mandar X-Forwarded-Proto: https).

Variáveis de ambiente: OPENROUTER_API_KEY, OPENROUTER_MODEL, OPENROUTER_WORKERS, LASTRO_SPACES (pasta
dos spaces, padrão ./spaces), LASTRO_PORT, LASTRO_HOST.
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

ROOT = Path(os.environ.get("LASTRO_SPACES", Path(__file__).parent / "spaces"))
UI_FILE = Path(__file__).parent / "gateway_ui.html"
MODEL = os.environ.get("OPENROUTER_MODEL", "deepseek/deepseek-v4.1-flash-1017")
MAX_UPLOAD = 100 * 1024 * 1024
_STOP = {"de", "da", "do", "das", "dos", "que", "com", "para", "por", "uma", "um", "the", "and", "qual", "quais",
         "quem", "como", "onde", "quando", "sobre", "seu", "sua", "nos", "nas", "aos", "foi", "sao", "esta"}
_locks: dict[str, threading.Lock] = {}
_io = threading.RLock()                                         # ler-alterar-gravar o space.json, um por vez
_kb_cache: dict[str, tuple[float, dict]] = {}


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
    path = _users_file()
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def save_users(users: dict) -> None:
    path = _users_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(users, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)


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
    for token in [t for t, s in _sessions.items() if s["usuario"] == username]:
        _sessions.pop(token, None)                               # senha trocada encerra as sessões abertas


def delete_user(username: str, by: str) -> None:
    with _io:
        users = load_users()
        if username not in users:
            raise Refused(404, "Usuário não encontrado.")
        if username == by:
            raise Refused(400, "Você não pode excluir o próprio usuário.")
        del users[username]
        save_users(users)
        for p in ROOT.glob("*/space.json"):                      # sai de todos os spaces
            s = json.loads(p.read_text(encoding="utf-8"))
            if username in s.get("membros", {}):
                del s["membros"][username]
                write_space(s)
    for token in [t for t, s in _sessions.items() if s["usuario"] == username]:
        _sessions.pop(token, None)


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
    _sessions[hashlib.sha256(token.encode()).hexdigest()] = {"usuario": username, "expira": time.time() + SESSION_SECONDS}
    return token


def session_user(cookie_header: str | None) -> dict | None:
    """O usuário da sessão no cookie, ou None."""
    match = re.search(r"(?:^|;\s*)lastro_sessao=([A-Za-z0-9_-]+)", cookie_header or "")
    if not match:
        return None
    digest = hashlib.sha256(match.group(1).encode()).hexdigest()
    session = _sessions.get(digest)
    if not session or session["expira"] < time.time():
        _sessions.pop(digest, None)
        return None
    user = load_users().get(session["usuario"])
    return public_user(session["usuario"], user) if user else None


def logout(cookie_header: str | None) -> None:
    match = re.search(r"(?:^|;\s*)lastro_sessao=([A-Za-z0-9_-]+)", cookie_header or "")
    if match:
        _sessions.pop(hashlib.sha256(match.group(1).encode()).hexdigest(), None)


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
# Spaces em disco: spaces/<id>/{space.json, docs/, base/, auditoria.jsonl}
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
    if not (path / "space.json").exists():
        raise Refused(404, "Space não encontrado.")
    return path


def read_space(sid: str) -> dict:
    return json.loads((space_dir(sid) / "space.json").read_text(encoding="utf-8"))


def write_space(space: dict) -> None:
    path = ROOT / space["id"] / "space.json"
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(space, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def audit(sid: str, action: str, **details) -> None:
    """Trilha de auditoria: uma linha por ação, só acrescentada."""
    details.setdefault("usuario", getattr(_ctx, "user", None) or "sistema")
    with (ROOT / sid / "auditoria.jsonl").open("a", encoding="utf-8") as f:
        f.write(json.dumps({"quando": _now(), "acao": action, **details}, ensure_ascii=False) + "\n")


def read_audit(sid: str, limit: int = 200) -> list[dict]:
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
    if (ROOT / sid).exists():
        raise Refused(409, f"Já existe um space com o nome '{name}'.")
    (ROOT / sid / "docs").mkdir(parents=True)
    (ROOT / sid / "base").mkdir()
    space = {"id": sid, "nome": name, "descricao": str(description or "")[:400], "perfil": profile or "auto",
             "criado_em": _now(), "status": "vazio", "mensagem": "", "chaves": [], "ultimo": {},
             "membros": {owner: "dono"} if owner else {}}
    write_space(space)
    audit(sid, "space_criado", nome=name, perfil=space["perfil"])
    return space


def list_spaces(user: dict | None = None) -> list[dict]:
    """Os spaces em que o usuário tem papel (sem usuário: todos, para uso em scripts)."""
    out = []
    for p in sorted(ROOT.glob("*/space.json")) if ROOT.exists() else []:
        s = json.loads(p.read_text(encoding="utf-8"))
        role = role_of(s, user) if user else "dono"
        if role is None:
            continue
        out.append({k: s.get(k) for k in ("id", "nome", "descricao", "status", "criado_em", "ultimo")}
                   | {"documentos": sum(1 for f in (p.parent / "docs").iterdir() if f.is_file()), "papel": role})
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

    def run() -> None:
        _ctx.user = who                                          # a auditoria da compilação leva quem a pediu
        t0 = time.time()
        space, changes = read_space(sid), {}
        try:
            present = {f.name for f in (root / "docs").iterdir() if f.is_file()}
            gone = [n for n in load_state(root / "base" / STATE_FILE)["documentos"] if n not in present]
            kb = compilar([root / "docs"], llm=make_llm(), saida=root / "base", perfil=space.get("perfil", "auto"),
                          remover=gone, refazer=redo, workers=int(os.environ.get("OPENROUTER_WORKERS", "8")))
            kb.report["segundos"], kb.report["modelo"] = round(time.time() - t0, 1), MODEL
            exportar(kb, root / "base", titulo=space["nome"],
                     subtitulo=f"{len(kb.entities)} entidades e {len(kb.relations)} relações. Toque em um nó para "
                               "ver o trecho que sustenta cada relação.")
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
    kb, terms = knowledge(sid), _terms(query)
    if not terms:
        raise Refused(400, "Informe a consulta no parâmetro q.")
    limit = max(1, min(int(limit), 50))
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
    return {
        "consulta": query,
        "entidades": [{"nome": e["name"], "tipo": e["type"], "descricao": e.get("description", ""),
                       "outros_nomes": e.get("aliases", []), "atributos": e.get("attributes", [])[:10],
                       "fontes": _sources(e)} for e in top],
        "relacoes": [{"origem": r["src"], "predicado": r["predicate"], "destino": r["tgt"],
                      "descricao": r.get("description", ""), "confianca": r.get("confidence"),
                      "fontes": _sources(r)} for _, r in rels[:limit * 2]],
        "trechos": [{"documento": c["doc"], "paginas": c.get("pages", []), "secao": c.get("heading_path", []),
                     "texto": c["text"]} for s, c in chunks[:limit] if s],
    }


def entity(sid: str, name: str) -> dict:
    kb, key = knowledge(sid), _plain(name)
    for e in kb["entities"]:
        if key in {_plain(e["name"])} | {_plain(a) for a in e.get("aliases", [])}:
            rels = [r for r in kb["relations"] if e["name"] in (r["src"], r["tgt"])]
            return {"nome": e["name"], "tipo": e["type"], "descricao": e.get("description", ""),
                    "outros_nomes": e.get("aliases", []), "atributos": e.get("attributes", []), "fontes": _sources(e, 10),
                    "relacoes": [{"origem": r["src"], "predicado": r["predicate"], "destino": r["tgt"],
                                  "confianca": r.get("confidence"), "fontes": _sources(r)} for r in rels]}
    raise Refused(404, "Entidade não encontrada neste space.")


def details(sid: str, base_url: str, user: dict | None = None) -> dict:
    space = read_space(sid)
    role = role_of(space, user) if user else "dono"
    users = load_users()
    return {**{k: v for k, v in space.items() if k not in ("chaves", "membros")},
            "papel": role,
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

    def _route(self) -> None:
        url = urlparse(self.path)
        parts = [unquote(p) for p in url.path.split("/") if p]
        query = {k: v[0] for k, v in parse_qs(url.query).items()}
        method = self.command
        base_url = f"http://{self.headers.get('Host', 'localhost')}"
        _ctx.user = None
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
                    shutil.rmtree(root)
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
    for p in ROOT.glob("*/space.json"):                          # compilação interrompida por queda do servidor
        s = json.loads(p.read_text(encoding="utf-8"))
        if s.get("status") == "compilando":
            s.update(status="erro", mensagem="A compilação foi interrompida porque o servidor parou.")
            write_space(s)
    return ThreadingHTTPServer((host, port), Handler)


if __name__ == "__main__":
    server = serve(os.environ.get("LASTRO_HOST", "127.0.0.1"), int(os.environ.get("LASTRO_PORT", "8765")))
    print(f"Lastro Gateway em http://{server.server_address[0]}:{server.server_address[1]}  (spaces em {ROOT})")
    if not os.environ.get("OPENROUTER_API_KEY"):
        print("Aviso: OPENROUTER_API_KEY não está definida; as compilações vão falhar até ela ser definida.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
