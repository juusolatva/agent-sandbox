"""The inference server's loaded context length, read before requests (host controller only).

LM Studio lists it in its native /api/v0/models; Ollama in /api/ps once the model is loaded
(the first chat request loads it). Until a reply identifies the server, each probe round tries
both endpoints, for at most MAX_PROBES rounds; afterwards one request to that server's endpoint
per step follows reloads (Ollama reloads a model when another client asks for a different
context size). Other servers, and routers that expose only /v1, reveal nothing; the loop then
relies on MAX_CONTEXT_TOKENS and the server's usage counts. Probes are bounded GETs to the
operator's inference host, PROBE_SECONDS each and PROBE_BUDGET seconds per run in total; their
replies are untrusted and can only lower the prompt limit.
"""
import time
from urllib.parse import urlsplit

from context_budget import plausible_tokens
import inference

PROBE_SECONDS = 5
PROBE_BUDGET = 15
PROBE_BYTES = 1024 * 1024
MAX_PROBES = 3


def server_root(base_url) -> str:
    """The server's root URL: the OpenAI-compatible base URL without its trailing /v1."""
    root = str(base_url).rstrip('/')
    return root.removesuffix('/v1') if urlsplit(root).path.endswith('/v1') else root


def entries(data, key):
    """The list of dict entries under key in a JSON object, ignoring anything else."""
    found = data.get(key) if isinstance(data, dict) else None
    return [entry for entry in found if isinstance(entry, dict)] if isinstance(found, list) else []


def listing(data, key):
    """Whether data has the shape of the expected server's listing (a list under key)."""
    return isinstance(data, dict) and isinstance(data.get(key), list)


def lm_studio_context(data, model):
    """loaded_context_length of the loaded model in LM Studio's /api/v0/models listing: None
    when data is not that listing, 0 when the model is not loaded (or reports nothing usable)."""
    if not listing(data, 'data'):
        return None
    for entry in entries(data, 'data'):
        if entry.get('id') == model and entry.get('state') == 'loaded':
            return plausible_tokens(entry.get('loaded_context_length')) or 0
    return 0


def ollama_context(data, model):
    """context_length of the model in Ollama's /api/ps list of loaded models: None when data is
    not that list, 0 when the model is not loaded (or reports nothing usable)."""
    if not listing(data, 'models'):
        return None
    names = (model, f'{model}:latest')  # a tuple: untrusted names may be unhashable
    for entry in entries(data, 'models'):
        if entry.get('name') in names or entry.get('model') in names:
            return plausible_tokens(entry.get('context_length')) or 0
    return 0


PROBES = (('lmstudio', '/api/v0/models', lm_studio_context), ('ollama', '/api/ps', ollama_context))


class ContextProbe:
    """Learns, and follows, the model's loaded context length as the server reports it."""

    def __init__(self, client, model, deadline):
        self.client, self.model, self.deadline = client, model, deadline
        self.server = self.tokens = None
        self.endpoint = None  # (path, parse) of the identified server
        self.rounds = 0
        self.spent = 0.0  # seconds of probing so far, against PROBE_BUDGET

    def context(self) -> int | None:
        """The latest loaded context length the server reported, if any."""
        if self.endpoint is not None:
            self.update(self.read(*self.endpoint))
        elif self.rounds < MAX_PROBES:
            self.rounds += 1
            self.identify()
        return self.tokens

    def identify(self) -> None:
        for server, path, parse in PROBES:
            found = self.read(path, parse)
            if found is not None:
                self.server, self.endpoint = server, (path, parse)
                self.update(found)
                return

    def update(self, found) -> None:
        if found:  # 0 or None: not loaded right now, or unreadable; keep what was learned
            self.tokens = found

    def read(self, path, parse):
        """parse(reply, model) for a bounded GET of path on the server, or None when anything fails."""
        seconds = min(PROBE_SECONDS, PROBE_BUDGET - self.spent, self.deadline - time.monotonic())
        if seconds <= 0:
            return None
        started = time.monotonic()
        try:
            with inference.bounded(seconds, PROBE_BYTES):
                reply = self.client.get(server_root(self.client.base_url) + path, cast_to=object,
                                        options={'timeout': seconds})
            return parse(reply, self.model)
        except Exception:  # optional: an unknown server, a router or a malformed reply changes nothing
            return None
        finally:
            self.spent += time.monotonic() - started
