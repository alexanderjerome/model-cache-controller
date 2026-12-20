"""Stateless Streamable HTTP tools backed by the controller's existing authorization."""
import json
from urllib.parse import urlsplit

SEARCH = {
    "type": "object", "required": ["q"],
    "properties": {
        "q": {"type": "string", "description": "Model family or task keyword"},
        "provider": {"type": "string", "description": "Configured search engine, or all"},
        "limit": {"type": "integer", "minimum": 1, "maximum": 20},
        "task": {"type": "string", "description": "Hugging Face pipeline tag, such as text-generation"},
        "max_bytes": {"type": "integer", "minimum": 1,
                      "description": "Return only results with a known artifact size within this limit"},
    },
}
ACTION = {
    "type": "object", "required": ["host", "provider", "model"],
    "properties": {
        "host": {"type": "string"},
        "provider": {"type": "string", "enum": ["huggingface", "ollama"]},
        "model": {"type": "string"},
        "action": {"type": "string", "enum": ["add", "remove", "touch"], "default": "add"},
        "include": {"type": "array", "items": {"type": "string"},
                    "description": "Hugging Face file globs, e.g. *Q4_K_M.gguf"},
    },
}
TOOLS = [
    {"name": "search_models", "description": "Search model registries. Unknown metrics are null. "
     "Download counts are native counters and may cover different periods.", "inputSchema": SEARCH},
    {"name": "list_cache", "description": "List hosts, reported inventory, and visible operations.",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "request_model_action", "description": "Stage, remove, or touch a model on a host. "
     "Member requests wait for administrator approval.", "inputSchema": ACTION},
]


def handle_mcp(controller, body, headers):
    origin = headers.get("Origin")
    if origin and urlsplit(origin).netloc != headers.get("Host"):
        return 403, {"error": "Origin is not permitted"}
    with controller.lock:
        role, _ = controller.authorize(headers)
    if role not in ("admin", "member"):
        return 401 if role is None else 403, {"error": "Operator bearer token required"}
    identifier = body.get("id")

    def response(result=None, error=None):
        envelope = {"jsonrpc": "2.0", "id": identifier}
        if error:
            envelope["error"] = {"code": error[0], "message": error[1]}
        else:
            envelope["result"] = result
        return 200, envelope

    method = body.get("method")
    params = body.get("params", {})
    if body.get("jsonrpc") != "2.0" or not isinstance(params, dict):
        return response(error=(-32600, "Invalid request"))
    if identifier is None:
        return 202, None
    if method == "initialize":
        version = params.get("protocolVersion")
        return response({"protocolVersion": version if version in
                         ("2025-03-26", "2025-06-18", "2025-11-25") else "2025-11-25",
                         "capabilities": {"tools": {}},
                         "serverInfo": {"name": "model-cache-controller", "version": "0.2.0"}})
    if method == "ping":
        return response({})
    if method == "tools/list":
        return response({"tools": TOOLS})
    if method != "tools/call":
        return response(error=(-32601, "Method not found"))
    name = params.get("name")
    args = params.get("arguments", {})
    if not isinstance(args, dict):
        return response(error=(-32602, "Expected an arguments object"))
    try:
        if name == "search_models":
            # Reuse the REST path so authorization is rechecked after token revocation.
            status, data = controller.handle("GET", "/api/search", {k: [v] for k, v in args.items()}, {}, headers)
        elif name == "list_cache":
            status, data = controller.handle("GET", "/api/state", {}, {}, headers)
            data = {key: value for key, value in data.items() if key in ("config", "status", "jobs", "requests")}
        elif name == "request_model_action":
            status, data = controller.handle("POST", "/api/jobs", {}, {"action": "add", **args}, headers)
        else:
            return response(error=(-32602, "Unknown tool"))
        if status >= 400:
            raise ValueError(data.get("error", "Request rejected"))
        if isinstance(data, list):
            data = {"results": data}
        return response({"content": [{"type": "text", "text": json.dumps(data)}],
                         "structuredContent": data})
    except (ValueError, TypeError, OSError) as exc:
        return response({"isError": True, "content": [{"type": "text", "text": str(exc)}]})
