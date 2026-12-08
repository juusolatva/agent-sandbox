"""The inference server's loaded context length, read before requests (host controller only).

LM Studio lists it in its native /api/v0/models; Ollama in /api/ps once the model is loaded
(the first chat request loads it, so the probe is repeated a few times). Other servers, and
routers that expose only /v1, reveal nothing; the loop then relies on MAX_CONTEXT_TOKENS and
the server's usage counts. Probes are bounded GETs to the operator's inference host; their
replies are untrusted and can only lower the prompt limit.
"""
import time

from context_budget import plausible_tokens
import inference

PROBE_SECONDS = 5
PROBE_BYTES = 1024 * 1024
MAX_PROBES = 3


def server_root(base_url) -> str:
    """The server's root URL: the OpenAI-compatible base URL without its trailing /v1."""
    root = str(base_url).rstrip('/')
    return root[:-3] if root.endswith('/v1') else root


def entries(data, key):
    """The list of dict entries under key in a JSON object, ignoring anything else."""
    found = data.get(key) if isinstance(data, dict) else None
    return [entry for entry in found if isinstance(entry, dict)] if isinstance(found, list) else []


def lm_studio_context(data, model):
    """loaded_context_length of the loaded model in LM Studio's /api/v0/models listing."""
    for entry in entries(data, 'data'):
        if entry.get('id') == model and entry.get('state') == 'loaded':
            return plausible_tokens(entry.get('loaded_context_length'))
    return None


def ollama_context(data, model):
    """context_length of the model in Ollama's /api/ps list of loaded models."""
    names = (model, f'{model}:latest')  # a tuple: untrusted names may be unhashable
    for entry in entries(data, 'models'):
        if entry.get('name') in names or entry.get('model') in names:
            return plausible_tokens(entry.get('context_length'))
    return None


PROBES = (('lmstudio', '/api/v0/models', lm_studio_context), ('ollama', '/api/ps', ollama_context))


class ContextProbe:
    """Learns the model's loaded context length from the server, probing at most MAX_PROBES times."""

    def __init__(self, client, model, deadline):
        self.client, self.model, self.deadline = client, model, deadline
        self.server = self.tokens = None
        self.probes = 0

    def context(self) -> int | None:
        """The loaded context length once known; probes again while unknown."""
        if self.tokens is None and self.probes < MAX_PROBES:
            self.probes += 1
            self.probe()
        return self.tokens

    def probe(self) -> None:
        for server, path, parse in PROBES:
            tokens = self.read(path, parse)
            if tokens:
                self.server, self.tokens = server, tokens
                return

    def read(self, path, parse):
        """parse(reply, model) for a bounded GET of path on the server, or None when anything fails."""
        seconds = min(PROBE_SECONDS, self.deadline - time.monotonic())
        if seconds <= 0:
            return None
        try:
            with inference.bounded(seconds, PROBE_BYTES):
                reply = self.client.get(server_root(self.client.base_url) + path, cast_to=object,
                                        options={'timeout': seconds})
            return parse(reply, self.model)
        except Exception:  # optional: an unknown server, a router or a malformed reply changes nothing
            return None
