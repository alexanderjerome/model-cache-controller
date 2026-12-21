from contextlib import contextmanager
import fcntl
import hashlib
import logging
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, build_opener

from .core import NoRedirect, digest, inventory_record, model_key, read_json, request, write_json
from .search import download_size


@contextmanager
def lock(path, mode=fcntl.LOCK_EX):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as file:
        fcntl.flock(file, mode)
        yield


class Cache:
    def __init__(self, root, config):
        self.root = Path(config["directory"]).resolve()
        allowed = root.resolve()
        if allowed == Path("/") or not self.root.is_relative_to(allowed):
            raise ValueError("Configured cache directory is outside the client's allowed root")
        self.roots = [Path(directory).resolve() for directory in config.get("directories", [config["directory"]])]
        if any(path == Path("/") or not path.is_relative_to(allowed) for path in self.roots):
            raise ValueError("Configured cache directory is outside the client's allowed root")
        self.works = [path / ".model-cache-controller" for path in self.roots]
        if any(path.is_symlink() for path in self.works):
            raise ValueError("Managed cache directory must not be a symlink")
        self.work = self.works[0]
        self.config = config

    def folder(self, key, directory=None):
        if directory is not None:
            path = Path(directory).resolve()
            if path not in self.roots:
                raise ValueError("Choose a configured cache directory")
            return path / ".model-cache-controller" / digest(key)
        for work in self.works:
            if (work / digest(key) / "model.json").exists():
                return work / digest(key)
        return self.work / digest(key)

    def receipt(self, key):
        return self.folder(key) / "model.json"

    def inventory(self):
        models = {}
        for work in self.works:
            for path in work.glob("*/model.json"):
                try:
                    record = read_json(path, {})
                    key = record["key"]
                    if path == self.receipt(key):
                        models[key] = inventory_record(key, record)
                except FileNotFoundError:
                    continue
                except (OSError, ValueError, KeyError, TypeError) as exc:
                    logging.warning("Ignoring invalid cache receipt %s: %s", path, exc)
        return models

    def ollama_env(self):
        if not self.config.get("ollama_url"):
            raise ValueError("Configure ollama_url for this host")
        return {**os.environ, "OLLAMA_HOST": self.config["ollama_url"]}

    def ollama_active(self, name):
        env = self.ollama_env()
        result = request(env["OLLAMA_HOST"].rstrip("/") + "/api/ps")
        return any(name in (model.get("model"), model.get("name")) for model in result["models"])

    def managed_bytes(self):
        files = sum(path.stat().st_size for work in self.works for path in work.rglob("*")
                    if path.is_file() and not path.is_symlink())
        estimates = 0
        for work in self.works:
            for receipt in work.glob("*/model.json"):
                try:
                    record = read_json(receipt, {})
                    if (isinstance(record, dict) and isinstance(record.get("key"), str)
                            and record["key"].startswith("ollama:")
                            and type(record.get("estimated_bytes")) is int and record["estimated_bytes"] >= 0):
                        estimates += record["estimated_bytes"]
                except (OSError, ValueError):
                    continue
        return files + estimates

    def storage_status(self):
        return {"managed_bytes": self.managed_bytes(), "free_bytes": {
            str(root): shutil.disk_usage(next(path for path in (root, *root.parents) if path.exists())).free
            for root in self.roots}}

    def ensure_capacity(self, folder, expected_bytes):
        if "max_cache_bytes" not in self.config and "min_free_bytes" not in self.config:
            return
        if type(expected_bytes) is not int or expected_bytes < 0:
            raise ValueError("Model size is unknown; cannot enforce storage budget")
        maximum = self.config.get("max_cache_bytes")
        if maximum is not None and self.managed_bytes() + expected_bytes > maximum:
            raise ValueError("Model exceeds this host's cache storage budget")
        if shutil.disk_usage(folder.parent).free < expected_bytes + self.config.get("min_free_bytes", 0):
            raise ValueError("Model would leave too little free disk space")

    def ensure_within_budget(self, folder):
        maximum = self.config.get("max_cache_bytes")
        if maximum is not None and self.managed_bytes() > maximum:
            shutil.rmtree(folder)
            raise ValueError("Downloaded model exceeded this host's cache storage budget")
        if shutil.disk_usage(folder.parent).free < self.config.get("min_free_bytes", 0):
            shutil.rmtree(folder)
            raise ValueError("Downloaded model exceeded this host's free-space reserve")

    def add(self, key, provider, model, include, mirror=None, token=None, directory=None):
        previous = read_json(self.receipt(key), None)
        if previous:
            if directory is not None and self.folder(key, directory) != self.folder(key):
                raise ValueError("Remove the current copy before changing its directory")
            if previous.get("include", []) != include:
                raise ValueError("Remove the current copy before changing its file selection")
            if not previous.get("pending"):
                return
        folder = self.folder(key, directory)
        folder.mkdir(parents=True, exist_ok=True)
        if mirror:
            if provider != "huggingface" or not token:
                raise ValueError("Mirroring requires a paired Hugging Face client")
            address = mirror["url"].rstrip("/") + "/api/mirror"
            base = {"source": mirror["source"], "key": key}
            manifest = request(address + "?" + urlencode(base), token=token)
            if not isinstance(manifest, dict) or not isinstance(manifest.get("files"), list):
                raise ValueError("Invalid mirror manifest")
            for item in manifest["files"]:
                if not isinstance(item, dict) or not isinstance(item.get("path"), str):
                    raise ValueError("Invalid mirror manifest")
                relative = Path(item["path"])
                if (relative.is_absolute() or ".." in relative.parts or not relative.parts
                        or type(item["size"]) is not int or item["size"] < 0
                        or not isinstance(item["sha256"], str) or len(item["sha256"]) != 64):
                    raise ValueError("Invalid mirror manifest")
            self.ensure_capacity(folder, sum(item["size"] for item in manifest["files"]))
            temporary = folder / "weights.partial"
            if temporary.exists():
                shutil.rmtree(temporary)
            temporary.mkdir()
            for item in manifest["files"]:
                relative = Path(item["path"])
                target = temporary / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                checksum = hashlib.sha256()
                fetched = 0
                link = address + "?" + urlencode({**base, "path": str(relative)})
                with build_opener(NoRedirect()).open(Request(link, headers={"Authorization": f"Bearer {token}"}), timeout=60) as stream:
                    with target.open("wb") as file:
                        while chunk := stream.read(1024 * 1024):
                            file.write(chunk)
                            checksum.update(chunk)
                            fetched += len(chunk)
                if fetched != item["size"] or checksum.hexdigest() != item["sha256"]:
                    raise ValueError("Mirror artifact failed integrity verification")
            path = folder / "weights"
            if path.exists():
                shutil.rmtree(path)
            temporary.rename(path)
            location = str(path)
        elif provider == "huggingface":
            if "max_cache_bytes" in self.config or "min_free_bytes" in self.config:
                self.ensure_capacity(folder, download_size(provider, model, include))
            # hf manages resumable downloads and publishes files inside this managed directory.
            env = os.environ.copy()
            if self.config.get("hf_endpoint"):
                env.update(HF_ENDPOINT=self.config["hf_endpoint"], HF_HUB_DISABLE_XET="1")
            path = folder / "weights"
            command = ["hf", "download", "--local-dir", str(path), model]
            for pattern in include:
                command.extend(["--include", pattern])
            subprocess.run(command, check=True, env=env,
                           stdout=subprocess.DEVNULL, timeout=21600)
            location = str(path)
        else:
            estimated_bytes = None
            if "max_cache_bytes" in self.config or "min_free_bytes" in self.config:
                estimated_bytes = download_size(provider, model, include)
                self.ensure_capacity(folder, estimated_bytes)
            env = self.ollama_env()
            write_json(folder / "model.json", {"key": key, "location": model, "last_used": time.time(),
                                           "include": include, "pending": True})
            subprocess.run(["ollama", "pull", model], env=env, check=True,
                           stdout=subprocess.DEVNULL, timeout=21600)
            location = model
        if provider == "huggingface":
            self.ensure_within_budget(folder)
        receipt = {"key": key, "location": location, "last_used": time.time(), "include": include}
        if provider == "ollama" and estimated_bytes is not None:
            receipt["estimated_bytes"] = estimated_bytes
        write_json(folder / "model.json", receipt)

    def detach(self, key):
        folder = self.folder(key)
        if folder.exists():
            folder.rename(folder.parent / (".removed-" + secrets.token_hex(12)))

    def remove(self, key, provider, model):
        if provider == "ollama" and self.receipt(key).exists():
            if self.ollama_active(model):
                raise ValueError("Model is loaded in Ollama")
            try:
                address = self.ollama_env()["OLLAMA_HOST"].rstrip("/") + "/api/delete"
                request(address, payload={"model": model}, method="DELETE")
            except HTTPError as error:
                if error.code != 404:
                    raise
        self.detach(key)

    def clean_removed(self):
        for work in self.works:
            for directory in work.glob(".removed-*"):
                try:
                    shutil.rmtree(directory)
                except FileNotFoundError:
                    continue
                except OSError as exc:
                    logging.warning("Could not clean detached cache directory: %s", exc)

    def touch(self, key):
        path = self.receipt(key)
        receipt = read_json(path, None)
        if receipt is None or receipt.get("pending"):
            raise ValueError("Model is not staged")
        receipt["last_used"] = time.time()
        write_json(path, receipt)
        return receipt["location"]

    def operation(self, job, url=None, token=None):
        provider, model = job["key"].split(":", 1)
        key = model_key(provider, model)
        action = job["action"]
        with lock(self.work / (digest(key) + ".lock"), fcntl.LOCK_EX | fcntl.LOCK_NB):
            if action == "touch":
                self.touch(key)
            elif action == "add":
                mirror = {"url": url, "source": job["mirror_from"]} if job.get("mirror_from") else None
                self.add(key, provider, model, job.get("include", []), mirror, token, job.get("directory"))
            elif action == "remove":
                self.remove(key, provider, model)
            else:
                raise ValueError("Unknown operation")

    def reap(self):
        self.clean_removed()
        ttl = self.config.get("idle_seconds", 0)
        if not ttl:
            return
        for key in self.inventory():
            provider, model = key.split(":", 1)
            try:
                with lock(self.work / (digest(key) + ".lock"), fcntl.LOCK_EX | fcntl.LOCK_NB):
                    row = read_json(self.receipt(key), None)
                    if row is None or time.time() - row["last_used"] < ttl:
                        continue
                    if provider == "ollama" and self.ollama_active(model):
                        if not row.get("pending"):
                            self.touch(key)
                    else:
                        self.remove(key, provider, model)
            except BlockingIOError:
                continue
            except (ValueError, OSError, URLError) as exc:
                logging.warning("Retention check failed for %s: %s", key, exc)

    def use(self, provider, model, command):
        key = model_key(provider, model)
        # Exclusive lease avoids concurrent timestamp writes and protects all files through exit.
        with lock(self.work / (digest(key) + ".lock")):
            location = self.touch(key)
            try:
                return subprocess.call(command, env={**os.environ, "MODEL_CACHE_LOCATION": location})
            finally:
                self.touch(key)


def retention_worker(root, policy_path, interval, stop):
    while not stop.is_set():
        try:
            config = read_json(policy_path, None)
            if config is not None:
                Cache(root, config).reap()
        except (OSError, ValueError, URLError) as exc:
            logging.warning("Retention pass failed: %s", exc)
        stop.wait(interval)


def select_route(routes, identity=None):
    for url in routes:
        try:
            health = request(url.rstrip("/") + "/health", timeout=5, direct=True)
            if health.get("ok") and (identity is None or health.get("identity") == identity):
                return url.rstrip("/")
        except (OSError, ValueError, URLError) as exc:
            logging.warning("Controller route %s unavailable: %s", url, exc)
            continue
    raise ValueError("No reachable controller route with the requested identity")


def report_progress(address, token, job, folder, stop):
    while not stop.is_set():
        amount = 0
        try:
            for path in folder.rglob("*"):
                if path.is_file() and not path.is_symlink():
                    amount += path.stat().st_size
            request(address, token=token, payload={"id": job["id"], "bytes": amount}, timeout=5, direct=True)
        except (OSError, ValueError, URLError) as exc:
            logging.warning("Progress update failed: %s", exc)
        stop.wait(3)


def run_agent(url, token, root, state, interval, once=False, routes=None, identity=None):
    routes = routes or [url]
    bootstrap_routes = routes
    bootstrap_identity = identity
    policy_path = state.with_suffix(".policy.json")
    policy = read_json(policy_path, None)
    cache = Cache(root, policy) if policy is not None else None
    error = ""
    stop = threading.Event()
    with lock(state.with_suffix(".lock"), fcntl.LOCK_EX | fcntl.LOCK_NB):
        worker = threading.Thread(target=retention_worker, args=(root, policy_path, interval, stop),
                                  daemon=True)
        if not once:
            worker.start()
        try:
            while True:
                try:
                    selected = select_route(routes, identity) if routes != [url] or identity else url.rstrip("/")
                    address = selected + "/api/client"
                    outbox = read_json(state, {})
                    reply = request(address, token=token, direct=True, payload={
                        "models": cache.inventory() if cache else {}, "results": outbox, "error": error,
                        "route": selected, "storage": cache.storage_status() if cache else {},
                    })
                    write_json(state, {})
                    cache = Cache(root, reply["config"])
                    routes = reply["config"].get("routes", bootstrap_routes)
                    identity = reply["config"].get("controller_identity", bootstrap_identity)
                    write_json(policy_path, reply["config"])
                    error = ""
                    for job in reply["jobs"]:
                        progress_stop = threading.Event()
                        progress_worker = None
                        if job["action"] == "add":
                            folder = cache.folder(job["key"], job.get("directory"))
                            progress_worker = threading.Thread(target=report_progress,
                                args=(selected + "/api/progress", token, job, folder, progress_stop), daemon=True)
                            progress_worker.start()
                        try:
                            cache.operation(job, selected, token)
                            result = {"ok": True}
                        except (ValueError, OSError, subprocess.SubprocessError, URLError) as exc:
                            result = {"ok": False, "detail": str(exc)}
                        finally:
                            progress_stop.set()
                            if progress_worker:
                                progress_worker.join(timeout=6)
                        outbox = read_json(state, {})
                        outbox[job["id"]] = result
                        write_json(state, outbox)
                    if once:
                        cache.reap()
                        request(address, token=token, direct=True, payload={"models": cache.inventory(),
                                "results": read_json(state, {}), "error": "", "route": selected,
                                "storage": cache.storage_status()})
                        write_json(state, {})
                        return
                except (OSError, ValueError, URLError) as exc:
                    if once:
                        raise
                    error = str(exc)
                    logging.warning("Agent check-in failed: %s", exc)
                stop.wait(interval)
        finally:
            stop.set()
            if worker.is_alive():
                worker.join()
