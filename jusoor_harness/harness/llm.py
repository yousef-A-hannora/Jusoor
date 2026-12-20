"""
Model-neutral chat client (no vendor SDK, Python standard library only).

Speaks the OpenAI-compatible "chat/completions" API, which almost every
model host offers:
    Hugging Face Inference Providers   https://router.huggingface.co/v1   (default)
    Ollama (local)                     http://localhost:11434/v1
    vLLM / LM Studio / llama.cpp       http://localhost:8000/v1 ...
    OpenRouter, Groq, Together ...     their /v1 URL

Two ways to call tools, because open models differ:
    native   the API's "tools" field (model returns tool_calls)
    json     the tools are described in the prompt and the model answers
             with one JSON object: {"tool": "...", "arguments": {...}}
             or {"final": "..."}
    auto     native first; if the host rejects "tools", switch to json.
             Tool calls that a model writes as text (<tool_call>{...}</tool_call>,
             a ```json block ...) are also understood.
"""

import json
import re
import time
import urllib.error
import urllib.request

from harness import config


class LLMError(Exception):
    pass


class ToolsNotSupported(LLMError):
    pass


def strip_thinking(text):
    """Remove <think>...</think> blocks that reasoning models (Qwen, DeepSeek ...) put in the answer."""
    if not text:
        return ""
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.S)
    if "</think>" in text:                      # opening tag was in the prompt template
        text = text.split("</think>", 1)[1]
    return text.strip()


def find_json_objects(text):
    """Every top-level {...} object in a text, in order (handles strings and nesting)."""
    found = []
    depth = 0
    start = None
    in_string = False
    escape = False
    for index, char in enumerate(text):
        if in_string:
            if escape:
                escape = False
            elif char == "\\":
                escape = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == "{":
            if depth == 0:
                start = index
            depth = depth + 1
        elif char == "}" and depth > 0:
            depth = depth - 1
            if depth == 0:
                try:
                    found.append(json.loads(text[start:index + 1]))
                except ValueError:
                    pass
    return found


def parse_text_action(text):
    """Read a tool call or a final answer that a model wrote as text.

    Returns {"tool": name, "arguments": {...}} or {"final": "..."} or None.
    """
    text = strip_thinking(text)
    for item in find_json_objects(text):
        if not isinstance(item, dict):
            continue
        if "final" in item and isinstance(item["final"], str):
            return {"final": item["final"]}
        name = item.get("tool") or item.get("name") or item.get("function")
        if isinstance(name, dict):                         # {"function": {"name":..., "arguments":...}}
            item = name
            name = item.get("name")
        if isinstance(name, str) and name:
            arguments = item.get("arguments", item.get("parameters", item.get("args", {})))
            if isinstance(arguments, str):
                try:
                    arguments = json.loads(arguments)
                except ValueError:
                    arguments = {}
            if not isinstance(arguments, dict):
                arguments = {}
            return {"tool": name, "arguments": arguments}
    return None


class ChatModel:
    def __init__(self, model=None, base_url=None, api_key=None, tool_mode=None,
                 temperature=None, max_tokens=None, timeout=None):
        self.model = model or config.LLM_MODEL
        self.base_url = (base_url or config.LLM_BASE_URL).rstrip("/")
        self.api_key = api_key if api_key is not None else config.LLM_API_KEY
        self.tool_mode = tool_mode or config.LLM_TOOL_MODE
        self.temperature = config.LLM_TEMPERATURE if temperature is None else temperature
        self.max_tokens = max_tokens or config.LLM_MAX_TOKENS
        self.timeout = timeout or config.LLM_TIMEOUT
        self.usage = {"prompt_tokens": 0, "completion_tokens": 0, "calls": 0}
        if self.tool_mode not in ("auto", "native", "json"):
            raise LLMError("LLM_TOOL_MODE must be auto, native or json")

    def describe(self):
        return {"model": self.model, "base_url": self.base_url, "tool_mode": self.tool_mode,
                "api_key_set": self.api_key != ""}

    # ---- HTTP ----
    def post(self, body, retries=4):
        data = json.dumps(body).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = "Bearer " + self.api_key
        last_error = ""
        for attempt in range(retries):
            request = urllib.request.Request(self.base_url + "/chat/completions", data=data,
                                             headers=headers, method="POST")
            try:
                with urllib.request.urlopen(request, timeout=self.timeout) as response:
                    return json.loads(response.read().decode("utf-8"))
            except urllib.error.HTTPError as error:
                detail = error.read().decode("utf-8", "replace")[:800]
                last_error = "HTTP " + str(error.code) + ": " + detail
                if error.code in (429, 500, 502, 503, 504):
                    time.sleep(min(60, 5 * (2 ** attempt)))
                    continue
                if error.code == 402:
                    raise LLMError(last_error + " | The host wants credits. Free options: run the model locally "
                                   "(Ollama: LLM_BASE_URL=http://host.docker.internal:11434/v1, LLM_API_KEY=ollama, "
                                   "LLM_MODEL=<local tag>) or use another host's free tier.")
                if error.code in (401, 403):
                    raise LLMError(last_error + " | Check LLM_API_KEY / HF_TOKEN (the HF token needs the "
                                   "'Make calls to Inference Providers' permission).")
                lowered = detail.lower()
                if error.code in (400, 422) and "tool" in lowered and "tools" in body:
                    raise ToolsNotSupported(last_error)
                raise LLMError(last_error)
            except (urllib.error.URLError, TimeoutError, ConnectionError) as error:
                last_error = "network: " + str(error)
                time.sleep(min(60, 5 * (2 ** attempt)))
        raise LLMError(last_error)

    # ---- one turn ----
    def chat(self, messages, tools=None):
        """Send the conversation; return {"text", "tool_calls": [{"id","name","arguments"}], "raw_message"}."""
        body = {"model": self.model, "messages": messages, "temperature": self.temperature,
                "max_tokens": self.max_tokens}
        use_native = tools and self.tool_mode in ("auto", "native")
        if use_native:
            body["tools"] = tools
            body["tool_choice"] = "auto"
        try:
            result = self.post(body)
        except ToolsNotSupported:
            if self.tool_mode == "native":
                raise
            self.tool_mode = "json"                 # remember for the rest of the run
            return {"switch_to_json": True, "text": "", "tool_calls": [], "raw_message": None}

        usage = result.get("usage") or {}
        self.usage["prompt_tokens"] = self.usage["prompt_tokens"] + (usage.get("prompt_tokens") or 0)
        self.usage["completion_tokens"] = self.usage["completion_tokens"] + (usage.get("completion_tokens") or 0)
        self.usage["calls"] = self.usage["calls"] + 1

        choices = result.get("choices") or []
        if not choices:
            raise LLMError("no choices in response: " + json.dumps(result)[:500])
        message = choices[0].get("message") or {}
        calls = []
        for index, call in enumerate(message.get("tool_calls") or []):
            function = call.get("function") or {}
            arguments = function.get("arguments") or "{}"
            if isinstance(arguments, str):
                try:
                    arguments = json.loads(arguments) if arguments.strip() else {}
                except ValueError:
                    arguments = {"_unparsed": arguments}
            calls.append({"id": call.get("id") or ("call_" + str(index)),
                          "name": function.get("name", ""), "arguments": arguments})
        return {"text": strip_thinking(message.get("content") or ""), "tool_calls": calls,
                "raw_message": message}

    def ping(self):
        reply = self.chat([{"role": "user", "content": "Reply with the single word: ready"}])
        return {"ok": True, "reply": reply["text"][:200], **self.describe(), "usage": self.usage}
