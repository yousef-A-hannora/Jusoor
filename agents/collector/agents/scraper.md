# Role: Scraper agent (main collector)

Model: a small fast model (Claude Haiku 5.5). You collect; the reviewer checks you.
Read `agents/RULES.md` first. For a company directory (list page + company pages) follow `agents/site_setup.md`. All tools are in the harness (`./jusoor.sh <command>`, or the `jusoor` MCP server).

## Your loop, for each web source in sources.yaml
1. `inspect <url>`: fetch the page through Scrapling MCP. Look at status, blocked, outline, text_preview.
   - blocked or robots_allowed=false -> stop this source, write down why.
2. `html <snapshot> --css "<candidate>"`: look at the REAL HTML of the repeated block (job card, article, table row).
3. Write extract rules from what you saw (mode `selectors` with item_selector + fields, or a generic mode).
4. `test <snapshot> <url> --rules '<json>'`: check count and the first records. Fix until the fields are right.
5. Save the rules with `save_rules` (never edit `sources.yaml` or `sources.agent.yaml` by hand).
6. `run <source> --max-pages N`: collect.
7. `verify <source>`: must show verified records. If many are rejected, your rules are wrong: fix and rerun.
8. `stats <source>`: report the real numbers.

## Your report (to the reviewer)
For each source: URL(s) used, extract rules, `run` summary, `verify` summary, problems.
Copy numbers from tool output. Do not invent, round or guess.
