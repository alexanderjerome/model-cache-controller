from functools import partial
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from model_cache_controller.controller import Controller, Handler
from model_cache_controller.core import request
from model_cache_controller.search import search, validate_engines


class PermissionsTest(unittest.TestCase):
    def test_mcp_member_request_and_administrator_decisions(self):
        with tempfile.TemporaryDirectory() as root:
            config = {"hosts": {"gpu": {"directory": root}}}
            controller = Controller(Path(root) / "state.json", config, "admin", "X-Authentik-Username", "admins")
            member = {"X-Authentik-Username": "learner", "X-Authentik-Groups": "users"}
            admin = {"X-Authentik-Username": "operator", "X-Authentik-Groups": "users|admins"}
            status, minted = controller.handle("POST", "/api/agent-tokens", {}, {"name": "agent"}, member)
            self.assertEqual(status, 200)
            server = ThreadingHTTPServer(("127.0.0.1", 0), partial(Handler, controller))
            threading.Thread(target=server.serve_forever, daemon=True).start()
            def mcp(method, params):
                return request(f"http://127.0.0.1:{server.server_port}/mcp",token=minted["token"],
                               payload={"jsonrpc":"2.0","id":1,"method":method,"params":params})["result"]
            try:
                self.assertEqual(len(mcp("tools/list", {})["tools"]), 3)
                first = mcp("tools/call", {"name": "request_model_action", "arguments": {
                    "host": "gpu", "provider": "huggingface", "model": "author/model"}})["structuredContent"]
                self.assertEqual(first["state"], "pending")
                self.assertEqual(controller.state["jobs"], {})
                decision = {"id": first["id"], "decision": "approve"}
                self.assertEqual(controller.handle("POST", "/api/decisions", {}, decision, member)[0], 403)
                self.assertEqual(controller.handle("POST", "/api/decisions", {}, decision, admin)[1]["state"], "approved")
                self.assertEqual(controller.state["jobs"][first["id"]]["state"], "queued")
                second = controller.handle("POST", "/api/jobs", {}, {"host":"gpu","provider":"ollama",
                                           "model":"qwen3","action":"remove"}, member)[1]
                self.assertEqual(controller.handle("POST", "/api/decisions", {},
                                 {"id":second["id"], "decision":"deny"}, admin)[1]["state"], "denied")
                self.assertNotIn(second["id"], controller.state["jobs"])
                self.assertEqual(controller.handle("GET", "/api/state", {}, {},
                                 {"X-Authentik-Username":"other"})[1]["requests"], {})
            finally:
                server.shutdown()
                server.server_close()

    def test_json_provider_mapping_and_unavailable_metrics(self):
        engines = validate_engines({"demo": {"format":"json","endpoint":"https://registry.example/models",
                     "query_key":"term","items":"payload.entries","fields":{"model":"name","downloads":"stats.pulls",
                         "description":"card.text","size_bytes":"bytes"},"official_prefix":"https://registry.example/"}})
        with patch("model_cache_controller.search.fetch", return_value=json.dumps({"payload":{"entries":[
            {"name":"example","stats":{"pulls":20},"card":{"text":"A model"},"bytes":1400}]}}).encode()) as fetch:
            row = search("demo", "query", engines, max_bytes=2000)[0]
        self.assertIn("term=query", fetch.call_args.args[0])
        self.assertEqual((row["downloads"],row["likes"],row["size_bytes"]), (20,None,1400))
        self.assertEqual(row["official_url"],"https://registry.example/example")
