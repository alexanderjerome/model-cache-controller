import argparse
import json
import logging
import os
from pathlib import Path
import sys
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode

from .agent import Cache, run_agent
from .controller import Controller, serve
from .core import PROVIDERS, request
from .search import load_engines


def main():
    parser = argparse.ArgumentParser(prog="model-cache")
    parser.add_argument("--url", default=os.environ.get("MODEL_CACHE_URL", "http://127.0.0.1:8185"))
    parser.add_argument("--token-file", type=Path, default=os.environ.get("MODEL_CACHE_TOKEN_FILE"))
    commands = parser.add_subparsers(dest="command", required=True)
    controller = commands.add_parser("serve")
    controller.add_argument("--listen", default="127.0.0.1")
    controller.add_argument("--port", type=int, default=8185)
    controller.add_argument("--state", type=Path, required=True)
    controller.add_argument("--config", type=Path)
    controller.add_argument("--identity-header")
    controller.add_argument("--admin-group")
    controller.add_argument("--search-engines", type=Path)
    agent = commands.add_parser("client")
    agent.add_argument("--root", type=Path, required=True)
    agent.add_argument("--state", type=Path, required=True)
    agent.add_argument("--interval", type=int, default=10)
    agent.add_argument("--once", action="store_true")

    commands.add_parser("mcp-stdio", help="Bridge a protected token file to the remote MCP endpoint")
    commands.add_parser("status")
    commands.add_parser("config-export")
    commands.add_parser("config-apply").add_argument("file", type=Path)
    query = commands.add_parser("search")
    query.add_argument("query")
    query.add_argument("--provider")
    query.add_argument("--limit", type=int, default=8)
    query.add_argument("--task")
    query.add_argument("--max-bytes", type=int)
    for action in ("add", "remove", "touch", "use"):
        operation = commands.add_parser(action)
        operation.add_argument("host" if action != "use" else "directory", type=Path if action == "use" else str)
        operation.add_argument("provider", choices=PROVIDERS)
        operation.add_argument("model")
        if action == "use":
            operation.add_argument("argv", nargs=argparse.REMAINDER)
        if action == "add":
            operation.add_argument("--include", action="append", default=[])
    token = commands.add_parser("token-create")
    token.add_argument("host")
    token.add_argument("name")
    commands.add_parser("token-revoke").add_argument("name")
    agent_token = commands.add_parser("agent-token-create")
    agent_token.add_argument("name")
    agent_token.add_argument("owner")
    commands.add_parser("agent-token-revoke").add_argument("name")
    decision = commands.add_parser("decide")
    decision.add_argument("id")
    decision.add_argument("decision", choices=["approve", "deny"])
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    command = args.command

    try:
        token = args.token_file.read_text().strip() if args.token_file else None
        if command == "serve":
            config = json.loads(args.config.read_text()) if args.config else None
            serve(Controller(args.state, config, token, args.identity_header, args.admin_group,
                             load_engines(args.search_engines)), args.listen, args.port)
            return 0
        if command == "client":
            if not token or args.interval < 1:
                parser.error("client requires a token file and a positive interval")
            run_agent(args.url, token, args.root, args.state, args.interval, args.once)
            return 0
        if command == "mcp-stdio":
            if not token:
                parser.error("mcp-stdio requires a token file")
            for line in sys.stdin:
                message = None
                try:
                    message = json.loads(line)
                    reply = request(args.url.rstrip("/") + "/mcp", token=token,
                                    payload=message, timeout=45)
                except (OSError, ValueError) as exc:
                    if not isinstance(message, dict) or "id" not in message:
                        continue
                    reply = {"jsonrpc": "2.0", "id": message["id"],
                             "error": {"code": -32000, "message": str(exc)}}
                if reply is not None:
                    print(json.dumps(reply), flush=True)
            return 0
        if command == "use":
            argv = args.argv[1:] if args.argv[:1] == ["--"] else args.argv
            if not argv:
                parser.error("use requires a command")
            directory = args.directory.resolve()
            return Cache(directory, {"directory": str(directory)}).use(args.provider, args.model, argv)

        def call(path, **kwargs):
            return request(args.url.rstrip("/") + "/api/" + path, token=token, **kwargs)

        if command == "status":
            result = call("state")
        elif command == "config-export":
            result = call("state")["config"]
        elif command == "config-apply":
            result = call("config", payload=json.loads(args.file.read_text()), method="PUT")
        elif command == "search":
            query = {"q": args.query, "provider": args.provider or "all", "limit": args.limit}
            if args.task:
                query["task"] = args.task
            if args.max_bytes:
                query["max_bytes"] = args.max_bytes
            result = call("search?" + urlencode(query))
        elif command in ("add", "remove", "touch"):
            result = call("jobs", payload={"host": args.host, "provider": args.provider,
                                         "model": args.model, "action": command, "include": getattr(args, "include", [])})
        elif command == "token-create":
            result = call("tokens", payload={"host": args.host, "name": args.name})
        elif command == "agent-token-create":
            result = call("agent-tokens", payload={"name": args.name, "owner": args.owner})
        elif command == "agent-token-revoke":
            result = call("agent-tokens", method="DELETE", payload={"name": args.name})
        elif command == "decide":
            result = call("decisions", payload={"id": args.id, "decision": args.decision})
        else:
            result = call("tokens", method="DELETE", payload={"name": args.name})
        print(json.dumps(result, indent=2))
        return 0
    except HTTPError as error:
        print(error.read().decode(errors="replace") or str(error), file=sys.stderr)
    except (OSError, ValueError, URLError) as error:
        print(f"model-cache: {error}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
