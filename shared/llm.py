"""One JSON answer from the LLM (OpenRouter or any OpenAI-compatible API)."""

import json
import os
import re

from openai import AsyncOpenAI

_client = None


def available():
    return bool(os.environ.get("OPENROUTER_API_KEY"))


async def ask_json(system, data, model=None, max_tokens=900):
    """data: a dict sent as JSON. Raises when the answer is not a JSON object: the queue tries the job again."""
    global _client
    if _client is None:
        _client = AsyncOpenAI(api_key=os.environ["OPENROUTER_API_KEY"], timeout=60.0,
                              base_url=os.environ.get("OPENROUTER_BASE_URL") or "https://openrouter.ai/api/v1")
    answer = await _client.chat.completions.create(
        model=model or os.environ.get("LEADS_MODEL") or "openrouter/free", temperature=0, max_tokens=max_tokens,
        response_format={"type": "json_object"},
        messages=[{"role": "system", "content": system},
                  {"role": "user", "content": json.dumps(data, ensure_ascii=False)}])
    text = (answer.choices[0].message.content or "") if answer.choices else ""
    found = re.search(r"\{.*\}", text, re.S)
    if not found:
        raise ValueError("the LLM gave no JSON")
    return json.loads(found.group(0))


def plain(text):
    return re.sub(r"\s+", " ", str(text or "")).strip().lower()


def quoted(quote, text):
    """True when the quote really is in the text: the check against invented evidence."""
    return len(plain(quote)) >= 3 and plain(quote) in plain(text)
