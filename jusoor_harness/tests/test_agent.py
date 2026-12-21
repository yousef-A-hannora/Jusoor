"""
Offline test of the open-model agent loop: a fake OpenAI-compatible server plays the model,
so the loop, both tool protocols, the role allow-list and the number check are tested with
no credits and no web requests.   Run:  ./jusoor.sh  -> see README (python -m tests.test_agent)
"""

import os
os.environ["JUSOOR_CALL_LOG"] = "0"          # keep test calls out of the real tool-call log
import json
import os
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

SCRIPT = []          # list of replies the fake model gives, in order
SEEN = []            # request bodies the fake model received


class FakeModel(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        SEEN.append(body)
        reply = SCRIPT.pop(0)
        if reply == "REJECT_TOOLS":
            if "tools" in body:
                self.send_response(400)
                self.end_headers()
                self.wfile.write(b'{"error":"tools are not supported for this model"}')
                return
            reply = SCRIPT.pop(0)
        data = json.dumps({"choices": [{"message": reply}], "usage": {"prompt_tokens": 10, "completion_tokens": 5}})
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(data.encode())


def call(name, args, cid):
    return {"role": "assistant", "content": None, "tool_calls": [
        {"id": cid, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}]}


def main():
    server = HTTPServer(("127.0.0.1", 0), FakeModel)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    os.environ["LLM_BASE_URL"] = "http://127.0.0.1:" + str(server.server_port) + "/v1"
    os.environ["LLM_API_KEY"] = "test"

    from harness import agent, config, tools
    config.LLM_BASE_URL = os.environ["LLM_BASE_URL"]
    config.LLM_API_KEY = "test"
    source = "listed_dfm"
    real = tools.source_stats(source)["jsonl_records"]

    # 1) native tool calling; the reviewer tries a forbidden tool; report has one invented number
    SCRIPT[:] = [
        call("source_stats", {"source_id": source}, "c1"),
        call("run_source", {"source_id": source}, "c2"),          # not allowed for reviewer
        {"role": "assistant", "content": "<think>ok</think>Verdict: accepted. Records: " + str(real) + ". Pages: 777."},
    ]
    result = agent.asyncio.run(agent.run_agent("reviewer", "review " + source, source, echo=False))
    assert result["report"].startswith("Verdict"), result
    assert result["check"]["unsupported_numbers"] == ["777"], result["check"]
    assert str(real) not in result["check"]["unsupported_numbers"]
    assert result["check"]["tools_used"] == {"source_stats": 1, "run_source": 1}
    forbidden = SEEN[2]["messages"][-1]["content"]
    assert "not allowed for the reviewer role" in forbidden, forbidden
    assert SEEN[0]["tools"] and SEEN[0]["model"] == config.LLM_MODEL
    print("native protocol: ok  (forbidden tool blocked, invented number 777 flagged)")

    # 2) host rejects tools -> JSON text protocol, with <think> blocks and a ```json fence
    SEEN.clear()
    SCRIPT[:] = [
        "REJECT_TOOLS",
        {"role": "assistant", "content": "<think>plan</think>```json\n{\"tool\": \"show_source\", \"arguments\": {\"source_id\": \"" + source + "\"}}\n```"},
        {"role": "assistant", "content": "{\"name\": \"budget\", \"arguments\": {}}"},
        {"role": "assistant", "content": "{\"final\": \"Rules use item_selector on dfm.ae. Records " + str(real) + ".\"}"},
    ]
    result = agent.asyncio.run(agent.run_agent("reviewer", "review " + source, source, echo=False))
    assert result["check"]["tools_used"] == {"show_source": 1, "budget": 1}, result["check"]
    # the count was not returned by any tool in THIS run (show_source/budget), so it is flagged
    # (unless the same number happens to be in the budget output, e.g. 0 records in a fresh clone with no data/)
    if str(real) not in json.dumps(tools.budget()):
        assert result["check"]["unsupported_numbers"] == [str(real)], result["check"]
    assert "tools" not in SEEN[-1] and "TOOL RESULT (budget)" in SEEN[-1]["messages"][-1]["content"]
    assert "text protocol" in SEEN[-1]["messages"][0]["content"]
    print("json protocol:   ok  (fallback, <think> stripped, fenced JSON parsed, ungrounded count flagged)")

    # 3) save_rules guard rails (no model needed)
    from harness import tools
    assert "error" in tools.save_rules("overture_places", "{\"mode\":\"selectors\"}")
    assert "error" in tools.save_rules("new_x", "{\"mode\":\"selectors\"}", urls_json="[\"file:///etc/passwd\"]",
                                       title="t", signal="s")
    assert not os.path.exists(config.AGENT_SOURCES_FILE) or "new_x" not in open(config.AGENT_SOURCES_FILE).read()
    print("save_rules:      ok  (bulk source and non-http URL refused)")
    print("ALL PASSED; transcripts in data/reports/agent_reviewer_*")


if __name__ == "__main__":
    main()
