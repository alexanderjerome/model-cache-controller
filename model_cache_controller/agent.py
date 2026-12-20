from contextlib import contextmanager
import fcntl
import logging
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import threading
import time
from urllib.error import HTTPError, URLError

from .core import digest, inventory_record, model_key, read_json, request, write_json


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
        self.work = self.root / ".model-cache-controller"
        if self.work.is_symlink():
            raise ValueError("Managed cache directory must not be a symlink")
        self.config = config

    def folder(self, key):
        return self.work / digest(key)

    def receipt(self, key):
        return self.folder(key) / "model.json"

    def inventory(self):
        models = {}
        for path in self.work.glob("*/model.json"):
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

    def add(self, key, provider, model, include):
        previous = read_json(self.receipt(key), None)
        if previous:
            if previous.get("include", []) != include:
                raise ValueError("Remove the current copy before changing its file selection")
            if not previous.get("pending"):
                return
        folder = self.folder(key)
        folder.mkdir(parents=True, exist_ok=True)
        if provider == "huggingface":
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
            env = self.ollama_env()
            write_json(self.receipt(key), {"key": key, "location": model, "last_used": time.time(),
                                           "include": include, "pending": True})
            subprocess.run(["ollama", "pull", model], env=env, check=True,
                           stdout=subprocess.DEVNULL, timeout=21600)
            location = model
        write_json(self.receipt(key), {"key": key, "location": location, "last_used": time.time(), "include": include})

    def detach(self, key):
        folder = self.folder(key)
        if folder.exists():
            folder.rename(self.work / (".removed-" + secrets.token_hex(12)))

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
        for directory in self.work.glob(".removed-*"):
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

    def operation(self, job):
        provider, model = job["key"].split(":", 1)
        key = model_key(provider, model)
        action = job["action"]
        with lock(self.work / (digest(key) + ".lock"), fcntl.LOCK_EX | fcntl.LOCK_NB):
            if action == "touch":
                self.touch(key)
            elif action == "add":
                self.add(key, provider, model, job.get("include", []))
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


def run_agent(url, token, root, state, interval, once=False):
    address = url.rstrip("/") + "/api/client"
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
                    outbox = read_json(state, {})
                    reply = request(address, token=token, payload={
                        "models": cache.inventory() if cache else {}, "results": outbox, "error": error,
                    })
                    write_json(state, {})
                    cache = Cache(root, reply["config"])
                    write_json(policy_path, reply["config"])
                    error = ""
                    for job in reply["jobs"]:
                        try:
                            cache.operation(job)
                            result = {"ok": True}
                        except (ValueError, OSError, subprocess.SubprocessError, URLError) as exc:
                            result = {"ok": False, "detail": str(exc)}
                        outbox = read_json(state, {})
                        outbox[job["id"]] = result
                        write_json(state, outbox)
                    if once:
                        cache.reap()
                        request(address, token=token, payload={"models": cache.inventory(),
                                "results": read_json(state, {}), "error": ""})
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
