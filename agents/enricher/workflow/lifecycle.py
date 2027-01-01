"""Derive per-host outcomes from observations, including older traces with missing stages."""

from agents.enricher.rules.normalize import normalize_domain
from agents.enricher.rules.quality import channel


def lifecycle(records, trace, evidence):
    hosts = {}

    def candidate(url):
        host = normalize_domain(url)
        if not host:
            return None
        return hosts.setdefault(
            host,
            dict(
                domain=host,
                discovered=False,
                discovery_source=None,
                queries=[],
                channel=channel(url),
                eligible=None,
                rank=None,
                visit_attempted=False,
                dns=None,
                robots=None,
                fetch_success=None,
                identity_status="insufficient_evidence",
                ownership_status="unverified",
                accepted=False,
                rejection_stage=None,
                rejection_reasons=[],
                positive_signals=[],
                negative_signals=[],
                evidence_ids=[],
                relationship="UNKNOWN",
                pages=[],
                rankings=[],
            ),
        )

    for rec in records:
        url = rec.get("canonical_url") or rec.get("resolved_url") or rec.get("raw_url")
        row = candidate(url)
        if not row:
            continue
        if "ranking" in rec:
            score = rec["ranking"]
            row["discovered"] = True
            row["discovery_source"] = "search"
            if rec.get("query") and rec["query"] not in row["queries"]:
                row["queries"].append(rec["query"])
            row["rankings"].append(dict(url=url, rank=rec.get("position"), **score))
            if rec.get("position"):
                row["rank"] = min(row["rank"] or rec["position"], rec["position"])
            row["eligible"] = bool(row["eligible"] or score["decision"] == "eligible")
            if score["decision"] != "eligible":
                row["rejection_reasons"].append(score["decision"])
        if rec.get("dns"):
            row.update(discovered=True, eligible=True)
            row["dns"] = rec["dns"]
            if row["dns"] != "resolved":
                row["rejection_stage"] = "dns"
                row["rejection_reasons"].append(row["dns"])
        d = rec.get("decision")
        if not d:
            continue
        ok = d["decision"].startswith("verified")
        row["positive_signals"].extend(d.get("signals", []))
        negatives = [
            k for k in ("parked", "name_conflict", "branch_conflict") if d.get(k)
        ]
        if ok:
            row.update(
                accepted=True,
                identity_status="verified",
                ownership_status="verified",
                relationship="SAME_ENTITY",
                rejection_stage=None,
            )
        elif not row["accepted"]:
            row["negative_signals"].extend(negatives)
            row["relationship"] = d.get("relationship", "UNKNOWN")
            row["identity_status"] = (
                "rejected"
                if negatives
                else ("probable" if len(d["signals"]) >= 2 else "insufficient_evidence")
            )
            row["rejection_stage"] = (
                "branch"
                if d.get("branch_conflict")
                else (
                    "ownership"
                    if not d["ownership"] and not negatives and len(d["signals"]) >= 2
                    else "identity"
                )
            )
            row["rejection_reasons"].extend(
                d.get("reasons")
                or negatives
                or [
                    "no ownership signal"
                    if not d["ownership"]
                    else "insufficient independent identity signals"
                ]
            )
    for step in trace:
        for event in step.get("fetch_events", []):
            for url in dict.fromkeys(
                normalize_domain(u)
                for u in (event.get("url"), event.get("final_url"))
                if u
            ):
                row = candidate(url)
                if not row:
                    continue
                row["pages"].append(event)
                row["visit_attempted"] = True
                row["discovery_source"] = row["discovery_source"] or step.get("reason")
                row["discovered"] = True
                row["eligible"] = True
                error = event.get("error_type")
                if event.get("http_status"):
                    row["dns"] = "resolved"
                if event.get("stage") == "page":
                    row["robots"] = "allowed"
                elif error == "robots_disallowed":
                    row["robots"] = "disallowed"
                if not error:
                    row["fetch_success"] = True
                    if event.get("policy_rejection"):
                        row["rejection_stage"] = event["policy_rejection"]
                        row["rejection_reasons"].append(event["policy_rejection"])
                elif not row["fetch_success"]:
                    row["fetch_success"] = False
                    row["rejection_stage"] = event["stage"]
                    row["rejection_reasons"].append(error)
        if step.get("action") == "visit" and step.get("target"):
            row = candidate(step["target"])
            if row and not row["discovery_source"]:
                row["discovery_source"] = step.get("reason")
    for item in evidence:
        row = candidate(item["source_url"])
        if row:
            row["evidence_ids"].append(item["id"])
    for row in hosts.values():
        if (
            row["discovered"]
            and not row["visit_attempted"]
            and not row["rejection_stage"]
        ):
            row["rejection_stage"] = "selection" if row["eligible"] else "filter"
        if row["accepted"]:
            row["rejection_stage"] = None
        for key in ("positive_signals", "negative_signals", "rejection_reasons"):
            row[key] = list(dict.fromkeys(row[key]))
    return list(hosts.values())
