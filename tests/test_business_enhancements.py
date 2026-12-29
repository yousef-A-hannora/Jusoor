r"""Offline tests for Wave 1 core business-model enhancements.

Run:
    .\.venv\Scripts\python.exe -m tests.test_business_enhancements
"""

from __future__ import annotations

import asyncio
import os
import unittest
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from agents.enricher import checker, planner
from agents.identifier import search as id_search
from agents.scorer import silver as scorer_silver
from agents.scorer.agent import NeedScorerAgent
from agents.scorer.schemas import ScorerLeadInput
from api import tickets as api_tickets
from shared import tickets as shared_tickets
from shared.schemas.input_schemas import CompanyInput
from shared.schemas.output_schemas import CompanyProfile, Evidence, Offering
from workflow import ticket_worker


class _FakeResult:
    def __init__(self, rows=None, rowcount=1):
        self._rows = list(rows or [])
        self.rowcount = rowcount

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)

    def __iter__(self):
        return iter(self._rows)


class _FakeCursor:
    def __init__(self, conn):
        self._conn = conn

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def executemany(self, sql, params_list):
        self._conn.many_calls.append((sql, list(params_list)))


class _FakeConn:
    def __init__(self, handler=None):
        self.calls: list[tuple[str, object]] = []
        self.many_calls: list[tuple[str, list]] = []
        self._handler = handler

    def transaction(self):
        return nullcontext()

    def cursor(self):
        return _FakeCursor(self)

    def execute(self, sql, params=None):
        self.calls.append((sql, params))
        if self._handler is not None:
            return self._handler(sql, params)
        return _FakeResult()


def _sample_profile() -> CompanyProfile:
    return CompanyProfile(
        company_name="Acme Packaging",
        country="EG",
        languages=["en"],
        primary_domain="packaging",
        business_model="manufacturer",
        offerings=[
            Offering(
                name="Flexible Packaging",
                kind="product",
                description="Printed food-grade pouches and film rolls.",
                category="packaging",
                evidence=[Evidence(snippet="food-grade pouches", source_url="https://acmepack.example")],
            )
        ],
        target_buyer_segments=["Food & Beverage"],
        geography_served=["EG", "SA", "AE"],
        confidence=0.9,
    )


class TestGccPlannerOrdering(unittest.TestCase):
    def test_pick_orders_gcc_high_arpu_first(self):
        conn = _FakeConn(lambda sql, params: _FakeResult([{"company_id": 10}, {"company_id": 20}]))
        ids = planner.pick(conn, "c.data_level = 'silver'", 50)
        self.assertEqual(ids, [10, 20])
        sql, _ = conn.calls[0]
        self.assertIn(
            "ORDER BY CASE c.country WHEN 'AE' THEN 0 WHEN 'KW' THEN 1 WHEN 'SA' THEN 2 WHEN 'EG' THEN 3 ELSE 4 END, c.company_id",
            sql,
        )
        self.assertIn("right(lower(c.domain), length(o.domain) + 1) = '.' || o.domain", sql)


class TestOptOutCompliance(unittest.TestCase):
    def test_opt_out_company_normalizes_domain_and_upserts(self):
        def handler(sql, params):
            if "SELECT company_key" in sql:
                return _FakeResult([{"company_key": "ck_123"}])
            return _FakeResult()

        conn = _FakeConn(handler)
        norm = shared_tickets.opt_out_company(
            conn, "https://WWW.ExampleCorp.com/privacy", reason="PDPL request", requested_by="legal@examplecorp.com"
        )
        self.assertEqual(norm, "examplecorp.com")
        self.assertTrue(any("SELECT company_key FROM core.companies" in s for s, _ in conn.calls))
        insert_calls = [(s, p) for s, p in conn.calls if "INSERT INTO meta.opt_out_companies" in s]
        self.assertEqual(len(insert_calls), 1)
        self.assertEqual(insert_calls[0][1], ("examplecorp.com", "ck_123", "PDPL request", "legal@examplecorp.com"))

    def test_opt_out_company_rejects_invalid_domains(self):
        conn = _FakeConn()
        for bad in ("not-a-domain", ".com", "127.0.0.1", "foo..bar", "-bad.com"):
            with self.assertRaises(ValueError, msg=f"Should reject {bad}"):
                shared_tickets.opt_out_company(conn, bad)

    def test_sql_queries_filter_opted_out_companies_everywhere(self):
        expected = "right(lower(c.domain), length(o.domain) + 1) = '.' || o.domain"

        # shared/tickets.py: leads, matches, match_summary, get
        def ticket_handler(sql, params):
            if "FROM app.tickets t" in sql:
                return _FakeResult([{"ticket_id": "t1", "status": "done", "session": {}}])
            return _FakeResult([{"total": 0, "scored": 0, "failed": 0, "added_later": 0}])

        conn = _FakeConn(ticket_handler)
        shared_tickets.leads(conn, "00000000-0000-0000-0000-000000000001", "user-1")
        shared_tickets.matches(conn, "00000000-0000-0000-0000-000000000001", "user-1")
        shared_tickets.match_summary(conn, "00000000-0000-0000-0000-000000000001", "user-1")
        shared_tickets.get(conn, "00000000-0000-0000-0000-000000000001", "user-1")
        # last call is the lead count query in get()
        lead_queries = [sql for sql, _ in conn.calls if "app.ticket_leads l" in sql]
        self.assertEqual(len(lead_queries), 5)
        for sql in lead_queries:
            self.assertIn("meta.opt_out_companies", sql)
            self.assertIn(expected, sql)

        # agents/identifier/search.py: nearest
        id_conn = _FakeConn()
        with patch.object(id_search, "to_sql", return_value="[0.1,0.2]"):
            id_search.nearest(id_conn, [0.1, 0.2], ["AE"], 10)
        self.assertIn(expected, id_conn.calls[0][0])

        # agents/scorer/silver.py: find_silver_backfill
        sil_conn = _FakeConn(lambda sql, params: _FakeResult([]))
        scorer_silver.find_silver_backfill(
            sil_conn,
            _sample_profile(),
            {"countries": ["AE"], "categories": ["Food"], "priority_keywords": ["food"]},
            needed=10,
        )
        self.assertIn(expected, sil_conn.calls[0][0])

        # workflow/ticket_worker.py: company_ids and watching
        tw_conn = _FakeConn(lambda sql, params: _FakeResult([]))
        ticket_worker.company_ids(tw_conn, ["ck_1"])
        ticket_worker.watching(tw_conn, 99)
        self.assertIn(expected, tw_conn.calls[0][0])
        self.assertIn(expected, tw_conn.calls[1][0])

        # agents/enricher/planner.py: FREE
        self.assertIn(expected, planner.FREE)

    def test_api_opt_out_auth_and_validation(self):
        app = FastAPI()
        app.include_router(api_tickets.route)
        fake_conn = _FakeConn(lambda sql, params: _FakeResult([]))

        def override_db():
            yield fake_conn

        app.dependency_overrides[api_tickets.database] = override_db
        client = TestClient(app)

        # 1. With COMPLIANCE_API_KEY unset: unauth -> 401; valid bearer -> 202
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("COMPLIANCE_API_KEY", None)
            r_unauth = client.post("/compliance/opt-out", json={"domain": "secret-firm.ae"})
            self.assertEqual(r_unauth.status_code, 401)

            with patch.object(api_tickets.auth, "user_of", return_value="u-1"):
                r_ok = client.post(
                    "/compliance/opt-out",
                    headers={"Authorization": "Bearer good-token"},
                    json={"domain": "https://www.secret-firm.ae/contact", "reason": "UAE PDPL", "requested_by": "dpo"},
                )
                self.assertEqual(r_ok.status_code, 202)
                self.assertEqual(r_ok.json(), {"status": "recorded"})

                for bad_dom in (".com", "127.0.0.1", "foo..bar", "-bad.com"):
                    r_bad = client.post(
                        "/compliance/opt-out",
                        headers={"Authorization": "Bearer good-token"},
                        json={"domain": bad_dom},
                    )
                    self.assertEqual(r_bad.status_code, 422, msg=f"Expected 422 for {bad_dom}")

        # 2. With COMPLIANCE_API_KEY set: bearer alone -> 401; matching X-Compliance-Key -> 202
        with patch.dict(os.environ, {"COMPLIANCE_API_KEY": "super-secret-compliance-key"}, clear=False):
            r_no_key = client.post("/compliance/opt-out", json={"domain": "secret-firm.ae"})
            self.assertEqual(r_no_key.status_code, 401)

            r_wrong_key = client.post(
                "/compliance/opt-out",
                headers={"X-Compliance-Key": "wrong"},
                json={"domain": "secret-firm.ae"},
            )
            self.assertEqual(r_wrong_key.status_code, 401)

            r_key_ok = client.post(
                "/compliance/opt-out",
                headers={"X-Compliance-Key": "super-secret-compliance-key"},
                json={"domain": "secret-firm.ae"},
            )
            self.assertEqual(r_key_ok.status_code, 202)
            self.assertEqual(r_key_ok.json(), {"status": "recorded"})

    def test_app_sql_contains_opt_out_and_zero_lock_bounce_constraint(self):
        sql = Path("shared/db/sql/app.sql").read_text(encoding="utf-8")
        self.assertIn("CREATE SCHEMA IF NOT EXISTS meta;", sql)
        self.assertIn("CREATE TABLE IF NOT EXISTS meta.opt_out_companies", sql)
        self.assertIn("pg_get_constraintdef(oid) LIKE '%closed_company%'", sql)
        for outcome in ("bounced", "wrong_number", "closed_company"):
            self.assertIn(f"'{outcome}'", sql)


class TestFeedbackAndChecker(unittest.TestCase):
    def test_bounce_feedback_skips_scorer_outcomes_and_enqueues_priority_1(self):
        def handler(sql, params):
            if "INSERT INTO app.lead_feedback" in sql:
                return _FakeResult(rowcount=1)
            if "SELECT company_id FROM app.ticket_leads" in sql:
                return _FakeResult([{"company_id": 777}])
            return _FakeResult(rowcount=1)

        conn = _FakeConn(handler)
        for outcome in ("bounced", "wrong_number", "closed_company"):
            conn.calls.clear()
            conn.many_calls.clear()
            saved = shared_tickets.feedback(conn, 42, "u1", outcome, note="hard bounce")
            self.assertTrue(saved)
            self.assertFalse(any("analytics.scorer_outcomes" in s for s, _ in conn.calls))
            self.assertTrue(any("UPDATE core.enrichment_state SET next_try_at = now()" in s for s, _ in conn.calls))
            self.assertEqual(len(conn.many_calls), 1)
            _, rows = conn.many_calls[0]
            self.assertEqual(rows, [("enrich", "777", 0, 1)])

    def test_positive_feedback_still_writes_scorer_outcomes(self):
        conn = _FakeConn(lambda sql, params: _FakeResult(rowcount=1))
        saved = shared_tickets.feedback(conn, 42, "u1", "meeting")
        self.assertTrue(saved)
        self.assertTrue(any("analytics.scorer_outcomes" in s for s, _ in conn.calls))
        self.assertEqual(len(conn.many_calls), 0)

    def test_checker_verdicts(self):
        good = {
            "data_level": "gold",
            "country": "AE",
            "phone": "+97141234567",
            "email": "sales@realindustrial.ae",
            "website": "https://realindustrial.ae",
            "description": "Leading manufacturer of industrial packaging films in Dubai.",
            "industry": "Packaging",
        }
        self.assertEqual(checker.check_company_record(good, bounce_count=0).status, "ok")

        v_stale = checker.check_company_record(good, bounce_count=0, is_stale=True)
        self.assertEqual(v_stale.status, "suspicious")
        self.assertIn("stale_gold_record", v_stale.reasons)

        v_bad_ws = checker.check_company_record({**good, "website": "n/a"}, bounce_count=0)
        self.assertEqual(v_bad_ws.status, "demote")
        self.assertIn("placeholder_or_dead_domain", v_bad_ws.reasons)

        sus = {**good, "email": "owner@gmail.com", "phone": "00000000", "description": ""}
        v_sus = checker.check_company_record(sus, bounce_count=0)
        self.assertEqual(v_sus.status, "suspicious")
        self.assertIn("freemail_or_personal_email", v_sus.reasons)
        self.assertIn("invalid_or_placeholder_phone", v_sus.reasons)
        self.assertIn("missing_description_on_gold", v_sus.reasons)

        v_no_contact = checker.check_company_record({**good, "phone": None, "email": None})
        self.assertEqual(v_no_contact.status, "suspicious")
        self.assertIn("missing_contact_on_gold", v_no_contact.reasons)

        v_bounce = checker.check_company_record(good, bounce_count=2)
        self.assertEqual(v_bounce.status, "demote")
        self.assertTrue(any("bounce_count_threshold" in r for r in v_bounce.reasons))

        v_placeholder = checker.check_company_record({**good, "website": "https://example.com"}, bounce_count=0)
        self.assertEqual(v_placeholder.status, "demote")
        self.assertIn("placeholder_or_dead_domain", v_placeholder.reasons)

    def test_find_stale_gold_sql_and_enqueue_priority_2(self):
        rows = [
            {
                "company_id": 11,
                "country": "SA",
                "phone": "+966112345678",
                "email": "sales@real-sa.com",
                "website": "https://real-sa.com",
                "domain": "real-sa.com",
                "description": "Valid long description of Saudi factory.",
                "industry": "Food & Beverage",
                "data_level": "gold",
                "bounce_count": 0,
                "is_stale": True,
            }
        ]
        conn = _FakeConn(lambda sql, params: _FakeResult(rows))
        flagged = checker.find_stale_or_suspicious_gold(conn, days=90, limit=50)
        self.assertEqual(len(flagged), 1)
        self.assertEqual(flagged[0][0], 11)
        self.assertEqual(flagged[0][1].status, "suspicious")
        self.assertIn("stale_gold_record", flagged[0][1].reasons)

        sql, params = conn.calls[0]
        self.assertIn("coalesce(e.last_try_at, c.last_seen_at)", sql)
        self.assertNotIn("e.next_try_at IS NULL", sql)
        self.assertIn("work.jobs", sql)
        self.assertIn("meta.opt_out_companies", sql)
        self.assertEqual(params, (90, 90, 50))

        conn.many_calls.clear()
        n = checker.enqueue_rechecks(conn, days=90, limit=50)
        self.assertEqual(n, 1)
        self.assertEqual(conn.many_calls[0][1], [("enrich", "11", 0, 2)])


class TestCompetitorWatchlistAndUI(unittest.TestCase):
    def test_company_input_watchlist_backwards_compatible(self):
        base = CompanyInput(website_url="https://acmepack.ae")
        self.assertEqual(base.excluded_domains, [])
        self.assertEqual(base.excluded_competitors, [])

        with_list = CompanyInput(
            company_description="Packaging supplier",
            excluded_domains=["https://www.rivalpack.ae"],
            excluded_competitors=["Rival Pack LLC"],
        )
        self.assertEqual(with_list.excluded_domains, ["https://www.rivalpack.ae"])
        self.assertEqual(with_list.excluded_competitors, ["Rival Pack LLC"])

    def test_scorer_watchlist_boundary_email_domain_and_xai_consistency(self):
        agent = NeedScorerAgent(api_key="")
        profile = _sample_profile()
        leads = [
            ScorerLeadInput(
                company_id="1",
                company_name="Rival Foods Co",
                country="AE",
                industry="Food & Beverage",
                description="Major food and beverage manufacturer buying flexible pouches.",
                email="sales@rivalpack.ae",
            ),
            ScorerLeadInput(
                company_id="2",
                company_name="Delta Competitor Group",
                country="EG",
                industry="Food & Beverage",
                description="Large food producer needing printed packaging film.",
                domain="deltacomp.eg",
                website="https://deltacomp.eg",
            ),
            ScorerLeadInput(
                company_id="3",
                company_name="Cairo Foods",
                country="SA",
                industry="Food & Beverage",
                description="Food producer needing food-grade flexible pouches and film.",
                domain="cairofoods.sa",
                website="https://cairofoods.sa",
            ),
        ]
        res = asyncio.run(
            agent.score(
                profile,
                leads,
                use_llm=False,
                excluded_domains=["https://www.rivalpack.ae"],
                excluded_competitors=["Delta Competitor", "Air"],
            )
        )
        by_id = {l.company_id: l for l in res.leads}
        # Email-domain match disqualified cleanly with zero pitch & no counterfactuals
        self.assertEqual(by_id["1"].need_score, 0)
        self.assertEqual(by_id["1"].pitch_angle, "")
        self.assertEqual(by_id["1"].xai.counterfactuals, [])
        self.assertIn("Explicitly listed on client competitor watchlist", [r.text for r in by_id["1"].reasons])
        # Whole-word name match disqualified
        self.assertEqual(by_id["2"].need_score, 0)
        self.assertEqual(by_id["2"].pitch_angle, "")
        self.assertEqual(by_id["2"].xai.counterfactuals, [])
        self.assertIn("Explicitly listed on client competitor watchlist", [r.text for r in by_id["2"].reasons])
        # "Air" must NOT match "Cairo Foods"
        self.assertGreater(by_id["3"].need_score, 0)

    def test_candidates_html_transparent_score_feedback_whatsapp_odoo(self):
        html = Path("web/candidates.html").read_text(encoding="utf-8")
        self.assertIn('dir="rtl"', html)
        self.assertIn("التوافق والإثبات:", html)
        self.assertIn("إشارات التوقيت (+30) قيد الرصد", html)
        self.assertIn("https://wa.me/", html)
        self.assertIn('.replace(/^00/, "")', html)
        self.assertIn("digits.length < 7 || digits.length > 15", html)
        self.assertIn("leads.length < PAGE || shown >= ticket.leads.scored", html)
        self.assertIn("/feedback", html)
        self.assertIn("data-odoo-push", html)
        for label in ("تم التواصل", "اجتماع", "صفقة", "رقم خاطئ", "غير مهتم"):
            self.assertIn(label, html)
        self.assertIn("safe(c.company_name)", html)
        self.assertIn("safe(encodeURIComponent(msg))", html)
        self.assertIn("/push-odoo", html)


class TestWave2OdooIntegration(unittest.TestCase):
    def test_ssrf_blocks_private_and_insecure_urls(self):
        from integrations import odoo

        for bad in (
            "http://example.com",
            "https://user:pass@example.com",
            "https://127.0.0.1",
            "https://169.254.169.254",
            "https://10.0.0.1",
            "https://192.168.1.5",
        ):
            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("ODOO_ALLOW_HTTP", None)
                with self.assertRaises(odoo.OdooError, msg=f"Should block {bad}"):
                    odoo._assert_public_odoo_url(bad)

        with patch.object(
            odoo.socket,
            "getaddrinfo",
            return_value=[(2, 1, 6, "", ("93.184.216.34", 443))],
        ):
            self.assertEqual(odoo._assert_public_odoo_url("https://odoo.realcorp.com/"), "https://odoo.realcorp.com")

    def test_secret_encrypt_decrypt_and_tamper_rejected(self):
        from integrations import odoo

        enc = odoo.encrypt_secret("my-odoo-api-key-123")
        self.assertTrue(enc.startswith("v1:"))
        self.assertNotIn("my-odoo-api-key-123", enc)
        self.assertEqual(odoo.decrypt_secret(enc), "my-odoo-api-key-123")
        tampered = enc[:-2] + ("AA" if not enc.endswith("AA") else "BB")
        with self.assertRaises(odoo.OdooError):
            odoo.decrypt_secret(tampered)

    def test_map_odoo_state_to_outcome(self):
        from integrations import odoo

        self.assertEqual(odoo.map_odoo_state_to_outcome({"probability": 100, "stage_id": [1, "Won"]}), "deal")
        self.assertEqual(
            odoo.map_odoo_state_to_outcome({"active": False, "lost_reason_id": [2, "Unreachable / wrong number"]}),
            "bounced",
        )
        self.assertEqual(
            odoo.map_odoo_state_to_outcome({"active": False, "lost_reason_id": [3, "Too expensive"]}),
            "not_interested",
        )
        self.assertEqual(odoo.map_odoo_state_to_outcome({"active": True, "stage_id": [4, "Proposal Sent"]}), "quote")
        self.assertEqual(odoo.map_odoo_state_to_outcome({"active": True, "stage_id": [5, "Meeting Booked"]}), "meeting")
        self.assertIsNone(odoo.map_odoo_state_to_outcome({"active": True, "stage_id": [6, "New"]}))

    def test_push_ticket_leads_opt_out_and_idempotent_link(self):
        from integrations import odoo

        pushed_calls = []

        class _FakeOdoo:
            def push_lead(self, lead, *, company, ticket_id, existing_odoo_id=None, default_stage_id=None):
                pushed_calls.append((lead["lead_id"], existing_odoo_id))
                return (555, "updated" if existing_odoo_id else "created")

        rows = [
            {
                "lead_id": 101,
                "company_id": 1,
                "need_score": 82,
                "band": "hot",
                "reasons": {"why_now": "Expansion", "pitch_angle": "Pouches"},
                "company_name": "Alpha Foods",
                "country": "AE",
                "city": "Dubai",
                "industry": "Food",
                "phone": "+97141234567",
                "email": "sales@alphafoods.ae",
                "website": "https://alphafoods.ae",
                "odoo_lead_id": None,
            }
        ]

        def handler(sql, params):
            if "FROM app.odoo_connections" in sql:
                return _FakeResult([{"user_id": "u1", "default_stage_id": 2, "api_key_enc": "v1:x", "odoo_url": "https://x.com", "odoo_db": "d", "username": "u", "auto_push": False, "webhook_secret": "s", "last_sync_at": None, "created_at": None, "updated_at": None}])
            if "FROM app.ticket_leads l" in sql:
                return _FakeResult(rows)
            return _FakeResult()

        conn = _FakeConn(handler)
        res = odoo.push_ticket_leads(conn, "u1", "t1", client=_FakeOdoo())
        self.assertEqual(res["created"], 1)
        lead_sql = [s for s, _ in conn.calls if "FROM app.ticket_leads l" in s][0]
        self.assertIn("meta.opt_out_companies", lead_sql)
        self.assertEqual(pushed_calls, [(101, None)])

    def test_sync_and_hmac_webhook(self):
        import hashlib
        import hmac
        import json
        from integrations import odoo

        class _FakeOdoo:
            def fetch_lead_states(self, ids):
                return [
                    {"id": 555, "active": False, "lost_reason_id": [1, "Invalid / bounced email"], "stage_id": [9, "Lost"]},
                ]

        def handler(sql, params):
            if "FROM app.odoo_connections" in sql:
                return _FakeResult([{"user_id": "u1", "default_stage_id": None, "api_key_enc": "v1:x", "odoo_url": "https://x.com", "odoo_db": "d", "username": "u", "auto_push": False, "webhook_secret": "whsec_test", "last_sync_at": None, "created_at": None, "updated_at": None}])
            if "FROM app.odoo_lead_links" in sql:
                return _FakeResult([{"lead_id": 101, "odoo_lead_id": 555, "last_stage": "New", "last_outcome": None}])
            return _FakeResult()

        conn = _FakeConn(handler)
        with patch.object(shared_tickets, "feedback", return_value=True) as fb_mock:
            sync_res = odoo.sync_odoo_outcomes(conn, "u1", client=_FakeOdoo())
            self.assertEqual(sync_res, {"checked": 1, "updated": 1})
            fb_mock.assert_called_once_with(conn, 101, "u1", "bounced", note="odoo_sync:Lost")

            body = json.dumps({"odoo_lead_id": 555, "outcome": "deal"}).encode("utf-8")
            with self.assertRaises(PermissionError):
                odoo.handle_odoo_webhook(conn, "u1", body, "bad-sig")

            sig = "sha256=" + hmac.new(b"whsec_test", body, hashlib.sha256).hexdigest()
            wh_res = odoo.handle_odoo_webhook(conn, "u1", body, sig)
            self.assertEqual(wh_res["outcome"], "deal")
            self.assertTrue(wh_res["updated"])


class TestWave2PlansAndDemo(unittest.TestCase):
    def test_plans_quota_overage_and_country_gating(self):
        from shared import plans

        # No row -> unrestricted
        unrestricted_conn = _FakeConn(lambda sql, params: _FakeResult([]))
        self.assertEqual(plans.check_quota_and_countries(unrestricted_conn, "u1", ["AE", "SA"])["plan_tier"], "unrestricted")

        # Quota exhausted -> QuotaExceededError
        def exhausted(sql, params):
            if "FROM app.user_plans" in sql:
                return _FakeResult([{"plan_tier": "starter", "monthly_run_limit": 15, "overage_runs": 0, "allowed_countries": ["AE"], "signals_addon": False}])
            return _FakeResult([{"n": 15}])

        with self.assertRaises(plans.QuotaExceededError):
            plans.check_quota_and_countries(_FakeConn(exhausted), "u1")

        # Overage allows the run, country gate blocks SA
        def overage(sql, params):
            if "FROM app.user_plans" in sql:
                return _FakeResult([{"plan_tier": "starter", "monthly_run_limit": 15, "overage_runs": 5, "allowed_countries": ["AE"], "signals_addon": False}])
            return _FakeResult([{"n": 16}])

        ok = plans.check_quota_and_countries(_FakeConn(overage), "u1", ["AE"])
        self.assertEqual(ok["runs_remaining"], 3)
        with self.assertRaises(plans.CountryNotAllowedError):
            plans.check_quota_and_countries(_FakeConn(overage), "u1", ["SA"])

    def test_per_client_calibration_fallback(self):
        from agents.scorer.feedback import PostgresFeedbackStore

        store = PostgresFeedbackStore(dsn="")
        store._ready = True
        calls = []

        class _MockPG:
            def execute(self, sql, params=None):
                calls.append((sql, params))
                if "WHERE user_id = %s" in sql:
                    return _FakeResult([("ck1", "packaging", "deal", None, {"product_fit": 30}, "2026-01-01T00:00:00")])
                return _FakeResult([
                    ("ck1", "packaging", "deal", None, {"product_fit": 30}, "2026-01-01T00:00:00"),
                    ("ck2", "packaging", "not_interested", None, {"product_fit": 5}, "2026-01-02T00:00:00"),
                ])

        store._conn = _MockPG()
        # Only 1 client sample < min_client_samples=10 -> falls back to global pool (2 rows)
        out = store.load(user_id="u-1", min_client_samples=10)
        self.assertEqual(len(out), 2)
        self.assertTrue(any("WHERE user_id = %s" in s for s, _ in calls))
        # min_client_samples=1 -> uses client-only pool (1 row)
        out_client = store.load(user_id="u-1", min_client_samples=1)
        self.assertEqual(len(out_client), 1)

    def test_demo_preview_masking_opt_out_xss_and_rate_limit(self):
        from api import demo

        demo._reset_rate_limits()
        app = FastAPI()
        app.include_router(demo.route)
        fake_rows = [
            {
                "company_name": f"<script>alert({i})</script> Corp {i}",
                "country": "AE",
                "city": "Dubai",
                "industry": "Packaging",
                "description": "Industrial packaging",
                "phone": f"+9714000000{i}",
                "email": f"sales{i}@corp{i}.ae",
                "website": f"https://corp{i}.ae",
            }
            for i in range(1, 7)
        ]
        demo_conn = _FakeConn(lambda sql, params: _FakeResult(fake_rows))

        def override_db():
            yield demo_conn

        app.dependency_overrides[demo.database] = override_db
        client = TestClient(app)

        r_json = client.post("/demo/preview", json={"product_or_service": "packaging", "country": "AE"})
        self.assertEqual(r_json.status_code, 200)
        leads = r_json.json()["leads"]
        self.assertEqual(len(leads), 6)
        self.assertFalse(leads[0]["masked"])
        self.assertFalse(leads[2]["masked"])
        self.assertTrue(leads[3]["masked"])
        self.assertIn("••••", leads[3]["phone"])
        self.assertTrue(leads[3]["email"].startswith("•••@"))
        self.assertIn("meta.opt_out_companies", demo_conn.calls[0][0])

        r_html = client.post(
            "/demo/preview?format=teaser_html",
            json={"product_or_service": "<img src=x onerror=alert(1)>", "country": "AE"},
        )
        self.assertEqual(r_html.status_code, 200)
        self.assertNotIn("<script>", r_html.text)
        self.assertIn("&lt;script&gt;", r_html.text)
        self.assertNotIn("<img src=x", r_html.text)

        # Remaining 3 allowed requests succeed (total 5/hr), 6th -> 429
        for _ in range(3):
            self.assertEqual(
                client.post("/demo/preview", json={"product_or_service": "pack", "country": "AE"}).status_code,
                200,
            )
        r_limited = client.post("/demo/preview", json={"product_or_service": "pack", "country": "AE"})
        self.assertEqual(r_limited.status_code, 429)
        self.assertIn("Retry-After", r_limited.headers)
        demo._reset_rate_limits()

    def test_wave2_critic_regressions(self):
        import hashlib
        import hmac
        import json
        import xmlrpc.client
        from integrations import odoo
        from api import demo
        from shared import plans

        # 1. SSRF blocks IPv4-mapped IPv6
        for bad in ("https://[::ffff:127.0.0.1]", "https://[::ffff:169.254.169.254]"):
            with self.assertRaises(odoo.OdooError, msg=f"Should block {bad}"):
                odoo._assert_public_odoo_url(bad)

        # 2. Odoo authenticate rejects bool True & wraps XML-RPC Fault
        client_obj = odoo.OdooClient("https://odoo.realcorp.com", "db", "user", "key", validate_url=False)
        class _BoolAuth:
            def authenticate(self, *args):
                return True
        with patch.object(odoo, "_make_proxy", return_value=_BoolAuth()):
            with self.assertRaises(odoo.OdooError):
                client_obj.authenticate()

        class _FaultAuth:
            def authenticate(self, *args):
                raise xmlrpc.client.Fault(1, "boom")
        with patch.object(odoo, "_make_proxy", return_value=_FaultAuth()):
            with self.assertRaises(odoo.OdooError):
                client_obj.authenticate()

        # 3. push_lead found by marker does NOT overwrite stage_id
        written = {}
        class _FakeModels:
            def execute_kw(self, db, uid, key, model, method, args, kwargs=None):
                if method == "search":
                    return [999]
                if method == "write":
                    written.update(args[1])
                    return True
                raise AssertionError(f"Unexpected {method}")
        client_obj._uid = 7
        with patch.object(client_obj, "_models", return_value=_FakeModels()):
            oid, action = client_obj.push_lead(
                {"lead_id": 10, "need_score": 80, "band": "hot", "reasons": {}},
                company={"company_name": "Acme"},
                ticket_id="t1",
                existing_odoo_id=None,
                default_stage_id=5,
            )
        self.assertEqual((oid, action), (999, "updated"))
        self.assertNotIn("stage_id", written)

        # 4. save_connection encrypts webhook_secret; webhook validates outcome/JSON/id/size
        saved_params = {}
        def wh_handler(sql, params):
            if "INSERT INTO app.odoo_connections" in sql:
                saved_params["args"] = params
            if "FROM app.odoo_connections" in sql:
                return _FakeResult([{
                    "user_id": "u1", "default_stage_id": None, "api_key_enc": odoo.encrypt_secret("k"),
                    "odoo_url": "https://odoo.realcorp.com", "odoo_db": "db", "username": "u",
                    "auto_push": False, "webhook_secret": saved_params["args"][7],
                    "last_sync_at": None, "created_at": None, "updated_at": None,
                }])
            return _FakeResult([{"lead_id": 101}])

        wh_conn = _FakeConn(wh_handler)
        with patch.object(odoo, "_assert_public_odoo_url", return_value="https://odoo.realcorp.com"):
            odoo.save_connection(
                wh_conn, "u1", odoo_url="https://odoo.realcorp.com", odoo_db="db",
                username="u", api_key="k", webhook_secret="my-wh-secret",
            )
        self.assertTrue(saved_params["args"][7].startswith("v1:"))

        def sign(raw: bytes) -> str:
            return "sha256=" + hmac.new(b"my-wh-secret", raw, hashlib.sha256).hexdigest()

        bad_outcome = json.dumps({"odoo_lead_id": 5, "outcome": "hacked_outcome"}).encode()
        with self.assertRaises(ValueError):
            odoo.handle_odoo_webhook(wh_conn, "u1", bad_outcome, sign(bad_outcome))

        bad_json = b"{not-json"
        with self.assertRaises(ValueError):
            odoo.handle_odoo_webhook(wh_conn, "u1", bad_json, sign(bad_json))

        bad_id = json.dumps({"odoo_lead_id": "abc", "outcome": "deal"}).encode()
        with self.assertRaises(ValueError):
            odoo.handle_odoo_webhook(wh_conn, "u1", bad_id, sign(bad_id))

        app = FastAPI()
        app.include_router(api_tickets.route)
        app.dependency_overrides[api_tickets.database] = lambda: (yield wh_conn)
        tc = TestClient(app)
        big_body = b"x" * 70000
        self.assertEqual(
            tc.post(
                "/integrations/odoo/webhook/00000000-0000-0000-0000-000000000001",
                content=big_body,
                headers={"X-Odoo-Signature": sign(big_body)},
            ).status_code,
            413,
        )

        # 5. Plans: POST /tickets with disallowed SA and unknown US -> 403
        def plan_handler(sql, params):
            if "FROM app.user_plans" in sql:
                return _FakeResult([{"plan_tier": "starter", "monthly_run_limit": 15, "overage_runs": 0, "allowed_countries": ["AE"], "signals_addon": False}])
            return _FakeResult([{"n": 0}])

        plan_conn = _FakeConn(plan_handler)
        app.dependency_overrides[api_tickets.database] = lambda: (yield plan_conn)
        app.dependency_overrides[api_tickets.current_user] = lambda: "u1"
        with self.assertRaises(plans.CountryNotAllowedError):
            plans.check_quota_and_countries(plan_conn, "u1", ["US"])
        self.assertEqual(
            tc.post("/tickets", json={"company": {"website_url": "https://a.com"}, "countries": ["SA"]}).status_code,
            403,
        )
        self.assertEqual(
            tc.post("/tickets", json={"company": {"website_url": "https://a.com"}, "countries": ["US"]}).status_code,
            403,
        )

        # 6. Demo: rightmost X-Forwarded-For, wildcard-only 422, ESCAPE '\\'
        demo._reset_rate_limits()
        demo_app = FastAPI()
        demo_app.include_router(demo.route)
        dconn = _FakeConn(lambda sql, params: _FakeResult([]))
        demo_app.dependency_overrides[demo.database] = lambda: (yield dconn)
        dtc = TestClient(demo_app)
        with patch.dict(os.environ, {"DEMO_TRUST_PROXY": "1"}):
            self.assertEqual(
                dtc.post(
                    "/demo/preview",
                    headers={"X-Forwarded-For": "1.2.3.4, 9.8.7.6"},
                    json={"product_or_service": "%%%", "country": "AE"},
                ).status_code,
                422,
            )
            self.assertIn("9.8.7.6", demo._hits)
            self.assertNotIn("1.2.3.4", demo._hits)
            self.assertEqual(
                dtc.post("/demo/preview", json={"product_or_service": "pack", "country": "AE"}).status_code,
                200,
            )
            self.assertIn("ESCAPE '\\'", dconn.calls[0][0])
        demo._reset_rate_limits()

    def test_client_qa_odoo_test_delete_bilingual_demo_and_ui_wiring(self):
        from api import demo
        from integrations import odoo

        # 1. Bilingual demo keyword expansion (Arabic -> English)
        pats = demo._expand_demo_patterns("تغليف")
        self.assertIn("%تغليف%", pats)
        self.assertIn("%packaging%", pats)

        # 2. Odoo test_connection & delete_connection + API endpoints
        from unittest.mock import MagicMock

        fake_client = MagicMock()
        fake_client.authenticate.return_value = 7
        conn = _FakeConn(
            lambda sql, params: _FakeResult([{"user_id": "u1", "odoo_url": "https://example.com", "odoo_db": "d", "username": "u", "api_key_enc": odoo.encrypt_secret("k"), "default_stage_id": None, "auto_push": False, "webhook_secret": None, "last_sync_at": None, "created_at": None, "updated_at": None}], rowcount=1)
        )
        self.assertEqual(odoo.test_connection(conn, "u1", client=fake_client), {"ok": True, "uid": 7})
        self.assertTrue(odoo.delete_connection(conn, "u1"))

        app = FastAPI()
        app.include_router(api_tickets.route)
        app.dependency_overrides[api_tickets.database] = lambda: (yield conn)
        app.dependency_overrides[api_tickets.current_user] = lambda: "u1"
        tc = TestClient(app)
        cfg_resp = tc.get("/integrations/odoo")
        self.assertEqual(cfg_resp.status_code, 200)
        self.assertEqual(cfg_resp.json()["webhook_path"], "/integrations/odoo/webhook/u1")
        with patch.object(api_tickets.odoo_integration, "test_connection", return_value={"ok": True, "uid": 7}):
            self.assertEqual(tc.post("/integrations/odoo/test").json(), {"ok": True, "uid": 7})
        self.assertEqual(tc.delete("/integrations/odoo").json(), {"deleted": True})

        # 3. UI files: settings.html exists, chat.html omits null excluded_domains, app.js links settings.html
        settings_html = Path("web/settings.html").read_text(encoding="utf-8")
        self.assertIn('dir="rtl"', settings_html)
        self.assertIn("/integrations/odoo/test", settings_html)
        self.assertIn("/account/plan", settings_html)
        self.assertIn("/compliance/opt-out", settings_html)
        chat_html = Path("web/chat.html").read_text(encoding="utf-8")
        self.assertIn("if (exclDomains.length) company.excluded_domains", chat_html)
        self.assertNotIn("excluded_domains: exclDomains.length ? exclDomains : null", chat_html)
        app_js = Path("web/app.js").read_text(encoding="utf-8")
        self.assertIn('"settings.html":', app_js)


def _optional_live_db_check():
    """Skip cleanly when local Postgres is offline."""
    try:
        from shared.db.setup import connect

        conn = connect()
        conn.close()
        print("Live Postgres reachable (optional smoke check OK).")
    except Exception as exc:
        print(f"Skipping live Postgres check (DB offline): {type(exc).__name__}")


if __name__ == "__main__":
    _optional_live_db_check()
    unittest.main(verbosity=2)
