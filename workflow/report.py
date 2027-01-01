"""summary.md of one client run."""

import json


def summary_md(summary, profile, response):
    lines = ["# " + profile.company_name, "",
             "- Input: " + summary["client"], "- Profiler: " + summary["profiler"],
             "- Domain: " + profile.primary_domain + " (" + profile.business_model + ")",
             "- Country: " + str(profile.country) + "; serves: " + ", ".join(profile.geography_served),
             "- Buyers searched: " + ", ".join(profile.target_buyer_segments),
             "- Leads: " + str(response.total_returned) + " " + json.dumps(response.tier_breakdown), "",
             "| # | Company | Tier | Industry | Country | Phone | Email | Website | Decision maker | Source |",
             "|---|---|---|---|---|---|---|---|---|---|"]
    for i, lead in enumerate(response.leads, 1):
        cells = [str(i), lead.company_name, lead.tier, lead.category, lead.country, lead.phone or "",
                 lead.email or "", lead.website or "",
                 "; ".join(p.full_name + " (" + p.job_title + ")" for p in lead.decision_makers[:2]), (lead.source_urls or [""])[0]]
        lines.append("| " + " | ".join(c.replace("|", "/") for c in cells) + " |")
    return "\n".join(lines) + "\n"
