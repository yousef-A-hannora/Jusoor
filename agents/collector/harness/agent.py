"""
Open-model agent loop: runs the scraper / reviewer roles with ANY chat model
(Qwen on Hugging Face by default) instead of Claude subagents.

    python -m harness.cli agent ping
    python -m harness.cli agent scraper --source listed_dfm
    python -m harness.cli agent reviewer --source listed_dfm
    python -m harness.cli agent pipeline --source listed_dfm     (scraper -> checks -> reviewer)

Every run writes a full transcript to data/reports/agent_<role>_<source>_<time>.jsonl
and ends with a code check of the model's final report:
  - every number in the report must appear in some tool output of the run
    (numbers the model did not get from a tool are flagged as unsupported)
  - for the scraper, the harness itself re-runs verify_source + source_stats
    and puts the real numbers next to the model's report
"""

import asyncio
import datetime
import json
import os
import re

from harness import agent_tools
from harness import config
from harness import llm
from harness import tools

ROLE_FILES = {"scraper": "scraper_open.md", "reviewer": "reviewer_open.md", "analyst": "analyst_open.md"}

JSON_PROTOCOL = """
## How to call tools (text protocol)
Answer with exactly ONE JSON object and nothing else.
To call a tool:   {"tool": "<name>", "arguments": {...}}
When finished:    {"final": "<your report>"}
After each tool call you get a message starting with TOOL RESULT. Then decide the next step.

Tools:
"""


def read_prompt(name):
    with open(os.path.join(config.AGENT_PROMPT_DIR, name), encoding="utf-8") as f:
        return f.read()


def system_prompt(role, json_mode):
    text = read_prompt("RULES.md") + "\n\n" + read_prompt(ROLE_FILES[role])
    if json_mode:
        text = text + "\n" + JSON_PROTOCOL + agent_tools.tools_as_text(role)
    return text


def numbers_in(text):
    """Numbers that carry meaning (ignore 1-digit counters like 'step 1' and years in URLs are kept)."""
    found = set()
    for match in re.findall(r"(?<![\w.])\d[\d,]*(?:\.\d+)?", text):
        clean = match.replace(",", "")
        if clean.endswith("."):
            clean = clean[:-1]
        if len(clean.replace(".", "")) >= 2:
            found.add(clean)
    return found


def unsupported_numbers(report, tool_texts):
    """Numbers in the final report that no tool output contained."""
    seen = set()
    for text in tool_texts:
        seen = seen | numbers_in(text)
    allowed = numbers_in(" ".join([str(config.BUDGET_MB), str(config.AGENT_MAX_PAGES)]))
    missing = []
    for number in sorted(numbers_in(report)):
        variants = {number, number.rstrip("0").rstrip(".") if "." in number else number}
        if not (variants & (seen | allowed)):
            missing.append(number)
    return missing


def trim_context(messages, limit):
    """Shorten old tool results when the conversation gets too long for a small model."""
    total = sum(len(str(m.get("content") or "")) for m in messages)
    index = 2
    while total > limit and index < len(messages) - 6:
        message = messages[index]
        is_result = message.get("role") == "tool" or str(message.get("content", "")).startswith("TOOL RESULT")
        if is_result and len(message["content"]) > 300:
            total = total - len(message["content"]) + 120
            message["content"] = message["content"][:100] + " ...[old result trimmed]"
        index = index + 1
    return messages


class Transcript:
    def __init__(self, role, source_id):
        os.makedirs(config.REPORT_DIR, exist_ok=True)
        stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        self.path = os.path.join(config.REPORT_DIR, "agent_" + role + "_" + (source_id or "all") + "_" + stamp + ".jsonl")

    def write(self, kind, **data):
        row = {"t": datetime.datetime.now(datetime.timezone.utc).isoformat(), "kind": kind}
        row.update(data)
        with open(self.path, "a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False, default=str) + "\n")


async def run_agent(role, task, source_id=None, model=None, max_steps=None, max_pages=None, echo=True):
    chat = llm.ChatModel(model=model)
    log = Transcript(role, source_id)
    steps = max_steps or config.AGENT_MAX_STEPS
    json_mode = chat.tool_mode == "json"
    messages = [{"role": "system", "content": system_prompt(role, json_mode)},
                {"role": "user", "content": task}]
    log.write("start", role=role, source=source_id, task=task, llm=chat.describe())
    tool_texts = []
    tool_count = {}
    final = None
    bad_turns = 0

    def say(text):
        if echo:
            print(text, flush=True)

    for step in range(1, steps + 1):
        trim_context(messages, config.AGENT_CONTEXT_CHARS)
        specs = None if json_mode else agent_tools.tool_specs(role)
        reply = chat.chat(messages, tools=specs)
        if reply.get("switch_to_json"):
            json_mode = True
            messages[0]["content"] = system_prompt(role, True)
            log.write("switch", note="host rejected native tools; using the JSON text protocol")
            say("[agent] host has no native tool calling -> JSON text protocol")
            reply = chat.chat(messages, tools=None)

        calls = reply["tool_calls"]
        text = reply["text"]
        if not calls:
            action = llm.parse_text_action(text)
            if action and "tool" in action:
                calls = [{"id": "text_" + str(step), "name": action["tool"], "arguments": action["arguments"],
                          "from_text": True}]
            elif action and "final" in action:
                final = action["final"]
            elif text and not json_mode:
                final = text                        # native mode: plain text = the model is done
            elif text:
                bad_turns = bad_turns + 1
                log.write("bad_turn", text=text[:2000])
                if bad_turns >= 3:
                    final = text
                else:
                    messages.append({"role": "assistant", "content": text})
                    messages.append({"role": "user", "content": "Answer with ONE JSON object: a tool call or {\"final\": ...}."})
                    continue
            else:
                bad_turns = bad_turns + 1
                if bad_turns >= 3:
                    final = "(the model returned empty answers)"
                else:
                    messages.append({"role": "user", "content": "Continue: call a tool, or give your final report."})
                    continue

        if final is not None:
            log.write("final", step=step, text=final)
            break

        # Record the assistant turn in the form the host expects
        native_calls = [c for c in calls if not c.get("from_text")]
        if native_calls:
            messages.append({"role": "assistant", "content": text or None, "tool_calls": [
                {"id": c["id"], "type": "function",
                 "function": {"name": c["name"], "arguments": json.dumps(c["arguments"], ensure_ascii=False)}}
                for c in native_calls]})
        else:
            messages.append({"role": "assistant", "content": text or json.dumps(
                {"tool": calls[0]["name"], "arguments": calls[0]["arguments"]}, ensure_ascii=False)})

        for call in calls:
            say("[" + role + " " + str(step) + "] " + call["name"] + " " + json.dumps(call["arguments"], ensure_ascii=False)[:200])
            result = await agent_tools.execute(call["name"], call["arguments"], role, max_pages_cap=max_pages)
            result_text = agent_tools.to_text(result)
            tool_texts.append(json.dumps(result, ensure_ascii=False, default=str))
            tool_count[call["name"]] = tool_count.get(call["name"], 0) + 1
            log.write("tool", step=step, name=call["name"], arguments=call["arguments"], result=result)
            if call.get("from_text"):
                messages.append({"role": "user", "content": "TOOL RESULT (" + call["name"] + "): " + result_text})
                break                               # text protocol: one call per turn
            messages.append({"role": "tool", "tool_call_id": call["id"], "content": result_text})
    else:
        final = "(stopped: reached the step limit of " + str(steps) + ")"
        log.write("final", step=steps, text=final)

    check = {"unsupported_numbers": unsupported_numbers(final, tool_texts), "tools_used": tool_count}
    if role == "scraper" and source_id and source_id in tools.load_sources():
        stats = tools.source_stats(source_id)
        check["harness_verify"] = tools.verify_source(source_id) if stats["jsonl_records"] else None
        check["harness_stats"] = {"jsonl_records": stats["jsonl_records"], "parquet_rows": stats["parquet_rows"],
                                  "size_mb": stats["size_mb"]}
    check["usage"] = chat.usage
    log.write("check", **check)
    return {"role": role, "source": source_id, "model": chat.model, "report": final, "check": check,
            "transcript": os.path.relpath(log.path, config.ROOT)}


def scraper_task(source_id, note=""):
    sources = tools.load_sources()
    if source_id in sources:
        text = ("Collect the web source '" + source_id + "'. Start with show_source to read its entry, "
                "then follow your loop. If its extract rules already work (test_extract on a fresh inspect_url), "
                "you may keep them.")
    else:
        text = ("Add a NEW web source with id '" + source_id + "'. " + (note or "")
                + " Find the page, write rules from real HTML, save them with save_rules, then run and verify.")
    if note and source_id in sources:
        text = text + " Extra instructions: " + note
    return text


def reviewer_task(source_id, scraper_report=None):
    text = "Review the source '" + source_id + "'. Measure everything yourself with the tools."
    if scraper_report:
        text = text + "\n\nThe scraper's report (do not trust it, check it):\n" + scraper_report
    return text


async def pipeline(source_id, note="", model=None, reviewer_model=None, max_steps=None, max_pages=None):
    scraper = await run_agent("scraper", scraper_task(source_id, note), source_id, model=model,
                              max_steps=max_steps, max_pages=max_pages)
    report = scraper["report"]
    if scraper["check"]["unsupported_numbers"]:
        report = report + "\n\n[harness note] numbers in this report that no tool returned: " + \
            ", ".join(scraper["check"]["unsupported_numbers"])
    reviewer = await run_agent("reviewer", reviewer_task(source_id, report), source_id,
                               model=reviewer_model or config.LLM_REVIEWER_MODEL, max_steps=max_steps)
    return {"scraper": scraper, "reviewer": reviewer}


def ping(model=None):
    return llm.ChatModel(model=model).ping()


def run(command, source_id=None, note="", model=None, reviewer_model=None, max_steps=None, max_pages=None):
    if command == "ping":
        return ping(model)
    if command == "pipeline":
        return asyncio.run(pipeline(source_id, note, model, reviewer_model, max_steps, max_pages))
    if command == "scraper":
        return asyncio.run(run_agent("scraper", scraper_task(source_id, note), source_id, model=model,
                                     max_steps=max_steps, max_pages=max_pages))
    if command == "reviewer":
        return asyncio.run(run_agent("reviewer", reviewer_task(source_id, note or None), source_id,
                                     model=reviewer_model or model or config.LLM_REVIEWER_MODEL, max_steps=max_steps))
    if command == "analyst":
        return asyncio.run(run_agent("analyst", note, None, model=model, max_steps=max_steps))
    raise ValueError("unknown agent command " + command)
