from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from functools import partial
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from model_cache_controller.agent import Cache, lock, retention_worker, run_agent, select_route
from model_cache_controller.controller import Controller, Handler
from model_cache_controller.core import digest, model_key, request, write_json
from model_cache_controller.search import OllamaCatalog, details, download_size


class IntegrationTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.cfg = {"hosts": {"alpha": {"directory": str(self.root / "cache"), "idle_seconds": 5},
                              "beta": {"directory": str(self.root / "beta")}}}
        self.controller = Controller(self.root / "server.json", self.cfg, "admin", None)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), partial(Handler, self.controller))
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def call(self, route, body=None, token="admin", method=None):
        return request(self.url + "/api/" + route, token=token, payload=body, method=method)

    def test_pairing_is_one_use_and_host_scoped(self):
        minted = self.call("pairings", {"host": "alpha", "name": "alpha-paired"})
        self.assertNotIn("pairings", self.call("state"))
        credential = self.call("pair", {"code": minted["code"]}, token=None)
        self.assertEqual(credential["host"], "alpha")
        self.assertEqual(self.call("client", {}, credential["token"])["jobs"], [])
        with self.assertRaises(HTTPError) as error:
            self.call("pair", {"code": minted["code"]}, token=None)
        self.assertEqual(error.exception.code, 401)
        with self.assertRaises(HTTPError) as error:
            self.call("state", token=credential["token"])
        self.assertEqual(error.exception.code, 403)
        self.assertEqual(self.call("state")["tokens"]["alpha-paired"], {"host": "alpha"})

    def test_preset_pairing_secret(self):
        secret = "chosen-secret-value-12345"
        minted = self.call("pairings", {"host": "alpha", "name": "preset", "secret": secret})
        self.assertEqual(minted["code"], secret)
        with self.assertRaises(HTTPError):
            self.call("pairings", {"host": "beta", "name": "duplicate", "secret": secret})
        self.assertEqual(self.call("pair", {"code": secret}, token=None)["host"], "alpha")
        with self.assertRaises(HTTPError):
            self.call("pair", {"code": secret}, token=None)

    def test_progress_is_host_scoped_and_finishes(self):
        token = self.call("tokens", {"host": "alpha", "name": "progress-client"})["token"]
        other = self.call("tokens", {"host": "beta", "name": "other-client"})["token"]
        job = self.call("jobs", {"host": "alpha", "provider": "huggingface", "model": "org/model", "action": "add"})
        with self.assertRaises(HTTPError):
            self.call("progress", {"id": job["id"], "bytes": 12}, other)
        self.call("progress", {"id": job["id"], "bytes": 12}, token)
        self.assertEqual(self.call("state")["jobs"][job["id"]]["state"], "running")
        self.assertEqual(self.call("client", {"results": {job["id"]: {"ok": True}}}, token)["jobs"], [])
        self.assertEqual(self.call("state")["jobs"][job["id"]]["state"], "done")

    def test_model_details_use_remote_artifact_sizes(self):
        with patch("model_cache_controller.search.request", return_value={"siblings": [
                {"rfilename": "model.gguf", "size": 100}, {"rfilename": "README.md", "size": 10}]}) as remote:
            self.assertEqual(details("huggingface", "org/model")["bytes"], 100)
            remote.assert_called_once()
        with patch("model_cache_controller.search.request", return_value={"layers": [
                {"size": 200}, {"size": 10}]}) as remote:
            self.assertEqual(details("ollama", "llama3:8b")["bytes"], 210)
            remote.assert_called_once()
        with patch("model_cache_controller.search.request", return_value={"siblings": [
                {"rfilename": "model-Q4.gguf", "size": 100},
                {"rfilename": "model-Q8.gguf", "size": 200}]}) as remote:
            self.assertEqual(download_size("huggingface", "org/model", ["*Q4.gguf"]), 100)
            remote.assert_called_once()

    def test_storage_budget_rejects_oversized_download(self):
        config = {"directory": str(self.root / "cache"), "max_cache_bytes": 8,
                  "min_free_bytes": 0}
        cache = Cache(self.root, config)
        with patch("model_cache_controller.agent.download_size", return_value=9), \
                patch("model_cache_controller.agent.subprocess.run") as download:
            with self.assertRaisesRegex(ValueError, "storage budget"):
                cache.add(model_key("huggingface", "org/model"), "huggingface", "org/model", [])
            download.assert_not_called()
        with patch("model_cache_controller.agent.download_size", return_value=4), \
                patch("model_cache_controller.agent.subprocess.run") as download:
            def write_too_much(args, **kwargs):
                target = Path(args[args.index("--local-dir") + 1])
                target.mkdir(parents=True)
                (target / "weights.gguf").write_bytes(b"0123456789")
            download.side_effect = write_too_much
            with self.assertRaisesRegex(ValueError, "exceeded"):
                cache.add(model_key("huggingface", "org/model"), "huggingface", "org/model", [])
            self.assertNotIn(model_key("huggingface", "org/model"), cache.inventory())
        with patch("model_cache_controller.agent.shutil.disk_usage", return_value=SimpleNamespace(free=5)):
            with self.assertRaisesRegex(ValueError, "free disk space"):
                cache.ensure_capacity(cache.folder(model_key("huggingface", "org/model")), 6)

    def test_storage_budget_config_validation(self):
        for value in (-1, True, "8"):
            invalid = {"hosts": {"alpha": {"directory": str(self.root / "cache"),
                                            "max_cache_bytes": value}}}
            with self.assertRaises(HTTPError):
                self.call("config", invalid, method="PUT")

    def test_storage_report_before_cache_directory_exists(self):
        cache = Cache(self.root, {"directory": str(self.root / "not-created")})
        report = cache.storage_status()
        self.assertEqual(report["managed_bytes"], 0)
        self.assertGreater(report["free_bytes"][str(self.root / "not-created")], 0)

    def test_per_model_directory_and_route_identity(self):
        alternate = str(self.root / "alternate")
        config = {"hosts": {"alpha": {"directory": self.cfg["hosts"]["alpha"]["directory"],
                                      "directories": [self.cfg["hosts"]["alpha"]["directory"], alternate]}}}
        self.call("config", config, method="PUT")
        token = self.call("tokens", {"host": "alpha", "name": "placed"})["token"]
        job = self.call("jobs", {"host": "alpha", "provider": "huggingface", "model": "org/model",
                                 "action": "add", "directory": alternate})
        with self.assertRaises(HTTPError):
            self.call("jobs", {"host": "alpha", "provider": "huggingface", "model": "org/other",
                               "action": "add", "directory": str(self.root / "wrong")})
        def fake_hf(args, **kwargs):
            target = Path(args[args.index("--local-dir") + 1])
            target.mkdir(parents=True)
            (target / "model.gguf").write_bytes(b"data")
        with patch("model_cache_controller.agent.subprocess.run", side_effect=fake_hf):
            run_agent(self.url, token, self.root, self.root / "placed.json", 1, once=True)
        cache = Cache(self.root, config["hosts"]["alpha"])
        self.assertEqual(cache.folder(job["key"]).parent.parent, Path(alternate))
        self.assertIn(job["key"], cache.inventory())
        self.controller.identity = "expected-controller"
        self.assertEqual(select_route(["http://127.0.0.1:1", self.url], "expected-controller"), self.url)
        with self.assertRaises(ValueError):
            select_route([self.url], "wrong-controller")
        config["hosts"]["alpha"].update(routes=["http://127.0.0.1:1", self.url],
                                          controller_identity="expected-controller")
        self.call("config", config, method="PUT")
        run_agent(self.url, token, self.root, self.root / "placed.json", 1, once=True,
                  routes=[self.url], identity="expected-controller")
        self.assertEqual(self.call("state")["status"]["alpha"]["route"], self.url)
        self.assertIn(str(Path(config["hosts"]["alpha"]["directory"]).resolve()),
                      self.call("state")["status"]["alpha"]["storage"]["free_bytes"])
        self.assertEqual(self.call("state")["config"]["hosts"]["alpha"]["routes"], config["hosts"]["alpha"]["routes"])
        config["hosts"]["alpha"]["routes"] = ["https://example.org/path"]
        with self.assertRaises(HTTPError):
            self.call("config", config, method="PUT")

    def test_selected_model_mirrors_with_integrity(self):
        self.controller.artifact_host = "alpha"
        key = model_key("huggingface", "org/model")
        source = Cache(self.root, self.cfg["hosts"]["alpha"])
        weights = source.folder(key) / "weights"
        weights.mkdir(parents=True)
        (weights / "model.gguf").write_bytes(b"GGUF")
        write_json(source.receipt(key), {"key": key, "location": str(weights), "last_used": time.time()})
        credential = self.call("pair", {"code": self.call("pairings", {
            "host": "beta", "name": "beta-mirror"})["code"]}, token=None)["token"]
        with self.assertRaises(HTTPError) as error:
            self.call("mirror?source=alpha&key=huggingface%3Aorg%2Fmodel", token=credential)
        self.assertEqual(error.exception.code, 404)
        queued = self.call("jobs", {"host": "beta", "provider": "huggingface", "model": "org/model",
                                    "action": "add", "mirror_from": "alpha"})
        run_agent(self.url, credential, self.root, self.root / "beta-client.json", 1, once=True)
        destination = Cache(self.root, self.cfg["hosts"]["beta"])
        self.assertEqual((destination.folder(key) / "weights" / "model.gguf").read_bytes(), b"GGUF")
        self.assertEqual(self.call("state")["jobs"][queued["id"]]["state"], "done")

    def test_cli_agent_cache_and_expiry(self):
        token_path = self.root / "admin-token"
        token_path.write_text("admin")

        def cli(*args):
            output = subprocess.check_output([sys.executable, "-m", "model_cache_controller",
                                             "--url", self.url, "--token-file", str(token_path), *args])
            return json.loads(output)

        token = cli("token-create", "alpha", "alpha-key")["token"]
        self.assertEqual(cli("config-export"), self.cfg)
        queued = cli("add", "alpha", "huggingface", "org/model")
        other = self.call("tokens", {"host": "beta", "name": "beta-key"})["token"]
        self.assertEqual(self.call("client", {}, other)["jobs"], [])
        with self.assertRaises(HTTPError) as error:
            self.call("state", token=token)
        self.assertEqual(error.exception.code, 403)
        with self.assertRaises(HTTPError) as error:
            self.call("state", token=None)
        self.assertEqual(error.exception.code, 401)

        def fake_hf(args, **kwargs):
            self.assertEqual(args[-1], "org/model")
            target = Path(args[args.index("--local-dir") + 1])
            target.mkdir()
            (target / "model.gguf").write_bytes(b"GGUF")

        with patch("model_cache_controller.agent.subprocess.run", side_effect=fake_hf):
            run_agent(self.url, token, self.root, self.root / "client.json", 1, once=True)
        state = cli("status")
        self.assertEqual(state["jobs"][queued["id"]]["state"], "done")
        self.assertNotIn("hash", state["tokens"]["alpha-key"])
        cache = Cache(self.root, self.cfg["hosts"]["alpha"])
        key = model_key("huggingface", "org/model")
        record = cache.inventory()[key]
        self.assertTrue((Path(record["location"]) / "model.gguf").exists())
        record["last_used"] = time.time() - 10
        write_json(cache.receipt(key), record)
        with lock(cache.work / (digest(key) + ".lock")):
            cache.reap()
            self.assertIn(key, cache.inventory())
        cache.reap()
        self.assertNotIn(key, cache.inventory())
        cli("token-revoke", "alpha-key")
        with self.assertRaises(HTTPError) as error:
            self.call("client", {}, token)
        self.assertEqual(error.exception.code, 401)

    def test_root_and_http_boundaries(self):
        with self.assertRaises(ValueError):
            Cache(self.root, {"directory": str(self.root.parent / "outside")})
        with self.assertRaises(ValueError):
            model_key("huggingface", "../weights")
        with self.assertRaises(HTTPError):
            self.call("config", {"hosts": {"alpha": {"directory": "/", "idle_seconds": 0}}}, method="PUT")
        self.assertEqual(self.call("state")["config"], self.cfg)

    def test_ollama_catalog_and_active_guard(self):
        parser = OllamaCatalog()
        parser.feed('<a href="/library/qwen3">first</a><a href="/library/qwen3">duplicate</a>'
                    '<a href="//elsewhere/qwen3">external</a>')
        self.assertEqual(list(parser.models), ["qwen3"])
        cache = Cache(self.root, {**self.cfg["hosts"]["alpha"], "ollama_url": "http://127.0.0.1:11434"})
        key = model_key("ollama", "qwen3")
        with patch("model_cache_controller.agent.subprocess.run") as pull:
            cache.operation({"key": key, "action": "add"})
        self.assertEqual(pull.call_args.args[0], ["ollama", "pull", "qwen3:latest"])
        with patch.object(cache, "ollama_active", return_value=True):
            with self.assertRaisesRegex(ValueError, "loaded"):
                cache.operation({"key": key, "action": "remove"})
        with patch.object(cache, "ollama_active", return_value=False), patch("model_cache_controller.agent.request"):
            cache.operation({"key": key, "action": "remove"})
        self.assertNotIn(key, cache.inventory())

    def test_host_replacement_revokes_token_and_queue(self):
        token = self.call("tokens", {"host": "alpha", "name": "old"})["token"]
        job = self.call("jobs", {"host": "alpha", "provider": "ollama",
                                 "model": "qwen3", "action": "add"})
        self.call("client", {}, token)
        self.call("config", {"hosts": {}}, method="PUT")
        self.call("config", self.cfg, method="PUT")
        with self.assertRaises(HTTPError) as error:
            self.call("client", {}, token)
        self.assertEqual(error.exception.code, 401)
        state = self.call("state")
        self.assertNotIn("alpha", state["status"])
        self.assertEqual(state["jobs"][job["id"]]["state"], "cancelled")
        new = Controller(self.controller.path, {"hosts": {}}, "admin", None)
        self.assertEqual(new.state["tokens"], {})

    def test_failed_persistence_and_bad_inventory(self):
        token = self.call("tokens", {"host": "alpha", "name": "client"})["token"]
        job = {"host": "alpha", "provider": "ollama", "model": "qwen3", "action": "add"}
        with patch("model_cache_controller.controller.write_json", side_effect=OSError("disk full")):
            with self.assertRaises(HTTPError) as error:
                self.call("jobs", job)
            self.assertEqual(error.exception.code, 503)
        self.assertEqual(self.call("client", {}, token)["jobs"], [])
        with self.assertRaises(HTTPError):
            self.call("client", {"models": {"ollama:qwen3:latest": None}}, token)
        self.assertEqual(self.call("state")["status"]["alpha"]["models"], {})
        key = "ollama:qwen3:latest"
        self.call("client", {"models": {key: {"key": key, "location": "qwen3:latest",
                        "last_used": 0, "bad": float("nan")}}}, token)
        self.assertNotIn("bad", self.call("state")["status"]["alpha"]["models"][key])

    def test_authenticated_requests_reject_redirect(self):
        class Redirect(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(302)
                self.send_header("Location", self.server.destination)
                self.end_headers()

        with ThreadingHTTPServer(("127.0.0.1", 0), Redirect) as proxy:
            proxy.destination = self.url + "/health"
            threading.Thread(target=proxy.serve_forever, daemon=True).start()
            try:
                with self.assertRaises(HTTPError) as error:
                    request(f"http://127.0.0.1:{proxy.server_port}", token="test-token")
                self.assertEqual(error.exception.code, 302)
            finally:
                proxy.shutdown()

    def test_persisted_retention_and_interrupted_cleanup(self):
        cache = Cache(self.root, self.cfg["hosts"]["alpha"])
        key = "huggingface:org/model"
        write_json(cache.receipt(key), {"key": key, "location": "/example", "last_used": 0})
        cache.operation({"key": key, "action": "remove"})
        self.assertNotIn(key, cache.inventory())
        self.assertTrue(list(cache.work.glob(".removed-*")))
        write_json(cache.receipt(key), {"key": key, "location": "/example", "last_used": 0})
        policy = self.root / "client.policy.json"
        write_json(policy, self.cfg["hosts"]["alpha"])
        write_json(cache.work / "broken/model.json", {"malformed": True})
        stop = threading.Event()
        with patch.object(stop, "wait", side_effect=lambda _: stop.set()):
            retention_worker(self.root, policy, 1, stop)
        self.assertNotIn(key, cache.inventory())
        cache.clean_removed()
        self.assertEqual(list(cache.work.glob(".removed-*")), [])

    def test_ollama_interrupted_pull_remains_managed(self):
        cache = Cache(self.root, {**self.cfg["hosts"]["alpha"], "ollama_url": "http://127.0.0.1:11434"})
        key = "ollama:qwen3:latest"
        with self.assertRaisesRegex(ValueError, "ollama_url"):
            Cache(self.root, self.cfg["hosts"]["alpha"]).operation({"key": key, "action": "add"})
        self.assertNotIn(key, cache.inventory())
        with patch("model_cache_controller.agent.subprocess.run", side_effect=OSError("interrupted")):
            with self.assertRaises(OSError):
                cache.operation({"key": key, "action": "add"})
        self.assertTrue(cache.inventory()[key]["pending"])
        with patch.object(cache, "ollama_active", return_value=False), patch("model_cache_controller.agent.request"):
            cache.operation({"key": key, "action": "remove"})
        self.assertNotIn(key, cache.inventory())

    def test_request_headers(self):
        from urllib.request import urlopen
        with urlopen(self.url) as response:
            self.assertRegex(response.headers["Content-Security-Policy"], re.compile("frame-ancestors 'none'"))
            self.assertIn(b"Find models", response.read())


if __name__ == "__main__":
    unittest.main()
