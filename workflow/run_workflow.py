"""
Jusoor workflow: one client in, a profile and matched B2B leads out.

    client (website URL | CSV row | plain-text description)
      -> Agent: Profiler    (src/agents/profiler)  reads the client's site / brief -> CompanyProfile
      -> Agent: Identifier  (src/agents/leads)     matches the profile against the collector's live database
      -> Agent: Collector   (jusoor_harness)       the lead pool itself (Postgres, gold/silver/bronze), and when a
                                                   buyer category has too few leads it searches for more company
                                                   sites and queues them, so the running collector crawls them next

LLM or not:
  - OPENROUTER_API_KEY set: the team's LLM profiler and the identifier's LLM expansion + scoring (as in the README).
  - not set: an offline profiler (rules + the collector's 22K-keyword category dictionary) and the identifier's
    deterministic matching. Same schemas, same output files, so the next agent cannot tell the difference.

Run from the repo root (Jusoor/), with the collector's Postgres up:
    python -m workflow.run_workflow --website https://example.com
    python -m workflow.run_workflow --csv workflow/samples/clients.csv
    python -m workflow.run_workflow --text workflow/samples/client_description.txt
  options: --leads 1000   --no-feed-collector   --offline (force the offline profiler even with a key)
  needs JUSOOR_PG_DSN (postgresql://jusoor:<password>@127.0.0.1:5434/jusoor); keys only in .env / environment.
Output: workflow/output/<client>/profile.json, leads.json, summary.md
"""

import argparse
import asyncio
import csv
import json
import os
import re
import sys
import time
import urllib.parse
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HARNESS = Path(os.environ.get("JUSOOR_HARNESS_DIR", ROOT / "jusoor_harness"))
sys.path.insert(0, str(ROOT))
sys.path.insert(1, str(HARNESS))

import psycopg  # noqa: E402
from psycopg.rows import dict_row  # noqa: E402
import yaml  # noqa: E402

from src.agents.leads.matcher import LeadMatcherAgent  # noqa: E402
from src.agents.profiler.agent import CompanyProfilerAgent  # noqa: E402
from src.agents.profiler.scraper import ScraplingWebsiteScraper  # noqa: E402
from src.core.config import get_settings  # noqa: E402
from src.db.duckdb_repository import DuckDBLeadRepository  # noqa: E402
from src.schemas.input_schemas import CompanyInput, SourceDocument  # noqa: E402
from src.schemas.output_schemas import CompanyProfileDraft, Evidence, Offering  # noqa: E402

OUT_DIR = Path(__file__).resolve().parent / "output"


# ------------------------------------------------------------------ collector database as the identifier's lead pool
class _PgCursorAdapter:
    """Lets the identifier's DuckDB SQL ('?' placeholders) run on Postgres ('%s'). DuckDB allows a select alias
    (kw_hits) inside ORDER BY expressions, Postgres does not: such a query is wrapped so the alias is a column."""

    def __init__(self, conn):
        self.conn = conn

    def execute(self, query, params=()):
        query = query.replace("?", "%s")
        if "AS kw_hits" in query and "ORDER BY" in query:
            inner, order = query.rsplit("ORDER BY", 1)
            query = "SELECT * FROM (" + inner + ") AS candidates ORDER BY " + order
        return self.conn.execute(query, list(params))


class CollectorLeadRepository(DuckDBLeadRepository):
    """The identifier's repository on the collector's live Postgres (same gold/silver/bronze.companies views and
    analytics.company_sources), read only. Every lead keeps its source_url from the collector."""

    def __init__(self, dsn):
        self.db_path = "postgres"
        self._pg = psycopg.connect(dsn, autocommit=True)
        self._pg.execute("SET default_transaction_read_only = on")
        self._pg.execute("SET statement_timeout = '120s'")
        self._conn = _PgCursorAdapter(self._pg)

    def close(self):
        self._pg.close()

    def count_by_tier(self):
        rows = self._pg.execute("SELECT data_level, count(*) FROM core.companies GROUP BY 1").fetchall()
        names = {"gold": "golden", "silver": "silver", "bronze": "bronze"}
        return {names[level]: int(n) for level, n in rows if level in names}

    def _fetch_signals(self, company_keys):
        return {}                       # the collector has no signal table yet


# ------------------------------------------------------------------ offline profiler (no LLM)
CATEGORY_LABELS = {
    "building_materials": "Building Materials", "wood_timber": "Wood & Timber",
    "plastics_packaging": "Plastics & Packaging", "metals_steel": "Metals & Steel",
    "food_manufacturing": "Food Manufacturing", "agriculture": "Agriculture", "chemicals": "Chemicals",
    "electrical": "Electrical Equipment", "hvac": "HVAC & Refrigeration", "furniture": "Furniture & Interiors",
    "textiles": "Textiles & Garments", "automotive": "Automotive", "healthcare": "Medical Supplies & Equipment",
    "pharma": "Pharmaceuticals", "printing_paper": "Printing & Paper", "machinery_industrial": "Industrial Machinery",
    "oil_gas_energy": "Oil, Gas & Energy", "gifts_household": "Gifts & Household Goods",
    "electronics_hardware": "Electronics & IT Hardware", "safety_security": "Safety & Security",
    "construction": "Construction & Contracting", "logistics": "Logistics & Shipping",
    "it_services": "IT Services & Software", "marketing": "Marketing & Advertising", "real_estate": "Real Estate",
    "education_training": "Education & Training", "hospitality": "Hospitality & Catering",
    "professional_services": "Professional Services", "cleaning_maintenance": "Cleaning & Maintenance",
    "healthcare_services": "Healthcare Services",
}

# Who buys from a company of each category (English + Arabic words that appear in the collector's industry,
# name and description fields; the identifier searches with these).
BUYERS = {
    "building_materials": ["construction contractors", "real estate developers", "مقاولات", "تطوير عقاري", "interior fit-out"],
    "wood_timber": ["furniture manufacturers", "مصانع أثاث", "construction contractors", "مقاولات", "interior design", "packaging pallets"],
    "plastics_packaging": ["food manufacturers", "مصانع أغذية", "beverage factories", "pharmaceutical companies", "cosmetics", "detergents", "مستحضرات تجميل"],
    "metals_steel": ["construction contractors", "مقاولات", "steel fabrication", "industrial machinery", "automotive", "real estate developers"],
    "food_manufacturing": ["supermarkets", "hypermarkets", "restaurants", "hotels", "catering", "food distributors", "مطاعم", "فنادق"],
    "agriculture": ["food manufacturers", "مصانع أغذية", "exporters", "feed mills", "supermarkets", "food distributors"],
    "chemicals": ["factories", "مصانع", "cleaning companies", "water treatment", "paints", "plastics", "textiles", "agriculture"],
    "electrical": ["construction contractors", "electrical contractors", "مقاولات", "factories", "real estate developers", "hotels"],
    "hvac": ["construction contractors", "hotels", "hospitals", "malls", "real estate developers", "مقاولات", "مستشفيات"],
    "furniture": ["hotels", "offices", "schools", "hospitals", "real estate developers", "interior design", "فنادق", "مدارس"],
    "textiles": ["garment factories", "uniforms", "hotels", "hospitals", "retail stores", "مصانع ملابس"],
    "automotive": ["fleet operators", "logistics", "car rental", "transport companies", "شحن", "نقل"],
    "healthcare": ["hospitals", "clinics", "laboratories", "pharmacies", "مستشفيات", "عيادات"],
    "pharma": ["hospitals", "pharmacies", "clinics", "medical distributors", "مستشفيات", "صيدليات"],
    "printing_paper": ["marketing agencies", "schools", "restaurants", "retail", "packaging", "events"],
    "machinery_industrial": ["factories", "مصانع", "food manufacturers", "plastics factories", "construction", "oil and gas"],
    "oil_gas_energy": ["factories", "industrial", "logistics", "construction", "power plants", "مصانع"],
    "gifts_household": ["hotels", "restaurants", "corporate offices", "events", "retail stores", "فنادق"],
    "electronics_hardware": ["offices", "schools", "banks", "hotels", "IT companies", "retail"],
    "safety_security": ["factories", "construction contractors", "hotels", "malls", "oil and gas", "مقاولات"],
    "construction": ["real estate developers", "تطوير عقاري", "hotels", "factories", "government", "investment"],
    "logistics": ["importers", "exporters", "factories", "e-commerce", "distributors", "مستورد", "مصدر"],
    "it_services": ["banks", "hospitals", "schools", "retail", "logistics", "factories", "real estate"],
    "marketing": ["real estate developers", "restaurants", "clinics", "retail", "hotels", "schools"],
    "real_estate": ["investors", "corporate offices", "retail", "clinics", "schools"],
    "education_training": ["corporate offices", "factories", "banks", "hospitals", "companies"],
    "hospitality": ["corporate offices", "events", "factories", "schools", "hospitals"],
    "professional_services": ["factories", "trading companies", "startups", "real estate", "contractors"],
    "cleaning_maintenance": ["hotels", "hospitals", "malls", "offices", "schools", "factories", "فنادق", "مستشفيات"],
    "healthcare_services": ["corporate offices", "factories", "schools", "insurance", "hotels"],
}

# Buyers a client names itself ("we sell to hotels and hospitals"): searched first.
STATED_BUYERS = {
    "hotels": ["hotel", "فندق", "فنادق"], "hospitals": ["hospital", "مستشفى", "مستشفيات"],
    "clinics": ["clinic", "عيادة", "عيادات"], "restaurants": ["restaurant", "مطعم", "مطاعم"],
    "cleaning companies": ["cleaning compan", "شركات النظافة", "شركات نظافة"],
    "supermarkets": ["supermarket", "hypermarket", "سوبر ماركت"], "schools": ["school", "مدرسة", "مدارس"],
    "furniture manufacturers": ["furniture workshop", "furniture manufactur", "ورش الأثاث", "مصانع الأثاث"],
    "construction contractors": ["contractors", "مقاولين", "شركات المقاولات"],
    "food manufacturers": ["food producer", "food manufactur", "food compan", "مصانع الأغذية"],
    "beverage factories": ["beverage", "مشروبات"], "dairy": ["dairy", "ألبان"],
    "exporters": ["exporters", "مصدرين"], "factories": ["for factories", "للمصانع"],
    "offices": ["offices", "مكاتب"], "real estate developers": ["developers", "مطورين عقاريين"],
}

COUNTRY_WORDS = {
    "Egypt": ["egypt", "egyptian", "مصر", "القاهرة", "cairo", "alexandria", "الإسكندرية", "giza", "الجيزة", ".eg", "+20"],
    "Saudi Arabia": ["saudi", "ksa", "السعودية", "الرياض", "riyadh", "jeddah", "جدة", "dammam", "الدمام", ".sa", "+966"],
    "UAE": ["uae", "emirates", "الإمارات", "dubai", "دبي", "abu dhabi", "أبوظبي", "sharjah", "الشارقة", ".ae", "+971"],
    "Kuwait": ["kuwait", "الكويت", ".kw", "+965"],
}
REGION_WORDS = ["gcc", "gulf", "middle east", "mena", "الخليج", "الشرق الأوسط"]

# The model whose words the client uses most (weighted); English words are matched as whole words, so a buyer
# named in the text ("we supply contractors") does not make the client a contractor.
MODEL_RULES = [
    ("manufacturer", 1.5, ["factory", "factories", "manufacturer", "manufacturing", "manufacture", "manufactures",
                           "production", "produce", "produces", "plant", "مصنع", "نصنع", "تصنيع", "إنتاج"]),
    ("software", 1.0, ["software", "saas", "app development", "برمجيات"]),
    ("contractor", 1.0, ["contracting", "contractor", "مقاولات", "مقاول"]),
    ("distributor", 1.0, ["distributor", "distribution", "wholesale", "موزع", "توزيع", "بالجملة"]),
    ("trader", 1.0, ["trading", "trader", "import", "imports", "تجارة", "تاجر", "استيراد", "نستورد"]),
    ("service_provider", 0.6, ["services", "consulting", "consultancy", "agency", "خدمات", "استشارات", "وكالة"]),
]


def business_model(low):
    best, best_score = None, 0.0
    for model, weight, words in MODEL_RULES:
        score = weight * sum(term_hits(w, low) for w in words)
        if score > best_score:
            best, best_score = model, score
    return best

FOLD = str.maketrans({"أ": "ا", "إ": "ا", "آ": "ا", "ة": "ه", "ى": "ي"})


def fold(text):
    return (text or "").lower().translate(FOLD)


def load_dictionary():
    with open(HARNESS / "harness" / "collector" / "keywords.yaml", encoding="utf-8") as handle:
        return yaml.safe_load(handle)


def term_hits(term, text):
    t = fold(term)
    if t.isascii():
        return len(re.findall(r"(?<![a-z0-9])" + re.escape(t) + r"(s|es)?(?![a-z0-9])", text))
    return text.count(t)


class OfflineProfileExtractor:
    """Same interface as the team's ProfileExtractor (extract -> CompanyProfileDraft), without an LLM."""

    def __init__(self):
        self.dictionary = load_dictionary()

    async def extract(self, company_input, sources, previous_draft=None, clarifications=None):
        text = "\n".join(s.title + "\n" + s.text for s in sources)
        low = fold(text)
        scores = []
        for cat in self.dictionary["categories"]:
            hits = []
            for term in cat.get("ar", []) + cat.get("en", []):
                n = term_hits(term, low)
                if n:
                    hits.append((n, term))
            if hits:
                hits.sort(reverse=True)
                scores.append((sum(n for n, _ in hits), cat["id"], cat.get("forms", "goods"), hits))
        scores.sort(reverse=True)
        draft = CompanyProfileDraft(company_name=company_name(company_input, sources), confidence=0.5)
        if scores:
            _, top, forms, hits = scores[0]
            draft.primary_domain = CATEGORY_LABELS.get(top, top)
            draft.secondary_domains = [CATEGORY_LABELS.get(c, c) for _, c, _, _ in scores[1:3]]
            draft.stated_customers = [b for b, words in STATED_BUYERS.items() if any(fold(w) in low for w in words)]
            draft.target_buyer_segments = list(dict.fromkeys(draft.stated_customers + BUYERS.get(top, [])))
            kind = "product" if forms == "goods" else "service"
            for n, term in hits[:6]:
                draft.offerings.append(Offering(name=term, kind=kind, category=draft.primary_domain,
                                                description=term + " (" + str(n) + " mentions in the client's material)",
                                                evidence=evidence(term, sources)))
        draft.business_model = business_model(low)
        if draft.business_model is None and scores:
            draft.business_model = "manufacturer" if scores[0][2] == "goods" else "service_provider"
        counts = {c: sum(low.count(fold(w)) for w in words) for c, words in COUNTRY_WORDS.items()}
        found = [c for c, n in sorted(counts.items(), key=lambda kv: -kv[1]) if n]
        if company_input.website_url:
            host = urllib.parse.urlparse(company_input.website_url).netloc.lower()
            for c, words in COUNTRY_WORDS.items():
                if any(host.endswith(w) for w in words if w.startswith(".")) and c not in found:
                    found.insert(0, c)
        draft.country = found[0] if found else None
        draft.geography_served = found or []
        if any(w in low for w in REGION_WORDS):
            draft.geography_served = list(dict.fromkeys(draft.geography_served + list(COUNTRY_WORDS)))
        draft.languages = (["Arabic"] if re.search(r"[\u0600-\u06FF]", text) else []) + (
            ["English"] if re.search(r"[A-Za-z]{4,}", text) else [])
        draft.gaps = ["offline profile (no LLM): offerings are dictionary terms, buyers come from the category map"]
        for field in ("company_name", "primary_domain", "business_model", "offerings", "geography_served"):
            if not getattr(draft, field):
                draft.gaps.append(field + " not found")
        if clarifications:
            apply_answers(draft, clarifications)
        return draft


def company_name(company_input, sources):
    for s in sources:
        m = re.search(r"(?im)^\s*(?:company name|اسم الشركة)\s*[:：]\s*(.+)$", s.text)
        if m:
            return m.group(1).strip()[:120]
    for s in sources:
        if s.url.startswith("http") and s.title:
            parts = [p.strip() for p in re.split(r"\s[|\-–—:]\s", s.title) if p.strip()]
            generic = {"home", "home page", "welcome", "الرئيسية", "الصفحة الرئيسية"}
            parts = [p for p in parts if p.lower() not in generic]
            if parts:
                return min(parts, key=len)[:120]
    if company_input.website_url:
        host = urllib.parse.urlparse(company_input.website_url).netloc.lower().removeprefix("www.")
        return host.split(".")[0].replace("-", " ").title()
    return None


def evidence(term, sources):
    t = fold(term)
    for s in sources:
        i = fold(s.text).find(t)
        if i >= 0:
            return [Evidence(source_url=s.url, snippet=s.text[max(0, i - 80): i + 120].strip())]
    return []


def apply_answers(draft, answers):
    for field, value in answers.items():
        if field == "offerings":
            draft.offerings = [Offering(name=v.strip(), kind="product", description=v.strip(),
                                        category=draft.primary_domain or "") for v in value.split(",") if v.strip()]
        elif field == "geography_served":
            draft.geography_served = [v.strip() for v in value.split(",") if v.strip()]
        elif field == "business_model":
            draft.business_model = value if value in {m for m, _, _ in MODEL_RULES} or value == "other" else "other"
        else:
            setattr(draft, field, value)


# ------------------------------------------------------------------ inputs
def client_input(**fields):
    """(CompanyInput, None), or (None, reason) when the input is too thin to profile (one bad client must not stop
    the others)."""
    try:
        return CompanyInput(**fields), None
    except ValueError as error:
        errors = getattr(error, "errors", None)
        message = errors()[0]["msg"] if callable(errors) and errors() else str(error)
        return None, message.removeprefix("Value error, ")[:200]


def inputs_from_args(args):
    """(label, CompanyInput or None, reason when None) for each client. Fully empty CSV rows are skipped."""
    if args.website:
        yield (args.website, *client_input(website_url=args.website))
    if args.text:
        brief = Path(args.text).read_text(encoding="utf-8")
        yield (Path(args.text).stem, *client_input(company_description=brief))
    if args.csv:
        with open(args.csv, encoding="utf-8-sig", newline="") as handle:
            for number, row in enumerate(csv.DictReader(handle), start=2):
                row = {k.strip().lower(): (v or "").strip() for k, v in row.items() if k}
                if not any(row.values()):
                    continue
                name = row.get("company_name") or row.get("name") or ""
                description = "\n".join(x for x in [
                    "Company name: " + name if name else "",
                    "Country: " + row["country"] if row.get("country") else "",
                    row.get("description", "")] if x)
                products = [p.strip() for p in re.split(r"[;,|]", row.get("products_services", "")) if p.strip()]
                yield ((name or row.get("website") or "CSV line " + str(number)),
                       *client_input(website_url=row.get("website") or None, company_description=description or None,
                                     business_domain=row.get("business_domain") or None,
                                     products_services=products))


# ------------------------------------------------------------------ collector feedback
def feed_collector(dsn, profile, response, total, log):
    """Too few leads for a buyer category: search for more company sites (SearXNG, honest) and queue the new ones
    in the collector's frontier, so the running collector crawls them in its next pass."""
    try:
        from harness.collector import discovery
    except Exception as error:
        return {"error": "collector not importable: " + repr(error)}
    if not discovery.searxng_up():
        return {"skipped": "SearXNG not reachable"}
    countries = [c for c in ([profile.country] if profile.country else []) + profile.geography_served
                 if c in COUNTRY_WORDS] or ["Egypt"]
    segments = [s for s in profile.target_buyer_segments if s.isascii()][:4]
    queries = [seg + " company " + countries[0] for seg in segments]
    added, ran = 0, []
    with psycopg.connect(dsn, autocommit=True, row_factory=dict_row) as conn:
        for q in queries:
            urls, error = discovery.searxng_search(q, term=q.split(" company ")[0])
            new = 0 if error else discovery.add_candidates(conn, urls, "workflow", None, None)
            discovery.log_query(conn, "searxng", q, None, None, len(urls), error)
            ran.append({"query": q, "results": len(urls), "new_sites_queued": new, "error": error})
            added += new
            time.sleep(1.0)
    log("  collector: " + str(added) + " new company sites queued for crawling from " + str(len(queries)) + " searches")
    return {"reason": "only " + str(response.total_returned) + " of " + str(total) + " leads", "searches": ran,
            "new_sites_queued": added}


# ------------------------------------------------------------------ workflow
def slug(text):
    return re.sub(r"[^\w\u0600-\u06FF]+", "_", text).strip("_")[:60] or "client"


async def run_one(label, company_input, args, repo, log):
    started = time.time()
    use_llm = bool(os.environ.get("OPENROUTER_API_KEY")) and not args.offline
    if use_llm:
        from src.agents.profiler.extractor import ProfileExtractor
        extractor = ProfileExtractor()
    else:
        extractor = OfflineProfileExtractor()
    profiler = CompanyProfilerAgent(scraper=ScraplingWebsiteScraper(max_pages=get_settings().max_pages), extractor=extractor)

    log("\n== " + label + "  (profiler: " + ("LLM" if use_llm else "offline") + ")")
    result = await profiler.start(company_input)
    if result.status == "needs_input":         # no person here: record the questions, fill what we can
        log("  profiler asks: " + "; ".join(q.field for q in result.questions))
        answers = {}
        if any(q.field == "geography_served" for q in result.questions):
            answers["geography_served"] = "Egypt, Saudi Arabia, UAE, Kuwait"
        if answers:
            result = await profiler.resume(result.session, answers)
    if result.status != "completed":
        log("  stopped: the profile still misses " + ", ".join(q.field for q in result.questions))
        return {"client": label, "status": "needs_input", "questions": [q.model_dump() for q in result.questions],
                "warnings": result.warnings}
    profile = result.profile
    log("  profile: " + profile.company_name + " | " + profile.primary_domain + " | " + profile.business_model
        + " | " + (profile.country or "?") + " | buyers: " + ", ".join(profile.target_buyer_segments[:4]))

    matcher = LeadMatcherAgent(repository=repo, api_key=None if use_llm else "")
    if use_llm:                                 # the LLM scoring already gives competitors fit 0
        response = await matcher.match(profile, total_leads=args.leads, use_llm=True)
        competitors = 0
    else:                                       # offline: ask for more, drop companies in the client's own category
        response = await matcher.match(profile, total_leads=args.leads * 2, use_llm=False)
        own = fold(profile.primary_domain)
        kept = [lead for lead in response.leads if fold(lead.category) != own]
        competitors = len(response.leads) - len(kept)
        response.leads = kept[:args.leads]
        response.total_requested, response.total_returned = args.leads, len(response.leads)
        response.tier_breakdown = {t: sum(1 for lead in response.leads if lead.tier == t)
                                   for t in ("golden", "bronze", "silver")}
    log("  identifier: " + str(response.total_returned) + " leads " + json.dumps(response.tier_breakdown)
        + (" (" + str(competitors) + " same-category companies left out)" if competitors else ""))

    feedback = None
    if not args.no_feed_collector and response.total_returned < args.leads:
        feedback = await asyncio.to_thread(feed_collector, args.dsn, profile, response, args.leads, log)

    folder = OUT_DIR / slug(profile.company_name or label)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "profile.json").write_text(profile.model_dump_json(indent=2), encoding="utf-8")
    (folder / "leads.json").write_text(response.model_dump_json(indent=2), encoding="utf-8")
    summary = {"client": label, "status": "completed", "profiler": "LLM" if use_llm else "offline",
               "seconds": round(time.time() - started, 1), "company_name": profile.company_name,
               "primary_domain": profile.primary_domain, "business_model": profile.business_model,
               "country": profile.country, "leads": response.total_returned, "tiers": response.tier_breakdown,
               "warnings": result.warnings, "competitors_left_out": competitors, "collector_feedback": feedback, "folder": str(folder)}
    (folder / "summary.md").write_text(summary_md(summary, profile, response), encoding="utf-8")
    return summary


def summary_md(summary, profile, response):
    lines = ["# " + profile.company_name, "",
             "- Input: " + summary["client"], "- Profiler: " + summary["profiler"],
             "- Domain: " + profile.primary_domain + " (" + profile.business_model + ")",
             "- Country: " + str(profile.country) + "; serves: " + ", ".join(profile.geography_served),
             "- Buyers searched: " + ", ".join(profile.target_buyer_segments),
             "- Leads: " + str(response.total_returned) + " " + json.dumps(response.tier_breakdown), "",
             "| # | Company | Tier | Industry | Country | Phone | Email | Website | Source |",
             "|---|---|---|---|---|---|---|---|---|"]
    for i, lead in enumerate(response.leads, 1):
        cells = [str(i), lead.company_name, lead.tier, lead.category, lead.country, lead.phone or "",
                 lead.email or "", lead.website or "", (lead.source_urls or [""])[0]]
        lines.append("| " + " | ".join(c.replace("|", "/") for c in cells) + " |")
    return "\n".join(lines) + "\n"


async def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--website", help="the client's website (live)")
    parser.add_argument("--csv", help="CSV of clients: company_name, website, country, description, products_services")
    parser.add_argument("--text", help="a .txt file describing the client's business")
    parser.add_argument("--leads", type=int, default=1000, help="leads per client (default 1000, max 1000)")
    parser.add_argument("--offline", action="store_true", help="offline profiler even when an LLM key is set")
    parser.add_argument("--no-feed-collector", action="store_true", help="do not queue new sites for the collector")
    parser.add_argument("--dsn", default=os.environ.get("JUSOOR_PG_DSN"), help="collector Postgres DSN")
    args = parser.parse_args(argv)
    if not (args.website or args.csv or args.text):
        parser.error("give --website, --csv or --text")
    if not 1 <= args.leads <= 1000:
        parser.error("--leads must be between 1 and 1000")
    if not args.dsn:
        parser.error("set JUSOOR_PG_DSN (the collector's Postgres)")
    repo = CollectorLeadRepository(args.dsn)
    print("lead pool (collector): " + json.dumps(repo.count_by_tier()))
    results = []
    try:
        for label, company_input, reason in inputs_from_args(args):
            if company_input is None:
                print("\n== " + label + "\n  skipped: " + reason)
                results.append({"client": label, "status": "invalid_input", "error": reason})
                continue
            try:
                results.append(await run_one(label, company_input, args, repo, print))
            except Exception as error:          # one client must not stop the others
                print("  failed: " + repr(error)[:300])
                results.append({"client": label, "status": "failed", "error": repr(error)[:500]})
    finally:
        repo.close()
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    (OUT_DIR / "last_run.json").write_text(json.dumps(results, indent=2, ensure_ascii=False, default=str),
                                           encoding="utf-8")
    print("\nresults: " + str(OUT_DIR / "last_run.json"))
    return results


if __name__ == "__main__":
    asyncio.run(main())
