"""Testa o gateway por HTTP, com um LLM falso e uma pasta temporária (sem chave de API).

    python test_gateway.py               # armazenamento em arquivos
    python test_gateway.py --postgres    # o mesmo roteiro com o Postgres de DATABASE_URL (ou do .env),
                                         # em um esquema de teste criado e apagado pelo próprio teste
"""
import json
import os
import re
import secrets
import subprocess
import sys
import time
import tempfile
import threading
import urllib.error
import urllib.request
from pathlib import Path

tmp = tempfile.TemporaryDirectory()
os.environ["LASTRO_SPACES"] = tmp.name
sys.path.insert(0, str(Path(__file__).parent))
import lastro_gateway as gw  # noqa: E402

POSTGRES = "--postgres" in sys.argv
if POSTGRES:
    gw.load_env(Path(__file__).parent / ".env")
    os.environ["LASTRO_DB_SCHEMA"] = "teste_" + secrets.token_hex(6)
    if not gw.use_database():
        sys.exit("--postgres pede DATABASE_URL no ambiente ou no arquivo .env.")
    print(f"armazenamento: Postgres, esquema {gw._db.schema}")

NAMES = [("Mercantil Aurora", "Organização"), ("Banco Litoral", "Organização"), ("Ponto Certo", "Produto"),
         ("Categoria Ouro", "Conceito")]
fail = [False]


def fake_llm(prompt: str) -> str:
    if fail[0]:
        raise RuntimeError("HTTP Error 402: Payment Required")
    text = prompt.split('Trecho:\n"""', 1)[1].rsplit('"""', 1)[0] if 'Trecho:\n"""' in prompt else ""
    if prompt.startswith("Liste as entidades"):
        return json.dumps({"entidades": [{"nome": n, "tipo": t, "outros_nomes": [], "frase": ""}
                                         for n, t in NAMES if n in text]})
    if not prompt.startswith("Você extrai"):
        return "{}"
    ids = dict((name, rid) for rid, name in re.findall(r"^(E\w{6}) \| ([^|(]+?)(?: \(também[^|]*)? \|", prompt, flags=re.M))
    rels = []
    for s, t, pred, ev in [("Mercantil Aurora", "Ponto Certo", "mantem", "O Ponto Certo é o programa da Mercantil Aurora"),
                           ("Banco Litoral", "Ponto Certo", "parceiro_de", "O Banco Litoral é parceiro do Ponto Certo"),
                           ("Categoria Ouro", "Ponto Certo", "parte_de", "A Categoria Ouro é um nível do Ponto Certo")]:
        if ev in text:
            rels.append({"source": {"mencao": s, "id": ids[s]}, "target": {"mencao": t, "id": ids[t]},
                         "predicate": pred, "evidence": ev, "confidence": 0.9})
    return json.dumps({"relations": rels, "attributes": []})


gw.make_llm = lambda: fake_llm
server = gw.serve("127.0.0.1", 0)
threading.Thread(target=server.serve_forever, daemon=True).start()
BASE = f"http://127.0.0.1:{server.server_address[1]}"
results = []


def check(name: str, ok: bool) -> None:
    results.append(bool(ok))
    print(f"{'ok    ' if ok else 'FALHOU'} {name}")


session = [""]                                                   # cookie da sessão em uso
PASSWORDS = {name: secrets.token_urlsafe(12) for name in ("ana", "edu", "lia", "zeca")}


def call(method: str, path: str, body=None, headers=None, admin=True):
    data = body if isinstance(body, bytes) else json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(BASE + path, data=data, method=method,
                                 headers={**({"X-Lastro": "1"} if admin else {}),
                                          **({"Cookie": session[0]} if session[0] and admin else {}), **(headers or {})})
    try:
        with urllib.request.urlopen(req) as res:
            raw = res.read()
            if res.headers.get("Set-Cookie"):
                session[0] = res.headers["Set-Cookie"].split(";")[0]
            return res.status, json.loads(raw) if "json" in res.headers.get("Content-Type", "") else raw
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read() or b"{}")


def compile_and_wait(sid: str, **kw) -> dict:
    gw.start_compile(sid, wait=True, **kw)
    return call("GET", f"/ui/api/spaces/{sid}")[1]


status, page = call("GET", "/", admin=False)
check("a página abre", status == 200 and b"Lastro Gateway" in page)
check("sem login, a administração recusa", call("GET", "/ui/api/spaces")[0] == 401
      and call("GET", "/ui/api/session")[1] == {"configurado": False, "usuario": None, "senha_minima": 10})
check("senha curta é recusada", call("POST", "/ui/api/setup", {"usuario": "ana", "senha": "curta"})[0] == 400)
status, made = call("POST", "/ui/api/setup", {"usuario": "Ana", "nome": "Ana Admin", "senha": PASSWORDS["ana"]})
check("primeiro acesso cria o administrador e já entra", status == 201 and made["usuario"]["admin"]
      and call("GET", "/ui/api/session")[1]["usuario"]["usuario"] == "ana")
check("o primeiro acesso só vale uma vez",
      call("POST", "/ui/api/setup", {"usuario": "intruso", "senha": PASSWORDS["zeca"]})[0] == 409)
users_file = gw.load_users()
check("a senha não fica gravada em claro", PASSWORDS["ana"] not in json.dumps(users_file) and "sal" in users_file["ana"]["senha"])
status, space = call("POST", "/ui/api/spaces", {"nome": "Fidelidade Aurora 2026", "perfil": "generico"})
sid = space.get("id")
check("space criado com o nome escolhido", status == 201 and sid == "fidelidade-aurora-2026" and space["status"] == "vazio")
check("nome repetido é recusado", call("POST", "/ui/api/spaces", {"nome": "Fidelidade  Aurora 2026"})[0] == 409)
check("requisição de administração sem o cabeçalho é recusada",
      call("POST", "/ui/api/spaces", {"nome": "Outro"}, admin=False)[0] == 403
      and call("POST", "/ui/api/spaces", {"nome": "Outro"}, headers={"Origin": "http://site-qualquer.example"})[0] == 403)
check("compilar sem documento é recusado", call("POST", f"/ui/api/spaces/{sid}/compile", {})[0] == 400)
doc = "# Programa\n\nO Ponto Certo é o programa da Mercantil Aurora. O Banco Litoral é parceiro do Ponto Certo.\n"
status, saved = call("PUT", f"/ui/api/spaces/{sid}/files/regulamento.md", doc.encode("utf-8"))
check("arquivo enviado fica registrado com a impressão digital", status == 201 and len(saved["sha256"]) == 64)
check("tipo de arquivo não aceito é recusado", call("PUT", f"/ui/api/spaces/{sid}/files/virus.exe", b"MZ")[0] == 400)
check("nome com caminho não sai da pasta do space",
      call("PUT", f"/ui/api/spaces/{sid}/files/..%2F..%2Ffora.md", b"# x\n\ntexto de teste aqui")[1].get("nome") == "fora.md"
      and not (Path(tmp.name) / "fora.md").exists())
call("DELETE", f"/ui/api/spaces/{sid}/files/fora.md")
detail = compile_and_wait(sid)
check("compilação gera a base e o grafo", detail["status"] == "pronto" and detail["tem_grafo"]
      and detail["ultimo"]["entidades"] == 3 and detail["ultimo"]["relacoes"] == 2)
check("documento aparece como parte da base", detail["documentos"][0]["situacao"] == "na base")
check("grafo é servido só a quem está logado", call("GET", f"/ui/spaces/{sid}/grafo")[0] == 200
      and call("GET", f"/ui/spaces/{sid}/grafo", admin=False)[0] == 401)

# ------------------------------------------------------------------ gateway
url = f"/v1/spaces/{sid}"
check("sem chave, o gateway recusa", call("GET", url + "/search?q=banco", admin=False)[0] == 401)
status, key = call("POST", f"/ui/api/spaces/{sid}/keys", {"rotulo": "chatbot"})
auth = {"Authorization": "Bearer " + key["chave"]}
stored = gw.read_space(sid)
check("a chave não fica gravada em claro", key["chave"].startswith("lastro_") and key["chave"] not in json.dumps(stored)
      and "hash" not in json.dumps(call("GET", f"/ui/api/spaces/{sid}")[1]["chaves"]))
status, found = call("GET", url + "/search?q=quem+%C3%A9+parceiro+do+banco+litoral", headers=auth, admin=False)
check("busca devolve entidade, relação e trecho com a fonte", status == 200
      and found["entidades"][0]["nome"] == "Banco Litoral"
      and any(r["origem"] == "Banco Litoral" and r["fontes"][0]["documento"] == "regulamento.md" for r in found["relacoes"])
      and found["trechos"][0]["documento"] == "regulamento.md")
status, ent = call("GET", url + "/entities/ponto%20certo", headers=auth, admin=False)
check("entidade com as relações", status == 200 and ent["nome"] == "Ponto Certo" and len(ent["relacoes"]) == 2)
check("grafo e payload do LightRAG", len(call("GET", url + "/graph", headers=auth, admin=False)[1]["relacoes"]) == 2
      and "entities" in call("GET", url + "/lightrag", headers=auth, admin=False)[1])
status, other = call("POST", "/ui/api/spaces", {"nome": "Outro space"})
check("chave de um space não abre outro", call("GET", f"/v1/spaces/{other['id']}", headers=auth, admin=False)[0] == 401)
check("uso da chave é contado", call("GET", f"/ui/api/spaces/{sid}")[1]["chaves"][0]["usos"] >= 4)

# ------------------------------------------------------------------ atualizar a base
call("POST", f"/ui/api/spaces/{sid}/text", {"titulo": "Níveis do programa", "texto": "A Categoria Ouro é um nível do Ponto Certo."})
before = call("GET", f"/ui/api/spaces/{sid}")[1]
check("texto colado vira documento pendente",
      [d["situacao"] for d in before["documentos"]] == ["novo, aguardando compilação", "na base"])
detail = compile_and_wait(sid)
check("atualização processa só o documento novo", detail["ultimo"]["ingestao"] == {"novos": ["niveis-do-programa.md"],
                                                                                 "sem_mudanca": ["regulamento.md"]}
      and detail["ultimo"]["entidades"] == 4 and detail["ultimo"]["relacoes"] == 3)
call("DELETE", f"/ui/api/spaces/{sid}/files/niveis-do-programa.md")
check("documento removido fica marcado até a próxima compilação",
      any(d["situacao"].startswith("removido") for d in call("GET", f"/ui/api/spaces/{sid}")[1]["documentos"]))
detail = compile_and_wait(sid)
check("documento removido sai do grafo", detail["ultimo"]["entidades"] == 3 and len(detail["documentos"]) == 1)
check("correção manual é gravada", call("POST", f"/ui/api/spaces/{sid}/corrections",
                                         {"tipo": "separar", "nomes": ["Banco Litoral", "Ponto Certo"]})[0] == 201
      and call("POST", f"/ui/api/spaces/{sid}/corrections", {"tipo": "separar", "nomes": ["só um"]})[0] == 400)
fail[0] = True
call("PUT", f"/ui/api/spaces/{sid}/files/novo.md", "# Novo\n\nO Banco Litoral é parceiro do Ponto Certo.\n".encode())
detail = compile_and_wait(sid)
check("chamadas que falham deixam um aviso de base incompleta", detail["status"] == "pronto"
      and "falharam" in detail["mensagem"] and detail["ultimo"]["falhas_de_llm"] == 2)
fail[0] = False
detail = compile_and_wait(sid)
check("atualizar de novo refaz só o que faltou", detail["mensagem"] == "" and detail["ultimo"]["falhas_de_llm"] == 0
      and detail["ultimo"]["chamadas_ao_llm"] == 2)


def no_key():
    raise RuntimeError("Defina a variável de ambiente OPENROUTER_API_KEY antes de iniciar o gateway.")


gw.make_llm = no_key
detail = compile_and_wait(sid)
check("compilação que não roda vira erro visível e a base anterior continua no ar", detail["status"] == "erro"
      and "OPENROUTER_API_KEY" in detail["mensagem"] and call("GET", url + "/graph", headers=auth, admin=False)[0] == 200)
gw.make_llm = lambda: fake_llm
actions = [a["acao"] for a in detail["auditoria"]]
check("trilha de auditoria registra tudo", {"space_criado", "documento_adicionado", "compilacao", "chave_criada", "consulta",
                                            "documento_removido", "correcao", "compilacao_falhou"} <= set(actions))
check("a auditoria diz quem fez", {a["usuario"] for a in detail["auditoria"] if a["acao"] == "compilacao"} == {"sistema"}
      and next(a for a in detail["auditoria"] if a["acao"] == "space_criado")["usuario"] == "ana"
      and next(a for a in detail["auditoria"] if a["acao"] == "consulta")["usuario"] == "chave:" + key["id"])

# ------------------------------------------------------------------ usuários e papéis
ADMIN = session[0]
for name in ("edu", "lia", "zeca"):
    call("POST", "/ui/api/users", {"usuario": name, "nome": name.title(), "senha": PASSWORDS[name]})
check("usuário repetido é recusado", call("POST", "/ui/api/users", {"usuario": "edu", "senha": PASSWORDS["edu"]})[0] == 409)
check("papéis são definidos pelo dono", call("POST", f"/ui/api/spaces/{sid}/members", {"usuario": "edu", "papel": "editor"})[0] == 201
      and call("POST", f"/ui/api/spaces/{sid}/members", {"usuario": "lia", "papel": "leitor"})[0] == 201
      and call("POST", f"/ui/api/spaces/{sid}/members", {"usuario": "ninguem", "papel": "leitor"})[0] == 404
      and call("POST", f"/ui/api/spaces/{sid}/members", {"usuario": "lia", "papel": "chefe"})[0] == 400)
check("o space não fica sem dono", call("DELETE", f"/ui/api/spaces/{sid}/members/ana")[0] == 400)
legacy = gw.create_space("Space antigo sem membros")             # criado antes de haver login
check("space antigo, sem membros, aceita o primeiro membro",
      call("POST", f"/ui/api/spaces/{legacy['id']}/members", {"usuario": "lia", "papel": "leitor"})[0] == 201)
call("DELETE", f"/ui/api/spaces/{legacy['id']}")


def enter(name: str, password: str | None = None) -> int:
    session[0] = ""
    return call("POST", "/ui/api/login", {"usuario": name, "senha": password or PASSWORDS[name]})[0]


check("senha errada não entra", enter("lia", "senha-errada-123") == 401 and enter("fantasma", "senha-errada-123") == 401)
check("leitor entra e vê o space, sem chaves nem membros", enter("lia") == 200
      and [x["papel"] for x in call("GET", "/ui/api/spaces")[1]["spaces"]] == ["leitor"]
      and call("GET", f"/ui/api/spaces/{sid}")[1]["chaves"] == [] and call("GET", f"/ui/api/spaces/{sid}")[1]["membros"] == []
      and call("GET", f"/ui/spaces/{sid}/grafo")[0] == 200)
check("leitor não altera nada", call("PUT", f"/ui/api/spaces/{sid}/files/x.md", b"# x\n\ntexto de teste aqui")[0] == 403
      and call("POST", f"/ui/api/spaces/{sid}/compile", {})[0] == 403
      and call("POST", f"/ui/api/spaces/{sid}/keys", {"rotulo": "x"})[0] == 403
      and call("DELETE", f"/ui/api/spaces/{sid}")[0] == 403 and call("GET", "/ui/api/users")[0] == 403)
check("editor envia e corrige, mas não mexe em chaves, membros nem exclui", enter("edu") == 200
      and call("PUT", f"/ui/api/spaces/{sid}/files/extra.md", "# Extra\n\nO Banco Litoral é parceiro do Ponto Certo.\n".encode())[0] == 201
      and call("POST", f"/ui/api/spaces/{sid}/corrections", {"tipo": "manter", "nomes": ["Ponto Certo"]})[0] == 201
      and call("POST", f"/ui/api/spaces/{sid}/keys", {"rotulo": "x"})[0] == 403
      and call("POST", f"/ui/api/spaces/{sid}/members", {"usuario": "edu", "papel": "dono"})[0] == 403
      and call("DELETE", f"/ui/api/spaces/{sid}")[0] == 403)
check("quem não é membro nem vê que o space existe", enter("zeca") == 200
      and call("GET", "/ui/api/spaces")[1]["spaces"] == [] and call("GET", f"/ui/api/spaces/{sid}")[0] == 404
      and call("GET", f"/ui/spaces/{sid}/grafo")[0] == 404)
status, own = call("POST", "/ui/api/spaces", {"nome": "Space do Zeca"})
check("quem cria um space vira dono dele", call("GET", f"/ui/api/spaces/{own['id']}")[1]["papel"] == "dono"
      and call("POST", f"/ui/api/spaces/{own['id']}/keys", {"rotulo": "meu"})[0] == 201)
new_pass = secrets.token_urlsafe(12)
old_cookie = session[0]
check("trocar a senha pede a atual", call("POST", "/ui/api/password", {"atual": "nao-e-esta-aqui", "nova": new_pass})[0] == 401
      and call("POST", "/ui/api/password", {"atual": PASSWORDS["zeca"], "nova": new_pass})[0] == 200)
fresh, session[0] = session[0], old_cookie
check("trocar a senha encerra a sessão antiga", call("GET", "/ui/api/spaces")[0] == 401
      and enter("zeca") == 401 and enter("zeca", new_pass) == 200 and fresh != old_cookie)
call("POST", "/ui/api/logout", {})
check("sair encerra a sessão", call("GET", "/ui/api/spaces")[0] == 401)
for _ in range(5):
    enter("lia", "senha-errada-123")
check("cinco senhas erradas travam o usuário por um minuto", enter("lia") == 429)
session[0] = ADMIN
check("administrador vê todos os spaces e exclui usuário", len(call("GET", "/ui/api/spaces")[1]["spaces"]) == 3
      and call("DELETE", "/ui/api/users/edu")[0] == 200 and call("DELETE", "/ui/api/users/ana")[0] == 400
      and "edu" not in [m["usuario"] for m in call("GET", f"/ui/api/spaces/{sid}")[1]["membros"]])
call("DELETE", f"/ui/api/spaces/{sid}/keys/{key['id']}")
check("chave revogada perde o acesso", call("GET", url + "/graph", headers=auth, admin=False)[0] == 401)
check("space excluído some", call("DELETE", f"/ui/api/spaces/{sid}")[0] == 200
      and call("GET", f"/ui/api/spaces/{sid}")[0] == 404 and not (Path(tmp.name) / sid).exists())

# ------------------------------------------------------------------ servidor MCP
def mcp(token, method, params=None, mid=1, path="/mcp"):
    body = {"jsonrpc": "2.0", "method": method, **({"params": params} if params is not None else {}),
            **({"id": mid} if mid is not None else {})}
    req = urllib.request.Request(BASE + path, data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json",
                                          **({"Authorization": "Bearer " + token} if token else {})})
    try:
        with urllib.request.urlopen(req) as res:
            raw = res.read()
            return res.status, json.loads(raw) if raw else None
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read() or b"{}")


def tool(token, name, **args):
    result = mcp(token, "tools/call", {"name": name, "arguments": args})[1]["result"]
    return result["content"][0]["text"], result["isError"]


def wait_ready(space_id: str) -> None:
    for _ in range(200):
        if gw.read_space(space_id)["status"] != "compilando":
            return
        time.sleep(0.05)


session[0] = ADMIN
check("sem token, o MCP recusa", mcp(None, "tools/list")[0] == 401 and mcp("lastro_pat_inventado", "tools/list")[0] == 401)
status, made = call("POST", "/ui/api/tokens", {"rotulo": "claude"})
PAT = made["token"]
check("token pessoal aparece uma vez e não fica gravado em claro", status == 201 and PAT.startswith("lastro_pat_")
      and PAT not in json.dumps(gw.load_users())
      and "token" not in call("GET", "/ui/api/tokens")[1]["tokens"][0])
status, init = mcp(PAT, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                       "clientInfo": {"name": "teste", "version": "0"}})
check("initialize negocia a versão e anuncia as ferramentas", status == 200 and init["id"] == 1
      and init["result"]["protocolVersion"] == "2025-06-18" and "tools" in init["result"]["capabilities"]
      and init["result"]["serverInfo"]["name"] == "lastro-gateway")
check("versão desconhecida recebe a mais nova do servidor",
      mcp(PAT, "initialize", {"protocolVersion": "1999-01-01"})[1]["result"]["protocolVersion"] == gw.MCP_VERSIONS[0])
check("notificação não tem resposta", mcp(PAT, "notifications/initialized", mid=None) == (202, None))
tools = mcp(PAT, "tools/list")[1]["result"]["tools"]
check("ferramentas com esquema de entrada", {t["name"] for t in tools} == {
    "listar_spaces", "consultar_space", "ver_entidade", "status_do_space", "criar_space", "adicionar_conhecimento",
    "atualizar_base"} and all(t["inputSchema"]["type"] == "object" and "write" not in t for t in tools))
text, failed = tool(PAT, "criar_space", nome="Base via MCP", descricao="criada pelo assistente", perfil="generico")
check("o assistente cria um space e vira dono", not failed and "base-via-mcp" in text
      and gw.read_space("base-via-mcp")["membros"] == {"ana": "dono"})
text, failed = tool(PAT, "adicionar_conhecimento", space="Base via MCP", titulo="Regras do programa",
                    texto="# Programa\n\nO Ponto Certo é o programa da Mercantil Aurora. O Banco Litoral é parceiro do Ponto Certo.\n")
wait_ready("base-via-mcp")
check("o assistente acrescenta conhecimento e a base é compilada", not failed and "regras-do-programa.md" in text
      and gw.read_space("base-via-mcp")["ultimo"]["relacoes"] == 2)
text, failed = tool(PAT, "consultar_space", space="base via mcp", pergunta="Quem é parceiro do Ponto Certo?")
check("a consulta devolve o fato com o trecho e o documento", not failed
      and "Banco Litoral —parceiro_de→ Ponto Certo" in text and "O Banco Litoral é parceiro do Ponto Certo" in text
      and "[regras-do-programa.md]" in text and "cite o documento" in text)
check("pergunta sem nada na base diz que não achou",
      "Nada encontrado" in tool(PAT, "consultar_space", space="base-via-mcp", pergunta="temperatura em Marte")[0])
check("entidade, situação e lista de spaces", "RELAÇÕES" in tool(PAT, "ver_entidade", space="base-via-mcp", nome="ponto certo")[0]
      and "situação: pronto" in tool(PAT, "status_do_space", space="base-via-mcp")[0]
      and "Base via MCP (id: base-via-mcp)" in tool(PAT, "listar_spaces")[0])
check("erro de ferramenta volta como texto para o modelo se corrigir",
      tool(PAT, "consultar_space", space="nao existe", pergunta="x y z")[1]
      and tool(PAT, "ferramenta_que_nao_existe", space="base-via-mcp")[1]
      and mcp(PAT, "metodo/inexistente")[1]["error"]["code"] == -32601)
check("token no caminho serve a clientes que não mandam cabeçalho",
      mcp(None, "tools/list", path="/mcp/" + PAT)[0] == 200)
log = gw.read_audit("base-via-mcp")
check("a auditoria marca o que veio pelo MCP", {a["acao"] for a in log if a.get("canal") == "mcp"} >= {
    "space_criado", "documento_adicionado", "consulta"} and all(a["usuario"] == "ana" for a in log if a.get("canal") == "mcp"))

# chave de um space: só consulta, só aquele space
space_key = call("POST", "/ui/api/spaces/base-via-mcp/keys", {"rotulo": "chatgpt"})[1]["chave"]
check("chave de space só enxerga as ferramentas de leitura",
      {t["name"] for t in mcp(space_key, "tools/list")[1]["result"]["tools"]} == {
          "listar_spaces", "consultar_space", "ver_entidade", "status_do_space"})
check("chave de space consulta sem dizer o space e não altera nada",
      "Banco Litoral" in tool(space_key, "consultar_space", pergunta="parceiro do Ponto Certo")[0]
      and tool(space_key, "criar_space", nome="Indevido")[1]
      and tool(space_key, "adicionar_conhecimento", titulo="x", texto="texto que não deve entrar na base")[1]
      and not (Path(tmp.name) / "indevido").exists())

# token de outro usuário: vale o papel dele
enter("zeca", new_pass)
ZPAT = call("POST", "/ui/api/tokens", {"rotulo": "meu"})[1]["token"]
check("token de quem não é membro não acha o space", tool(ZPAT, "consultar_space", space="base-via-mcp", pergunta="parceiro")[1])
session[0] = ADMIN
call("POST", "/ui/api/spaces/base-via-mcp/members", {"usuario": "zeca", "papel": "leitor"})
check("leitor consulta pelo MCP, mas não acrescenta conhecimento",
      not tool(ZPAT, "consultar_space", space="base-via-mcp", pergunta="parceiro do Ponto Certo")[1]
      and "papel de editor" in tool(ZPAT, "adicionar_conhecimento", space="base-via-mcp", titulo="x",
                                    texto="texto que não deve entrar na base")[0])

# ponte stdio
lines = [json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}}),
         json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
         json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                     "params": {"name": "consultar_space", "arguments": {"space": "base-via-mcp", "pergunta": "parceiro do Ponto Certo"}}})]
proc = subprocess.run([sys.executable, str(Path(__file__).parent / "lastro_mcp.py")], input="\n".join(lines) + "\n",
                      capture_output=True, text=True, encoding="utf-8", timeout=60,
                      env={**os.environ, "LASTRO_MCP_TOKEN": PAT, "LASTRO_URL": BASE})
out = [json.loads(x) for x in proc.stdout.splitlines() if x.strip()]
check("a ponte stdio repassa as mensagens e ignora a notificação", [o["id"] for o in out] == [1, 2]
      and "Banco Litoral" in out[1]["result"]["content"][0]["text"])
call("DELETE", "/ui/api/tokens/" + made["id"])
check("token revogado perde o acesso", mcp(PAT, "tools/list")[0] == 401)

# ------------------------------------------------------------------ progresso da compilação
session[0] = ADMIN
hold, reached = threading.Event(), threading.Event()


def slow_llm(prompt: str) -> str:                               # para na extração até o teste olhar o progresso
    if prompt.startswith("Você extrai"):
        reached.set()
        hold.wait(10)
    return fake_llm(prompt)


gw.make_llm = lambda: slow_llm
pid = call("POST", "/ui/api/spaces", {"nome": "Space com progresso", "perfil": "generico"})[1]["id"]
call("PUT", f"/ui/api/spaces/{pid}/files/regras.md",
     "# Programa\n\nO Ponto Certo é o programa da Mercantil Aurora. O Banco Litoral é parceiro do Ponto Certo.\n".encode())
call("POST", f"/ui/api/spaces/{pid}/compile", {})
reached.wait(10)
mid = call("GET", f"/ui/api/spaces/{pid}")[1]
prog = mid.get("progresso") or {}
check("durante a compilação, o space mostra o percentual, a etapa e o documento", mid["status"] == "compilando"
      and 40 <= prog.get("pct", 0) < 100 and prog["etapa"] == "extracao" and prog["documentos"] == ["regras.md"]
      and prog["descricao"] == "Extraindo relações e fatos" and prog["total"] == 1)
check("a lista de spaces e o MCP também mostram o percentual",
      next(x for x in call("GET", "/ui/api/spaces")[1]["spaces"] if x["id"] == pid)["pct"] == prog["pct"]
      and "Progresso:" in tool(call("POST", "/ui/api/tokens", {"rotulo": "p"})[1]["token"], "status_do_space", space=pid)[0])
hold.set()
wait_ready(pid)
done = call("GET", f"/ui/api/spaces/{pid}")[1]
check("ao terminar, o progresso some e a base fica pronta", done["status"] == "pronto" and done["progresso"] is None
      and next(x for x in call("GET", "/ui/api/spaces")[1]["spaces"] if x["id"] == pid)["pct"] is None)
gw.make_llm = lambda: fake_llm
events = []
import lastro  # noqa: E402
lastro.compilar([Path(tmp.name) / pid / "docs"], llm=fake_llm, perfil="generico", consolidar=False, workers=1,
                progresso=events.append)
pcts = [e["pct"] for e in events]
check("o percentual só cresce e passa por todas as etapas com chamadas", pcts == sorted(pcts) and pcts[0] <= 5
      and pcts[-1] >= 95 and {"leitura", "mencoes", "extracao", "consolidacao"} <= {e["etapa"] for e in events})
check("quem mostra o progresso não derruba a compilação",
      lastro.compilar([Path(tmp.name) / pid / "docs"], llm=fake_llm, perfil="generico", consolidar=False, workers=1,
                      progresso=lambda e: 1 / 0).entities)
server.shutdown()
if POSTGRES:
    check("o banco guarda usuários, spaces, auditoria e o grafo",
          all(gw._db.counts()[t] > 0 for t in ("usuarios", "spaces", "auditoria", "entidades", "relacoes", "trechos")))
    check("o space não deixa ficha nem auditoria em arquivo",
          not list(Path(tmp.name).glob("*/space.json")) and not list(Path(tmp.name).glob("*/auditoria.jsonl")))
    gw._db.drop_schema()
    gw._db.close()
print(f"\n{sum(results)}/{len(results)} verificações passaram")
sys.exit(0 if all(results) else 1)
