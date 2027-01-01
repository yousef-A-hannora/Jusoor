"""Service `oracle-llm`: Oracle's language models behind an OpenAI-style address, for the agents that work on the data 24/7.

    python -m shared.llm_gateway        (JUSOOR_PG_DSN; on a server that an Oracle policy allows to use generative-ai-chat)

There is no key: the server itself is allowed (instance principal). The address is only open inside Docker's network.
LLM_DAILY_USD (default 5) is the most that all agents together spend in one day (UTC). After it every request gets 429 and
the agents put their jobs off. The last LLM_CLIENT_USD (default 1) of it are only for the client's side, so that the work on
the data never stops the website. work.llm_spend shows which agent used what.
It is paid from a free credit, so two more limits hold for everybody: LLM_TOTAL_USD (default 200) is the most of all days
together, and after LLM_LAST_DAY (like 2027-01-20) nothing is sent to Oracle any more."""

import datetime
import json
import logging
import math
import os
import socket
import threading
from functools import lru_cache

import requests
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from shared.db.setup import connect

logger = logging.getLogger("jusoor.oracle_llm")
REGION = os.environ.get("ORACLE_REGION", "me-riyadh-1")
MODEL_REGIONS = os.environ.get("ORACLE_MODEL_REGIONS", "eu-frankfurt-1")      # where the model runs; Riyadh has none on demand
DAILY_USD = float(os.environ.get("LLM_DAILY_USD", "5"))
CLIENT_USD = float(os.environ.get("LLM_CLIENT_USD", "1"))
TOTAL_USD = float(os.environ.get("LLM_TOTAL_USD") or 200)


def last_day(text):
    """None: no last day. A date that cannot be read raises, so the service does not start without its limit."""
    return datetime.date.fromisoformat(text.strip()) if text.strip() else None


LAST_DAY = last_day(os.environ.get("LLM_LAST_DAY", ""))
CLIENT_SIDE = {"api", "ticket-worker", "scorer"}
PRICES = {"openai.gpt-oss-120b": (0.15, 0.60), "openai.gpt-oss-20b": (0.07, 0.30),      # USD for a million tokens in, out
          "meta.llama-3.3-70b-instruct": (0.72, 0.72)}      # Oracle bills its characters: 0.0018 USD for 10,000, about 4 a token
THINKING = 3000               # tokens on top of what the agent asked for: these models think first, and that counts too
FINISH = {"max_tokens": "length", "length": "length"}

app = FastAPI(title="oracle-llm", docs_url=None, redoc_url=None, openapi_url=None)
lock = threading.Lock()


@lru_cache
def signer():
    import oci                                       # only in this service's image
    return oci.auth.signers.InstancePrincipalsSecurityTokenSigner()


@lru_cache
def database():
    return connect()


def db(sql, args=()):
    with lock:
        conn = database()
        if conn.closed or conn.broken:
            database.cache_clear()
            conn = database()
        cursor = conn.execute(sql, args)
        return cursor.fetchone() if cursor.description else None


def spent():
    return float(db("SELECT coalesce(sum(usd), 0) AS usd FROM work.llm_spend WHERE day = (now() AT TIME ZONE 'utc')::date")["usd"])


def credit_problem():
    """(code, why) when the free credit must not be used any more, else None."""
    if LAST_DAY and datetime.datetime.now(datetime.UTC).date() > LAST_DAY:
        return "credit_ended", f"the last day for Oracle's models was {LAST_DAY}"
    if float(db("SELECT coalesce(sum(usd), 0) AS usd FROM work.llm_spend")["usd"]) >= TOTAL_USD:
        return "credit_used", f"all {TOTAL_USD:g} USD for Oracle's models are used up"
    return None


def record(agent, model, tokens_in, tokens_out):
    price = PRICES[model]
    db("""INSERT INTO work.llm_spend (day, agent, model, calls, tokens_in, tokens_out, usd)
          VALUES ((now() AT TIME ZONE 'utc')::date, %s, %s, 1, %s, %s, %s)
          ON CONFLICT (day, agent, model) DO UPDATE SET calls = llm_spend.calls + 1,
              tokens_in = llm_spend.tokens_in + EXCLUDED.tokens_in, tokens_out = llm_spend.tokens_out + EXCLUDED.tokens_out,
              usd = llm_spend.usd + EXCLUDED.usd""",
       (agent, model, tokens_in, tokens_out, (tokens_in * price[0] + tokens_out * price[1]) / 1e6))


def agent_name(address):
    """Docker's name of the caller: jusoor-enricher-1.jusoor_default -> enricher. Not kept: an address moves to another container."""
    try:
        name = socket.gethostbyaddr(address)[0].split(".")[0]
    except OSError:
        return "unknown"
    parts = name.split("-")
    return "-".join(parts[1:-1]) or name


def to_oracle(body, tenancy):
    """An OpenAI request in Oracle's own format."""
    chat = {"apiFormat": "GENERIC", "messages": [
        {"role": m["role"].upper(), "content": [{"type": "TEXT", "text": m["content"]}]} for m in body["messages"]]}
    chat["maxTokens"] = min(int(body.get("max_completion_tokens") or body.get("max_tokens") or 4000) + THINKING, 16000)
    if body.get("temperature") is not None:
        chat["temperature"] = body["temperature"]
    if (body.get("response_format") or {}).get("type") == "json_object":
        chat["responseFormat"] = {"type": "JSON_OBJECT"}
    return {"compartmentId": tenancy, "servingMode": {"servingType": "ON_DEMAND", "modelId": body["model"]}, "chatRequest": chat}


def to_openai(model, answer):
    """Oracle's answer in OpenAI's format."""
    chat = answer["chatResponse"]
    usage = {"prompt_tokens": chat["usage"]["promptTokens"], "completion_tokens": chat["usage"].get("completionTokens", 0)}
    choices = []
    for choice in chat["choices"]:
        text = "".join(part.get("text") or "" for part in choice["message"].get("content") or [])
        reason = str(choice.get("finishReason") or "stop").lower()
        choices.append({"index": choice.get("index", 0), "finish_reason": FINISH.get(reason, "stop"),
                        "message": {"role": "assistant", "content": text}})
    return {"id": "oracle", "object": "chat.completion", "created": 0, "model": model, "choices": choices,
            "usage": {**usage, "total_tokens": sum(usage.values())}}


def call_oracle(request):
    url = f"https://inference.generativeai.{REGION}.oci.oraclecloud.com/20231130/actions/chat"
    headers = {"opc-genai-preferred-routing-regions": MODEL_REGIONS}
    answer = requests.post(url, json=request, headers=headers, auth=signer(), timeout=90, allow_redirects=False)
    if answer.status_code == 401:                    # the server's own pass ran out
        signer().refresh_security_token()
        answer = requests.post(url, json=request, headers=headers, auth=signer(), timeout=90, allow_redirects=False)
    return answer


def refuse(status, message, code, seconds=None):
    # x-should-retry: OpenAI's library must not try again by itself; the agents' queue does
    headers = {"x-should-retry": "false", **({"retry-after": str(seconds)} if seconds else {})}
    return JSONResponse({"error": {"message": message, "type": code, "code": code}}, status, headers)


def until_tomorrow():
    now = datetime.datetime.now(datetime.UTC)
    end = datetime.datetime.combine(now.date() + datetime.timedelta(days=1), datetime.time(), datetime.UTC)
    return math.ceil((end - now).total_seconds())


@app.get("/health")
def health():
    used = spent()
    stopped = credit_problem()
    return {"spent_today_usd": round(used, 4), "daily_usd": DAILY_USD, "total_usd": TOTAL_USD, "last_day": LAST_DAY,
            "stopped": stopped and stopped[1]}


def complete(body, agent):
    model = body.get("model")
    if model not in PRICES:
        return refuse(400, f"use one of: {', '.join(PRICES)}", "unknown_model")
    if body.get("stream") or body.get("tools") or not all(isinstance(m.get("content"), str) for m in body.get("messages") or [{}]):
        return refuse(400, "only plain text messages, without streaming or tools", "not_supported")
    stopped = credit_problem()
    if stopped:
        return refuse(429, stopped[1], stopped[0], 3600)
    limit = DAILY_USD if agent in CLIENT_SIDE else DAILY_USD - CLIENT_USD
    if spent() >= limit:
        return refuse(429, f"the {limit:g} USD of today for {agent} are used up", "daily_cap", min(3600, until_tomorrow()))
    try:
        answer = call_oracle(to_oracle(body, signer().tenancy_id))
    except requests.RequestException as error:
        return refuse(503, "Oracle does not answer: " + type(error).__name__, "unavailable", 60)
    if answer.status_code == 429:
        return refuse(429, "Oracle asks for a slower pace", "rate_limit", 30)
    if answer.status_code != 200:
        logger.warning("%s: Oracle %s %s", agent, answer.status_code, answer.text[:300])
        return refuse(answer.status_code if answer.status_code == 400 else 503, answer.text[:300], "oracle_error", 60)
    out = to_openai(model, answer.json())
    record(agent, model, out["usage"]["prompt_tokens"], out["usage"]["completion_tokens"])
    return JSONResponse(out)


@app.post("/v1/chat/completions")
async def chat_completions(request: Request):
    from starlette.concurrency import run_in_threadpool
    try:
        body = json.loads(await request.body())
    except ValueError:
        return refuse(400, "not JSON", "bad_request")
    agent = await run_in_threadpool(agent_name, request.client.host)
    return await run_in_threadpool(complete, body, agent)


if __name__ == "__main__":
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"), format="%(asctime)s %(name)s %(message)s")
    uvicorn.run(app, host="0.0.0.0", port=8100, access_log=False)
