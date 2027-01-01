"""Admin seeding, 24/7 agent guidance modes, category taxonomy, and resource-based auto-scaling."""

from __future__ import annotations

import argparse
import json
import logging
import os
import time
from functools import lru_cache
from typing import Any

import psutil
import yaml
from dotenv import dotenv_values

from api import auth
from shared import plans
from shared.config import COLLECTOR_DIR, ROOT
from shared.db.setup import connect, setup

logger = logging.getLogger("jusoor.admin")
DEFAULT_ADMIN_EMAIL = "admin@jusoor.io"
PUBLISHED = {"JusoorAdmin2026!"}      # was the default in this public repository: never accepted
MIN_PASSWORD = 12

AGENT_NAMES = ("collector", "enricher", "signal_collector", "embedder")
VALID_MODES = ("database_enrichment", "country_enrichment", "category_enrichment")
VALID_COUNTRIES = ("EG", "SA", "AE", "KW")
MAX_INSTANCES_PER_AGENT = 8

COUNTRY_CATALOG = [
    {"code": "EG", "en": "Egypt", "ar": "مصر"},
    {"code": "SA", "en": "Saudi Arabia", "ar": "السعودية"},
    {"code": "AE", "en": "United Arab Emirates", "ar": "الإمارات"},
    {"code": "KW", "en": "Kuwait", "ar": "الكويت"},
]

# All 30 discovery/warehouse categories with Arabic & English labels and SQL matching stems.
CATEGORY_CATALOG: list[dict[str, Any]] = [
    {"id": "food_manufacturing", "en": "Food & Beverage Manufacturing", "ar": "تصنيع الأغذية والمشروبات",
     "terms": ["food", "beverage", "dairy", "bakery", "confectionery", "أغذية", "مشروبات", "ألبان", "مخبوزات", "غذائية"]},
    {"id": "plastics_packaging", "en": "Plastics & Packaging", "ar": "البلاستيك والتعبئة والتغليف",
     "terms": ["plastic", "packaging", "polymer", "carton", "corrugated", "بلاستيك", "تغليف", "تعبئة", "بوليمر", "كرتون"]},
    {"id": "construction", "en": "Construction & Contracting", "ar": "المقاولات والإنشاءات",
     "terms": ["construction", "contracting", "contractor", "civil", "مقاولات", "إنشاءات", "مقاول", "بناء"]},
    {"id": "building_materials", "en": "Building Materials", "ar": "مواد البناء",
     "terms": ["building material", "cement", "ceramic", "marble", "granite", "gypsum", "paint", "مواد بناء", "أسمنت", "سيراميك", "رخام", "دهانات"]},
    {"id": "metals_steel", "en": "Metals & Steel", "ar": "المعادن والحديد والصلب",
     "terms": ["metal", "steel", "iron", "aluminium", "aluminum", "copper", "stainless", "حديد", "صلب", "معادن", "ألومنيوم", "نحاس"]},
    {"id": "chemicals", "en": "Chemicals & Detergents", "ar": "الكيماويات والمنظفات",
     "terms": ["chemical", "detergent", "solvent", "adhesive", "fertilizer", "كيماويات", "كيميائية", "منظفات", "أسمدة"]},
    {"id": "electrical", "en": "Electrical Equipment & Cables", "ar": "المعدات الكهربائية والكابلات",
     "terms": ["electrical", "cable", "transformer", "switchgear", "lighting", "solar", "كهرباء", "كهربائية", "كابلات", "إنارة"]},
    {"id": "machinery_industrial", "en": "Industrial Machinery & Equipment", "ar": "الآلات والمعدات الصناعية",
     "terms": ["machinery", "industrial equipment", "pump", "compressor", "generator", "cnc", "آلات", "معدات صناعية", "مضخات", "مولدات"]},
    {"id": "wood_timber", "en": "Wood & Timber", "ar": "الأخشاب والباليتات",
     "terms": ["wood", "timber", "plywood", "mdf", "pallet", "lumber", "أخشاب", "خشب", "باليتات"]},
    {"id": "logistics", "en": "Logistics, Shipping & Warehousing", "ar": "اللوجستيات والشحن والتخزين",
     "terms": ["logistics", "shipping", "freight", "transport", "warehouse", "customs", "شحن", "لوجستي", "نقل", "تخزين", "تخليص"]},
    {"id": "agriculture", "en": "Agriculture & Agribusiness", "ar": "الزراعة والإنتاج الزراعي",
     "terms": ["agriculture", "agricultural", "farm", "seeds", "irrigation", "feed", "زراعة", "زراعية", "أعلاف", "بذور", "ري"]},
    {"id": "hvac", "en": "HVAC & Refrigeration", "ar": "التكييف والتبريد",
     "terms": ["hvac", "air conditioning", "refrigeration", "cooling", "chiller", "ventilation", "تكييف", "تبريد", "تهوية"]},
    {"id": "furniture", "en": "Furniture & Interiors", "ar": "الأثاث والتجهيزات الداخلية",
     "terms": ["furniture", "interior", "office furniture", "mattress", "أثاث", "مفروشات", "ديكور"]},
    {"id": "textiles", "en": "Textiles & Garments", "ar": "المنسوجات والملابس",
     "terms": ["textile", "garment", "apparel", "fabric", "cotton", "spinning", "weaving", "منسوجات", "نسيج", "ملابس", "غزل"]},
    {"id": "automotive", "en": "Automotive & Spare Parts", "ar": "السيارات وقطع الغيار",
     "terms": ["automotive", "auto parts", "spare parts", "tire", "lubricant", "vehicle", "سيارات", "قطع غيار", "إطارات", "زيوت"]},
    {"id": "healthcare", "en": "Medical Supplies & Equipment", "ar": "المستلزمات والأجهزة الطبية",
     "terms": ["medical", "surgical", "laboratory", "diagnostic", "dental supply", "مستلزمات طبية", "أجهزة طبية", "مختبرات"]},
    {"id": "healthcare_services", "en": "Hospitals & Healthcare Services", "ar": "المستشفيات والخدمات الصحية",
     "terms": ["hospital", "clinic", "healthcare", "medical center", "مستشفى", "عيادة", "رعاية صحية", "مركز طبي"]},
    {"id": "pharma", "en": "Pharmaceuticals & Cosmetics", "ar": "الأدوية ومستحضرات التجميل",
     "terms": ["pharma", "pharmaceutical", "medicine", "cosmetic", "veterinary", "أدوية", "دوائية", "تجميل", "بيطرية"]},
    {"id": "printing_paper", "en": "Printing & Paper", "ar": "الطباعة والورق",
     "terms": ["printing", "print", "paper", "tissue", "stationery", "publishing", "طباعة", "ورق", "مطبعة", "مناديل"]},
    {"id": "oil_gas_energy", "en": "Oil, Gas & Energy", "ar": "النفط والغاز والطاقة",
     "terms": ["oil", "gas", "petroleum", "petrochemical", "energy", "renewable", "نفط", "بترول", "غاز", "طاقة"]},
    {"id": "it_services", "en": "IT Services & Software", "ar": "تقنية المعلومات والبرمجيات",
     "terms": ["software", "it service", "technology", "cloud", "cybersecurity", "erp", "برمجيات", "تقنية المعلومات", "تكنولوجيا"]},
    {"id": "electronics_hardware", "en": "Electronics & IT Hardware", "ar": "الإلكترونيات والأجهزة التقنية",
     "terms": ["electronics", "computer", "hardware", "networking", "pos", "إلكترونيات", "حاسبات", "أجهزة"]},
    {"id": "safety_security", "en": "Safety, Fire & Security", "ar": "الأمن والسلامة ومكافحة الحريق",
     "terms": ["safety", "security", "fire fighting", "cctv", "alarm", "ppe", "أمن", "سلامة", "إطفاء", "حريق"]},
    {"id": "cleaning_maintenance", "en": "Cleaning & Facility Management", "ar": "النظافة والصيانة وإدارة المرافق",
     "terms": ["cleaning", "maintenance", "facility", "pest control", "waste", "نظافة", "صيانة", "مرافق"]},
    {"id": "hospitality", "en": "Hospitality, Hotels & Catering", "ar": "الضيافة والفنادق والتموين",
     "terms": ["hospitality", "catering", "hotel", "resort", "restaurant supply", "ضيافة", "تموين", "فنادق", "فندق"]},
    {"id": "real_estate", "en": "Real Estate Development", "ar": "التطوير والاستثمار العقاري",
     "terms": ["real estate", "property", "developer", "عقارات", "تطوير عقاري", "استثمار عقاري"]},
    {"id": "marketing", "en": "Marketing, Advertising & Events", "ar": "التسويق والإعلان والفعاليات",
     "terms": ["marketing", "advertising", "branding", "exhibition", "events", "تسويق", "دعاية", "إعلان", "معارض"]},
    {"id": "professional_services", "en": "Consulting, Legal & Accounting", "ar": "الاستشارات والخدمات المهنية",
     "terms": ["consulting", "accounting", "audit", "legal", "engineeringfirm", "استشارات", "محاسبة", "قانونية", "هندسية"]},
    {"id": "education_training", "en": "Education & Training Centers", "ar": "التعليم ومراكز التدريب",
     "terms": ["training", "education", "academy", "school", "institute", "تدريب", "تعليم", "أكاديمية", "معهد"]},
    {"id": "gifts_household", "en": "Household Goods & Appliances", "ar": "الأدوات المنزلية والأجهزة",
     "terms": ["household", "kitchenware", "appliance", "glassware", "gift", "أدوات منزلية", "أجهزة منزلية", "زجاج"]},
]

CATEGORY_BY_ID: dict[str, dict[str, Any]] = {item["id"]: item for item in CATEGORY_CATALOG}


@lru_cache(maxsize=1)
def _keywords_category_terms() -> dict[str, list[str]]:
    """Augment category terms with key terms from collector's keywords.yaml when present."""
    path = COLLECTOR_DIR / "harness" / "collector" / "keywords.yaml"
    out: dict[str, list[str]] = {c["id"]: list(c["terms"]) for c in CATEGORY_CATALOG}
    if not path.exists():
        return out
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        for cat in data.get("categories") or []:
            cid = cat.get("id")
            if not cid:
                continue
            existing = out.setdefault(cid, [])
            seen = {t.lower() for t in existing}
            for lang in ("en", "ar"):
                for term in (cat.get(lang) or [])[:10]:
                    s = str(term).strip()
                    if len(s) >= 3 and s.lower() not in seen:
                        seen.add(s.lower())
                        existing.append(s)
    except Exception:
        pass
    return out


def category_like_patterns(category_id: str | None) -> list[str]:
    """SQL ILIKE patterns (e.g. ['%food%', '%أغذية%']) for matching companies in a category."""
    if not category_id:
        return []
    terms = _keywords_category_terms().get(category_id)
    if not terms:
        clean = category_id.replace("_", " ").strip()
        return [f"%{clean}%"] if clean else []
    return [f"%{t}%" for t in terms[:24]]


def configured_admin_credentials() -> tuple[str, str | None]:
    """The password is None without a usable ADMIN_PASSWORD: then there is no admin account."""
    env_file = dotenv_values(ROOT / ".env") if (ROOT / ".env").exists() else {}
    email = (os.environ.get("ADMIN_EMAIL") or env_file.get("ADMIN_EMAIL") or DEFAULT_ADMIN_EMAIL).strip().lower()
    password = (os.environ.get("ADMIN_PASSWORD") or env_file.get("ADMIN_PASSWORD") or "").strip()
    return email, password if len(password) >= MIN_PASSWORD and password not in PUBLISHED else None


def ensure_admin_schema(conn) -> None:
    sql_path = ROOT / "shared" / "db" / "sql" / "admin.sql"
    if sql_path.exists():
        conn.execute(sql_path.read_text(encoding="utf-8"))


def seed_admin(
    conn,
    email: str | None = None,
    password: str | None = None,
    *,
    name: str = "Jusoor Admin",
    reset_password: bool = False,
) -> dict[str, Any]:
    """Create the admin account from ADMIN_EMAIL and ADMIN_PASSWORD. Safe and idempotent. Without a usable ADMIN_PASSWORD
    nobody is made admin. An account that exists already and is not admin gets this password and loses its sessions:
    anybody can register an email on the website, also this one."""
    ensure_admin_schema(conn)
    cfg_email, cfg_password = configured_admin_credentials()
    target_email = (email or cfg_email).strip().lower()
    target_password = password or cfg_password
    if target_password is None:
        logger.warning("No admin account: set ADMIN_PASSWORD (at least %d characters, your own)", MIN_PASSWORD)
        return {"user_id": None, "email": None, "created": False}
    if len(target_password) < MIN_PASSWORD or target_password in PUBLISHED:
        raise ValueError(f"The admin password must have at least {MIN_PASSWORD} characters and be your own")

    with conn.transaction():
        existing = conn.execute(
            "SELECT user_id, email, is_admin FROM app.users WHERE email = %s",
            (target_email,),
        ).fetchone()
        if existing is None:
            hashed = auth.hash_password(target_password)
            row = conn.execute(
                """INSERT INTO app.users (email, password_hash, name, is_admin)
                   VALUES (%s, %s, %s, TRUE)
                   RETURNING user_id""",
                (target_email, hashed, name),
            ).fetchone()
            user_id = row["user_id"]
            plans.ensure_plan(conn, user_id)
            plans.set_plan(conn, target_email, "agency")
            created = True
        else:
            user_id = existing["user_id"]
            if reset_password or password is not None or not existing["is_admin"]:
                hashed = auth.hash_password(target_password)
                conn.execute(
                    "UPDATE app.users SET is_admin = TRUE, password_hash = %s, name = coalesce(name, %s) WHERE user_id = %s",
                    (hashed, name, user_id),
                )
                conn.execute("DELETE FROM app.sessions WHERE user_id = %s", (user_id,))
            plans.ensure_plan(conn, user_id)
            created = False
    return {"user_id": str(user_id), "email": target_email, "created": created}


def is_admin_user(conn, user_id) -> bool:
    if user_id is None:
        return False
    row = conn.execute("SELECT is_admin FROM app.users WHERE user_id = %s", (user_id,)).fetchone()
    return bool(row and row.get("is_admin"))


def normalize_instances_config(raw: Any) -> dict[str, int | str]:
    base: dict[str, int | str] = {name: "auto" for name in AGENT_NAMES}
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            raw = {}
    if not isinstance(raw, dict):
        return base
    for name in AGENT_NAMES:
        if name not in raw:
            continue
        val = raw[name]
        if isinstance(val, str) and val.strip().lower() == "auto":
            base[name] = "auto"
        else:
            try:
                num = int(val)
            except (TypeError, ValueError):
                base[name] = "auto"
            else:
                base[name] = max(0, min(MAX_INSTANCES_PER_AGENT, num))
    return base


# Short in-process cache so background loops can poll control state cleanly without DB churn.
_CONTROL_CACHE: tuple[float, dict[str, Any]] | None = None
_CACHE_TTL = 3.0


def invalidate_control_cache() -> None:
    global _CONTROL_CACHE
    _CONTROL_CACHE = None


def get_agent_control(conn, *, use_cache: bool = False) -> dict[str, Any]:
    global _CONTROL_CACHE
    now = time.monotonic()
    if use_cache and _CONTROL_CACHE is not None and now < _CONTROL_CACHE[0]:
        return dict(_CONTROL_CACHE[1])

    reg = conn.execute("SELECT to_regclass('work.agent_control') AS t").fetchone()
    if not reg or reg["t"] is None:
        default = {
            "enabled": True,
            "mode": "database_enrichment",
            "target_country": None,
            "target_category": None,
            "instances": {name: "auto" for name in AGENT_NAMES},
            "updated_at": None,
        }
        _CONTROL_CACHE = (now + _CACHE_TTL, default)
        return dict(default)

    row = conn.execute("SELECT * FROM work.agent_control WHERE control_id = 1").fetchone()
    if row is None:
        conn.execute("INSERT INTO work.agent_control (control_id) VALUES (1) ON CONFLICT DO NOTHING")
        row = conn.execute("SELECT * FROM work.agent_control WHERE control_id = 1").fetchone()

    out = {
        "enabled": bool(row["enabled"]),
        "mode": row["mode"] if row["mode"] in VALID_MODES else "database_enrichment",
        "target_country": row["target_country"] if row["mode"] == "country_enrichment" else None,
        "target_category": row["target_category"] if row["mode"] == "category_enrichment" else None,
        "instances": normalize_instances_config(row.get("instances")),
        "updated_at": row.get("updated_at"),
    }
    _CONTROL_CACHE = (now + _CACHE_TTL, out)
    return dict(out)


def update_agent_control(
    conn,
    *,
    enabled: bool | None = None,
    mode: str | None = None,
    target_country: str | None = None,
    target_category: str | None = None,
    instances: dict[str, int | str] | None = None,
    updated_by=None,
) -> dict[str, Any]:
    ensure_admin_schema(conn)
    current = get_agent_control(conn, use_cache=False)

    new_enabled = current["enabled"] if enabled is None else bool(enabled)
    new_mode = current["mode"] if mode is None else str(mode).strip()
    if new_mode not in VALID_MODES:
        raise ValueError(f"Unsupported mode: {new_mode}")

    if new_mode == "country_enrichment":
        cc = (target_country if target_country is not None else current.get("target_country") or "").strip().upper()
        if cc not in VALID_COUNTRIES:
            raise ValueError("Select a valid target country (EG, SA, AE, KW)")
        new_country, new_category = cc, None
    elif new_mode == "category_enrichment":
        cat = (target_category if target_category is not None else current.get("target_category") or "").strip()
        if not cat or cat not in CATEGORY_BY_ID:
            raise ValueError("Select a valid target category")
        new_country, new_category = None, cat
    else:
        new_country, new_category = None, None

    merged_instances = dict(current["instances"])
    if instances is not None:
        for k, v in instances.items():
            if k in AGENT_NAMES:
                merged_instances[k] = v
    clean_instances = normalize_instances_config(merged_instances)

    with conn.transaction():
        conn.execute(
            """UPDATE work.agent_control
               SET enabled = %s,
                   mode = %s,
                   target_country = %s,
                   target_category = %s,
                   instances = %s::jsonb,
                   updated_by = %s,
                   updated_at = now()
               WHERE control_id = 1""",
            (
                new_enabled,
                new_mode,
                new_country,
                new_category,
                json.dumps(clean_instances),
                updated_by,
            ),
        )
        # Re-prioritize existing queued work when switching focus, or enqueue missing Gold embeddings for focus scope.
        _apply_focus_boost(conn, new_mode, new_country, new_category)

    invalidate_control_cache()
    return get_agent_control(conn, use_cache=False)


def _apply_focus_boost(conn, mode: str, country: str | None, category: str | None) -> None:
    """Boost matching queued jobs and queue unembedded Gold companies in the chosen scope."""
    where_sql, params = scope_sql_filter(mode, country, category, alias="c")
    if where_sql:
        # Raise priority of matching queued enrich & signal_company jobs to priority 1
        conn.execute(
            f"""UPDATE work.jobs j
                SET priority = 1
                FROM core.companies c
                WHERE j.state = 'queued'
                  AND j.kind IN ('enrich', 'signal_company', 'embed')
                  AND j.key = c.company_id::text
                  AND {where_sql}""",
            params,
        )
    # Queue up to 300 unembedded Gold companies matching current scope so Embedder immediately focuses on them
    if conn.execute("SELECT to_regclass('core.company_embeddings') AS t").fetchone()["t"] is not None:
        extra = f"AND {where_sql}" if where_sql else ""
        conn.execute(
            f"""INSERT INTO work.jobs (kind, key, priority)
                SELECT 'embed', c.company_id::text, 2
                FROM core.companies c
                LEFT JOIN core.company_embeddings e USING (company_id)
                WHERE c.data_level = 'gold' AND e.company_id IS NULL {extra}
                LIMIT 300
                ON CONFLICT (kind, key) WHERE state IN ('queued', 'running') DO NOTHING""",
            params,
        )


def scope_sql_filter(
    mode: str | None,
    target_country: str | None,
    target_category: str | None,
    *,
    alias: str = "c",
) -> tuple[str, dict[str, Any]]:
    """Return (sql_predicate, named_params) to filter core.companies rows by the active admin guidance mode."""
    prefix = f"{alias}." if alias else ""
    if mode == "country_enrichment" and target_country in VALID_COUNTRIES:
        return f"{prefix}country = %(focus_country)s", {"focus_country": target_country}
    if mode == "category_enrichment" and target_category:
        patterns = category_like_patterns(target_category)
        if patterns:
            sql = (
                f"(coalesce({prefix}industry, '') ILIKE ANY(%(focus_patterns)s) "
                f"OR {prefix}company_name ILIKE ANY(%(focus_patterns)s) "
                f"OR coalesce({prefix}description, '') ILIKE ANY(%(focus_patterns)s) "
                f"OR EXISTS (SELECT 1 FROM crawl.sites s WHERE s.domain = {prefix}domain AND s.category = %(focus_cat_id)s))"
            )
            return sql, {"focus_patterns": patterns, "focus_cat_id": target_category}
    return "", {}


def system_resources() -> dict[str, Any]:
    vm = psutil.virtual_memory()
    cores = max(1, os.cpu_count() or 2)
    try:
        cpu_pct = round(psutil.cpu_percent(interval=None), 1)
    except Exception:
        cpu_pct = 0.0
    return {
        "total_memory_mb": round(vm.total / (1024 * 1024)),
        "available_memory_mb": round(vm.available / (1024 * 1024)),
        "used_memory_percent": round(vm.percent, 1),
        "cpu_cores": cores,
        "cpu_percent": cpu_pct,
    }


def recommend_instances(resources: dict[str, Any] | None = None) -> dict[str, int]:
    """Compute optimal instance count per 24/7 agent based on available RAM and CPU cores."""
    res = resources or system_resources()
    avail_mb = res["available_memory_mb"]
    cores = res["cpu_cores"]
    cpu_pct = res.get("cpu_percent", 0.0)

    # Keep ~1000 MB headroom for OS, Postgres, SearXNG, and the API server.
    usable_mb = max(250, avail_mb - 1000)
    busy_penalty = 0.6 if cpu_pct >= 85.0 else 1.0

    # Collector already manages an internal worker pool, so 1 instance is ideal under normal RAM, 2 on large hosts.
    collector_n = 2 if (usable_mb >= 4500 and cores >= 6 and busy_penalty == 1.0) else 1
    remaining_mb = max(0, usable_mb - collector_n * 500)

    enricher_cap = min(4, max(1, int((cores * 0.75) * busy_penalty)))
    enricher_n = max(1, min(enricher_cap, 1 + remaining_mb // 700))

    signal_cap = min(3, max(1, int((cores * 0.5) * busy_penalty)))
    signal_n = max(1, min(signal_cap, 1 + remaining_mb // 1100))

    embedder_cap = min(2, max(1, cores // 3 or 1))
    embedder_n = max(1, min(embedder_cap, 1 + remaining_mb // 1800))

    return {
        "collector": int(collector_n),
        "enricher": int(enricher_n),
        "signal_collector": int(signal_n),
        "embedder": int(embedder_n),
    }


def resolve_target_instances(control: dict[str, Any], resources: dict[str, Any] | None = None) -> dict[str, int]:
    """Effective target instance counts after applying global ON/OFF and per-agent Auto/Manual choices."""
    if not control.get("enabled", True):
        return {name: 0 for name in AGENT_NAMES}
    auto_rec = recommend_instances(resources)
    cfg = normalize_instances_config(control.get("instances"))
    resolved: dict[str, int] = {}
    for name in AGENT_NAMES:
        choice = cfg.get(name, "auto")
        resolved[name] = auto_rec[name] if choice == "auto" else int(choice)
    return resolved


def record_heartbeat(
    conn,
    worker_id: str,
    agent_name: str,
    *,
    host: str | None = None,
    pid: int | None = None,
    managed: bool = False,
    state: str = "running",
) -> None:
    if agent_name not in AGENT_NAMES:
        return
    reg = conn.execute("SELECT to_regclass('work.agent_instances') AS t").fetchone()
    if not reg or reg["t"] is None:
        return
    conn.execute(
        """INSERT INTO work.agent_instances (worker_id, agent_name, host, pid, managed, state, heartbeat_at)
           VALUES (%s, %s, %s, %s, %s, %s, now())
           ON CONFLICT (worker_id) DO UPDATE
           SET state = EXCLUDED.state,
               pid = coalesce(EXCLUDED.pid, work.agent_instances.pid),
               heartbeat_at = now()""",
        (worker_id, agent_name, host, pid, managed, state),
    )
    conn.execute("DELETE FROM work.agent_instances WHERE heartbeat_at < now() - interval '10 minutes'")


def remove_heartbeat(conn, worker_id: str) -> None:
    reg = conn.execute("SELECT to_regclass('work.agent_instances') AS t").fetchone()
    if not reg or reg["t"] is None:
        return
    conn.execute("DELETE FROM work.agent_instances WHERE worker_id = %s", (worker_id,))


def active_instances_by_agent(conn, *, fresh_seconds: int = 90) -> dict[str, list[dict[str, Any]]]:
    out: dict[str, list[dict[str, Any]]] = {name: [] for name in AGENT_NAMES}
    reg = conn.execute("SELECT to_regclass('work.agent_instances') AS t").fetchone()
    if not reg or reg["t"] is None:
        return out
    rows = conn.execute(
        """SELECT worker_id, agent_name, host, pid, managed, state, started_at, heartbeat_at
           FROM work.agent_instances
           WHERE heartbeat_at >= now() - make_interval(secs => %s)
           ORDER BY started_at ASC, worker_id ASC""",
        (fresh_seconds,),
    ).fetchall()
    for row in rows:
        name = row["agent_name"]
        if name in out:
            out[name].append(dict(row))
    return out


def instance_should_work(conn, worker_id: str, agent_name: str, *, fresh_seconds: int = 90) -> bool:
    """Return True if 24/7 agents are enabled and this worker sits within the allowed instance count."""
    control = get_agent_control(conn, use_cache=True)
    if not control["enabled"]:
        return False
    target = resolve_target_instances(control).get(agent_name, 1)
    if target <= 0:
        return False
    active = active_instances_by_agent(conn, fresh_seconds=fresh_seconds).get(agent_name, [])
    ids = [r["worker_id"] for r in active]
    if worker_id not in ids:
        return True
    return ids.index(worker_id) < target


def dashboard_snapshot(conn, managed_status: dict[str, Any] | None = None) -> dict[str, Any]:
    """Complete admin dashboard payload: control state, resource recommendations, live instances, and DB KPIs."""
    ensure_admin_schema(conn)
    control = get_agent_control(conn, use_cache=False)
    resources = system_resources()
    recommended = recommend_instances(resources)
    effective_targets = resolve_target_instances(control, resources)
    live_db = active_instances_by_agent(conn)

    # Company counts (overall + in active scope)
    by_level = {"gold": 0, "silver": 0, "bronze": 0}
    for row in conn.execute("SELECT data_level, count(*) AS n FROM core.companies GROUP BY 1").fetchall():
        by_level[row["data_level"]] = row["n"]

    where_sql, params = scope_sql_filter(control["mode"], control["target_country"], control["target_category"], alias="c")
    scoped_by_level = dict(by_level)
    if where_sql:
        scoped_by_level = {"gold": 0, "silver": 0, "bronze": 0}
        for row in conn.execute(
            f"SELECT c.data_level, count(*) AS n FROM core.companies c WHERE {where_sql} GROUP BY 1",
            params,
        ).fetchall():
            scoped_by_level[row["data_level"]] = row["n"]

    dm_count = conn.execute("SELECT count(*) AS n FROM core.decision_makers").fetchone()["n"]
    signals_count = 0
    if conn.execute("SELECT to_regclass('analytics.fact_signal') AS t").fetchone()["t"] is not None:
        signals_count = conn.execute("SELECT count(*) AS n FROM analytics.fact_signal").fetchone()["n"]
    embeddings_count = 0
    if conn.execute("SELECT to_regclass('core.company_embeddings') AS t").fetchone()["t"] is not None:
        embeddings_count = conn.execute("SELECT count(*) AS n FROM core.company_embeddings").fetchone()["n"]

    # Queue counts per agent
    queue_by_kind: dict[str, dict[str, int]] = {}
    for row in conn.execute(
        "SELECT kind, state, count(*) AS n FROM work.jobs WHERE state IN ('queued', 'running') GROUP BY 1, 2"
    ).fetchall():
        queue_by_kind.setdefault(row["kind"], {})[row["state"]] = row["n"]

    frontier_counts: dict[str, int] = {}
    for row in conn.execute(
        "SELECT state, count(*) AS n FROM crawl.frontier WHERE state IN ('queued', 'running') GROUP BY 1"
    ).fetchall():
        frontier_counts[row["state"]] = row["n"]

    agent_queues = {
        "collector": {
            "queued": frontier_counts.get("queued", 0),
            "running": frontier_counts.get("running", 0),
        },
        "enricher": {
            "queued": queue_by_kind.get("enrich", {}).get("queued", 0),
            "running": queue_by_kind.get("enrich", {}).get("running", 0),
        },
        "signal_collector": {
            "queued": queue_by_kind.get("signal_company", {}).get("queued", 0)
            + queue_by_kind.get("signal_feed", {}).get("queued", 0),
            "running": queue_by_kind.get("signal_company", {}).get("running", 0)
            + queue_by_kind.get("signal_feed", {}).get("running", 0),
        },
        "embedder": {
            "queued": queue_by_kind.get("embed", {}).get("queued", 0),
            "running": queue_by_kind.get("embed", {}).get("running", 0),
        },
    }

    managed_procs = (managed_status or {}).get("processes") or {}
    agents_summary = {}
    for name in AGENT_NAMES:
        db_workers = live_db.get(name, [])
        local_pids = managed_procs.get(name, [])
        # Combine live heartbeats and freshly spawned local processes
        running_count = max(
            sum(1 for w in db_workers if w.get("state") == "running"),
            len(local_pids),
        )
        agents_summary[name] = {
            "configured": control["instances"].get(name, "auto"),
            "recommended_auto": recommended[name],
            "target_instances": effective_targets[name],
            "active_instances": running_count,
            "paused_instances": sum(1 for w in db_workers if w.get("state") == "paused"),
            "local_pids": local_pids,
            "workers": [
                {
                    "worker_id": w["worker_id"],
                    "host": w["host"],
                    "pid": w["pid"],
                    "state": w["state"],
                    "managed": w["managed"],
                }
                for w in db_workers
            ],
            "queue": agent_queues[name],
        }

    return {
        "control": control,
        "resources": resources,
        "recommended_instances": recommended,
        "agents": agents_summary,
        "database": {
            "total_companies": sum(by_level.values()),
            "by_level": by_level,
            "scoped_total": sum(scoped_by_level.values()),
            "scoped_by_level": scoped_by_level,
            "decision_makers": dm_count,
            "buying_signals": signals_count,
            "embeddings": embeddings_count,
        },
        "catalog": {
            "countries": COUNTRY_CATALOG,
            "categories": [
                {"id": c["id"], "en": c["en"], "ar": c["ar"]}
                for c in CATEGORY_CATALOG
            ],
        },
    }


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="python -m shared.admin")
    sub = parser.add_subparsers(dest="command", required=True)
    seed_cmd = sub.add_parser("seed", help="Create or update the seeded admin account")
    seed_cmd.add_argument("--email", default=None, help=f"Admin email (default: ADMIN_EMAIL or {DEFAULT_ADMIN_EMAIL})")
    seed_cmd.add_argument("--password", default=None, help="Admin password (min 8 chars)")
    seed_cmd.add_argument("--name", default="Jusoor Admin", help="Display name")
    seed_cmd.add_argument("--reset-password", action="store_true", help="Overwrite password if admin already exists")
    args = parser.parse_args(argv)

    if args.command == "seed":
        with connect() as conn:
            setup(conn)
            info = seed_admin(
                conn,
                email=args.email,
                password=args.password,
                name=args.name,
                reset_password=bool(args.reset_password or args.password),
            )
        print(json.dumps(info, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
