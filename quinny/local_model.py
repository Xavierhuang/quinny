"""Local llama.cpp transport with exact preflight token accounting."""
from __future__ import annotations

import json
import urllib.request


class _LocalOnly(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class LocalModel:
    def __init__(self, port: int, *, seed: int = 20261221, name: str | None = None):
        if not 0 < port < 65536:
            raise ValueError("Invalid port")
        self.url = f"http://127.0.0.1:{port}/"
        self.seed = seed
        self.http = urllib.request.build_opener(urllib.request.ProxyHandler({}), _LocalOnly())
        with self.http.open(self.url + "v1/models", timeout=10) as r:
            try:
                models = [m["id"] for m in json.load(r)["data"]]
            except (TypeError, KeyError) as exc:
                raise ValueError("Invalid model list from llama.cpp") from exc
        if len(models) != 1 or (name and name != models[0]):
            raise ValueError(f"Unexpected models on port {port}: {models}")
        self.name = models[0]

    def _post(self, endpoint, **body):
        req = urllib.request.Request(self.url + endpoint, data=json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json"})
        with self.http.open(req, timeout=600) as response:
            result = json.load(response)
        if not isinstance(result, dict):
            raise ValueError(f"Unexpected llama.cpp response to {endpoint}")
        return result

    def encode(self, prompt: str) -> list[int]:
        text = self._post("apply-template", messages=[{"role": "user", "content": prompt}],
                          chat_template_kwargs={"enable_thinking": False}).get("prompt")
        if not isinstance(text, str) or not text:
            raise ValueError("Empty or invalid rendered prompt")
        ids = self._post("tokenize", content=text, add_special=True, parse_special=True).get("tokens")
        if not isinstance(ids, list) or not ids or not all(type(t) is int for t in ids):
            raise ValueError("Invalid token IDs from llama.cpp")
        return ids

    def complete(self, ids: list[int], limit: int) -> tuple[str, int]:
        data = self._post("completion", prompt=ids, temperature=0.0, seed=self.seed,
                          n_predict=limit, cache_prompt=False, stream=False)
        if data.get("tokens_evaluated") != len(ids) or data.get("truncated"):
            raise ValueError("The server did not evaluate the complete prompt")
        used = data.get("tokens_predicted")
        if type(used) is not int or not 0 <= used <= limit or not isinstance(data.get("content"), str):
            raise ValueError("Invalid completion or usage from llama.cpp")
        return data["content"], used
