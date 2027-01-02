"""Generic company extraction from any page: JSON-LD, microdata, OpenGraph, tel:/mailto: links.
Works on sites with no written rules. Returns contract field names (schema/companies.sql); the pipeline
cleans them. A schema.org Person is never a company record: decision makers are read by people.py."""

import html as htmllib
import json
import re
from urllib.parse import urljoin, urlparse

import lxml.html

NOT_ORG_TYPES = {
    "person", "website", "webpage", "breadcrumblist", "imageobject", "article", "newsarticle", "blogposting",
    "product", "offer", "aggregateoffer", "faqpage", "question", "answer", "itemlist", "listitem", "searchaction",
    "videoobject", "event", "review", "aggregaterating", "rating", "sitenavigationelement", "collectionpage",
    "aboutpage", "contactpage", "postaladdress", "geocoordinates", "openinghoursspecification", "readaction",
    "howto", "recipe", "jobposting", "course", "creativework", "thing", "entrypoint", "contactpoint",
    # parts of a web page, not a business (seen as "industry": WPFooter, Search Results Page)
    "wpheader", "wpfooter", "wpsidebar", "wpadblock", "webpageelement", "searchresultspage", "itempage",
    "profilepage", "checkoutpage", "medicalwebpage", "realestatelisting", "qapage", "imagegallery",
    "mediagallery", "mediaobject", "audioobject", "dataset", "softwareapplication", "mobileapplication",
    "webapplication", "brand", "service", "place", "table", "comment", "discussionforumposting", "specialannouncement",
}
GENERIC_TYPES = {"organization", "corporation", "localbusiness", "store", "onlinebusiness", "professionalservice"}
# Generic company mailboxes only (RULES.md rule 1): a name before the @ may be a person's.
GENERIC_MAILBOXES = {
    "info", "sales", "contact", "contactus", "hello", "support", "admin", "office", "enquiries", "enquiry", "inquiry",
    "inquiries", "marketing", "cs", "customerservice", "customercare", "care", "service", "services", "hr", "careers",
    "jobs", "mail", "team", "export", "accounts", "booking", "bookings", "reservations", "orders", "order", "help",
    "general", "business", "media", "pr", "partners", "partnerships", "procurement", "purchasing", "info.eg",
    "info.sa", "info.ae", "info.kw", "admin.office", "management", "operations", "trade", "factory", "tender",
    "tenders", "quotation", "quotes", "rfq", "feedback", "webmaster",
}
CONTACT_WORDS = re.compile(r"contact|about|who-we-are|company-profile|اتصل|تواصل|من-نحن|من نحن|عن الشركة|عنا", re.I)
TEAM_WORDS = re.compile(r"\b((our|the|meet)[- ]?team|meet[- ](the|our)[- ]?team|leadership|management[- ]?team|board[- ]of[- ]directors|"
                        r"our[- ]?(people|leaders|founders?)|founders?|(ceo|chairman|president|director)('s|s)?[- ]message|"
                        r"message[- ]from)\b|/team\b(?!-?(building|work))|"
                        r"فريق[- ]?(العمل|الإدارة|القيادة)|فريقنا|مجلس[- ]الإدارة|كلمة[- ](رئيس|المدير|المؤسس|الرئيس)", re.I)
# A site that calls itself a directory / list of companies (title or site name)
DIRECTORY_WORDS = re.compile(r"\bdirectory\b|\byellow ?pages\b|\bbusiness listings?\b|\bcompanies list\b|"
                             r"\blist of companies\b|\bconstruction companies\b|\bb2b marketplace\b|دليل|الصفحات الصفراء|"
                             r"دليل الشركات|قائمة الشركات", re.I)
PHONE_IN_HREF = re.compile(r"^tel:\s*([+0-9 ()./-]{7,})", re.I)


def is_generic_email(email):
    if not email or "@" not in email:
        return False
    local = email.split("@")[0].lower().strip()
    return local in GENERIC_MAILBOXES


def _types(obj):
    value = obj.get("@type")
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list):
        return []
    return [str(v).split("/")[-1].lower() for v in value]


def _walk(node):
    """Every dict in a JSON-LD tree (handles @graph and lists)."""
    if isinstance(node, list):
        for item in node:
            yield from _walk(item)
    elif isinstance(node, dict):
        yield node
        for key in ("@graph", "itemListElement", "item", "mainEntity", "publisher", "provider", "author"):
            if key in node:
                yield from _walk(node[key])


def json_ld_objects(doc):
    found = []
    for script in doc.xpath("//script[@type='application/ld+json']"):
        raw = (script.text or "").strip()
        if not raw:
            continue
        try:
            data = json.loads(raw)
        except ValueError:
            try:
                data = json.loads(re.sub(r"[\x00-\x1f]", " ", raw))
            except ValueError:
                continue
        found.extend(_walk(data))
    return found


def is_org(obj):
    types = _types(obj)
    if not types or any(t == "person" for t in types):
        return False
    if all(t in NOT_ORG_TYPES for t in types):
        return False
    return bool(_text(obj.get("name")))


def _text(value):
    if isinstance(value, list):
        value = value[0] if value else None
    if isinstance(value, dict):
        value = value.get("name") or value.get("@value")
    if value is None:
        return None
    value = re.sub(r"\s+", " ", htmllib.unescape(str(value))).strip()     # &amp; -> &
    return value or None


def type_words(name):
    """A schema.org type as words: HVACBusiness -> HVAC Business, AutoPartsStore -> Auto Parts Store."""
    return re.sub(r"(?<=[a-z])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])", " ", name).strip()



def from_json_ld(obj):
    out = {"company_name": _text(obj.get("name")) or _text(obj.get("legalName")),
           "description": _text(obj.get("description")),
           "phone": _text(obj.get("telephone")),
           "email": _text(obj.get("email")),
           "website": _text(obj.get("url"))}
    raw_types = obj.get("@type")
    raw_types = raw_types if isinstance(raw_types, list) else [raw_types]
    for t in raw_types:
        name = str(t or "").split("/")[-1]
        if name and name.lower() not in GENERIC_TYPES and name.lower() not in NOT_ORG_TYPES:
            out["industry"] = type_words(name)
            break
    address = obj.get("address")
    if isinstance(address, list):
        address = address[0] if address else None
    if isinstance(address, dict):
        parts = [_text(address.get(k)) for k in ("streetAddress", "addressLocality", "addressRegion")]
        out["address"] = ", ".join(p for p in parts if p) or None
        out["city"] = _text(address.get("addressLocality"))
        out["country"] = _text(address.get("addressCountry"))
    elif address:
        out["address"] = _text(address)
    geo = obj.get("geo")
    if isinstance(geo, dict):
        out["lat"], out["lon"] = geo.get("latitude"), geo.get("longitude")
    point = obj.get("contactPoint")
    if isinstance(point, list):
        point = point[0] if point else None
    if isinstance(point, dict):
        out.setdefault("phone", None)
        out["phone"] = out["phone"] or _text(point.get("telephone"))
        out["email"] = out.get("email") or _text(point.get("email"))
    if obj.get("foundingDate"):
        out["founded"] = _text(obj.get("foundingDate"))
    return {k: v for k, v in out.items() if v not in (None, "")}


def from_microdata(doc):
    for scope in doc.xpath("//*[@itemscope][contains(@itemtype, 'schema.org')]"):
        kind = scope.get("itemtype", "").rstrip("/").split("/")[-1].lower()
        if kind in NOT_ORG_TYPES or kind == "person":
            continue

        def prop(name):
            nodes = scope.xpath(".//*[@itemprop='" + name + "']")
            if not nodes:
                return None
            node = nodes[0]
            return _text(node.get("content") or node.get("href") or node.text_content())

        name = prop("name")
        if not name:
            continue
        out = {"company_name": name, "phone": prop("telephone"), "email": prop("email"),
               "description": prop("description"), "address": prop("address")}
        if kind not in GENERIC_TYPES:
            out["industry"] = type_words(scope.get("itemtype", "").rstrip("/").split("/")[-1])
        return {k: (v.replace("mailto:", "").replace("tel:", "") if isinstance(v, str) else v)
                for k, v in out.items() if v}
    return {}


def _meta(doc, *names):
    for name in names:
        nodes = doc.xpath("//meta[@property='" + name + "' or @name='" + name + "']/@content")
        for value in nodes:
            value = _text(value)
            if value:
                return value
    return None


def parse(html):
    try:
        return lxml.html.fromstring(html)
    except (ValueError, lxml.etree.ParserError):
        return None


def extract_company(html, url):
    """The company a page is about, from structured data first, then page signals.
    _method lists where each part came from (json_ld, microdata, opengraph, links)."""
    doc = parse(html)
    if doc is None:
        return {}
    result, methods = {}, []

    def fill(values, method):
        added = False
        for key, value in values.items():
            if value not in (None, "") and result.get(key) in (None, ""):
                result[key] = value
                added = True
        if added:
            methods.append(method)

    host = urlparse(url).netloc.lower()
    orgs = [o for o in json_ld_objects(doc) if is_org(o)]
    # the organisation of this site first: its url on the same host, else the first one
    orgs.sort(key=lambda o: 0 if host and host in str(o.get("url", "")).lower() else 1)
    if orgs:
        fill(from_json_ld(orgs[0]), "json_ld")
    fill(from_microdata(doc), "microdata")
    fill({"company_name": _meta(doc, "og:site_name", "application-name"),
          "description": _meta(doc, "og:description", "description")}, "opengraph")

    links = {}
    for href in doc.xpath("//a/@href"):
        href = href.strip()
        match = PHONE_IN_HREF.match(href)
        if match and "phone" not in links:
            links["phone"] = match.group(1).strip()
        if href.lower().startswith("mailto:") and "email" not in links:
            email = href[7:].split("?")[0].strip().lower()
            if is_generic_email(email):
                links["email"] = email
    fill(links, "links")

    if result.get("email") and not is_generic_email(str(result["email"]).replace("mailto:", "")):
        result.pop("email")                       # a named mailbox may be a person's (rule 1)
    if not result.get("company_name"):
        title = _text(doc.findtext(".//title"))
        if title:
            result["company_name"] = re.split(r"\s+[|\-–—:]\s+", title)[0][:300]
            methods.append("title")
    if not result.get("website") and host:
        result["website"] = urlparse(url).scheme + "://" + host
    if result:
        result["_method"] = methods
    return result


def contact_links(html, url, limit=2, words=CONTACT_WORDS):
    """Contact / about pages on the same site (or the pages `words` matches), at most `limit`."""
    doc = parse(html)
    if doc is None:
        return []
    host = urlparse(url).netloc.lower()
    found = []
    for anchor in doc.xpath("//a[@href]"):
        try:
            href = urljoin(url, anchor.get("href").strip()).split("#")[0]
        except ValueError:                          # http://[shortcode]: not an address
            continue
        if urlparse(href).netloc.lower() != host or href.rstrip("/") == url.rstrip("/") or "/cdn-cgi/" in href:
            continue                                # /cdn-cgi/: Cloudflare's email-protection links, not pages
        label = (anchor.text_content() or "") + " " + href
        if words.search(label) and href not in found and urlparse(href).scheme in ("http", "https"):
            found.append(href)
            if len(found) >= limit:
                break
    return found


def looks_like_directory(html, url):
    """A list of many companies (a directory), not one company's own site."""
    doc = parse(html)
    if doc is None:
        return False
    orgs = [o for o in json_ld_objects(doc) if is_org(o)]
    if len(orgs) >= 5:
        return True
    phones = {h.strip() for h in doc.xpath("//a/@href") if PHONE_IN_HREF.match(h.strip())}
    if len(phones) >= 6:
        return True
    name = " ".join(filter(None, [_meta(doc, "og:site_name"), _text(doc.findtext(".//title"))]))
    return bool(DIRECTORY_WORDS.search(name))
