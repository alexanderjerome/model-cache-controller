from copy import deepcopy
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hmac
import json
import logging
from pathlib import Path
import hashlib
import secrets
import threading
import time
from urllib.error import URLError
from urllib.parse import parse_qs, urlsplit

from .core import HOST, digest, inventory_record, model_key, read_json, validate_config, write_json
from .search import details, search


class Controller:
    def __init__(self, state_path, config, admin_token, identity_header, artifact_host=None, identity=None):
        self.path = state_path
        self.lock = threading.Lock()
        self.state = read_json(state_path, {"config": {"hosts": {}}, "tokens": {}, "jobs": {}, "status": {}})
        self.state.setdefault("pairings", {})
        if config is not None:
            self.apply_config(config)
            write_json(self.path, self.state)
        self.admin_hash = digest(admin_token) if admin_token else None
        self.identity_header = identity_header
        self.artifact_host = artifact_host
        self.identity = identity

    def artifact(self, source, key, path, headers):
        role, host = self.authorize(headers)
        if source != self.artifact_host or role not in ("admin", "client"):
            return None
        if role == "client" and not any(job["host"] == host and job["key"] == key
                and job["action"] == "add" and job.get("mirror_from") == source
                and job["state"] in ("queued", "running") for job in self.state["jobs"].values()):
            return None
        config = self.state["config"]["hosts"].get(source)
        if config is None:
            return None
        weights = next((candidate for directory in config.get("directories", [config["directory"]])
                        if (candidate := Path(directory) / ".model-cache-controller" / digest(key) / "weights").is_dir()
                        and not candidate.is_symlink()), None)
        if weights is None:
            return None
        receipt = read_json(weights.parent / "model.json", None)
        if (weights.is_symlink() or not weights.is_dir() or not isinstance(receipt, dict)
                or receipt.get("key") != key or receipt.get("pending")):
            return None
        if not path:
            return weights
        target = weights / path
        if not target.resolve().is_relative_to(weights.resolve()) or not target.is_file():
            return None
        return target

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
        self.state["pairings"] = {key: row for key, row in self.state["pairings"].items()
                                  if row["host"] in hosts}
        for job in self.state["jobs"].values():
            if job["state"] == "queued" and job["host"] not in hosts:
                job.update(state="cancelled", detail="Host removed")

    def handle(self, method, route, query, payload, headers):
        if route in ("/api/search", "/api/details") and method == "GET":
            with self.lock:
                role, _ = self.authorize(headers)
            if role == "admin":
                provider = query.get("provider", [""])[0]
                if route == "/api/search":
                    return 200, search(provider, query.get("q", [""])[0])
                return 200, details(provider, query.get("model", [""])[0])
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
        if route == "/api/pair" and method == "POST":
            code = payload.get("code")
            if not isinstance(code, str) or len(code) > 256:
                return 400, {"error": "Invalid pairing code"}
            hashed = digest(code)
            record = self.state["pairings"].get(hashed)
            if record is None or record["expires"] < time.time():
                return 401, {"error": "Pairing code expired or unknown"}
            if record["name"] in self.state["tokens"]:
                return 409, {"error": "Pairing name already has a token"}
            del self.state["pairings"][hashed]
            token = secrets.token_urlsafe(32)
            self.state["tokens"][record["name"]] = {"host": record["host"], "hash": digest(token)}
            return self.save({"host": record["host"], "token": token})
        role, host = self.authorize(headers)
        if role is None:
            return 401, {"error": "Sign in or provide an API token"}
        if route == "/api/client" and method == "POST" and role == "client":
            return 200, self.check_in(host, payload)
        if route == "/api/progress" and method == "POST" and role == "client":
            job = self.state["jobs"].get(payload.get("id"))
            if not job or job["host"] != host or job["state"] not in ("queued", "running"):
                return 404, {"error": "Unknown active job"}
            amount = payload.get("bytes")
            if type(amount) is not int or amount < 0:
                raise ValueError("Invalid progress")
            job.update(state="running", bytes=amount, started=job.get("started", time.time()))
            return self.save({"ok": True})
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
            state.pop("pairings", None)
            return 200, {**state, "tokens": tokens}
        if route == "/api/config" and method == "PUT":
            self.apply_config(payload)
        elif route == "/api/pairings" and method == "POST":
            name, chosen = payload.get("name"), payload.get("host")
            if (not isinstance(name, str) or not HOST.fullmatch(name)
                    or not isinstance(chosen, str) or chosen not in self.state["config"]["hosts"]):
                raise ValueError("Use a valid pairing name and configured host")
            if name in self.state["tokens"] or any(row["name"] == name for row in self.state["pairings"].values()):
                return 409, {"error": "Pairing name already exists"}
            self.state["pairings"] = {key: row for key, row in self.state["pairings"].items()
                                      if row["expires"] >= time.time()}
            code = payload.get("secret")
            if code is None:
                code = secrets.token_urlsafe(32)
            elif not isinstance(code, str) or len(code) < 16 or len(code) > 256:
                raise ValueError("Pairing secret must be 16 to 256 characters")
            if digest(code) in self.state["pairings"]:
                raise ValueError("Pairing secret already in use")
            expires = time.time() + 300
            self.state["pairings"][digest(code)] = {"name": name, "host": chosen, "expires": expires}
            return self.save({"code": code, "expires": expires})
        elif route == "/api/tokens" and method == "POST":
            name, chosen = payload.get("name"), payload.get("host")
            if (not isinstance(name, str) or not HOST.fullmatch(name)
                    or not isinstance(chosen, str) or chosen not in self.state["config"]["hosts"]):
                raise ValueError("Use a valid token name and configured host")
            if name in self.state["tokens"] or any(
                    row["name"] == name for row in self.state["pairings"].values()):
                return 409, {"error": "Token or pairing name already exists"}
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
        directory = body.get("directory")
        configured = self.state["config"]["hosts"][host]
        if directory is not None and directory not in configured.get("directories", [configured["directory"]]):
            raise ValueError("Choose a configured cache directory")
        include = body.get("include", [])
        mirror_from = body.get("mirror_from")
        if mirror_from is not None and (action != "add" or not key.startswith("huggingface:")
                or include or mirror_from == host or mirror_from != self.artifact_host):
            raise ValueError("Choose a local artifact source for a Hugging Face add")
        for job in self.state["jobs"].values():
            if job["host"] == host and job["key"] == key and job["state"] in ("queued", "running"):
                raise ValueError("An operation for this model is already queued")
        if (not isinstance(include, list) or len(include) > 20 or any(
                not isinstance(pattern, str) or not pattern or len(pattern) > 200 or
                pattern.startswith("/") or ".." in pattern.split("/") for pattern in include)):
            raise ValueError("Invalid Hugging Face include patterns")
        if include and (action != "add" or not key.startswith("huggingface:")):
            raise ValueError("File patterns apply only to Hugging Face staging")
        identifier = secrets.token_hex(12)
        job = {"id": identifier, "host": host, "key": key, "action": action,
               "state": "queued", "created": time.time(), "include": include}
        if mirror_from is not None:
            job["mirror_from"] = mirror_from
        if directory is not None:
            job["directory"] = directory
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
        storage = body.get("storage", {})
        if not isinstance(storage, dict):
            raise ValueError("Invalid storage report")
        if storage:
            free = storage.get("free_bytes")
            allowed = [str(Path(directory).resolve()) for directory in config.get("directories", [config["directory"]])]
            if (type(storage.get("managed_bytes")) is not int
                    or storage["managed_bytes"] < 0 or not isinstance(free, dict)
                    or set(free) != set(allowed) or any(type(value) is not int or value < 0
                                                        for value in free.values())):
                raise ValueError("Invalid storage report")
        models = {key: inventory_record(key, row) for key, row in models.items()}
        for identifier, result in results.items():
            job = self.state["jobs"].get(identifier)
            if job and job["host"] == host and job["state"] in ("queued", "running"):
                if not isinstance(result, dict) or type(result.get("ok")) is not bool:
                    raise ValueError("Invalid operation result")
                job.update(state="done" if result["ok"] else "failed",
                           detail=str(result.get("detail", ""))[:1000])
        self.state["status"][host] = {"seen": time.time(), "models": models,
                                      "error": str(body.get("error", ""))[:1000],
                                      "route": str(body.get("route", ""))[:256],
                                      "storage": storage}
        # Limit history while retaining pending operations and recent outcomes.
        finished = [key for key, job in self.state["jobs"].items() if job["state"] != "queued"]
        for key in finished[:-250]:
            del self.state["jobs"][key]
        write_json(self.path, self.state)
        return {"config": config, "jobs": [job for job in self.state["jobs"].values()
                                            if job["host"] == host and job["state"] in ("queued", "running")]}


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
            self.respond(200, {"ok": True, "identity": self.controller.identity})
            return
        if self.command == "GET" and (route.path in ASSETS or route.path == "/pair"):
            name, mime = ASSETS.get(route.path, ASSETS["/"])
            self.respond(200, Path(__file__).with_name(name).read_bytes(), mime)
            return
        if self.command == "GET" and route.path == "/api/mirror":
            query = parse_qs(route.query)
            source = query.get("source", [""])[0]
            key = query.get("key", [""])[0]
            path = query.get("path", [""])[0]
            with self.controller.lock:
                target = self.controller.artifact(source, key, path, self.headers)
            if target is None:
                self.respond(404, {"error": "Mirror artifact unavailable"})
            elif not path:
                files = []
                for file in sorted(target.rglob("*")):
                    if file.is_symlink() or not file.is_file():
                        continue
                    with file.open("rb") as stream:
                        checksum = hashlib.file_digest(stream, "sha256").hexdigest()
                    files.append({"path": str(file.relative_to(target)), "size": file.stat().st_size,
                                  "sha256": checksum})
                self.respond(200, {"files": files})
            else:
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(target.stat().st_size))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                with target.open("rb") as stream:
                    while chunk := stream.read(1024 * 1024):
                        self.wfile.write(chunk)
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
