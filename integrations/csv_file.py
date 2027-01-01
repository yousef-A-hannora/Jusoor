"""The leads of a ticket as a CSV file for any CRM. The column names are Odoo's own, so its import recognises them."""

import csv
import io

from integrations.odoo.mapping import COUNTRIES

COLUMNS = ["Opportunity", "Company Name", "Contact Name", "Job Position", "Phone", "Email", "Website", "Street", "City", "Country",
           "Priority", "Notes"]
PRIORITY = {"hot": "Very High", "warm": "High", "later": "Medium"}


def safe(value):
    """Excel runs a cell that starts with = + - @ as a formula, and this text comes from the web."""
    text = " ".join(str(value or "").split())
    return "'" + text if text[:1] in ("=", "+", "-", "@") else text


def notes(lead):
    why = lead.get("reasons") or {}
    out = [f"Jusoor score: {lead['need_score']} / 100"]
    if why.get("pitch_angle"):
        out.append("Lead with: " + str(why["pitch_angle"]))
    for reason in (why.get("reasons") or [])[:3]:
        out.append("Reason: " + str(reason.get("text", "")) + (f" ({reason['source_url']})" if reason.get("source_url") else ""))
    if lead.get("industry"):
        out.append("Industry: " + lead["industry"])
    return " | ".join(out)


def leads_csv(leads):
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(COLUMNS)
    for lead in leads:
        person = (lead.get("decision_makers") or [{}])[0]
        phone = lead.get("phone") or person.get("phone") or ""         # always +digits (checked by the database)
        writer.writerow([safe(lead["company_name"]), safe(lead["company_name"]), safe(person.get("full_name")),
                         safe(person.get("job_title")), phone, safe(lead.get("email") or person.get("email")), safe(lead.get("website")),
                         safe(lead.get("address")), safe(lead.get("city")), COUNTRIES.get(lead["country"], lead["country"]),
                         PRIORITY.get(lead["band"], "Low"), safe(notes(lead))])
    return "\ufeff" + out.getvalue()                                   # the mark makes Excel read Arabic correctly
