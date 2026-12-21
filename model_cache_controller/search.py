from html.parser import HTMLParser
from fnmatch import fnmatch
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from .core import model_key, request


def details(provider, model):
    key = model_key(provider, model)
    model = key.split(":", 1)[1]
    if provider == "huggingface":
        row = request("https://huggingface.co/api/models/" + model + "?blobs=true")
        files = row.get("siblings", [])
        weights = [file for file in files if file.get("rfilename", "").endswith(
            (".gguf", ".safetensors", ".bin", ".msgpack"))]
        if not weights:
            weights = files
        size = sum(file.get("size") or (file.get("lfs") or {}).get("size", 0) for file in weights)
        return {"bytes": size or row.get("usedStorage"), "parameters":
                (row.get("safetensors") or {}).get("total"), "variant": "Selected weight files may differ"}
    name, _, tag = model.partition(":")
    if "/" in name:
        raise ValueError("Only library Ollama models support estimates")
    manifest = request(f"https://registry.ollama.ai/v2/library/{name}/manifests/{tag}")
    size = sum(layer.get("size", 0) for layer in manifest.get("layers", []))
    return {"bytes": size or None, "parameters": None, "variant": tag}


def download_size(provider, model, include):
    if provider != "huggingface" or not include:
        return details(provider, model)["bytes"]
    row = request("https://huggingface.co/api/models/" + model + "?blobs=true")
    selected = [file for file in row.get("siblings", []) if any(
        fnmatch(file.get("rfilename", ""), pattern) for pattern in include)]
    if not selected:
        raise ValueError("No Hugging Face files match the selected patterns")
    sizes = [file.get("size") or (file.get("lfs") or {}).get("size") for file in selected]
    if any(type(size) is not int or size < 0 for size in sizes):
        return None
    return sum(sizes)


class OllamaCatalog(HTMLParser):
    def __init__(self):
        super().__init__()
        self.models = {}

    def handle_starttag(self, tag, attrs):
        href = dict(attrs).get("href") or ""
        parts = href.strip("/").split("/")
        if tag != "a" or not href.startswith("/") or len(parts) != 2:
            return
        if parts[0] not in ("library", "models") or len(self.models) >= 30:
            return
        name = parts[1]
        try:
            model_key("ollama", name)
        except ValueError:
            return
        self.models[name] = {"provider": "ollama", "model": name, "url": f"https://ollama.com{href}"}


def search(provider, query):
    if not query.strip() or len(query) > 100:
        raise ValueError("Enter a search term of 1 to 100 characters")
    if provider == "huggingface":
        params = urlencode({"search": query, "limit": 30, "sort": "downloads", "direction": -1})
        return [{"provider": provider, "model": row["id"],
                 "url": "https://huggingface.co/" + row["id"]}
                for row in request("https://huggingface.co/api/models?" + params)]
    if provider == "ollama":
        # Ollama exposes a public search page, so parse only links to library cards.
        req = Request("https://ollama.com/search?" + urlencode({"q": query}),
                      headers={"User-Agent": "model-cache-controller/0.1"})
        with urlopen(req, timeout=15) as response:
            parser = OllamaCatalog()
            parser.feed(response.read(2_000_000).decode("utf-8"))
        return list(parser.models.values())
    raise ValueError("Unknown search provider")
