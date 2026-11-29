"""
lastro_mcp.py — ponte stdio para o servidor MCP do Lastro Gateway.

Clientes que só iniciam um programa local (Claude Desktop, por exemplo) falam MCP pela entrada e
saída padrão. Esta ponte repassa cada mensagem ao gateway, que precisa estar no ar, e devolve a
resposta. Só biblioteca padrão.

    LASTRO_MCP_TOKEN   token pessoal (página do gateway, "Conectar por MCP") ou chave de um space
    LASTRO_URL         endereço do gateway (padrão http://127.0.0.1:8765)

Exemplo de configuração no cliente:

    {"mcpServers": {"lastro": {"command": "python", "args": ["C:/caminho/Lastro/lastro_mcp.py"],
                               "env": {"LASTRO_MCP_TOKEN": "lastro_pat_...", "LASTRO_URL": "http://127.0.0.1:8765"}}}}
"""
import json
import os
import sys
import urllib.error
import urllib.request


def forward(line: str, url: str, token: str) -> str | None:
    """Manda uma mensagem JSON-RPC ao gateway. Devolve a resposta em uma linha, ou None se não há."""
    try:
        message = json.loads(line)
    except ValueError:
        return json.dumps({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "JSON inválido."}})
    expects_answer = isinstance(message, list) or (isinstance(message, dict) and "id" in message)
    req = urllib.request.Request(url, data=line.encode("utf-8"), method="POST",
                                 headers={"Content-Type": "application/json", "Accept": "application/json",
                                          "Authorization": "Bearer " + token})
    try:
        with urllib.request.urlopen(req, timeout=120) as res:
            body = res.read().decode("utf-8").strip()
            return body or None
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:300]
        error = f"O gateway recusou a chamada (HTTP {exc.code}): {detail}"
    except (urllib.error.URLError, OSError) as exc:
        error = f"Não foi possível falar com o gateway em {url}: {exc}. Ele está no ar?"
    if not expects_answer:
        return None
    mid = message.get("id") if isinstance(message, dict) else None
    return json.dumps({"jsonrpc": "2.0", "id": mid, "error": {"code": -32000, "message": error}}, ensure_ascii=False)


def main() -> None:
    token = os.environ.get("LASTRO_MCP_TOKEN", "")
    url = os.environ.get("LASTRO_URL", "http://127.0.0.1:8765").rstrip("/") + "/mcp"
    if not token:
        print("Defina LASTRO_MCP_TOKEN com um token pessoal ou a chave de um space.", file=sys.stderr)
        sys.exit(2)
    sys.stdin.reconfigure(encoding="utf-8")
    sys.stdout.reconfigure(encoding="utf-8", newline="\n")
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        answer = forward(line, url, token)
        if answer is not None:
            sys.stdout.write(answer.replace("\n", " ") + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
