"""Unauthenticated 2-minute live demo preview & XSS-safe 5-lead HTML teaser."""

from __future__ import annotations

import html
import os
import re
import threading
import time
from collections import deque
from typing import Literal

import psycopg
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator

from shared.db.setup import connect
from shared.tickets import OPT_OUT_FILTER
from shared.input_guardrails import clean_text

route = APIRouter()

_RATE_LIMIT = 5
_WINDOW_SECONDS = 3600
_PRUNE_THRESHOLD = 1000
_MAX_TRACKED_IPS = 10000
_hits: dict[str, deque[float]] = {}
_hits_lock = threading.Lock()


def database():
    try:
        conn = connect()
    except (psycopg.OperationalError, RuntimeError) as exc:
        raise HTTPException(status_code=503, detail="Database unavailable") from exc
    try:
        yield conn
    finally:
        conn.close()


def _client_ip(request: Request) -> str:
    if os.environ.get("DEMO_TRUST_PROXY") == "1":
        fwd = request.headers.get("x-forwarded-for", "")
        if fwd.strip():
            return fwd.split(",")[-1].strip()
    return request.client.host if request.client else "unknown"


def _prune_hits(now: float) -> None:
    empty_keys = []
    for k, q in _hits.items():
        while q and now - q[0] >= _WINDOW_SECONDS:
            q.popleft()
        if not q:
            empty_keys.append(k)
    for k in empty_keys:
        _hits.pop(k, None)
    if len(_hits) > _MAX_TRACKED_IPS:
        oldest = sorted(_hits.items(), key=lambda kv: kv[1][0] if kv[1] else 0.0)
        for k, _ in oldest[: len(_hits) - _MAX_TRACKED_IPS]:
            _hits.pop(k, None)


def _check_rate_limit(ip: str) -> None:
    now = time.monotonic()
    with _hits_lock:
        if len(_hits) > _PRUNE_THRESHOLD:
            _prune_hits(now)
        bucket = _hits.setdefault(ip, deque())
        while bucket and now - bucket[0] >= _WINDOW_SECONDS:
            bucket.popleft()
        if len(bucket) >= _RATE_LIMIT:
            retry_after = max(1, int(_WINDOW_SECONDS - (now - bucket[0])))
            raise HTTPException(
                status_code=429,
                detail="Demo rate limit exceeded (5 requests per hour).",
                headers={"Retry-After": str(retry_after)},
            )
        bucket.append(now)


def _reset_rate_limits() -> None:
    with _hits_lock:
        _hits.clear()


def _mask_phone(phone: str | None) -> str | None:
    if not phone:
        return None
    s = str(phone).strip()
    return (s[:4] + " •••• ••••") if len(s) > 4 else "••••"


def _mask_email(email: str | None) -> str | None:
    if not email or "@" not in str(email):
        return None
    _, _, domain = str(email).partition("@")
    return f"•••@{domain}"


class DemoRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    product_or_service: str = Field(min_length=2, max_length=200)
    country: Literal["AE", "SA", "EG", "KW"]
    industry: str | None = Field(default=None, max_length=120)
    format: Literal["json", "teaser_html"] | None = None

    @field_validator("product_or_service", "industry", mode="before")
    @classmethod
    def clean_demo_text(cls, value, info):
        limit = 200 if info.field_name == "product_or_service" else 120
        return clean_text(value, max_length=limit) if value is not None else None


_AR_TO_EN_DEMO_TERMS: dict[str, str] = {
    "تغليف": "packaging",
    "تعبئة": "packaging",
    "عبوات": "packaging",
    "أغذية": "food",
    "اغذية": "food",
    "غذائية": "food",
    "غذاء": "food",
    "مقاولات": "construction",
    "إنشاءات": "construction",
    "انشاءات": "construction",
    "بناء": "building",
    "شحن": "logistics",
    "لوجستيات": "logistics",
    "نقل": "logistics",
    "فنادق": "hotel",
    "فندق": "hotel",
    "ضيافة": "hospitality",
    "مستشفيات": "medical",
    "مستشفى": "hospital",
    "طبي": "medical",
    "طبية": "medical",
    "أدوية": "pharma",
    "ادوية": "pharma",
    "بلاستيك": "plastic",
    "حديد": "steel",
    "معادن": "metal",
    "نظافة": "cleaning",
    "منظفات": "cleaning",
    "برمجيات": "software",
    "تقنية": "software",
    "كهرباء": "electrical",
    "كهربائية": "electrical",
    "أثاث": "furniture",
    "اثاث": "furniture",
    "تكييف": "hvac",
    "تبريد": "hvac",
    "كيماويات": "chemical",
    "طباعة": "printing",
    "ورق": "paper",
    "سيارات": "automotive",
    "زراعة": "agriculture",
    "عقارات": "real estate",
    "مطاعم": "restaurant",
    "مطعم": "restaurant",
    "تجميل": "cosmetic",
}


def _escape_ilike(term: str) -> str:
    return "%" + term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def _expand_demo_patterns(keyword: str) -> list[str]:
    patterns = [_escape_ilike(keyword)]
    low = keyword.lower()
    for ar, en in _AR_TO_EN_DEMO_TERMS.items():
        if ar in low:
            en_pat = _escape_ilike(en)
            if en_pat not in patterns:
                patterns.append(en_pat)
    return patterns[:4]


def _render_teaser_html(req: DemoRequest, leads: list[dict]) -> str:
    rows = []
    for i, lead in enumerate(leads[:5], 1):
        name = html.escape(str(lead.get("company_name") or ""))
        city = html.escape(str(lead.get("city") or ""))
        ind = html.escape(str(lead.get("industry") or ""))
        contact = (
            "<em>أنشئ حسابًا لفتح بيانات التواصل الكاملة</em>"
            if lead.get("masked")
            else html.escape(" · ".join(x for x in (lead.get("phone"), lead.get("email")) if x))
        )
        rows.append(
            f"<li><strong>{i}. {name}</strong> — {ind}"
            + (f" ({city})" if city else "")
            + f"<br><span dir=\"ltr\">{contact}</span></li>"
        )
    heading = html.escape(f"أفضل {len(rows)} شركات مناسبة في {req.country} لـ {req.product_or_service}")
    body = "".join(rows) if rows else "<li>لم نعثر على شركات مطابقة حاليًا.</li>"
    return (
        f"<section class=\"jusoor-teaser\" dir=\"rtl\">"
        f"<h2>{heading}</h2>"
        f"<ol>{body}</ol>"
        f"</section>"
    )


@route.post("/demo/preview")
def demo_preview(
    req: DemoRequest,
    request: Request,
    format: Literal["json", "teaser_html"] | None = Query(default=None),
    conn=Depends(database),
):
    _check_rate_limit(_client_ip(request))
    out_format = format or req.format or "json"
    keyword = (req.industry or req.product_or_service).strip()
    if len(re.sub(r"[\W_]+", "", keyword, flags=re.UNICODE)) < 2:
        raise HTTPException(status_code=422, detail="Provide at least 2 alphanumeric characters.")
    patterns = _expand_demo_patterns(keyword)
    match_clauses = []
    params: list[str] = [req.country]
    for pat in patterns:
        match_clauses.append(
            "(c.industry ILIKE %s ESCAPE '\\' OR c.description ILIKE %s ESCAPE '\\' OR c.company_name ILIKE %s ESCAPE '\\')"
        )
        params.extend([pat, pat, pat])
    where_match = " OR ".join(match_clauses)

    rows = conn.execute(
        f"""SELECT c.company_name, c.country, c.city, c.industry, c.description,
                   c.phone, c.email, c.website
            FROM core.companies c
            WHERE c.data_level = 'gold'
              AND c.country = %s
              AND ({where_match})
              {OPT_OUT_FILTER}
            ORDER BY c.company_id
            LIMIT 10""",
        tuple(params),
    ).fetchall()

    leads: list[dict] = []
    for idx, row in enumerate(rows, 1):
        masked = idx > 3
        leads.append({
            "rank": idx,
            "company_name": row.get("company_name"),
            "country": row.get("country"),
            "city": row.get("city"),
            "industry": row.get("industry"),
            "website": row.get("website"),
            "phone": _mask_phone(row.get("phone")) if masked else row.get("phone"),
            "email": _mask_email(row.get("email")) if masked else row.get("email"),
            "masked": masked,
        })

    if out_format == "teaser_html":
        return HTMLResponse(content=_render_teaser_html(req, leads))
    return {"country": req.country, "total_preview": len(leads), "leads": leads}
