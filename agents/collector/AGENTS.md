# Jusoor data harness: instructions for AI agents

Read by Claude Code (through CLAUDE.md), Devin, Antigravity, Codex and any agent that reads AGENTS.md.
The harness works the same for every agent: the same tools, the same checks, the same approval step.

## What you may do here
- Set up or repair a company directory as a source: follow `agents/site_setup.md`.
- Look at data: `warehouse_sql` (read only), `source_stats`, `field_coverage`, `source_health`.
- Review another agent's work: `agents/reviewer.md`.
Always read `agents/RULES.md` first. The rules there are enforced in code too.

## Never
- Edit `sources.yaml`, `sources.agent.yaml`, `data/` or `warehouse/` files by hand. Change sources only with `save_rules`.
- Run `python -m harness.cli approve ...`: approving full runs is a person's decision.
- Bypass robots.txt, a block, a CAPTCHA or Cloudflare; pretend to be a browser; store personal data beyond
  the decision-maker rule (RULES.md rule 1).
- Put keys in code or in a commit. Keys live in `.env` (ignored by git).
- Type company data yourself or report a number that did not come from a tool result.

## Connecting your agent to the tools
Option A, MCP (Claude Code, Antigravity, Cursor, Devin MCP, any MCP client). A stdio server:
```json
{
  "jusoor": {
    "command": "<repo>/.venv/Scripts/python.exe",
    "args": ["-m", "harness.server"],
    "env": {
      "PYTHONPATH": "<repo>/agents/collector",
      "PYTHONIOENCODING": "utf-8",
      "SCRAPLING_MCP_COMMAND": "<repo>/.venv/Scripts/scrapling.exe"
    }
  }
}
```
(Linux / macOS: `.venv/bin/python` and `.venv/bin/scrapling`.) Claude Code reads it from `<repo>/.mcp.json`;
Antigravity from its MCP settings (`mcp_config.json`); Devin from its MCP settings, or use option B.

Option B, shell only (any agent that can run commands), from `agents/collector/` with `PYTHONPATH=.`:
```
python -m harness.cli tool <tool_name> --args '{"source_id": "..."}'
python -m harness.cli tool inspect_url --args '{"url": "https://..."}'
```
Same tool names and arguments as MCP. Shortcuts: `show`, `inspect`, `html`, `test`, `test-detail`,
`save-rules`, `run`, `verify`, `coverage`, `health`, `rejected`, `stats` (`python -m harness.cli -h`).

Option C, an open model (Qwen on Hugging Face, any OpenAI-compatible API) driving the same tools:
`python -m harness.cli agent scraper --source <id>` (see README, "Open-model version").

## Claude Code
The subagent `jusoor-site-builder` (model: Haiku, `.claude/agents/` in the repo root) runs `agents/site_setup.md`.
Ask Claude Code: "use jusoor-site-builder to set up <url> as source <id>".

## How the pieces fit
agent writes rules (save_rules) -> trial run (5 list pages, 10 company pages each) -> verify + field_coverage ->
person approves (`approve`, saves a health baseline) -> full runs by code, no model -> pipeline stage (verify on the
list page AND the company page, contract cleaning) -> warehouse (gold / silver / bronze, `source_url` on every record) ->
every run is compared with the baseline: when the site changes the source is marked `needs_repair` and stops
until an agent repairs the rules and a person approves again.

## Tests (no internet, no model, temporary folders)
`python -m tests.test_dynamic_source`, `python -m tests.test_pipeline`, `python -m tests.test_ingest`, `python -m tests.test_agent`,
`python -m tests.test_collector`, `python -m tests.test_directory_import`, `python -m tests.test_yello`
