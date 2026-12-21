import contextlib
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener, urlopen

HOST = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}")
MODEL = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*(?:/[a-zA-Z0-9][a-zA-Z0-9_.-]*)?(?::[a-zA-Z0-9][a-zA-Z0-9_.-]*)?")
PROVIDERS = ("huggingface", "ollama")


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def model_key(provider, model):
    if not isinstance(model, str) or len(model) > 200 or not MODEL.fullmatch(model):
        raise ValueError("Invalid model identifier")
    if provider not in PROVIDERS or (provider == "huggingface" and ("/" not in model or ":" in model)):
        raise ValueError("Select a supported provider and model")
    if provider == "ollama":
        model = model.removeprefix("library/")
        if ":" not in model:
            model += ":latest"
    return f"{provider}:{model}"


def inventory_record(key, row):
    provider, _, model = key.partition(":")
    if (model_key(provider, model) != key or not isinstance(row, dict)
            or row.get("key") != key or not isinstance(row.get("location"), str)
            or type(row.get("last_used")) not in (int, float)
            or not 0 <= row["last_used"] <= 253402300799
            or type(row.get("pending", False)) is not bool):
        raise ValueError("Invalid model inventory record")
    return {"key": key, "location": row["location"], "last_used": row["last_used"],
            "pending": row.get("pending", False)}

def validate_config(config):
    if not isinstance(config, dict) or set(config) != {"hosts"} or not isinstance(config["hosts"], dict):
        raise ValueError("Expected an object with a hosts map")
    for name, host in config["hosts"].items():
        if not HOST.fullmatch(name) or not isinstance(host, dict):
            raise ValueError("Invalid host")
        if set(host) - {"directory", "idle_seconds", "ollama_url", "hf_endpoint", "directories", "routes", "controller_identity", "max_cache_bytes", "min_free_bytes"}:
            raise ValueError(f"Unknown setting for {name}")
        directory = host.get("directory")
        if (not isinstance(directory, str) or not Path(directory).is_absolute()
                or ".." in Path(directory).parts
                or Path(directory).parent == Path(directory)):
            raise ValueError(f"{name} requires an absolute cache directory below the filesystem root")
        directories = host.get("directories", [directory])
        if (not isinstance(directories, list) or not directories or any(
                not isinstance(item, str) or not Path(item).is_absolute() or ".." in Path(item).parts
                or Path(item).parent == Path(item) for item in directories)
                or len(set(directories)) != len(directories) or directory not in directories):
            raise ValueError(f"{name}: directories must include the primary directory and contain absolute paths")
        ttl = host.get("idle_seconds", 0)
        if type(ttl) is not int or ttl < 0:
            raise ValueError(f"{name}: idle_seconds must be a nonnegative integer")
        for setting in ("max_cache_bytes", "min_free_bytes"):
            if setting in host and (type(host[setting]) is not int or host[setting] < 0):
                raise ValueError(f"{name}: {setting} must be a nonnegative integer")
        from urllib.parse import urlsplit
        for key in ("ollama_url", "hf_endpoint"):
            if key in host:
                if not isinstance(host[key], str):
                    raise ValueError(f"{name}: {key} must be a URL")
                url = urlsplit(host[key])
                if url.scheme not in ("http", "https") or not url.hostname or url.username or url.query or url.fragment:
                    raise ValueError(f"{name}: invalid {key}")
        if "routes" in host:
            routes = host["routes"]
            if (not isinstance(routes, list) or not routes or len(routes) > 8
                    or len(set(map(str, routes))) != len(routes)):
                raise ValueError(f"{name}: routes must be a nonempty list of distinct URLs")
            for route in routes:
                if not isinstance(route, str):
                    raise ValueError(f"{name}: invalid route")
                url = urlsplit(route)
                if (url.scheme not in ("http", "https") or not url.hostname or url.username
                        or url.password or url.path not in ("", "/") or url.query or url.fragment):
                    raise ValueError(f"{name}: invalid route")
        if "controller_identity" in host and (not isinstance(host["controller_identity"], str)
                or not HOST.fullmatch(host["controller_identity"])):
            raise ValueError(f"{name}: invalid controller identity")
    return config


def read_json(path, default):
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return default


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    name = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", delete=False) as file:
            name = file.name
            json.dump(value, file, indent=2)
            file.write("\n")
            file.flush()
            os.fsync(file.fileno())
        os.replace(name, path)
    finally:
        if name:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(name)


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def request(url, *, token=None, payload=None, method=None, timeout=20, direct=False):
    headers = {"Accept": "application/json", "User-Agent": "model-cache-controller/0.1"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if payload is not None:
        headers["Content-Type"] = "application/json"
    req = Request(url, headers=headers, method=method,
                  data=None if payload is None else json.dumps(payload).encode())
    handlers = [ProxyHandler({})] if direct else []
    if token:
        handlers.append(NoRedirect())
    open_request = build_opener(*handlers).open if handlers else urlopen
    with open_request(req, timeout=timeout) as response:
        data = response.read()
        return json.loads(data) if data else None
