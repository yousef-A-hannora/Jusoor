"""
Source definitions: sources.yaml (written by people) + sources.agent.yaml (rules an agent saved).

Any agent (Claude Code, Devin, Antigravity, the open-model loop) changes a source only through
save_rules() below, never by editing a file. Rules an agent saves:
  - go to sources.agent.yaml, never to sources.yaml
  - start as approved: false. Until a person runs `python -m harness.cli approve <source>`, a source
    can only be run on a few trial pages (config.AGENT_MAX_PAGES)
  - with `contract: company`, every field must be a company contract field
    (schema/company_record.schema.json); such a source is gated: its rows reach the warehouse only
    through harness/pipeline.py

Light module (yaml only): warehouse/build.py and harness/pipeline.py import it too.
"""

import json
import os
import time

import yaml

from harness import config

# Keys an agent may set for a source (in sources.agent.yaml, never in sources.yaml)
AGENT_KEYS = ["title", "signal", "country", "fetch", "urls", "pagination", "extract", "detail", "contract",
              "dedupe_key", "context_fields", "required_fields", "approved", "timeout"]

# company contract fields (schema/company_record.schema.json); collected_at is set by the harness
CONTRACT_FIELDS = ["source_record_id", "company_name", "country", "city", "address", "lat", "lon", "industry",
                   "cr_or_700_number", "trade_license_no", "website", "domain", "email", "phone", "company_stage",
                   "head_count", "description", "source_url"]
CONTRACTS = ["company"]


def load_overlay():
    if not os.path.exists(config.AGENT_SOURCES_FILE):
        return {}
    with open(config.AGENT_SOURCES_FILE, encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def write_overlay(overlay):
    """Written to a temporary file and moved into place, so a reader (the collector) never sees half a file."""
    tmp = config.AGENT_SOURCES_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write("# Written through save_rules (harness/sources.py) by an agent. Review before approving:\n")
        f.write("#   python -m harness.cli approve <source>\n")
        f.write("# Overlays sources.yaml; a source with contract: company is gated (harness/pipeline.py).\n")
        yaml.safe_dump(overlay, f, allow_unicode=True, sort_keys=False)
    for attempt in range(20):
        try:
            os.replace(tmp, config.AGENT_SOURCES_FILE)
            return
        except PermissionError:          # Windows: the file is open in a reader for a moment
            time.sleep(0.25)
    os.replace(tmp, config.AGENT_SOURCES_FILE)


def load_sources():
    """sources.yaml, plus the rules agents saved in sources.agent.yaml (overlay, reviewable, never mixed in)."""
    with open(config.SOURCES_FILE, encoding="utf-8") as f:
        sources = yaml.safe_load(f) or {}
    for source_id, entry in load_overlay().items():
        entry = entry or {}
        if source_id in sources:
            if sources[source_id].get("kind") != "web":
                continue                     # agents only change web sources
            merged = dict(sources[source_id])
            for key in AGENT_KEYS:
                if key in entry and key != "title":
                    merged[key] = entry[key]
        else:
            merged = {"group": "agent", "kind": "web"}
            for key in AGENT_KEYS:
                if key in entry:
                    merged[key] = entry[key]
        merged["rules_from"] = "sources.agent.yaml"
        if merged.get("contract") == "company":
            merged["gate"] = True            # contract sources reach the warehouse only through the pipeline
        sources[source_id] = merged
    return sources


def is_agent_source(spec):
    return spec.get("rules_from") == "sources.agent.yaml"


def trial_only(spec):
    """Agent rules a person has not approved yet: only a few trial pages may be run."""
    return is_agent_source(spec) and not spec.get("approved")


def parse_json_arg(value, name):
    if value is None or value == "":
        return None
    if isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(value)
    except ValueError as error:
        raise ValueError(name + " is not valid JSON: " + str(error))


def field_names(extract, detail):
    names = list((extract or {}).get("fields", {}) or {})
    names += list((detail or {}).get("fields", {}) or {})
    return names


def check_contract_fields(extract, detail):
    """Errors for a contract: company source (empty list = fine)."""
    errors = []
    if (extract or {}).get("mode", "selectors") != "selectors":
        errors.append("a contract source needs extract mode 'selectors'")
    helper = (detail or {}).get("link_field")
    for name in field_names(extract, detail):
        if name == helper:
            continue
        if name not in CONTRACT_FIELDS:
            errors.append("field '" + name + "' is not a company contract field (allowed: " +
                          ", ".join(CONTRACT_FIELDS) + "; plus detail.link_field)")
    if "company_name" not in field_names(extract, detail):
        errors.append("a contract source must extract company_name")
    return errors


def check_detail(detail, extract):
    if detail is None:
        return []
    errors = []
    if not isinstance(detail, dict):
        return ["detail_json must be an object: {link_field or url_template, fields, max_per_page}"]
    list_fields = (extract or {}).get("fields") or {}
    link = detail.get("link_field")
    template = detail.get("url_template")
    if link and template:
        errors.append("detail takes link_field OR url_template, not both")
    elif template:
        # for sites that load a company's details by script from a URL built from its id,
        # e.g. "https://site/get-listing-data/{source_record_id}"
        names = [part.split("}")[0] for part in str(template).split("{")[1:]]
        if not str(template).startswith(("http://", "https://", "/")) or not names:
            errors.append("detail.url_template must be a URL (or /path) with {list_field} parts")
        for name in names:
            if name not in list_fields:
                errors.append("detail.url_template part {" + name + "} is not a field of the list-page extract rules")
    elif not link:
        errors.append("detail needs link_field (the list-page field with each company's page URL) "
                      "or url_template (a URL built from list fields, e.g. .../{source_record_id})")
    elif link not in list_fields:
        errors.append("detail.link_field '" + str(link) + "' is not a field of the list-page extract rules")
    if not isinstance(detail.get("fields"), dict) or not detail.get("fields"):
        errors.append("detail needs fields: {name: css}")
    if "max_per_page" in detail and (not isinstance(detail["max_per_page"], int) or detail["max_per_page"] < 1):
        errors.append("detail.max_per_page must be a positive whole number")
    return errors


def save_rules(source_id, extract_json, urls_json=None, pagination_json=None, detail_json=None, contract=None,
               dedupe_key=None, title=None, signal=None, country=None, fetch=None, timeout=None):
    """The only way an agent changes a source. Resets approval: changed rules need a person's OK again."""
    if not source_id or not source_id.replace("_", "").isalnum() or source_id.startswith("_") \
            or source_id != source_id.lower():
        return {"error": "source_id must be lower-case letters, digits and _ only"}
    if source_id.startswith(("team_", "signals_team_")):
        return {"error": "team_ and signals_team_ names are kept for team submissions"}
    sources = load_sources()
    existing = sources.get(source_id)
    if existing is not None and existing.get("kind") != "web":
        return {"error": source_id + " is a " + str(existing.get("kind")) + " source; agents only edit web sources"}
    try:
        extract = parse_json_arg(extract_json, "extract_json")
        urls = parse_json_arg(urls_json, "urls_json")
        pagination = parse_json_arg(pagination_json, "pagination_json")
        detail = parse_json_arg(detail_json, "detail_json")
    except ValueError as error:
        return {"error": str(error)}
    if not isinstance(extract, dict) or "mode" not in extract:
        return {"error": "extract_json must be an object with a 'mode' key"}
    if urls is None and existing is None:
        return {"error": "a new source needs urls_json"}
    if urls is not None:
        url_list = urls if isinstance(urls, list) else [urls.get("template", "")] if isinstance(urls, dict) else []
        if not url_list:
            return {"error": "urls_json must be a list of URLs or a {template, vars} object"}
        for url in url_list:
            if not isinstance(url, str) or not url.startswith(("http://", "https://")):
                return {"error": "every URL must start with http:// or https://"}
    if existing is None and (not title or not signal):
        return {"error": "a new source needs title and signal"}
    if contract not in (None, "") and contract not in CONTRACTS:
        return {"error": "contract must be one of: " + ", ".join(CONTRACTS)}
    if fetch not in (None, "", "http", "browser"):
        return {"error": "fetch must be 'http' or 'browser'"}
    if timeout not in (None, ""):
        try:
            timeout = int(timeout)
        except (TypeError, ValueError):
            return {"error": "timeout must be whole seconds"}
        if not 5 <= timeout <= 60:
            return {"error": "timeout must be 5 to 60 seconds (seconds to wait for one page of this site)"}
    errors = check_detail(detail, extract)
    if contract == "company":
        errors += check_contract_fields(extract, detail)
        if not country and not (existing or {}).get("country") and "country" not in field_names(extract, detail):
            errors.append("a contract source needs country (EG, SA, AE, KW ...) or a country field")
    if errors:
        return {"error": "; ".join(errors)}

    entry = {"extract": extract}
    if urls is not None:
        entry["urls"] = urls
    if pagination is not None:
        entry["pagination"] = pagination
    if detail is not None:
        entry["detail"] = detail
    for key, value in (("contract", contract), ("dedupe_key", dedupe_key), ("title", title), ("signal", signal),
                       ("country", country), ("fetch", fetch), ("timeout", timeout)):
        if value:
            entry[key] = value
    entry["approved"] = False
    overlay = load_overlay()
    overlay[source_id] = entry
    write_overlay(overlay)
    return {"saved": source_id, "file": "sources.agent.yaml", "new_source": existing is None, "approved": False,
            "next": "run_source on a few trial pages, verify_source, field_coverage; a person approves the full run"}


def set_approved(source_id, approved=True):
    overlay = load_overlay()
    if source_id not in overlay:
        return {"error": source_id + " has no agent rules in sources.agent.yaml"}
    overlay[source_id]["approved"] = bool(approved)
    write_overlay(overlay)
    return {"source": source_id, "approved": bool(approved)}
