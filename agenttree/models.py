"""Finds the models that local model servers have loaded."""
import http.client
import json
import re
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor


def get_json(url, timeout=0.8):
    parts = urllib.parse.urlsplit(url)
    connection = http.client.HTTPConnection(parts.hostname, parts.port, timeout=timeout)
    try:
        connection.request("GET", parts.path)
        response = connection.getresponse()
        return json.loads(response.read()) if response.status == 200 else None
    except (OSError, ValueError, http.client.HTTPException):
        return None
    finally:
        connection.close()


def probe_ollama(url):
    data = get_json(url + "/api/ps")
    if not isinstance(data, dict) or "models" not in data:
        return None
    models = []
    for model in data["models"] or []:
        size = model.get("size") or 0
        on_gpu = model.get("size_vram") or 0
        if on_gpu >= size:
            place = "on the GPU"
        elif on_gpu:
            place = f"{round(100 * on_gpu / size)}% on the GPU"
        else:
            place = "on the CPU"
        detail = f"{size / 1e9:.1f} GB {place}" if size else place
        name = model.get("name") or model.get("model") or "model"
        models.append({"name": name, "detail": detail})
    return {"name": "Ollama", "models": models}


def probe_lm_studio(url):
    data = get_json(url + "/api/v0/models")
    if not isinstance(data, dict) or not isinstance(data.get("data"), list):
        return None
    models = [
        {"name": model["id"], "detail": model.get("quantization") or ""}
        for model in data["data"]
        if model.get("state") == "loaded"
    ]
    return {"name": "LM Studio", "models": models}


def probe_llama_cpp_or_vllm(url):
    listing = get_json(url + "/v1/models")
    data = listing.get("data") if isinstance(listing, dict) else None
    if not isinstance(data, list) or not data or not isinstance(data[0], dict):
        return None
    owner = data[0].get("owned_by")
    if owner not in ("llamacpp", "vllm"):
        return None  # some other program with an OpenAI-style API

    models = []
    for model in data:
        file_name = re.split(r"[\\/]", model.get("id", "model"))[-1]
        models.append({"name": file_name, "detail": ""})
    if owner == "vllm":
        return {"name": "vLLM", "models": models}

    busy = 0
    slots = get_json(url + "/slots")
    if isinstance(slots, list):
        busy = sum(bool(slot.get("is_processing")) for slot in slots)
        models[0]["detail"] = f"{busy} of {len(slots)} slots in use"
    return {"name": "llama.cpp", "models": models, "busy": busy}


def probe_openai(url):
    return probe_lm_studio(url) or probe_llama_cpp_or_vllm(url)


def probe_any(url):
    return probe_ollama(url) or probe_openai(url)


DEFAULT_SERVERS = {
    "http://127.0.0.1:11434": probe_ollama,
    "http://127.0.0.1:1234": probe_openai,
    "http://127.0.0.1:8080": probe_openai,
    "http://127.0.0.1:8000": probe_openai,
}


class Probe:
    """Checks a set of model servers and keeps the latest answers in `found`."""

    def __init__(self, servers=None, extra=()):
        self.servers = dict(servers or DEFAULT_SERVERS)
        for url in extra:
            self.servers.setdefault(url, probe_any)
        self.found = {}
        self.pool = ThreadPoolExecutor(max_workers=len(self.servers))

    def refresh(self):
        futures = {url: self.pool.submit(probe, url) for url, probe in self.servers.items()}
        results = {url: future.result() for url, future in futures.items()}
        self.found = {url: result for url, result in results.items() if result}

    def run(self, interval=4):
        while True:
            self.refresh()
            time.sleep(interval)


def _child(parent, name, detail):
    for child in parent["children"]:
        if child["name"] == name:
            return child
    child = {
        "id": f"{parent['id']}#{name}",
        "kind": "model",
        "name": name,
        "status": "idle",
        "detail": detail,
        "children": [],
    }
    parent["children"].append(child)
    return child


def model_tree(found, conversations, recorded_urls):
    """Return server nodes with their models, and the recorded conversations below those."""
    servers = {}

    def server(url, name):
        if url not in servers:
            host = urllib.parse.urlsplit(url).hostname
            is_local = host in ("127.0.0.1", "localhost")
            servers[url] = {
                "id": url,
                "kind": "server",
                "name": name if is_local else f"{name} on {host}",
                "status": "idle",
                "recorded": url in recorded_urls,
                "children": [],
            }
        return servers[url]

    for url, result in found.items():
        node = server(url, result["name"])
        for model in result["models"]:
            _child(node, model["name"], model["detail"])
        if result.get("busy") and node["children"]:
            node["children"][0]["status"] = "working"

    for conversation in sorted(conversations, key=lambda c: c.started, reverse=True):
        node = server(conversation.upstream, "Model server")
        model = _child(node, conversation.model, "Not loaded")
        model["children"].append(conversation.node())
    return list(servers.values())
