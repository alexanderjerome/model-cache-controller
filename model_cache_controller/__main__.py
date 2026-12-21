import argparse
import json
import logging
import os
from pathlib import Path
import sys
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit

from .agent import Cache, run_agent
from .controller import Controller, serve
from .core import PROVIDERS, request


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
    controller.add_argument("--artifact-host")
    controller.add_argument("--identity")
    agent = commands.add_parser("client")
    agent.add_argument("--root", type=Path, required=True)
    agent.add_argument("--state", type=Path, required=True)
    agent.add_argument("--interval", type=int, default=10)
    agent.add_argument("--once", action="store_true")
    agent.add_argument("--route", action="append", default=[], help="Additional LAN or Tailscale controller URL, in preference order")
    agent.add_argument("--controller-identity", help="Expected identity returned by the controller health endpoint")

    commands.add_parser("status")
    pairing = commands.add_parser("pair-create")
    pairing.add_argument("host")
    pairing.add_argument("name")
    pairing.add_argument("--secret-file", type=Path)
    accept = commands.add_parser("pair-accept")
    accept.add_argument("link")
    accept.add_argument("credential_file", type=Path)
    commands.add_parser("config-export")
    commands.add_parser("config-apply").add_argument("file", type=Path)
    query = commands.add_parser("search")
    query.add_argument("query")
    query.add_argument("--provider", choices=PROVIDERS, action="append")
    for action in ("add", "remove", "touch", "use"):
        operation = commands.add_parser(action)
        operation.add_argument("host" if action != "use" else "directory", type=Path if action == "use" else str)
        operation.add_argument("provider", choices=PROVIDERS)
        operation.add_argument("model")
        if action == "use":
            operation.add_argument("argv", nargs=argparse.REMAINDER)
        if action == "add":
            operation.add_argument("--include", action="append", default=[])
            operation.add_argument("--mirror-from")
            operation.add_argument("--directory")
    token = commands.add_parser("token-create")
    token.add_argument("host")
    token.add_argument("name")
    commands.add_parser("token-revoke").add_argument("name")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    command = args.command

    try:
        token = args.token_file.read_text().strip() if args.token_file else None
        if command == "serve":
            config = json.loads(args.config.read_text()) if args.config else None
            serve(Controller(args.state, config, token, args.identity_header, args.artifact_host, args.identity), args.listen, args.port)
            return 0
        if command == "client":
            if not token or args.interval < 1:
                parser.error("client requires a token file and a positive interval")
            run_agent(args.url, token, args.root, args.state, args.interval, args.once,
                      [*args.route, args.url] if args.route else None, args.controller_identity)
            return 0
        if command == "pair-accept":
            link = urlsplit(args.link)
            if link.scheme not in ("http", "https") or not link.netloc or link.path != "/pair" or not link.fragment:
                parser.error("pair-accept requires a complete /pair#CODE URL")
            if args.credential_file.exists():
                parser.error("credential file already exists")
            base = f"{link.scheme}://{link.netloc}"
            result = request(base + "/api/pair", payload={"code": link.fragment}, method="POST")
            args.credential_file.parent.mkdir(parents=True, exist_ok=True)
            descriptor = os.open(args.credential_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(descriptor, "w") as file:
                file.write(result["token"] + "\n")
            print(json.dumps({"host": result["host"], "url": base,
                              "credential_file": str(args.credential_file)}, indent=2))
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
        elif command == "pair-create":
            secret = args.secret_file.read_text().strip() if args.secret_file else None
            minted = call("pairings", payload={"host": args.host, "name": args.name, "secret": secret})
            result = {"url": args.url.rstrip("/") + "/pair#" + minted["code"], "expires": minted["expires"]}
        elif command == "config-export":
            result = call("state")["config"]
        elif command == "config-apply":
            result = call("config", payload=json.loads(args.file.read_text()), method="PUT")
        elif command == "search":
            result = {}
            for provider in args.provider or PROVIDERS:
                try:
                    result[provider] = call("search?" + urlencode({"provider": provider, "q": args.query}))
                except (HTTPError, URLError) as exc:
                    result[provider] = {"error": str(exc)}
            print(json.dumps(result, indent=2))
            return int(all(isinstance(rows, dict) for rows in result.values()))
        elif command in ("add", "remove", "touch"):
            result = call("jobs", payload={"host": args.host, "provider": args.provider,
                                         "model": args.model, "action": command, "include": getattr(args, "include", []),
                                         "mirror_from": getattr(args, "mirror_from", None),
                                         "directory": getattr(args, "directory", None)})
        elif command == "token-create":
            result = call("tokens", payload={"host": args.host, "name": args.name})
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
