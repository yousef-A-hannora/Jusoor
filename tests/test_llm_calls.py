"""Without Langfuse keys (the server) the standard OpenAI client is used, and it refuses arguments it does not know.
On 2027-01-01 the scorer gave 50 leads to the rules because every model call was sent with `name`."""

import ast
import inspect
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from openai.resources.chat.completions import AsyncCompletions
from openai.resources.embeddings import Embeddings

from shared import tracing

ROOT = Path(__file__).resolve().parents[1]
KNOWN = {"completions": set(inspect.signature(AsyncCompletions.create).parameters),
         "embeddings": set(inspect.signature(Embeddings.create).parameters)}


def model_calls():
    for folder in ("agents", "shared", "workflow", "api"):
        for path in (ROOT / folder).rglob("*.py"):
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8-sig"))):
                target = node.func if isinstance(node, ast.Call) else None
                if (isinstance(target, ast.Attribute) and target.attr == "create" and isinstance(target.value, ast.Attribute)
                        and target.value.attr in KNOWN):
                    yield f"{path.relative_to(ROOT)}:{node.lineno}", target.value.attr, {k.arg for k in node.keywords if k.arg}


def test_every_model_call_uses_only_arguments_the_client_knows():
    calls = list(model_calls())
    assert len(calls) >= 10
    assert [(where, given - KNOWN[kind]) for where, kind, given in calls if given - KNOWN[kind]] == []


def test_a_real_client_makes_the_embedding_call(monkeypatch):
    if tracing.tracing_enabled():
        pytest.skip("Langfuse keys are set here")
    from agents.embedder import model

    class Api(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            body = json.dumps({"object": "list", "model": "m", "data": [{"object": "embedding", "index": 0, "embedding": [0.5, 1.0]}],
                               "usage": {"prompt_tokens": 1, "total_tokens": 1}}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Api)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    client = tracing.OpenAI(api_key="x", base_url=f"http://127.0.0.1:{server.server_port}", max_retries=0)
    monkeypatch.setattr(model, "client", lambda: client)
    assert model.embed(["Nile Plastics"], "m") == [[0.5, 1.0]]
    server.shutdown()
