"""Deterministic field normalization (aligned with collector/clean.py & notebook helpers)."""

import re
from urllib.parse import urlparse

from shared.schemas.enrichment_schemas import DataLevel

ARABIC_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789")

PHONE_RULES: dict[str, tuple[str, set[int]]] = {
    "EG": ("20", {9, 10}),
    "SA": ("966", {9}),
    "AE": ("971", {8, 9}),
    "KW": ("965", {8}),
    "BH": ("973", {8}),
    "QA": ("974", {8}),
    "OM": ("968", {8}),
    "JO": ("962", {8, 9}),
}

GENERIC_MAILBOXES: set[str] = {
    "info",
    "sales",
    "contact",
    "contactus",
    "hello",
    "support",
    "admin",
    "office",
    "enquiries",
    "enquiry",
    "inquiry",
    "inquiries",
    "marketing",
    "cs",
    "customerservice",
    "customercare",
    "care",
    "service",
    "services",
    "hr",
    "careers",
    "jobs",
    "mail",
    "team",
    "export",
    "accounts",
    "booking",
    "bookings",
    "reservations",
    "orders",
    "order",
    "help",
    "general",
    "business",
    "media",
    "pr",
    "partners",
    "partnerships",
    "procurement",
    "purchasing",
    "info.eg",
    "info.sa",
    "info.ae",
    "info.kw",
    "management",
    "operations",
    "trade",
    "factory",
    "tender",
    "tenders",
    "quotation",
    "quotes",
    "rfq",
    "feedback",
    "webmaster",
}

FREE_EMAIL_DOMAINS: set[str] = {
    "gmail.com",
    "yahoo.com",
    "hotmail.com",
    "outlook.com",
    "live.com",
    "icloud.com",
    "aol.com",
    "proton.me",
    "protonmail.com",
    "mail.com",
    "yandex.com",
    "gmx.com",
    "msn.com",
    "me.com",
    "zoho.com",
}

BOILERPLATE_DESC = re.compile(
    r"^(just another wordpress site|my wordpress blog|my blog|coming soon|under construction|"
    r"website coming soon|welcome to (my|our) (new )?(site|website)|default description|lorem ipsum)",
    re.I,
)
EMAIL_IN_TEXT = re.compile(r"[^@\s]+@[^@\s]+\.[A-Za-z]{2,}")
DOMAIN_RE = re.compile(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)*\.[a-z]{2,}$")
PHONE_E164_RE = re.compile(r"^\+[0-9]{8,15}$")


def normalize_digits(text: str) -> str:
    return text.translate(ARABIC_DIGITS)


def squash_for_match(text: str) -> str:
    """Lowercase and strip spaces/punctuation for verbatim evidence checks (from notebook)."""
    return re.sub(r"[\s\-().+]", "", normalize_digits(text or "")).lower()


def normalize_domain(url_or_domain: str | None) -> str | None:
    if not url_or_domain:
        return None
    raw = str(url_or_domain).strip().lower()
    if not raw:
        return None
    if "://" not in raw:
        raw = "https://" + raw
    try:
        host = (urlparse(raw).hostname or "").strip().lower()
    except ValueError:
        return None
    if host.startswith("www."):
        host = host[4:]
    if not DOMAIN_RE.match(host):
        return None
    return host


def normalize_website(url: str | None) -> str | None:
    if not url:
        return None
    raw = str(url).strip()
    if not raw:
        return None
    if "://" not in raw:
        raw = "https://" + raw
    try:
        parsed = urlparse(raw)
    except ValueError:
        return None
    if parsed.scheme not in ("http", "https") or not normalize_domain(raw):
        return None
    return f"{parsed.scheme}://{parsed.netloc}{parsed.path or ''}".rstrip("/")


def normalize_phone(phone: str | None, country: str | None = None) -> str | None:
    """Normalize a phone string to E.164 format (+countrycode...)."""
    if not phone:
        return None
    raw = normalize_digits(str(phone)).strip()
    first = re.split(r"\s*(?:/|,|;|\bor\b|\bext\b)", raw)[0].strip()
    explicit = first.startswith("+") or first.startswith("00")
    digits = re.sub(r"\D", "", first)
    if digits.startswith("00"):
        digits = digits[2:]
    if not digits:
        return None

    # International listings sometimes retain the domestic trunk prefix.
    cc = (country or "").upper()
    if cc in {"AE", "EG", "SA", "JO"}:
        code, lengths = PHONE_RULES[cc]
        if digits.startswith(code + "0") and len(digits) - len(code) - 1 in lengths:
            return "+" + code + digits[len(code) + 1 :]

    # Check if already starts with a known country code
    for code, lengths in PHONE_RULES.values():
        if digits.startswith(code) and (len(digits) - len(code)) in lengths:
            return "+" + digits

    # Apply local country hint when missing international prefix
    if not explicit and cc in PHONE_RULES:
        code, lengths = PHONE_RULES[cc]
        local = digits.lstrip("0")
        if len(local) in lengths:
            return "+" + code + local

    candidate = "+" + digits
    return candidate if explicit and PHONE_E164_RE.match(candidate) else None


def normalize_email(email: str | None, *, require_generic: bool = True) -> str | None:
    """Lowercase valid company emails; drop personal free-mail and non-generic mailboxes."""
    if not email:
        return None
    cleaned = str(email).strip().lower().removeprefix("mailto:").split("?")[0].strip()
    if not re.match(r"^[^@\s]+@[a-z0-9.-]+\.[a-z]{2,}$", cleaned):
        return None
    local, domain = cleaned.split("@", 1)
    if (
        ".." in cleaned
        or local.startswith(".")
        or local.endswith(".")
        or len(local) > 64
        or len(cleaned) > 254
        or not re.fullmatch(r"[a-z0-9._%+-]+", local)
        or any(
            not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label) for label in domain.split(".")
        )
        or domain in {"example.com", "example.org", "example.net", "yourdomain.com", "domain.com"}
    ):
        return None
    if domain in FREE_EMAIL_DOMAINS:
        return None
    if require_generic and local not in GENERIC_MAILBOXES:
        return None
    return cleaned


def normalize_description(desc: str | None, company_name: str | None = None) -> str | None:
    if not desc:
        return None
    text = re.sub(r"\s+", " ", str(desc)).strip()
    if len(text) < 15:
        return None
    if company_name and text.lower() == company_name.strip().lower():
        return None
    if BOILERPLATE_DESC.search(text):
        return None
    if re.search(
        r"write a review|ask questions the .+? community|phone number,? email,? address|"
        r"\b(?:business|company) listed (?:in|on)\b|\bprofiled (?:on|in) .{0,60}directory\b|"
        r"مدرج(?:ة)? في دليل",
        text,
        re.I,
    ):
        return None
    if EMAIL_IN_TEXT.search(text):
        return None
    return text[:2000]


def normalize_field(
    field: str, value: str | None, *, country: str | None = None, company_name: str | None = None
) -> str | None:
    if value is None:
        return None
    if field == "website":
        return normalize_website(value)
    if field == "domain":
        return normalize_domain(value)
    if field == "phone":
        return normalize_phone(value, country=country)
    if field == "email":
        return normalize_email(value)
    if field == "description":
        return normalize_description(value, company_name=company_name)
    text = re.sub(r"\s+", " ", str(value)).strip()
    return text or None


def compute_data_level(rec: dict) -> DataLevel:
    """Match collector/clean.py promotion rules exactly."""
    has_contact = bool(rec.get("phone") or rec.get("email"))
    has_industry = bool(rec.get("industry"))
    has_desc = bool(rec.get("description"))
    if has_contact and has_industry and has_desc:
        return "gold"
    if has_contact and has_industry:
        return "silver"
    return "bronze"


URL_IN_TEXT_RE = re.compile(r"https?://[^\s<>\"')]+", re.I)
PHONE_CANDIDATE_RE = re.compile(r"(?:\+|00)?[0-9٠-٩][0-9٠-٩\s\-().]{6,18}[0-9٠-٩]")
SOCIAL_SKIP_DOMAINS = (
    "facebook.com",
    "fb.com",
    "fb.me",
    "instagram.com",
    "linkedin.com",
    "twitter.com",
    "x.com",
    "youtube.com",
    "tiktok.com",
    "wa.me",
    "whatsapp.com",
)


def phone_candidates(text: str, country: str | None = None):
    """Yield normalized voice contacts in source order, excluding fax labels."""
    for match in PHONE_CANDIDATE_RE.finditer(text):
        raw_phone = match.group(0).strip()
        prefix_ctx = text[max(0, match.start() - 18) : match.start()].lower()
        if re.search(r"(?:fax|فاكس)[:.\s-]*$", prefix_ctx):
            continue
        has_dial_prefix = raw_phone.startswith(("+", "00", "0", "٠"))
        has_phone_label = bool(
            re.search(r"(tel|phone|call|mobile|whatsapp|هاتف|جوال|تليفون|اتصل|واتساب)[:\s]*$", prefix_ctx)
        )
        # Skip bare registration/LEI IDs like "REGISTERED AS: 12401448"
        code, lengths = PHONE_RULES.get((country or "").upper(), ("", set()))
        formatted = code and re.match(rf"^{code}[ .-]+", normalize_digits(raw_phone))
        if not has_dial_prefix and not has_phone_label and not formatted:
            continue
        cleaned = normalize_phone(raw_phone, country=country)
        if formatted and cleaned and len(cleaned) - len(code) - 1 not in lengths:
            continue
        if cleaned:
            yield cleaned


def extract_contacts_from_text(text: str, *, country: str | None = None) -> dict[str, str]:
    """Deterministic regex pre-extractor for phone, email, and non-social website (saves LLM tokens)."""
    out: dict[str, str] = {}
    if not text:
        return out

    for raw_email in EMAIL_IN_TEXT.findall(text):
        cleaned = normalize_email(raw_email)
        if cleaned:
            out["email"] = cleaned
            break

    phone = next(phone_candidates(text, country), None)
    if phone:
        out["phone"] = phone

    for raw_url in URL_IN_TEXT_RE.findall(text):
        dom = normalize_domain(raw_url)
        if not dom:
            continue
        if any(dom == s or dom.endswith("." + s) for s in SOCIAL_SKIP_DOMAINS):
            continue
        site = normalize_website(raw_url)
        if site:
            out["website"] = site
            out["domain"] = dom
            break

    return out
