from pathlib import Path

import duckdb

from shared.schemas.lead_schemas import LeadRecord, LeadTier

COUNTRY_NAME_TO_CODE: dict[str, str] = {
    "egypt": "EG",
    "eg": "EG",
    "saudi arabia": "SA",
    "ksa": "SA",
    "sa": "SA",
    "uae": "AE",
    "united arab emirates": "AE",
    "ae": "AE",
    "kuwait": "KW",
    "kw": "KW",
    "bahrain": "BH",
    "bh": "BH",
    "qatar": "QA",
    "qa": "QA",
    "oman": "OM",
    "om": "OM",
    "jordan": "JO",
    "jo": "JO",
    "mena": "MENA",
}

_TIER_TO_TABLE: dict[LeadTier, str] = {
    "golden": "gold.companies",
    "bronze": "bronze.companies",
    "silver": "silver.companies",
}

_ENRICHABLE_FIELDS = ("phone", "email", "website", "industry", "description", "address")

_GENERIC_SQL_KEYWORDS = {
    "office", "company", "services", "service", "solutions", "solution",
    "center", "centre", "group", "general", "trading", "shop", "store",
    "business", "management", "tech", "international", "egypt", "saudi", "dubai",
}

_MANUFACTURER_NOISE_TERMS = (
    "games", "pet doctor", "vet games", "salon", "spa",
    "dentist", "buys used", "scrap materials", "supermarket",
)


def _escape_like_term(term: str) -> str:
    return term.replace("%", "").replace("_", "").strip().lower()


def normalize_country_codes(countries: set[str] | list[str]) -> list[str]:
    codes: list[str] = []
    for raw in countries:
        norm = raw.strip().lower()
        code = COUNTRY_NAME_TO_CODE.get(norm)
        if code and code not in codes:
            codes.append(code)
    return codes


class DuckDBLeadRepository:
    """Read-only DuckDB repository for the 1.26M-row Jusoor warehouse (`jusoor_levels.duckdb`)."""

    def __init__(self, db_path: str | Path = "data/jusoor_levels.duckdb"):
        self.db_path = str(db_path)
        self._conn = duckdb.connect(self.db_path, read_only=True)

    def close(self) -> None:
        self._conn.close()

    def count_by_tier(self) -> dict[str, int]:
        rows = self._conn.execute(
            "SELECT data_level, COUNT(*) FROM analytics.companies GROUP BY 1"
        ).fetchall()
        counts = {"golden": 0, "bronze": 0, "silver": 0}
        for level, cnt in rows:
            if level == "gold":
                counts["golden"] = int(cnt)
            elif level in ("bronze", "silver"):
                counts[level] = int(cnt)
        return counts

    def search_candidates(
        self,
        tier: LeadTier,
        keywords: set[str],
        countries: set[str],
        home_country: str = "",
        exclude_company_name: str = "",
        limit: int = 120,
        priority_keywords: list[str] | None = None,
        business_model: str = "",
    ) -> list[LeadRecord]:
        table = _TIER_TO_TABLE[tier]
        country_codes = normalize_country_codes(countries)
        home_code = COUNTRY_NAME_TO_CODE.get(home_country.strip().lower(), "")

        # Deterministic keyword list: ordered priority keywords first, then sorted fallback tokens.
        kw_list: list[str] = []
        seen_kw: set[str] = set()
        for raw_kw in [*(priority_keywords or []), *sorted(keywords)]:
            kw = _escape_like_term(raw_kw)
            if len(kw) < 3 or kw in _GENERIC_SQL_KEYWORDS or kw in seen_kw:
                continue
            kw_list.append(kw)
            seen_kw.add(kw)
            if len(kw_list) >= 30:
                break

        where_clauses: list[str] = []
        where_params: list[str | int] = []

        if exclude_company_name:
            where_clauses.append("lower(trim(company_name)) != ?")
            where_params.append(exclude_company_name.strip().lower())

        kw_hit_expr = "0"
        kw_hit_params: list[str] = []
        if kw_list:
            kw_parts: list[str] = []
            hit_parts: list[str] = []
            for kw in kw_list:
                like = f"%{kw}%"
                cond = (
                    "(lower(coalesce(industry, '')) LIKE ? "
                    "OR lower(company_name) LIKE ? "
                    "OR lower(coalesce(description, '')) LIKE ?)"
                )
                kw_parts.append(cond)
                where_params.extend([like, like, like])
                hit_parts.append(f"(CASE WHEN {cond} THEN 1 ELSE 0 END)")
                kw_hit_params.extend([like, like, like])
            where_clauses.append("(" + " OR ".join(kw_parts) + ")")
            kw_hit_expr = " + ".join(hit_parts)

        # Exclude obvious non-B2B / consumer noise for manufacturers unless explicitly requested.
        if business_model == "manufacturer":
            active_noise = [
                term for term in _MANUFACTURER_NOISE_TERMS
                if not any(term in kw or kw in term for kw in kw_list)
            ]
            for term in active_noise:
                like = f"%{term}%"
                where_clauses.append(
                    "(lower(coalesce(industry, '')) NOT LIKE ? "
                    "AND lower(coalesce(description, '')) NOT LIKE ?)"
                )
                where_params.extend([like, like])

        where_sql = ("WHERE " + " AND ".join(where_clauses)) if where_clauses else ""

        # Prioritize home country first, then target countries, without filtering out other strong leads.
        order_params: list[str] = []
        geo_cases: list[str] = []
        if home_code:
            geo_cases.append("WHEN country = ? THEN 2")
            order_params.append(home_code)
        if country_codes:
            placeholders = ", ".join("?" for _ in country_codes)
            geo_cases.append(f"WHEN country IN ({placeholders}) THEN 1")
            order_params.extend(country_codes)
        geo_order = f"(CASE {' '.join(geo_cases)} ELSE 0 END) DESC," if geo_cases else ""

        select_hit_sql = f"({kw_hit_expr}) AS kw_hits"
        query = f"""
            SELECT
                company_id,
                company_key,
                company_name,
                country,
                city,
                industry,
                description,
                email,
                phone,
                website,
                domain,
                head_count,
                address,
                signal_count,
                {select_hit_sql}
            FROM {table}
            {where_sql}
            ORDER BY (CASE WHEN kw_hits >= 2 THEN 2 WHEN kw_hits = 1 THEN 1 ELSE 0 END) DESC,
                     {geo_order}
                     kw_hits DESC,
                     signal_count DESC,
                     (CASE WHEN email IS NOT NULL THEN 1 ELSE 0 END) DESC,
                     (CASE WHEN phone IS NOT NULL THEN 1 ELSE 0 END) DESC
            LIMIT ?
        """
        rows = self._conn.execute(
            query, [*kw_hit_params, *where_params, *order_params, limit]
        ).fetchall()
        return self._records([row[:14] for row in rows], tier)

    def search_silver_sql(
        self,
        keywords: set[str] | None = None,
        countries: set[str] | None = None,
        home_country: str = "",
        exclude_company_name: str = "",
        exclude_ids: set[str] | None = None,
        exclude_names: set[str] | None = None,
        limit: int = 100,
        priority_keywords: list[str] | None = None,
        business_model: str = "",
    ) -> list[LeadRecord]:
        """Direct SQL query on `silver.companies` (no embeddings or RAG), excluding Gold matches."""
        if limit <= 0:
            return []

        country_codes = normalize_country_codes(countries or set())
        home_code = COUNTRY_NAME_TO_CODE.get(home_country.strip().lower(), "")
        kw_list: list[str] = []
        seen_kw: set[str] = set()
        for raw_kw in [*(priority_keywords or []), *sorted(keywords or set())]:
            kw = _escape_like_term(raw_kw)
            if len(kw) < 3 or kw in _GENERIC_SQL_KEYWORDS or kw in seen_kw:
                continue
            kw_list.append(kw)
            seen_kw.add(kw)
            if len(kw_list) >= 30:
                break

        where_clauses: list[str] = []
        where_params: list[str | int] = []

        if exclude_company_name:
            where_clauses.append("lower(trim(company_name)) != ?")
            where_params.append(exclude_company_name.strip().lower())

        if exclude_ids:
            id_list = sorted(exclude_ids)
            placeholders = ", ".join("?" for _ in id_list)
            where_clauses.append(
                f"(company_key NOT IN ({placeholders}) AND CAST(company_id AS VARCHAR) NOT IN ({placeholders}))"
            )
            where_params.extend([*id_list, *id_list])

        if exclude_names:
            name_list = sorted(exclude_names)
            placeholders = ", ".join("?" for _ in name_list)
            where_clauses.append(f"lower(trim(company_name)) NOT IN ({placeholders})")
            where_params.extend(name_list)

        kw_hit_expr = "0"
        kw_hit_params: list[str] = []
        if kw_list:
            kw_parts: list[str] = []
            hit_parts: list[str] = []
            for kw in kw_list:
                like = f"%{kw}%"
                cond = (
                    "(lower(coalesce(industry, '')) LIKE ? "
                    "OR lower(company_name) LIKE ? "
                    "OR lower(coalesce(description, '')) LIKE ?)"
                )
                kw_parts.append(cond)
                where_params.extend([like, like, like])
                hit_parts.append(f"(CASE WHEN {cond} THEN 1 ELSE 0 END)")
                kw_hit_params.extend([like, like, like])
            where_clauses.append("(" + " OR ".join(kw_parts) + ")")
            kw_hit_expr = " + ".join(hit_parts)

        if business_model == "manufacturer":
            active_noise = [
                term for term in _MANUFACTURER_NOISE_TERMS
                if not any(term in kw or kw in term for kw in kw_list)
            ]
            for term in active_noise:
                like = f"%{term}%"
                where_clauses.append(
                    "(lower(coalesce(industry, '')) NOT LIKE ? "
                    "AND lower(coalesce(description, '')) NOT LIKE ?)"
                )
                where_params.extend([like, like])

        where_sql = ("WHERE " + " AND ".join(where_clauses)) if where_clauses else ""

        order_params: list[str] = []
        geo_cases: list[str] = []
        if home_code:
            geo_cases.append("WHEN country = ? THEN 2")
            order_params.append(home_code)
        if country_codes:
            placeholders = ", ".join("?" for _ in country_codes)
            geo_cases.append(f"WHEN country IN ({placeholders}) THEN 1")
            order_params.extend(country_codes)
        geo_order = f"(CASE {' '.join(geo_cases)} ELSE 0 END) DESC," if geo_cases else ""

        select_hit_sql = f"({kw_hit_expr}) AS kw_hits"
        query = f"""
            SELECT
                company_id,
                company_key,
                company_name,
                country,
                city,
                industry,
                description,
                email,
                phone,
                website,
                domain,
                head_count,
                address,
                signal_count,
                {select_hit_sql}
            FROM silver.companies
            {where_sql}
            ORDER BY (CASE WHEN kw_hits >= 2 THEN 2 WHEN kw_hits = 1 THEN 1 ELSE 0 END) DESC,
                     {geo_order}
                     kw_hits DESC,
                     signal_count DESC,
                     (CASE WHEN email IS NOT NULL THEN 1 ELSE 0 END) DESC,
                     (CASE WHEN phone IS NOT NULL THEN 1 ELSE 0 END) DESC
            LIMIT ?
        """
        rows = self._conn.execute(
            query, [*kw_hit_params, *where_params, *order_params, limit]
        ).fetchall()
        return self._records([row[:14] for row in rows], "silver")

    def fetch_gold_by_ids(self, ids: list[str]) -> list[LeadRecord]:
        """Fetch newly promoted records from `gold.companies` by company_key or company_id."""
        clean_ids = [str(i).strip() for i in ids if str(i).strip()]
        if not clean_ids:
            return []
        placeholders = ", ".join("?" for _ in clean_ids)
        query = f"""
            SELECT
                company_id,
                company_key,
                company_name,
                country,
                city,
                industry,
                description,
                email,
                phone,
                website,
                domain,
                head_count,
                address,
                signal_count
            FROM gold.companies
            WHERE company_key IN ({placeholders})
               OR CAST(company_id AS VARCHAR) IN ({placeholders})
        """
        rows = self._conn.execute(query, [*clean_ids, *clean_ids]).fetchall()
        return self._records([row[:14] for row in rows], "golden")

    def _records(self, rows: list[tuple], tier: LeadTier) -> list[LeadRecord]:
        """rows: company_id, company_key, company_name, country, city, industry, description, email, phone, website,
        domain, head_count, address, signal_count."""
        company_keys = [r[1] for r in rows if r[13] and r[13] > 0]
        all_keys = [r[1] for r in rows if r[1]]
        signals_map = self._fetch_signals(company_keys)
        sources_map = self._fetch_source_urls(all_keys)

        records: list[LeadRecord] = []
        for row in rows:
            (
                company_id,
                company_key,
                company_name,
                country,
                city,
                industry,
                description,
                email,
                phone,
                website,
                domain,
                head_count,
                address,
                _signal_count,
            ) = row

            raw_fields = {
                "phone": phone,
                "email": email,
                "website": website,
                "industry": industry,
                "description": description,
                "address": address,
            }
            missing = [f for f in _ENRICHABLE_FIELDS if not raw_fields.get(f)]

            records.append(
                LeadRecord(
                    id=str(company_key or company_id),
                    tier=tier,
                    company_name=company_name,
                    category=industry or "Uncategorized",
                    subcategories=[],
                    country=country,
                    location=city or address or country,
                    description=description,
                    email=email,
                    phone=phone,
                    website=website,
                    domain=domain,
                    address=address,
                    company_size=head_count,
                    buying_signals=signals_map.get(company_key, []),
                    source_urls=sources_map.get(company_key, []),
                    missing_fields=missing,
                )
            )
        return records

    def _fetch_signals(self, company_keys: list[str]) -> dict[str, list[str]]:
        if not company_keys:
            return {}
        placeholders = ", ".join("?" for _ in company_keys)
        rows = self._conn.execute(
            f"""
            SELECT company_key, signal_type, evidence
            FROM analytics.fact_signal
            WHERE company_key IN ({placeholders})
            """,
            company_keys,
        ).fetchall()
        signals: dict[str, list[str]] = {}
        for key, sig_type, evidence in rows:
            label = f"{sig_type}: {evidence}" if evidence else str(sig_type)
            signals.setdefault(key, []).append(label[:160])
        return signals

    def _fetch_source_urls(self, company_keys: list[str]) -> dict[str, list[str]]:
        if not company_keys:
            return {}
        placeholders = ", ".join("?" for _ in company_keys)
        rows = self._conn.execute(
            f"""
            SELECT DISTINCT company_key, source_url
            FROM analytics.company_sources
            WHERE company_key IN ({placeholders})
              AND source_url IS NOT NULL
              AND source_url != ''
            """,
            company_keys,
        ).fetchall()
        sources: dict[str, list[str]] = {}
        for key, url in rows:
            urls = sources.setdefault(key, [])
            if len(urls) < 5:
                urls.append(str(url))
        return sources
