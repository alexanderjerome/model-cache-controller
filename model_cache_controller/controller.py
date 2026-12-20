from copy import deepcopy
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hmac
import json
import logging
from pathlib import Path
import secrets
import threading
import time
from urllib.error import URLError
from urllib.parse import parse_qs, urlsplit

from .core import HOST, digest, inventory_record, model_key, read_json, validate_config, write_json
from .search import search


class Controller:
    def __init__(self, state_path, config, admin_token, identity_header):
        self.path = state_path
        self.lock = threading.Lock()
        self.state = read_json(state_path, {"config": {"hosts": {}}, "tokens": {}, "jobs": {}, "status": {}})
        if config is not None:
            self.apply_config(config)
            write_json(self.path, self.state)
        self.admin_hash = digest(admin_token) if admin_token else None
        self.identity_header = identity_header

    def authorize(self, headers):
        token = headers.get("Authorization", "")
        if token.startswith("Bearer "):
            hashed = digest(token[7:])
            if self.admin_hash and hmac.compare_digest(hashed, self.admin_hash):
                return "admin", None
            for name, record in self.state["tokens"].items():
                if hmac.compare_digest(record["hash"], hashed):
                    return "client", record["host"]
            return None, None
        if self.identity_header and headers.get(self.identity_header, "").strip():
            return "admin", None
        return None, None

    def apply_config(self, config):
        config = validate_config(config)
        hosts = config["hosts"]
        self.state["config"] = config
        self.state["tokens"] = {name: row for name, row in self.state["tokens"].items()
                                if row["host"] in hosts}
        self.state["status"] = {host: row for host, row in self.state["status"].items() if host in hosts}
        for job in self.state["jobs"].values():
            if job["state"] == "queued" and job["host"] not in hosts:
                job.update(state="cancelled", detail="Host removed")

    def handle(self, method, route, query, payload, headers):
        if route == "/api/search" and method == "GET":
            with self.lock:
                role, _ = self.authorize(headers)
            if role == "admin":
                return 200, search(query.get("provider", [""])[0], query.get("q", [""])[0])
        with self.lock:
            previous = self.state
            if method != "GET":
                self.state = deepcopy(previous)
            try:
                return self.dispatch(method, route, payload, headers)
            except Exception:
                self.state = previous
                raise

    def dispatch(self, method, route, payload, headers):
        role, host = self.authorize(headers)
        if role is None:
            return 401, {"error": "Sign in or provide an API token"}
        if route == "/api/client" and method == "POST" and role == "client":
            return 200, self.check_in(host, payload)
        if role != "admin":
            return 403, {"error": "Administrator access required"}
        if route == "/api/state" and method == "GET":
            tokens = {name: {"host": token["host"]}
                      for name, token in self.state["tokens"].items()}
            state = deepcopy(self.state)
            for host in state["status"].values():
                valid = {}
                for key, record in host["models"].items():
                    try:
                        valid[key] = inventory_record(key, record)
                    except ValueError:
                        continue
                host["models"] = valid
            return 200, {**state, "tokens": tokens}
        if route == "/api/config" and method == "PUT":
            self.apply_config(payload)
        elif route == "/api/tokens" and method == "POST":
            name, chosen = payload.get("name"), payload.get("host")
            if (not isinstance(name, str) or not HOST.fullmatch(name)
                    or not isinstance(chosen, str) or chosen not in self.state["config"]["hosts"]):
                raise ValueError("Use a valid token name and configured host")
            if name in self.state["tokens"]:
                return 409, {"error": "Revoke the existing token before reusing its name"}
            token = secrets.token_urlsafe(32)
            self.state["tokens"][name] = {"host": chosen, "hash": digest(token)}
            return self.save({"name": name, "token": token})
        elif route == "/api/tokens" and method == "DELETE":
            name = payload.get("name")
            if not isinstance(name, str) or self.state["tokens"].pop(name, None) is None:
                return 404, {"error": "Unknown token"}
        elif route == "/api/jobs" and method == "POST":
            job = self.enqueue(payload)
            return self.save(job)
        else:
            return 404, {"error": "Unknown endpoint"}
        return self.save({"ok": True})

    def save(self, payload):
        write_json(self.path, self.state)
        return 200, payload

    def enqueue(self, body):
        host, action = body.get("host"), body.get("action")
        if not isinstance(host, str) or host not in self.state["config"]["hosts"]:
            raise ValueError("Choose a configured host")
        if action not in ("add", "remove", "touch"):
            raise ValueError("Unknown operation")
        key = model_key(body.get("provider"), body.get("model"))
        for job in self.state["jobs"].values():
            if job["host"] == host and job["key"] == key and job["state"] == "queued":
                raise ValueError("An operation for this model is already queued")
        include = body.get("include", [])
        if (not isinstance(include, list) or len(include) > 20 or any(
                not isinstance(pattern, str) or not pattern or len(pattern) > 200 or
                pattern.startswith("/") or ".." in pattern.split("/") for pattern in include)):
            raise ValueError("Invalid Hugging Face include patterns")
        if include and (action != "add" or not key.startswith("huggingface:")):
            raise ValueError("File patterns apply only to Hugging Face staging")
        identifier = secrets.token_hex(12)
        job = {"id": identifier, "host": host, "key": key, "action": action,
               "state": "queued", "created": time.time(), "include": include}
        self.state["jobs"][identifier] = job
        return job

    def check_in(self, host, body):
        config = self.state["config"]["hosts"].get(host)
        if config is None:
            raise ValueError("Host is no longer configured")
        models = body.get("models", {})
        results = body.get("results", {})
        if not isinstance(models, dict) or not isinstance(results, dict):
            raise ValueError("Expected model and result maps")
        models = {key: inventory_record(key, row) for key, row in models.items()}
        for identifier, result in results.items():
            job = self.state["jobs"].get(identifier)
            if job and job["host"] == host and job["state"] == "queued":
                if not isinstance(result, dict) or type(result.get("ok")) is not bool:
                    raise ValueError("Invalid operation result")
                job.update(state="done" if result["ok"] else "failed",
                           detail=str(result.get("detail", ""))[:1000])
        self.state["status"][host] = {"seen": time.time(), "models": models,
                                      "error": str(body.get("error", ""))[:1000]}
        # Limit history while retaining pending operations and recent outcomes.
        finished = [key for key, job in self.state["jobs"].items() if job["state"] != "queued"]
        for key in finished[:-250]:
            del self.state["jobs"][key]
        write_json(self.path, self.state)
        return {"config": config, "jobs": [job for job in self.state["jobs"].values()
                                            if job["host"] == host and job["state"] == "queued"]}


ASSETS = {"/": ("index.html", "text/html"), "/app.js": ("app.js", "text/javascript"),
          "/style.css": ("style.css", "text/css")}


class Handler(BaseHTTPRequestHandler):
    def __init__(self, controller, *args, **kwargs):
        self.controller = controller
        super().__init__(*args, **kwargs)

    def log_message(self, fmt, *args):
        logging.info("%s %s", self.client_address[0], fmt % args)

    def respond(self, status, data, mime="application/json"):
        if mime == "application/json":
            data = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy",
                         "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
                         "base-uri 'none'; frame-ancestors 'none'; form-action 'self'")
        self.end_headers()
        self.wfile.write(data)

    def dispatch(self):
        route = urlsplit(self.path)
        if self.command == "GET" and route.path == "/health":
            self.respond(200, {"ok": True})
            return
        if self.command == "GET" and route.path in ASSETS:
            name, mime = ASSETS[route.path]
            self.respond(200, Path(__file__).with_name(name).read_bytes(), mime)
            return
        try:
            body = {}
            if self.command != "GET":
                # Browser mutations require JSON. Cross-origin preflight is unsupported.
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size <= 1_048_576 or self.headers.get_content_type() != "application/json":
                    self.respond(415, {"error": "Send a JSON request body up to 1 MiB"})
                    return
                body = json.loads(self.rfile.read(size))
                if not isinstance(body, dict):
                    raise ValueError("Expected a JSON object")
            status, result = self.controller.handle(self.command, route.path, parse_qs(route.query),
                                                    body, self.headers)
        except ValueError as error:
            status, result = 400, {"error": str(error)}
        except (URLError, TimeoutError):
            status, result = 502, {"error": "Model registry is unavailable"}
        except OSError:
            logging.exception("Controller request failed")
            status, result = 503, {"error": "Controller could not persist this operation"}
        self.respond(status, result)

    do_GET = do_POST = do_DELETE = do_PUT = dispatch


def serve(controller, listen, port):
    if controller.identity_header and listen not in ("127.0.0.1", "::1", "localhost"):
        raise ValueError("Forward-auth identity headers require a loopback listener")
    if not controller.admin_hash and not controller.identity_header:
        raise ValueError("Configure an administrator token file or trusted identity header")
    with ThreadingHTTPServer((listen, port), partial(Handler, controller)) as server:
        server.serve_forever()
