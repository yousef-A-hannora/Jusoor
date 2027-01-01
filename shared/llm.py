"""One JSON answer from the LLM (OpenRouter or any OpenAI-compatible API)."""

import asyncio
import json
import os
import re
import unicodedata
import weakref

from openai import RateLimitError

from shared.tracing import AsyncOpenAI, langfuse_prompt_kwargs, trace_metadata, tracing_enabled
from shared.prompts import get_prompt

from shared.service import Later

_clients: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()


def available():
    return bool(os.environ.get("OPENROUTER_API_KEY"))


def _client_for(api_key, base_url):
    """One client per (running loop, key, base_url): weak-keyed by loop so sequential asyncio.run() never reuses a closed loop."""
    loop = asyncio.get_running_loop()
    per_loop = _clients.get(loop)
    if per_loop is None:
        per_loop = {}
        _clients[loop] = per_loop
    key = (api_key, base_url)
    client = per_loop.get(key)
    if client is None:
        if len(per_loop) > 8:
            per_loop.clear()
        client = per_loop[key] = AsyncOpenAI(api_key=api_key, timeout=60.0, max_retries=1, base_url=base_url)
    return client


async def ask_json(system, data, model=None, max_tokens=900, *, prompt_name=None, langfuse_prompt=None):
    """data: a dict sent as JSON. Raises when the answer is not a JSON object: the queue tries the job again. Later: not now."""
    if prompt_name:
        managed = get_prompt(prompt_name, system)
        system = managed.text
        langfuse_prompt = managed.prompt
    client = _client_for(os.environ["OPENROUTER_API_KEY"],
                         os.environ.get("OPENROUTER_BASE_URL") or "https://openrouter.ai/api/v1")
    try:
        trace_kwargs = {}
        if tracing_enabled():
            trace_kwargs = {
                "name": "generate-json",
                "metadata": trace_metadata(),
                **langfuse_prompt_kwargs(langfuse_prompt),
            }
        answer = await client.chat.completions.create(
            **trace_kwargs,
            model=model or os.environ.get("LEADS_MODEL") or "openrouter/free", temperature=0, max_tokens=max_tokens,
            response_format={"type": "json_object"},
            messages=[{"role": "system", "content": system},
                      {"role": "user", "content": json.dumps(data, ensure_ascii=False)}])
    except RateLimitError as error:                  # the day's money is used up, or a slower pace is asked for
        wait = error.response.headers.get("retry-after", "")
        raise Later("the LLM's limit is reached", int(wait) if wait.isdecimal() else 300) from None
    choice = answer.choices[0] if answer.choices else None
    if choice is not None and getattr(choice, "finish_reason", None) == "length":
        raise ValueError("the LLM answer was cut off (finish_reason=length)")
    text = (choice.message.content or "") if choice is not None else ""
    start = text.find("{")
    if start < 0:
        raise ValueError("the LLM gave no JSON")
    try:
        value, _ = json.JSONDecoder().raw_decode(text, start)
    except json.JSONDecodeError as exc:
        raise ValueError("the LLM gave invalid JSON") from exc
    if not isinstance(value, dict):
        raise ValueError("the LLM gave no JSON object")
    return value


def plain(text):
    return re.sub(r"\s+", " ", str(text or "")).strip().lower()


_ARABIC_FOLD = str.maketrans({
    "\u0623": "\u0627", "\u0625": "\u0627", "\u0622": "\u0627", "\u0671": "\u0627",
    "\u0629": "\u0647", "\u0649": "\u064a", "\u0624": "\u0648", "\u0626": "\u064a",
    "\u06cc": "\u064a", "\u06a9": "\u0643",
})
_DIGITS = str.maketrans({**{chr(0x0660 + i): str(i) for i in range(10)},
                         **{chr(0x06F0 + i): str(i) for i in range(10)}})
_ARABIC_DIACRITICS = re.compile(r"[\u0610-\u061A\u064B-\u065F\u0670\u0640]")
_INVISIBLE = re.compile("[\u200B-\u200F\u202A-\u202E\u2066-\u2069\uFEFF\u00AD]")
_NON_WORD = re.compile(r"[\W_]+")


def fold_quote(text):
    """Normalize (NFKC, invisible chars, Arabic/Persian letters, digits, diacritics, punctuation) for quote checks."""
    cleaned = unicodedata.normalize("NFKC", str(text or ""))
    cleaned = _INVISIBLE.sub("", cleaned)
    cleaned = _ARABIC_DIACRITICS.sub("", cleaned).lower().translate(_ARABIC_FOLD).translate(_DIGITS)
    return _NON_WORD.sub(" ", cleaned).strip()


def quoted(quote, text, min_chars=3):
    """True when the quote really is in the text as whole words (Arabic/punctuation-aware): check against invented evidence."""
    folded_q = fold_quote(quote)
    if len(folded_q) < min_chars:
        return False
    return f" {folded_q} " in f" {fold_quote(text)} "
