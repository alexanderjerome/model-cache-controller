from html.parser import HTMLParser
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from .core import model_key, request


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
