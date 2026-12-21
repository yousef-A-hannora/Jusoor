import json
import sqlite3
from pathlib import Path

from shared.schemas.lead_schemas import LeadRecord, LeadTier


class LeadRepository:
    """SQLite repository for the 3-tier (golden, bronze, silver) leads database."""

    def __init__(self, db_path: str | Path = "data/leads.db"):
        self.db_path = str(db_path)
        if self.db_path != ":memory:":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self.init_db()

    def init_db(self) -> None:
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS leads (
                id TEXT PRIMARY KEY,
                tier TEXT NOT NULL CHECK (tier IN ('golden', 'bronze', 'silver')),
                company_name TEXT NOT NULL,
                category TEXT NOT NULL,
                subcategories TEXT NOT NULL DEFAULT '[]',
                country TEXT NOT NULL,
                location TEXT NOT NULL,
                description TEXT,
                email TEXT,
                phone TEXT,
                website TEXT,
                domain TEXT,
                address TEXT,
                company_size TEXT,
                buying_signals TEXT NOT NULL DEFAULT '[]',
                source_urls TEXT NOT NULL DEFAULT '[]',
                missing_fields TEXT NOT NULL DEFAULT '[]'
            )
            """
        )
        # Upgrade existing SQLite schemas safely if columns are missing.
        existing_cols = {
            row["name"]
            for row in self._conn.execute("PRAGMA table_info(leads)").fetchall()
        }
        migrations = [
            ("domain", "ALTER TABLE leads ADD COLUMN domain TEXT"),
            ("address", "ALTER TABLE leads ADD COLUMN address TEXT"),
            ("source_urls", "ALTER TABLE leads ADD COLUMN source_urls TEXT NOT NULL DEFAULT '[]'"),
        ]
        for col, ddl in migrations:
            if col not in existing_cols:
                self._conn.execute(ddl)
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_leads_tier ON leads(tier)"
        )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_leads_country ON leads(country)"
        )
        self._conn.commit()

    def close(self) -> None:
        self._conn.close()

    def upsert_leads(self, leads: list[LeadRecord]) -> int:
        rows = [
            (
                lead.id,
                lead.tier,
                lead.company_name,
                lead.category,
                json.dumps(lead.subcategories),
                lead.country,
                lead.location,
                lead.description,
                lead.email,
                lead.phone,
                lead.website,
                lead.domain,
                lead.address,
                lead.company_size,
                json.dumps(lead.buying_signals),
                json.dumps(lead.source_urls),
                json.dumps(lead.missing_fields),
            )
            for lead in leads
        ]
        self._conn.executemany(
            """
            INSERT INTO leads (
                id, tier, company_name, category, subcategories, country,
                location, description, email, phone, website, domain, address,
                company_size, buying_signals, source_urls, missing_fields
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                tier = excluded.tier,
                company_name = excluded.company_name,
                category = excluded.category,
                subcategories = excluded.subcategories,
                country = excluded.country,
                location = excluded.location,
                description = excluded.description,
                email = excluded.email,
                phone = excluded.phone,
                website = excluded.website,
                domain = excluded.domain,
                address = excluded.address,
                company_size = excluded.company_size,
                buying_signals = excluded.buying_signals,
                source_urls = excluded.source_urls,
                missing_fields = excluded.missing_fields
            """,
            rows,
        )
        self._conn.commit()
        return len(rows)

    def get_by_tier(self, tier: LeadTier) -> list[LeadRecord]:
        cursor = self._conn.execute(
            "SELECT * FROM leads WHERE tier = ?",
            (tier,),
        )
        return [self._row_to_lead(row) for row in cursor.fetchall()]

    def count_by_tier(self) -> dict[str, int]:
        cursor = self._conn.execute(
            "SELECT tier, COUNT(*) AS cnt FROM leads GROUP BY tier"
        )
        counts = {"golden": 0, "bronze": 0, "silver": 0}
        for row in cursor.fetchall():
            counts[row["tier"]] = row["cnt"]
        return counts

    @staticmethod
    def _row_to_lead(row: sqlite3.Row) -> LeadRecord:
        return LeadRecord(
            id=row["id"],
            tier=row["tier"],
            company_name=row["company_name"],
            category=row["category"],
            subcategories=json.loads(row["subcategories"]),
            country=row["country"],
            location=row["location"],
            description=row["description"],
            email=row["email"],
            phone=row["phone"],
            website=row["website"],
            domain=row["domain"],
            address=row["address"],
            company_size=row["company_size"],
            buying_signals=json.loads(row["buying_signals"]),
            source_urls=json.loads(row["source_urls"]),
            missing_fields=json.loads(row["missing_fields"]),
        )
