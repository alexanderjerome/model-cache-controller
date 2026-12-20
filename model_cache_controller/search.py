from concurrent.futures import ThreadPoolExecutor
from html.parser import HTMLParser
import json
from pathlib import Path
import re
from urllib.parse import quote, urlencode, urlparse
from urllib.request import Request, urlopen


def fetch(url, limit=2_000_000):
    with urlopen(Request(url, headers={"User-Agent": "model-cache-controller/0.2"}), timeout=7) as response:
        return response.read(limit + 1)


def value(row, path):
    for part in (path or "").split("."):
        if not isinstance(row, dict):
            return None
        row = row.get(part)
    return row


def count(number):
    return number if type(number) is int and number >= 0 else None


def description(text):
    return " ".join(text.split())[:700] if isinstance(text, str) else None


def repo_paragraph(text):
    text = re.sub(r"^---\s*\n.*?\n---\s*\n", "", text, count=1, flags=re.S)
    for paragraph in text.split("\n\n"):
        paragraph = paragraph.strip()
        if (len(paragraph) >= 60 and not paragraph.startswith(("#", "<", "!", "[", "```"))
                and re.match(r"[A-Za-z].*[.!?]", paragraph, re.S)):
            return description(paragraph)
    return None


class OllamaCatalog(HTMLParser):
    def __init__(self):
        super().__init__()
        self.models = {}
        self.card = None
        self.in_description = False

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "a" and re.fullmatch(r"/library/[\w.-]+", attrs.get("href", "")):
            href = attrs["href"]
            self.card = self.models.setdefault(href, {"name": href.rsplit("/", 1)[1],
                                                      "path": href, "description": ""})
        if not self.card:
            return
        if tag == "p":
            self.in_description = True
        matches = re.fullmatch(r"([\d,]+) downloads", attrs.get("title", ""))
        if matches:
            self.card["downloads"] = int(matches[1].replace(",", ""))

    def handle_endtag(self, tag):
        if tag == "a":
            self.card = None
        elif tag == "p":
            self.in_description = False

    def handle_data(self, data):
        if self.card and self.in_description:
            self.card["description"] += data


DEFAULTS = {
    "huggingface": {
        "format": "json", "endpoint": "https://huggingface.co/api/models",
        "query_key": "search", "params": {"limit": 12, "sort": "downloads", "direction": -1,
                                        "full": "true", "cardData": "true"},
        "fields": {"model": "id", "description": "cardData.description", "downloads": "downloads",
                   "likes": "likes", "task": "pipeline_tag", "tags": "tags"},
        "official_prefix": "https://huggingface.co/", "enrich": "huggingface",
        "stage_provider": "huggingface",
    },
    "ollama": {
        "format": "ollama_html", "endpoint": "https://ollama.com/search", "query_key": "q",
        "fields": {"model": "name", "description": "description", "downloads": "downloads"},
        "official_prefix": "https://ollama.com/library/", "enrich": "ollama",
        "stage_provider": "ollama",
    },
}


def validate_engines(engines):
    if not isinstance(engines, dict) or not 1 <= len(engines) <= 12:
        raise ValueError("Configure 1 to 12 search engines")
    for name, engine in engines.items():
        if (not re.fullmatch(r"[a-z][a-z0-9_-]{0,62}", name) or not isinstance(engine, dict)
                or engine.get("format") not in ("json", "ollama_html")
                or not isinstance(engine.get("fields"), dict) or not engine["fields"].get("model")
                or not all(isinstance(field, str) for field in engine["fields"].values())
                or not isinstance(engine.get("query_key"), str)
                or not isinstance(engine.get("params", {}), dict)
                or engine.get("enrich") not in (None, "huggingface", "ollama")
                or engine.get("stage_provider") not in (None, "huggingface", "ollama")):
            raise ValueError(f"Invalid search engine {name}")
        for key in ("endpoint", "official_prefix"):
            endpoint = engine.get(key)
            if endpoint is None and key != "endpoint":
                continue
            if not isinstance(endpoint, str) or not endpoint.startswith("https://") or not urlparse(endpoint).hostname:
                raise ValueError(f"{name} requires HTTPS {key}")
    return engines


def load_engines(path: Path | None):
    return validate_engines(json.loads(path.read_text()) if path else DEFAULTS)


def available_url(url):
    return url if isinstance(url, str) and url.startswith("https://") else None


def enrich_one(row, kind):
    name = row["model"]
    if not re.fullmatch(r"[\w.-]+(?:/[\w.-]+)?", name):
        return row
    if kind == "huggingface":
        base = f"https://huggingface.co/api/models/{quote(name, safe='/')}"
        try:
            resp = json.loads(fetch(base + "?blobs=true"))
            files = resp.get("siblings", [])
            weights = [{"name": file["rfilename"], "size_bytes": file["size"]} for file in files
                       if file.get("rfilename", "").endswith((".safetensors", ".gguf", ".bin"))
                       and count(file.get("size")) is not None]
            row["artifacts"] = weights[:30]
            if len(weights) == 1:
                row["size_bytes"], row["size_basis"] = weights[0]["size_bytes"], "single listed weight file"
            elif any(file.get("rfilename") == "model.safetensors.index.json" for file in files):
                shards = [file for file in weights if re.fullmatch(r"model-\d+-of-\d+\.safetensors", file["name"])]
                if shards:
                    row["size_bytes"] = sum(file["size_bytes"] for file in shards)
                    row["size_basis"] = "standard safetensors shards"
        except (OSError, ValueError, TypeError):
            pass
        if not row["description"]:
            try:
                text = fetch(f"https://huggingface.co/{quote(name, safe='/')}/resolve/main/README.md", 12000)
                row["description"] = repo_paragraph(text.decode("utf-8", "replace"))
            except (OSError, ValueError):
                pass
    if kind == "ollama":
        try:
            manifest = json.loads(fetch(f"https://registry.ollama.ai/v2/library/{quote(name, safe='')}/manifests/latest"))
            layers = manifest["layers"]
            if layers and all(count(layer.get("size")) is not None for layer in layers):
                row["size_bytes"] = sum(layer["size"] for layer in layers)
                row["size_basis"] = "Ollama latest manifest layers"
        except (OSError, ValueError, KeyError, TypeError):
            pass
    return row


def search(provider, query, engines=None, limit=8, task=None, max_bytes=None):
    engines = engines or DEFAULTS
    if not isinstance(query, str) or not query.strip() or len(query) > 100:
        raise ValueError("Enter a search term of 1 to 100 characters")
    if provider not in engines or type(limit) is not int or not 1 <= limit <= 20:
        raise ValueError("Choose a configured search engine and a limit from 1 to 20")
    if max_bytes is not None and (type(max_bytes) is not int or max_bytes < 1):
        raise ValueError("max_bytes must be a positive integer")
    engine = engines[provider]
    params = {**engine.get("params", {}), engine["query_key"]: query}
    if engine.get("enrich") == "huggingface" and task:
        params["pipeline_tag"] = task
    raw = fetch(engine["endpoint"] + ("&" if "?" in engine["endpoint"] else "?") + urlencode(params, doseq=True))
    if engine["format"] == "ollama_html":
        parser = OllamaCatalog()
        parser.feed(raw.decode("utf-8", "replace"))
        records = list(parser.models.values())
    else:
        data = json.loads(raw)
        records = value(data, engine["items"]) if engine.get("items") else data
    if not isinstance(records, list):
        raise ValueError("Registry response does not match engine items mapping")
    fields = engine["fields"]
    rows = []
    for record in records[:limit]:
        get = lambda field: value(record, fields.get(field))
        name = get("model")
        if not isinstance(name, str) or not name:
            continue
        official = get("url") or (engine.get("official_prefix", "") + quote(name, safe="/"))
        rows.append({"provider": provider, "model": name[:200], "stage_provider": engine.get("stage_provider"),
                     "official_url": available_url(official), "description": description(get("description")),
                     "downloads": count(get("downloads")), "likes": count(get("likes")),
                     "size_bytes": count(get("size_bytes")), "size_basis": description(get("size_basis")),
                     "task": description(get("task")), "artifacts": []})
    if engine.get("enrich") and rows:
        with ThreadPoolExecutor(max_workers=6) as pool:
            rows = list(pool.map(lambda row: enrich_one(row, engine["enrich"]), rows))
    if max_bytes is not None:
        rows = [row for row in rows if row["size_bytes"] is not None and row["size_bytes"] <= max_bytes]
    return rows
