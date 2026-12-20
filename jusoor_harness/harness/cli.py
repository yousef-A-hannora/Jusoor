"""
Command line for the agent tools. Prints JSON, so an agent (or a person)
can read the result directly.

  python -m harness.cli list
  python -m harness.cli inspect <url>
  python -m harness.cli html <snapshot> [--css "div.card"] [--from <source>]
  python -m harness.cli test <snapshot> <url> (--source <id> | --rules '<json>') [--from <source>]
  python -m harness.cli run <source_id> [--max-pages N] [--max-urls N] [--opt key=value ...]
  python -m harness.cli verify <source_id>
  python -m harness.cli stats <source_id>
  python -m harness.cli budget
  python -m harness.cli sql "<SELECT ...>"
  python -m harness.cli mcp-tools          (lists the Scrapling MCP tools we are connected to)
  python -m harness.cli ingest --file F --team T --source S [--mapping M.yaml] [--table T] [--dry-run]
  python -m harness.cli pipeline stage|run|status [--source yello_ae ...]   crawler rows -> data/staged -> warehouse
                                           (team data file -> company contract, see docs/data_submission_guide.md)

  Open-model agent (any OpenAI-compatible model; default Qwen on Hugging Face, see harness/agent.py):
  python -m harness.cli agent ping [--model M]
  python -m harness.cli agent scraper  --source <id> [--note "..."] [--model M] [--max-steps N] [--max-pages N]
  python -m harness.cli agent reviewer --source <id> [--note "<scraper report>"]
  python -m harness.cli agent pipeline --source <id> [--note "..."]    (scraper -> code checks -> reviewer)
  python -m harness.cli agent analyst  --note "<question about the warehouse>"
"""

import argparse
import asyncio
import json
import sys

from harness import tools
from harness.scrapling_mcp import ScraplingClient


def show(value):
    sys.stdout.write(json.dumps(value, ensure_ascii=False, indent=2, default=str) + "\n")


def parse_option(text):
    name, value = text.split("=", 1)
    if value.isdigit():
        return name, int(value)
    if value.lower() in ("true", "false"):
        return name, value.lower() == "true"
    if "," in value:
        return name, value.split(",")
    return name, value


async def scrapling_tools():
    async with ScraplingClient() as client:
        return await client.list_tools()


def main():
    parser = argparse.ArgumentParser(prog="harness")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("list")
    p = sub.add_parser("inspect")
    p.add_argument("url")
    p = sub.add_parser("html")
    p.add_argument("snapshot")
    p.add_argument("--css")
    p.add_argument("--from", dest="snapshot_source", default=tools.PROBE_SOURCE)
    p = sub.add_parser("test")
    p.add_argument("snapshot")
    p.add_argument("url")
    p.add_argument("--source")
    p.add_argument("--rules")
    p.add_argument("--from", dest="snapshot_source", default=tools.PROBE_SOURCE)
    p = sub.add_parser("run")
    p.add_argument("source_id")
    p.add_argument("--max-pages", type=int)
    p.add_argument("--max-urls", type=int)
    p.add_argument("--start-page", type=int, help="continue after the list pages already collected (1 = first)")
    p.add_argument("--opt", action="append", default=[])
    p = sub.add_parser("verify")
    p.add_argument("source_id")
    p = sub.add_parser("show", help="the full definition of one source")
    p.add_argument("source_id")
    p = sub.add_parser("test-detail", help="try company-page rules on a saved page")
    p.add_argument("snapshot")
    p.add_argument("url")
    p.add_argument("--fields", required=True, help='JSON {"field": "css"}')
    p.add_argument("--from", dest="snapshot_source", default=tools.PROBE_SOURCE)
    p = sub.add_parser("save-rules", help="the only way an agent changes a source (sources.agent.yaml)")
    p.add_argument("source_id")
    p.add_argument("--extract", required=True, help="list-page rules (JSON)")
    p.add_argument("--urls", help="JSON list of start URLs")
    p.add_argument("--pagination", help="JSON pagination object")
    p.add_argument("--detail", help='JSON {"link_field" or "url_template": ..., "fields": {...}, "max_per_page": N}')
    p.add_argument("--contract", choices=["company"])
    p.add_argument("--dedupe-key")
    p.add_argument("--title")
    p.add_argument("--signal")
    p.add_argument("--country")
    p.add_argument("--fetch", choices=["http", "browser"])
    p.add_argument("--timeout", type=int, help="seconds to wait for one page of this site (5-60)")
    p = sub.add_parser("rejected", help="first rejected records of a source")
    p.add_argument("source_id")
    p.add_argument("--limit", type=int, default=5)
    p = sub.add_parser("coverage", help="field fill rates and hints for missing fields")
    p.add_argument("source_id")
    p = sub.add_parser("health", help="last run vs the approved baseline")
    p.add_argument("source_id")
    p = sub.add_parser("approve", help="PEOPLE ONLY: approve an agent's rules for full runs (saves the baseline)")
    p.add_argument("source_id")
    p = sub.add_parser("tool", help="call any agent tool by name with JSON arguments (for agents without MCP)")
    p.add_argument("name")
    p.add_argument("--args", default="{}", help="JSON object of the tool's arguments")
    p.add_argument("--args-file", help="read the JSON arguments from this file (avoids shell quoting)")
    p = sub.add_parser("stats")
    p.add_argument("source_id")
    sub.add_parser("budget")
    p = sub.add_parser("sql")
    p.add_argument("query")
    sub.add_parser("mcp-tools")
    p = sub.add_parser("ingest", help="validate a team data file into the company contract")
    p.add_argument("--file", required=True)
    p.add_argument("--team", required=True)
    p.add_argument("--source", dest="submission", required=True)
    p.add_argument("--mapping")
    p.add_argument("--table")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--kind", choices=["companies", "signals"], default="companies")
    p.add_argument("--companies")
    p = sub.add_parser("pipeline", help="crawler insert pipeline: check new rows into data/staged, rebuild the warehouse")
    p.add_argument("pipeline_command", choices=["stage", "run", "status"])
    p.add_argument("--source", dest="pipeline_sources", action="append")
    p = sub.add_parser("agent")
    p.add_argument("agent_command", choices=["ping", "scraper", "reviewer", "pipeline", "analyst"])
    p.add_argument("--source")
    p.add_argument("--note", default="")
    p.add_argument("--model")
    p.add_argument("--reviewer-model")
    p.add_argument("--max-steps", type=int)
    p.add_argument("--max-pages", type=int)

    args = parser.parse_args()

    if args.command == "list":
        show(tools.list_sources())
    elif args.command == "inspect":
        show(asyncio.run(tools.inspect_url(args.url)))
    elif args.command == "html":
        show(tools.show_snapshot_html(args.snapshot, css=args.css, snapshot_source=args.snapshot_source))
    elif args.command == "test":
        show(tools.test_extract(args.snapshot, args.url, rules=args.rules, source_id=args.source,
                                snapshot_source=args.snapshot_source))
    elif args.command == "run":
        options = {}
        for text in args.opt:
            name, value = parse_option(text)
            options[name] = value
        show(asyncio.run(tools.run_source(args.source_id, max_pages=args.max_pages, max_urls=args.max_urls,
                                          start_page=args.start_page, **options)))
    elif args.command == "verify":
        show(tools.verify_source(args.source_id))
    elif args.command == "stats":
        show(tools.source_stats(args.source_id))
    elif args.command == "show":
        show(tools.show_source(args.source_id))
    elif args.command == "test-detail":
        show(tools.test_detail(args.snapshot, args.url, args.fields, snapshot_source=args.snapshot_source))
    elif args.command == "save-rules":
        show(tools.save_rules(args.source_id, args.extract, urls_json=args.urls, pagination_json=args.pagination,
                              detail_json=args.detail, contract=args.contract, dedupe_key=args.dedupe_key,
                              title=args.title, signal=args.signal, country=args.country, fetch=args.fetch,
                              timeout=args.timeout))
    elif args.command == "rejected":
        show(tools.read_rejected(args.source_id, args.limit))
    elif args.command == "coverage":
        show(tools.field_coverage(args.source_id))
    elif args.command == "health":
        show(tools.source_health(args.source_id))
    elif args.command == "approve":
        show(tools.approve(args.source_id))
    elif args.command == "tool":
        from harness import agent_tools
        if args.args_file:
            with open(args.args_file, encoding="utf-8") as handle:
                tool_args = json.load(handle)
        else:
            tool_args = json.loads(args.args)
        show(asyncio.run(agent_tools.execute(args.name, tool_args, "scraper", via="cli")))
    elif args.command == "budget":
        show(tools.budget())
    elif args.command == "sql":
        show(tools.warehouse_sql(args.query))
    elif args.command == "mcp-tools":
        show(asyncio.run(scrapling_tools()))
    elif args.command == "ingest":
        from harness import ingest
        argv = ["--file", args.file, "--team", args.team, "--source", args.submission]
        if args.mapping:
            argv += ["--mapping", args.mapping]
        if args.table:
            argv += ["--table", args.table]
        if args.dry_run:
            argv.append("--dry-run")
        argv += ["--kind", args.kind]
        if args.companies:
            argv += ["--companies", args.companies]
        sys.exit(ingest.main(argv))
    elif args.command == "pipeline":
        from harness import pipeline
        argv = [args.pipeline_command]
        for source_id in args.pipeline_sources or []:
            argv += ["--source", source_id]
        sys.exit(pipeline.main(argv))
    elif args.command == "agent":
        from harness import agent
        if args.agent_command in ("scraper", "reviewer", "pipeline") and not args.source:
            parser.error("agent " + args.agent_command + " needs --source")
        show(agent.run(args.agent_command, source_id=args.source, note=args.note, model=args.model,
                       reviewer_model=args.reviewer_model, max_steps=args.max_steps, max_pages=args.max_pages))


if __name__ == "__main__":
    main()
