"""One scored Jusoor lead -> the fields of an Odoo opportunity (crm.lead)."""

import re
from html import escape

STARS = {"hot": "3", "warm": "2", "later": "1"}
REFERENCE = "Jusoor lead "          # in "Referred by": how a lead that was already sent is found again
COUNTRIES = {"EG": "Egypt", "SA": "Saudi Arabia", "AE": "United Arab Emirates", "KW": "Kuwait"}


def reference(lead_id):
    return REFERENCE + str(lead_id)


def link(url):
    if not re.match(r"https?://", str(url or "")):
        return ""
    return f' <a href="{escape(str(url), quote=True)}" target="_blank" rel="noopener">source</a>'


def notes(lead):
    """Why this company: score, reasons with their sources, what it does. Everything from the web is escaped."""
    why = lead.get("reasons") or {}
    out = [f"<p><b>Jusoor score: {lead['need_score']} / 100 ({escape(lead['band'])})</b></p>"]
    for title, key in (("Lead with", "pitch_angle"), ("Why now", "why_now")):
        if why.get(key) and (key != "why_now" or (why.get("breakdown") or {}).get("timing", 0) > 0):
            out.append(f"<p><b>{title}:</b> {escape(str(why[key]))}</p>")
    reasons = [f"<li>{escape(str(r.get('text', '')))}{link(r.get('source_url'))}</li>" for r in (why.get("reasons") or [])[:5]]
    if reasons:
        out.append("<p><b>Reasons</b></p><ul>" + "".join(reasons) + "</ul>")
    risks = [f"<li>{escape(str(r))}</li>" for r in (why.get("risks") or [])[:3]]
    if risks:
        out.append("<p><b>Check first</b></p><ul>" + "".join(risks) + "</ul>")
    if lead.get("industry"):
        out.append(f"<p><b>Industry:</b> {escape(lead['industry'])}</p>")
    if lead.get("description"):
        out.append(f"<p><b>About:</b> {escape(lead['description'][:1000])}</p>")
    pages = [link(url).strip() for url in (lead.get("source_urls") or [])[:3]]
    if any(pages):
        out.append("<p><b>Company data from:</b> " + " ".join(p for p in pages if p) + "</p>")
    return "".join(out)


def opportunity(lead, country_id=None, tag_id=None):
    people = lead.get("decision_makers") or []
    person = people[0] if people else {}
    values = {
        "name": lead["company_name"], "type": "opportunity", "partner_name": lead["company_name"],
        "contact_name": person.get("full_name"), "function": person.get("job_title"),
        "phone": lead.get("phone") or person.get("phone"), "email_from": lead.get("email") or person.get("email"),
        "website": lead.get("website"), "street": lead.get("address"), "city": lead.get("city"), "country_id": country_id,
        "priority": STARS.get(lead["band"], "0"), "description": notes(lead), "referred": reference(lead["lead_id"]),
    }
    if tag_id:
        values["tag_ids"] = [[4, tag_id]]
    return {name: value for name, value in values.items() if value not in (None, "")}


def outcome(record):
    """What the client's sales team did with it: 'deal', 'not_interested', or None while it is open."""
    if record.get("won_status") in ("won", "lost"):
        return {"won": "deal", "lost": "not_interested"}[record["won_status"]]
    if not record.get("active", True) and not record.get("probability"):
        return "not_interested"
    return "deal" if record.get("active") and record.get("probability") == 100 else None
