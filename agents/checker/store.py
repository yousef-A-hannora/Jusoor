"""Saves the result of a check: the repaired or cleared fields, the old values, and the level.

A company with a field that could not be cured becomes silver (a name cannot be empty, so a bad name stays, on a silver
company). It is gold again when the collector or the enricher brings a good value, and is then checked again."""

import hashlib

from agents.checker import reviewer, rules

CHECKED = ("country", *rules.FIELDS)
EMBEDDED = ("company_name", "industry", "description", "city")


def digest(company):
    return hashlib.md5("|".join(str(company.get(f) or "") for f in CHECKED).encode("utf-8")).hexdigest()


def is_checked(conn, company):
    row = conn.execute("SELECT text_hash, version FROM core.quality_checks WHERE company_id = %s",
                       (company["company_id"],)).fetchone()
    return bool(row) and row["version"] == reviewer.VERSION and row["text_hash"] == digest(company)


def known(conn, company_id):
    """Earlier decisions about this company's values, for reviewer.check."""
    return {(r["field"], r["old_value"]): (r["action"], r["new_value"]) for r in conn.execute(
        "SELECT field, old_value, action, new_value FROM core.quality_changes WHERE company_id = %s ORDER BY change_id",
        (company_id,))}


def changed(company, changes):
    """(the company after the changes, True when it fails)."""
    now, failed = dict(company), False
    for field, action, value, *_ in changes:
        if action == "cured":
            now[field] = value
        else:
            failed = True
            if field != "company_name":
                now[field] = None
    if failed:
        now["data_level"] = "silver"
    contact = now.get("phone") or now.get("email")
    place = now.get("city") or now.get("address") or now.get("lat") is not None
    now["outreach_readiness"] = "seed" if not contact else "high" if now.get("domain") and place else "medium"
    return now, failed


def save(conn, company, changes):
    """Inside a transaction. The company after the changes, or None when it changed since it was read."""
    row = conn.execute("SELECT * FROM core.companies WHERE company_id = %s FOR UPDATE", (company["company_id"],)).fetchone()
    if row is None or row["data_level"] != "gold" or digest(row) != digest(company):
        return None
    now, failed = changed(row, changes)
    if changes:
        conn.execute("""UPDATE core.companies SET company_name = %(company_name)s, industry = %(industry)s, city = %(city)s,
                        phone = %(phone)s, email = %(email)s, address = %(address)s, description = %(description)s,
                        data_level = %(data_level)s, outreach_readiness = %(outreach_readiness)s
                        WHERE company_id = %(company_id)s""", now)
        old = dict(row)
        for field, action, value, rule, reason in changes:
            conn.execute("""INSERT INTO core.quality_changes (company_id, field, action, old_value, new_value, rule, reason, model)
                            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)""",
                         (row["company_id"], field, action, str(old[field]), value, rule, reason,
                          None if rule in rules.FINAL or rule in ("code", "known") else reviewer.MODEL))
            old[field] = value if action == "cured" else old[field]
    if failed:
        conn.execute("INSERT INTO analytics.level_changes (company_id, company_key, from_level, to_level) "
                     "VALUES (%s, %s, 'gold', 'silver')", (row["company_id"], row["company_key"]))
    if changes and (failed or any(row[f] != now[f] for f in EMBEDDED)) and conn.execute(
            "SELECT to_regclass('core.company_embeddings') AS t").fetchone()["t"]:
        conn.execute("DELETE FROM core.company_embeddings WHERE company_id = %s", (row["company_id"],))     # made again from the new text
    conn.execute("""INSERT INTO core.quality_checks (company_id, version, text_hash, result) VALUES (%s, %s, %s, %s)
                    ON CONFLICT (company_id) DO UPDATE SET version = EXCLUDED.version, text_hash = EXCLUDED.text_hash,
                    result = EXCLUDED.result, checked_at = now()""",
                 (row["company_id"], reviewer.VERSION, digest(now), "failed" if failed else "cured" if changes else "ok"))
    return now
