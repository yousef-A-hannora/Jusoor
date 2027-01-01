"""Oracle's models for the 24/7 agents: the translation, the money limits, and what the agents do when one is reached.

    JUSOOR_TEST_PG_DSN=... python -m tests.test_llm_gateway       (an empty test database: it is wiped)"""

import asyncio
import os
import sys
import tempfile

DSN = os.environ.get("JUSOOR_TEST_PG_DSN")
if not DSN:
    print("skip (set JUSOOR_TEST_PG_DSN to an empty test database)")
    sys.exit(0)
os.environ["JUSOOR_PG_DSN"] = DSN
os.environ.pop("LLM_DATA_USD", None)
os.environ.update(LLM_DAILY_USD="0.001")          # the server's .env still has it: it must do nothing

import httpx2 as httpx  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from openai import OpenAI, RateLimitError  # noqa: E402

from agents.enricher.llm import ProviderSession  # noqa: E402
from shared import llm, llm_gateway as gateway, tickets  # noqa: E402
from shared.db.setup import connect, setup  # noqa: E402
from shared.service import Later  # noqa: E402

conn = connect(DSN)
for schema in ("app", "work", "crawl", "staging", "core", "gold", "silver", "bronze", "analytics", "meta", "discovery"):
    conn.execute("DROP SCHEMA IF EXISTS " + schema + " CASCADE")
setup(conn)
sent = []


class Answer:
    def __init__(self, status=200, tokens=1000):
        self.status_code, self.text = status, "no"
        self.body = {"chatResponse": {"usage": {"promptTokens": tokens, "completionTokens": tokens}, "choices": [
            {"index": 0, "finishReason": "stop", "message": {"content": [{"type": "TEXT", "text": '{"ok": true}'}]}}]}}

    def json(self):
        return self.body


class Signer:
    tenancy_id = "tenancy"


gateway.signer = Signer
gateway.call_oracle = lambda request: sent.append(request) or Answer()
gateway.agent_name = lambda address: "enricher"
client = TestClient(gateway.app)
ask = {"model": "openai.gpt-oss-120b", "max_tokens": 900, "temperature": 0, "response_format": {"type": "json_object"},
       "messages": [{"role": "system", "content": "s"}, {"role": "user", "content": "u"}]}

first = client.post("/v1/chat/completions", json=ask)
assert first.status_code == 200 and first.json()["choices"][0]["message"]["content"] == '{"ok": true}', first.text
chat = sent[0]["chatRequest"]
assert sent[0]["servingMode"]["modelId"] == "openai.gpt-oss-120b" and chat["maxTokens"] == 3900 and chat["temperature"] == 0
assert [m["role"] for m in chat["messages"]] == ["SYSTEM", "USER"] and chat["responseFormat"] == {"type": "JSON_OBJECT"}
row = conn.execute("SELECT * FROM work.llm_spend").fetchone()
assert (row["agent"], row["calls"], float(row["usd"])) == ("enricher", 1, 0.00075), row
assert client.post("/v1/chat/completions", json={**ask, "model": "claude"}).status_code == 400
assert client.post("/v1/chat/completions", json={**ask, "stream": True}).status_code == 400

# the 24/7 agents have 150 USD of all days together, and no limit for a day; the rest of the credit is for the clients' side
before = len(sent)
assert [client.post("/v1/chat/completions", json=ask).status_code for _ in range(3)] == [200] * 3, "no daily limit"
assert gateway.DATA_USD == 150
conn.execute("INSERT INTO work.llm_spend (day, agent, model, calls, tokens_in, tokens_out, usd) VALUES ('2026-12-01', 'embedder', 'm', 1, 1, 1, 149.9999)")
conn.execute("INSERT INTO work.llm_spend (day, agent, model, calls, tokens_in, tokens_out, usd) VALUES ('2026-12-01', 'scorer', 'm', 1, 1, 1, 10)")
full = client.post("/v1/chat/completions", json=ask)
assert full.status_code == 429 and full.json()["error"]["code"] == "data_credit_used", full.text
assert full.headers["x-should-retry"] == "false" and int(full.headers["retry-after"]) <= 3600 and len(sent) == before + 3
for name in ("ticket-worker", "scorer", "api"):
    gateway.agent_name = lambda address, name=name: name
    assert client.post("/v1/chat/completions", json=ask).status_code == 200, f"{name}: a client never waits for the data's money"
conn.execute("UPDATE work.llm_spend SET usd = 139 WHERE agent = 'embedder'")
gateway.agent_name = lambda address: "enricher"
assert client.post("/v1/chat/completions", json=ask).status_code == 200, "what the clients' side used is not the data's"
gateway.agent_name = lambda address: "ticket-worker"
conn.execute("DELETE FROM work.llm_spend WHERE day = '2026-12-01'")

# the free credit: nothing goes to Oracle above LLM_TOTAL_USD of all days, or after LLM_LAST_DAY, also not for a client
before = len(sent)
conn.execute("INSERT INTO work.llm_spend (day, agent, model, calls, tokens_in, tokens_out, usd) VALUES ('2026-12-01', 'enricher', 'm', 1, 1, 1, 199.9999)")
stopped = client.post("/v1/chat/completions", json=ask)
assert stopped.status_code == 429 and stopped.json()["error"]["code"] == "credit_used", stopped.text
assert client.get("/health").json()["stopped"], "the health page says why"
conn.execute("UPDATE work.llm_spend SET usd = 150 WHERE day = '2026-12-01'")
assert client.post("/v1/chat/completions", json=ask).status_code == 200, "150 of 200 USD"
today = gateway.datetime.datetime.now(gateway.datetime.UTC).date()
gateway.LAST_DAY = today
assert client.post("/v1/chat/completions", json=ask).status_code == 200, "the last day still counts"
gateway.LAST_DAY = today - gateway.datetime.timedelta(days=1)
over = client.post("/v1/chat/completions", json=ask)
assert over.status_code == 429 and over.json()["error"]["code"] == "credit_ended" and len(sent) == before + 2
gateway.LAST_DAY = None
for wrong in ("31/01/2027", "soon"):
    try:
        gateway.last_day(wrong)
        raise AssertionError("a date that cannot be read must stop the service, not open it")
    except ValueError:
        pass
assert gateway.last_day("") is None and str(gateway.last_day("2027-01-20")) == "2027-01-20"

# ---------- what the agents do then ----------
calls = []


def answer(status, headers=None):
    def handle(request):
        calls.append(1)
        return httpx.Response(status, headers=headers or {}, json={"error": {"message": "no", "code": "data_credit_used"}})
    return httpx.MockTransport(handle)


from openai import AsyncOpenAI  # noqa: E402

capped = {"x-should-retry": "false", "retry-after": "1200"}
os.environ["OPENROUTER_API_KEY"] = "test"
llm._client_for = lambda key, url: AsyncOpenAI(api_key="test", base_url="http://llm/v1", http_client=httpx.AsyncClient(transport=answer(429, capped)))
try:
    asyncio.run(llm.ask_json("s", {}))
    raise AssertionError("no Later")
except Later as later:
    assert later.seconds == 1200 and len(calls) == 1, "one try, then the job is put off"

for status in (429, 402, 503):                       # used up, no money, not there: never "the company has nothing"
    session = ProviderSession("test", "http://llm/v1", "m")
    session.client = OpenAI(api_key="test", base_url="http://llm/v1", max_retries=0, http_client=httpx.Client(transport=answer(status)))
    first = session.request("extract", "p")
    assert first == {}, f"HTTP {status}: failed provider response should produce an empty result"
    assert session.usage["rate_limits"] == 1, f"HTTP {status}: expected one rate limit/cooldown, got {dict(session.usage)}"
    second = session.request("extract", "p")
    assert second == {}, f"HTTP {status}: request during cooldown should be skipped"
    assert session.usage["quota_skips"] == 1, f"HTTP {status}: expected one cooldown skip, got {dict(session.usage)}"

# 2027-01-01: one answer took longer than 30 seconds, and for five minutes no company got the LLM
slow = {"now": True}


def sometimes_slow(request):
    calls.append(1)
    if slow["now"]:
        raise httpx.ReadTimeout("slow", request=request)
    return httpx.Response(200, json={"id": "x", "object": "chat.completion", "created": 0, "model": "m", "choices": [
        {"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": '{"ok": true}'}}]})


def slow_session():
    session = ProviderSession("test", "http://llm/v1", "m")
    session.client = OpenAI(api_key="test", base_url="http://llm/v1", max_retries=0, http_client=httpx.Client(transport=httpx.MockTransport(sometimes_slow)))
    return session


session = slow_session()
assert session.request("extract", "p") == {} and session.usage["rate_limits"] == 1, "this company is put off, not finished without the LLM"
slow["now"] = False
assert session.request("extract", "p") == {"ok": True} and not session.usage["quota_skips"], "the next company gets the LLM at once"
slow["now"] = True
assert [session.request("extract", "p") for _ in range(2)] == [{}, {}] and session.resume_at == 0, "an answer in between starts the count again"
session.request("extract", "p")
before = len(calls)
assert session.request("extract", "p") == {} and len(calls) == before and session.usage["quota_skips"] == 1, "three in a row: nobody is there, so it waits"

# ---------- the verifier goes on when the embedding API does not answer ----------
from openai import OpenAIError  # noqa: E402

from agents.embedder import service as embedder  # noqa: E402

checks = []


async def fake_check(company, known=None):
    checks.append(company["company_id"])
    return []


def no_vectors(texts):
    raise OpenAIError("no money")


embedder.reviewer.check, embedder.model.embed_companies = fake_check, no_vectors
company = conn.execute("""INSERT INTO core.companies (company_key, normalized_name, company_name, country, city, industry, phone, description,
                          data_level, outreach_readiness) VALUES ('n:v', 'v', 'Nile Valves', 'EG', 'Cairo', 'Industrial Machinery',
                          '+20223456780', 'Steel valves for water networks in Egypt.', 'gold', 'high') RETURNING company_id""").fetchone()["company_id"]
embedder.mq.put(conn, "embed", company)
service = embedder.make_service(DSN)
asyncio.run(service.drain())
job = conn.execute("SELECT state, attempts, run_after > now() AS later FROM work.jobs WHERE kind = 'embed' AND state = 'queued'").fetchone()
assert checks == [company] and job["later"] and job["attempts"] == 0, "checked once, and only the vector waits"
embedder.model.embed_companies = lambda texts: [[0.1] * 768 for _ in texts]
conn.execute("UPDATE work.jobs SET run_after = now()")
asyncio.run(service.drain())
assert checks == [company] and conn.execute("SELECT count(*) AS n FROM core.company_embeddings").fetchone()["n"] == 1, "not checked again"

print("test_llm_gateway: ok")
