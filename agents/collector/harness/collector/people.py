"""Decision makers of a company (agents/RULES.md rule 1): who can buy, from what the company itself publishes.

extract()  a page of the company's own site -> people with a decision-making title, in its schema.org data (JSON-LD) and in
           its visible text (people_text.py)
clean()    title, name, email and phone rules; anything that does not pass is dropped
save()     core.decision_makers, one row per person and company; people who asked to be removed are never stored
forget()   removes a person and keeps the request, so a later crawl cannot bring them back

Never stored: people without a decision-making title, free-mail addresses, a guessed email, anything the page does
not say. A person must be tied to this company by the page: listed inside its organisation, worksFor it, or using
an email on its domain. That leaves out article authors and customers quoted in a testimonial."""

import json
import re
from urllib.parse import urlparse

from harness import ingest
from harness.collector import people_text, structured

MAX_PER_PAGE = 20
ORG_PEOPLE_KEYS = {"founder": "Founder", "founders": "Founder", "employee": None, "employees": None, "member": None,
                   "members": None}
NOT_DECISION = re.compile(r"\b(assistant|secretary|intern|trainee|former|ex|retired)\b|\b(product|process) owner\b|"
                          r"مساعد|سكرتير|سابق|متدرب", re.I)
# First match wins: a "Founder & CEO" is an owner, a "Procurement Director" is procurement.
ROLE_GROUPS = [
    ("owner", re.compile(r"\b(owner|(co-?)?founder|proprietor)\b|^(managing |senior |founding )?partner\b|"
                         r"(?<!\w)(وال|ال|و)?(مالك|مالكة|صاحب|مؤسس|مؤسسة(?= الشركة| ورئيس| ومدير))(?!\w)", re.I)),
    ("procurement", re.compile(r"\b(procurement|purchasing|sourcing|supply chain|buyer)\b|مشتريات|سلاسل الإمداد|"
                               r"سلسلة الإمداد", re.I)),
    ("executive", re.compile(r"\bchief [\w &]+ officer\b|\b(ceo|cfo|cto|coo|cmo|cio|gm|president|chairman|chairwoman|"
                             r"chairperson|managing director|general manager|board member)\b|رئيس مجلس|"
                             r"الرئيس التنفيذي|رئيس تنفيذي|مدير عام|المدير العام|عضو منتدب|العضو المنتدب", re.I)),
    ("management", re.compile(r"\b(director|head of)\b|\b(operations|sales|marketing|commercial|finance|financial|"
                              r"factory|plant|production|export|it|business development) manager\b|"
                              r"مدير (ال)?(مبيعات|تسويق|عمليات|مالي|مصنع|إنتاج|تصدير)|رئيس قسم", re.I)),
]
LINKEDIN_PERSON = re.compile(r"^https?://([a-z]+\.)?linkedin\.com/in/[^/?#\s]+", re.I)


def role_group(title):
    """owner / procurement / executive / management, or None: not a decision maker."""
    title = str(title or "")
    if not title or NOT_DECISION.search(title):
        return None
    for group, pattern in ROLE_GROUPS:
        if pattern.search(title):
            return group
    return None


def name_key(name):
    return re.sub(r"[\W_]", "", str(name or "").lower())


def _as_list(value):
    return value if isinstance(value, list) else [] if value is None else [value]


def _host(url):
    host = urlparse(str(url or "")).netloc.lower()
    return host[4:] if host.startswith("www.") else host


_PUBLIC_SUFFIXES = frozenset({
    "com.eg", "org.eg", "net.eg", "com.sa", "net.sa", "org.sa",
    "co.ae", "com.kw", "co.uk", "com.jo",
})


def _on_domain(email, host):
    raw = str(email or "").lower().replace("mailto:", "").strip()
    if "@" not in raw:
        return False
    domain = raw.rpartition("@")[2].rstrip(".")
    host = str(host or "").lower().rstrip(".")
    if not host or not domain or domain in _PUBLIC_SUFFIXES:
        return False
    return domain == host or host.endswith("." + domain) or domain.endswith("." + host)


def _works_for(person, orgs, host):
    ids = {o.get("@id") for o in orgs if o.get("@id")}
    names = {name_key(structured._text(o.get("name"))) for o in orgs}
    for employer in _as_list(person.get("worksFor")):
        if isinstance(employer, dict):
            if employer.get("@id") in ids or (host and _host(employer.get("url")) == host):
                return True
        if name_key(structured._text(employer)) in names - {""}:
            return True
    return False


def _person(obj, title=None):
    links = [str(u) for u in _as_list(obj.get("sameAs")) + _as_list(obj.get("url"))]
    out = {"full_name": structured._text(obj.get("name")), "job_title": structured._text(obj.get("jobTitle")) or title,
           "email": structured._text(obj.get("email")), "phone": structured._text(obj.get("telephone")),
           "profile_url": next((u for u in links if LINKEDIN_PERSON.match(u)), None)}
    return {k: v for k, v in out.items() if v}


def extract(html, url):
    """Decision makers the page names, as published (clean() runs in the pipeline): its JSON-LD first, then its visible text."""
    doc = structured.parse(html)
    if doc is None:
        return []
    host = _host(url)
    objects = structured.json_ld_objects(doc)
    orgs = [o for o in objects if structured.is_org(o)]
    # with several organisations on the page only those on this site count (the others are clients or partners)
    own = [o for o in orgs if host and _host(o.get("url")) == host] or (orgs if len(orgs) == 1 else [])
    by_id = {o["@id"]: o for o in objects if isinstance(o.get("@id"), str) and "person" in structured._types(o)}
    found = []
    for org in own:
        for key, default_title in ORG_PEOPLE_KEYS.items():
            for person in _as_list(org.get(key)):
                if isinstance(person, dict):
                    person = {**by_id.get(person.get("@id"), {}), **person}
                    if "person" in structured._types(person):
                        found.append(_person(person, default_title))
    for obj in objects:
        if "person" in structured._types(obj) and (_works_for(obj, own, host) or _on_domain(
                structured._text(obj.get("email")), host)):
            found.append(_person(obj))
    people, seen = [], set()
    for person in found + people_text.extract(html, url):
        key = name_key(person.get("full_name"))
        if key and key not in seen and role_group(person.get("job_title")):
            seen.add(key)
            people.append(person)
    return people[:MAX_PER_PAGE]


def clean(person, company):
    """A row for core.decision_makers, or None. company: the cleaned company (domain, country)."""
    name = re.sub(r"\s+", " ", str(person.get("full_name") or "")).strip()
    name = re.sub(r"^meet (?=\S+ \S)", "", name, flags=re.I)        # the heading "Meet Mona Adel"
    title = re.sub(r"\s+", " ", str(person.get("job_title") or "")).strip()
    title = re.sub(r"^\[\s*(.*?)\s*\]$", r"\1", title)
    group = role_group(title)
    if not group or not 3 <= len(name) <= 100 or len(title) > 150 or re.search(r"[\d@/<>]", name):
        return None
    if " " not in name or name_key(name) == name_key(company.get("company_name")):
        return None                                  # "Admin", or the company itself marked as a person
    email = ingest.clean_email(person.get("email"))[0]
    if email and not _on_domain(email, company.get("domain")):
        email = None                                 # only a mailbox on the company's own domain
    profile = LINKEDIN_PERSON.match(str(person.get("profile_url") or ""))
    return {"full_name": name, "name_key": name_key(name), "job_title": title, "role_group": group, "email": email,
            "phone": ingest.clean_phone(person.get("phone"), company.get("country"))[0],
            "profile_url": profile.group(0) if profile else None}


def save(conn, company, people, source, source_url):
    """Insert or refresh the company's decision makers. Returns how many were stored. A person read on another page than the
    record (the team page) brings their own source_url."""
    if not source_url:
        return 0                                     # no proof, no row
    stored = 0
    for person in people or []:
        row = clean(person, company) if isinstance(person, dict) else None
        if row is None:
            continue
        key = company["company_key"]
        page = person.get("source_url")
        page = page if re.match(r"https?://\S+$", str(page or "")) else source_url
        if conn.execute("SELECT 1 FROM meta.people_optout WHERE company_key = %s AND name_key = %s",
                        (key, row["name_key"])).fetchone():
            continue
        conn.execute(
            """INSERT INTO core.decision_makers AS d (company_key, name_key, full_name, job_title, role_group, email,
                                                      phone, profile_url, source, source_url)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
               ON CONFLICT (company_key, name_key) DO UPDATE SET
                   job_title = EXCLUDED.job_title, role_group = EXCLUDED.role_group,
                   email = coalesce(EXCLUDED.email, d.email), phone = coalesce(EXCLUDED.phone, d.phone),
                   profile_url = coalesce(EXCLUDED.profile_url, d.profile_url),
                   source = EXCLUDED.source, source_url = EXCLUDED.source_url, last_seen_at = now()""",
            (key, row["name_key"], row["full_name"], row["job_title"], row["role_group"], row["email"], row["phone"],
             row["profile_url"], source, page))
        stored += 1
    return stored


def forget(conn, company_key, full_name):
    """A person asked to be removed: delete the row and the raw copy in staging, and remember the request.
    Saved page snapshots are files and are not touched here. Returns the number of rows deleted."""
    key = name_key(full_name)
    if not key:
        raise ValueError("a name is needed")
    with conn.transaction():
        conn.execute("INSERT INTO meta.people_optout (company_key, name_key) VALUES (%s, %s) ON CONFLICT DO NOTHING",
                     (company_key, key))
        rows = conn.execute("""SELECT record_id, record->'decision_makers' AS people FROM staging.records
                               WHERE jsonb_typeof(record->'decision_makers') = 'array'""").fetchall()
        for row in rows:
            people_list = row["people"] if isinstance(row["people"], list) else []
            kept = [p for p in people_list if not (isinstance(p, dict) and name_key(p.get("full_name")) == key)]
            if len(kept) != len(people_list):
                conn.execute(
                    "UPDATE staging.records SET record = jsonb_set(record, '{decision_makers}', %s::jsonb) WHERE record_id = %s",
                    (json.dumps(kept, ensure_ascii=False), row["record_id"]),
                )
        return conn.execute("DELETE FROM core.decision_makers WHERE company_key = %s AND name_key = %s",
                            (company_key, key)).rowcount
