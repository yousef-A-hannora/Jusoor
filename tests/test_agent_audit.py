r"""Offline regression tests for Wave 3A production audit of client-side agents & API.

Run:
    .\.venv\Scripts\python.exe -m tests.test_agent_audit
"""

from __future__ import annotations

import asyncio
import unittest
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from agents.embedder import model as embed_model
from agents.embedder import service as embed_service
from agents.identifier import search as id_search
from agents.identifier.matcher import LeadMatcherAgent
from agents.profiler import offline as profiler_offline
from agents.profiler.extractor import ProfileExtractor
from agents.profiler.scraper import ScraplingWebsiteScraper
from api import auth as api_auth
from api import routes as api_routes
from api import tickets as api_tickets
from shared.schemas.input_schemas import CompanyInput, SourceDocument
from shared.schemas.output_schemas import CompanyProfileDraft
from workflow import ticket_worker


class _FakeResult:
    def __init__(self, rows=None, rowcount=1):
        self._rows = list(rows or [])
        self.rowcount = rowcount

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)


class _FakeConn:
    def __init__(self, handler=None):
        self._handler = handler
        self.calls = []

    def transaction(self):
        return nullcontext()

    def execute(self, sql, params=None):
        self.calls.append((sql, params))
        if self._handler is not None:
            return self._handler(sql, params)
        return _FakeResult()


class TestScraperSSRFAndDefaults(unittest.TestCase):
    def test_blocks_ipv4_mapped_ipv6_and_preserves_zero_delay(self):
        s = ScraplingWebsiteScraper(max_pages=2, request_delay=0.0, timeout=10)
        self.assertEqual(s.request_delay, 0.0)
        self.assertEqual(s.timeout, 10)
        for bad in ("::ffff:127.0.0.1", "::ffff:169.254.169.254", "127.0.0.1", "10.0.0.1", "fe80::1%eth0"):
            with self.assertRaises(ValueError, msg=f"Should block {bad}"):
                s.assert_public_host(bad)

    def test_safe_get_blocks_redirect_to_metadata_or_loopback(self):
        s = ScraplingWebsiteScraper(max_pages=2, request_delay=0.0)
        for target in ("http://169.254.169.254/latest/meta-data", "http://127.0.0.1/admin"):
            redir_resp = SimpleNamespace(status=302, headers={"location": target}, body=b"")
            with (
                patch.object(s, "assert_public_host", side_effect=lambda h: (_ for _ in ()).throw(ValueError("blocked")) if h in ("169.254.169.254", "127.0.0.1") else None),
                patch("agents.profiler.scraper.AsyncFetcher.get", new=AsyncMock(return_value=redir_resp)),
            ):
                with self.assertRaises(ValueError):
                    asyncio.run(s._safe_get("https://public.example.com/start"))


class TestApiRoutesAuthAndErrorMasking(unittest.TestCase):
    def test_match_leads_requires_auth_and_503_masks_exception(self):
        app = FastAPI()
        app.include_router(api_routes.route)
        client = TestClient(app)

        r_unauth = client.post(
            "/leads/match",
            json={"company_profile": {"company_name": "X", "primary_domain": "packaging", "business_model": "manufacturer", "confidence": 0.9}},
        )
        self.assertEqual(r_unauth.status_code, 401)

        with patch.object(api_routes, "_open_lead_repository", side_effect=FileNotFoundError("/secret/internal/path.duckdb")):
            r_stats = client.get("/leads/stats")
            self.assertEqual(r_stats.status_code, 503)
            self.assertEqual(r_stats.json()["detail"], "Leads database unavailable")
            self.assertNotIn("secret", r_stats.text)

            app.dependency_overrides[api_tickets.current_user] = lambda: "u-1"
            r_match = client.post(
                "/leads/match",
                json={"company_profile": {"company_name": "X", "primary_domain": "packaging", "business_model": "manufacturer", "confidence": 0.9}},
            )
            self.assertEqual(r_match.status_code, 503)
            self.assertEqual(r_match.json()["detail"], "Leads database unavailable")
            self.assertNotIn("secret", r_match.text)


class TestProfilerExtractorAndOffline(unittest.TestCase):
    def test_extractor_sets_timeout_and_strips_code_fences(self):
        with patch.dict("os.environ", {"OPENROUTER_API_KEY": "test-key"}):
            with patch("agents.profiler.extractor.AsyncOpenAI") as mock_cls:
                mock_client = MagicMock()
                mock_cls.return_value = mock_client
                fenced = '```json\n{"company_name":"Acme","primary_domain":"packaging","business_model":"manufacturer","confidence":0.8}\n```'
                mock_client.chat.completions.create = AsyncMock(
                    return_value=SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=fenced))])
                )
                ext = ProfileExtractor()
                _, kwargs = mock_cls.call_args
                self.assertIsNotNone(kwargs.get("timeout"))
                draft = asyncio.run(
                    ext.extract(
                        CompanyInput(website_url="https://acme.ae"),
                        [SourceDocument(url="https://acme.ae", title="Acme", text="Packaging factory")],
                    )
                )
                self.assertEqual(draft.company_name, "Acme")

    def test_offline_url_host_and_apply_answers_whitelist(self):
        self.assertEqual(profiler_offline._url_host("acmepack.ae"), "acmepack.ae")
        self.assertEqual(profiler_offline._url_host("https://www.acmepack.ae/about"), "www.acmepack.ae")

        draft = CompanyProfileDraft(company_name="Old", confidence=0.5)
        profiler_offline.apply_answers(
            draft,
            {"company_name": "New Co", "confidence": "999", "__foo__": "injected"},
        )
        self.assertEqual(draft.company_name, "New Co")
        self.assertEqual(draft.confidence, 0.5)
        self.assertFalse(hasattr(draft, "__foo__"))

        ext = profiler_offline.OfflineProfileExtractor()
        res = asyncio.run(
            ext.extract(
                CompanyInput(website_url="acmepack.ae"),
                [SourceDocument(url="https://acmepack.ae", title="Acme", text="Industrial packaging pouches")],
            )
        )
        self.assertEqual(res.country, "UAE")


class TestEmbedderAndWorker(unittest.TestCase):
    def test_embedder_none_description_empty_list_and_demoted_skip(self):
        txt = embed_model.company_text({"company_name": "NoDesc Co", "industry": "Food", "description": None, "city": "Dubai", "country": "AE"})
        self.assertIn("NoDesc Co", txt)
        self.assertEqual(embed_model.embed([], "m"), [])

        fake_service = SimpleNamespace(
            db=AsyncMock(return_value=({"company_id": 10, "company_name": "X", "industry": "Y", "description": "Z", "city": "", "country": "AE", "text_hash": "h"},
                                       True, {}))
        )
        with patch.object(embed_model, "embed_companies", return_value=[[0.1, 0.2]]):
            save_fn = asyncio.run(embed_service.handle({"key": "10"}, fake_service))
        conn = _FakeConn(lambda sql, params: _FakeResult([{"company_id": 10, "data_level": "silver"}]))
        save_fn(conn)
        self.assertFalse(any("INSERT INTO core.company_embeddings" in s for s, _ in conn.calls))

    def test_ticket_worker_none_ticket_and_country_filters(self):
        fake_service = SimpleNamespace(db=AsyncMock(return_value=None), dsn=None)
        self.assertIsNone(asyncio.run(ticket_worker.match({"key": "missing-id"}, fake_service)))

        # follow_up skips newly-Gold company outside search_plan["countries"]
        company = {
            "company_id": 1, "company_key": "ck1", "company_name": "Saudi Co", "industry": "Food",
            "country": "SA", "city": "Riyadh", "address": "", "description": "Food manufacturer",
            "email": "info@saudico.sa", "phone": "+96611111111", "website": "https://saudico.sa", "domain": "saudico.sa",
        }
        open_ticket = {
            "ticket_id": "t1",
            "search_plan": {"countries": ["AE"], "categories": ["Food"], "priority_keywords": ["food"]},
            "profile": {"company_name": "Acme", "primary_domain": "packaging", "business_model": "manufacturer", "confidence": 0.9},
            "last_rank": 0,
            "already_silver": False,
        }
        fu_service = SimpleNamespace(db=AsyncMock(return_value=(company, [open_ticket])))
        save_fn = asyncio.run(ticket_worker.follow_up({"key": "1"}, fu_service))
        conn = _FakeConn()
        save_fn(conn)
        self.assertEqual(conn.calls, [])

        # by_words filters out countries outside plan["countries"]
        fake_leads = [
            SimpleNamespace(id="1", country="SA", category="Food", fit_score=0.8, explanation="SA lead"),
            SimpleNamespace(id="2", country="AE", category="Food", fit_score=0.7, explanation="AE lead"),
        ]
        fake_matcher = MagicMock()
        fake_matcher.match = AsyncMock(return_value=SimpleNamespace(leads=fake_leads))

        async def fake_db(fn, *args):
            return {"2": 200}

        bw_service = SimpleNamespace(db=fake_db, dsn="postgresql://unused")
        client = SimpleNamespace(primary_domain="packaging")
        with (
            patch("workflow.ticket_worker.CollectorLeadRepository") as repo_cls,
            patch("workflow.ticket_worker.make_matcher", return_value=fake_matcher),
        ):
            repo_cls.return_value = MagicMock()
            out = asyncio.run(ticket_worker.by_words(client, {"countries": ["AE"]}, 10, bw_service))
        self.assertEqual(out, [(200, 0.7, "AE lead")])


class TestMatcherSearchAndAuth(unittest.TestCase):
    def test_clamp_score_rejects_nan_and_inf(self):
        self.assertEqual(LeadMatcherAgent._clamp_score("nan", 0.4), 0.4)
        self.assertEqual(LeadMatcherAgent._clamp_score("inf", 0.4), 0.4)
        self.assertEqual(LeadMatcherAgent._clamp_score("-inf", 0.4), 0.4)
        self.assertEqual(LeadMatcherAgent._clamp_score(0.75, 0.4), 0.75)

    def test_search_empty_wanted_skips_embed_queries(self):
        with patch.object(id_search, "embed_queries") as mock_eq:
            self.assertEqual(id_search.search(_FakeConn(), [], ["AE"], 10), [])
            mock_eq.assert_not_called()

    def test_auth_corrupt_hash_answers_bounds_and_login_rate_limit(self):
        self.assertFalse(api_auth.password_ok("pw", "corrupt"))
        self.assertFalse(api_auth.password_ok("pw", "zz$yy"))

        api_tickets._reset_auth_rate_limits()
        app = FastAPI()
        app.include_router(api_tickets.route)
        fake_conn = _FakeConn(lambda sql, params: _FakeResult([]))
        app.dependency_overrides[api_tickets.database] = lambda: (yield fake_conn)
        app.dependency_overrides[api_tickets.current_user] = lambda: "u-1"
        client = TestClient(app)

        too_many = {f"f{i}": "val" for i in range(21)}
        self.assertEqual(
            client.post("/tickets/00000000-0000-0000-0000-000000000001/answers", json=too_many).status_code,
            422,
        )
        too_long = {"company_name": "x" * 2001}
        self.assertEqual(
            client.post("/tickets/00000000-0000-0000-0000-000000000001/answers", json=too_long).status_code,
            422,
        )

        with patch.object(api_tickets.auth, "login", return_value=None):
            for _ in range(30):
                self.assertEqual(
                    client.post("/auth/login", json={"email": "a@b.com", "password": "password123"}).status_code,
                    401,
                )
            r_429 = client.post("/auth/login", json={"email": "a@b.com", "password": "password123"})
            self.assertEqual(r_429.status_code, 429)
            self.assertIn("Retry-After", r_429.headers)
        api_tickets._reset_auth_rate_limits()


class TestWave3BAudit(unittest.TestCase):
    def test_report_neutralizes_javascript_and_data_urls(self):
        from agents.scorer import report as scorer_report
        from agents.scorer.schemas import (
            ContactInfo, CreditSummary, ScoreBreakdown, RunTelemetry,
            ScoreReason, ScoredLead, ScorerResponse, ScorerRunMeta, XAIExplanation,
        )

        lead = ScoredLead(
            rank=1,
            company_id="1",
            company_name="Acme",
            need_score=70,
            band="warm",
            score_confidence="medium",
            breakdown=ScoreBreakdown(product_fit=30, timing=0, size=10, reachability=15, confidence=15, negative=0),
            why_now="Fit",
            reasons=[
                ScoreReason(text="Bad JS", evidence_id="e1", source_url="javascript:alert(1)", category="product_fit"),
                ScoreReason(text="Bad Data", evidence_id="e2", source_url="data:text/html,<script>", category="product_fit"),
                ScoreReason(text="Good Link", evidence_id="e3", source_url="https://acme.ae/about", category="product_fit"),
            ],
            pitch_angle="Pitch",
            contact=ContactInfo(website="javascript:alert(2)"),
            xai=XAIExplanation(base_score=0, raw_score=70, final_score=70, confidence_score=0.8),
        )
        resp = ScorerResponse(
            run=ScorerRunMeta(
                run_id="r1", profile_company="Client", mode="offline", output_language="en",
                summary={"received": 1, "scored": 1, "skipped": 0, "hot": 0, "warm": 1, "later": 0},
                telemetry=RunTelemetry(), credits=CreditSummary(),
            ),
            leads=[lead],
        )
        html_out = scorer_report.render_html_report(resp)
        self.assertNotIn('href="javascript:', html_out)
        self.assertNotIn('href="data:', html_out)
        self.assertIn('href="https://acme.ae/about"', html_out)

    def test_enricher_gold_recheck_ask_optout_and_ssrf(self):
        import sys
        from agents.enricher import enricher as enr
        fake_scrapling = MagicMock()
        with patch.dict(sys.modules, {"harness.scrapling_mcp": fake_scrapling}):
            from agents.enricher import service as enr_svc

        # Gold company with all fields present MUST re-check website instead of silent 'enriched'
        gold = {
            "company_id": 1, "company_name": "Acme Foods", "country": "AE", "city": "Dubai",
            "industry": "Food", "description": "Valid description of Acme Foods.",
            "phone": "+97141234567", "email": "sales@acmefoods.ae",
            "website": "https://acmefoods.ae", "domain": "acmefoods.ae", "data_level": "gold",
        }
        get_404 = AsyncMock(return_value={"status": 404, "blocked": False, "error": None, "html": ""})
        res_404 = asyncio.run(enr.enrich(gold, get_404, AsyncMock()))
        get_404.assert_called()
        self.assertEqual(res_404.result, "not_found")

        get_parked = AsyncMock(return_value={"status": 200, "blocked": False, "error": None, "url": "https://acmefoods.ae", "html": "<html><body>Domain for sale</body></html>"})
        res_parked = asyncio.run(enr.enrich(gold, get_parked, AsyncMock()))
        self.assertEqual(res_parked.result, "ambiguous")

        # ask() handles non-dict JSON reply cleanly
        with patch.object(enr.llm, "available", return_value=True), patch.object(enr.llm, "ask_json", new=AsyncMock(return_value=["not", "a", "dict"])):
            self.assertEqual(asyncio.run(enr.ask([("https://a.com", "some text")], gold, AsyncMock())), {})

        # service.load() includes OPT_OUT_FILTER
        c = _FakeConn()
        enr_svc.load(c, 5)
        self.assertIn("meta.opt_out_companies", c.calls[0][0])

        # page_reader blocks loopback & metadata IPs
        svc = SimpleNamespace(db=AsyncMock())
        reader = enr_svc.page_reader(svc, gold, MagicMock())
        self.assertIsNone(asyncio.run(reader("http://127.0.0.1/")))
        self.assertIsNone(asyncio.run(reader("http://169.254.169.254/latest/meta-data/")))
        svc.db.assert_not_called()

    def test_collector_people_frontier_discovery_and_optout(self):
        import sys
        from shared.config import use_collector
        use_collector()
        with patch.dict(sys.modules, {"harness.scrapling_mcp": MagicMock()}):
            from harness.collector import discovery, frontier, people, pipeline

        self.assertFalse(people._on_domain("person@com.eg", "acme.com.eg"))
        self.assertFalse(people._on_domain("acme.com", "acme.com"))
        self.assertTrue(people._on_domain("ceo@acme.com.eg", "acme.com.eg"))

        # people.forget() keeps other decision makers in the array
        updated_sql = []
        def fg_handler(sql, params):
            if "FROM staging.records" in sql:
                return _FakeResult([{"record_id": 7, "people": [{"full_name": "Alice Smith"}, {"full_name": "Bob Jones"}]}])
            if "UPDATE staging.records" in sql:
                updated_sql.append((sql, params))
            return _FakeResult()
        fg_conn = _FakeConn(fg_handler)
        people.forget(fg_conn, "ck1", "Alice Smith")
        self.assertEqual(len(updated_sql), 1)
        self.assertIn("jsonb_set", updated_sql[0][0])
        self.assertNotIn("Alice Smith", updated_sql[0][1][0])
        self.assertIn("Bob Jones", updated_sql[0][1][0])

        # frontier domain_of & set_delay
        self.assertEqual(frontier.domain_of("www.Acme.ae./about"), "acme.ae")
        self.assertEqual(frontier.domain_of("acme.ae"), "acme.ae")
        fconn = _FakeConn()
        frontier.set_delay(fconn, 1, float("nan"))
        self.assertEqual(fconn.calls, [])
        frontier.set_delay(fconn, 1, 9999)
        self.assertEqual(fconn.calls[0][1][1], 60.0)

        # discovery http_json rejects file://
        with self.assertRaises(ValueError):
            discovery.http_json("file:///etc/passwd")

        # pipeline._is_opted_out handles missing table & subdomain opt-out
        no_tbl = _FakeConn(lambda sql, params: _FakeResult([{"t": None}]))
        self.assertFalse(pipeline._is_opted_out(no_tbl, "sub.acme.ae"))
        yes_tbl = _FakeConn(lambda sql, params: _FakeResult([{"t": "meta.opt_out_companies"}]) if "to_regclass" in sql else _FakeResult([{"1": 1}]))
        self.assertTrue(pipeline._is_opted_out(yes_tbl, "sub.acme.ae"))

    def test_scorer_service_load_rubric_eviction_and_nan_fit(self):
        from agents.scorer import agent as sc_agent
        from agents.scorer import service as sc_svc
        from agents.scorer.xai_engine import ProductFitAssessment

        # load() includes OPT_OUT_FILTER and returns 4 Nones when company missing
        def load_handler(sql, params):
            if "FROM app.ticket_leads" in sql:
                return _FakeResult([{"lead_id": 1, "company_id": 9, "state": "to_score", "status": "scoring", "input": {}, "profile": {}}])
            return _FakeResult([])
        sc_conn = _FakeConn(load_handler)
        self.assertEqual(sc_svc.load(sc_conn, 1), (None, None, None, None))
        comp_sql = [s for s, _ in sc_conn.calls if "FROM core.companies" in s][0]
        self.assertIn("meta.opt_out_companies", comp_sql)

        # Scorer.rubric() evicts failed task so next call retries & succeeds
        scorer = sc_svc.Scorer()
        calls = {"n": 0}
        async def flaky_build(client, use_llm=False, output_language=None):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("transient")
            return "ok-rubric"
        scorer.agent.rubric_builder.build = flaky_build
        with self.assertRaises(RuntimeError):
            asyncio.run(scorer.rubric("t1", {}, False))
        self.assertEqual(asyncio.run(scorer.rubric("t1", {}, False)), "ok-rubric")

        # _parse_llm_fit_entry handles NaN and non-numeric strings safely
        base = ProductFitAssessment(direct_offering_match=0.45, segment_alignment=0.65)
        parsed = sc_agent._parse_llm_fit_entry(
            {"direct_offering_match": "NaN", "segment_alignment": "bad"}, base
        )
        self.assertEqual(parsed.direct_offering_match, 0.45)
        self.assertEqual(parsed.segment_alignment, 0.65)


class TestAutoWorkersLifespan(unittest.TestCase):
    def test_should_auto_start_workers_env_guards(self):
        from api import main as api_main

        with patch.dict("os.environ", {"JUSOOR_AUTO_WORKERS": "0", "JUSOOR_PG_DSN": "postgresql://x/y"}, clear=False):
            self.assertFalse(api_main._should_auto_start_workers())
        with patch.dict("os.environ", {"JUSOOR_AUTO_WORKERS": "1", "JUSOOR_PG_DSN": ""}, clear=False):
            self.assertFalse(api_main._should_auto_start_workers())
        with patch.dict("os.environ", {"JUSOOR_AUTO_WORKERS": "1", "JUSOOR_PG_DSN": "postgresql://x/y"}, clear=False):
            self.assertTrue(api_main._should_auto_start_workers())

    def test_lifespan_starts_and_terminates_all_default_workers(self):
        from api import main as api_main

        started: list[tuple[list[str], MagicMock]] = []

        def fake_popen(cmd, *args, **kwargs):
            proc = MagicMock()
            proc.pid = 1000 + len(started)
            proc.poll.return_value = None
            proc.wait.return_value = 0
            started.append((cmd, proc))
            return proc

        async def run_lifecycle():
            with patch.dict("os.environ", {"JUSOOR_AUTO_WORKERS": "1", "JUSOOR_PG_DSN": "postgresql://x/y"}, clear=False):
                with patch.object(api_main.subprocess, "Popen", side_effect=fake_popen):
                    async with api_main.lifespan(api_main.app):
                        self.assertEqual(len(started), 3)

        asyncio.run(run_lifecycle())
        mods = [cmd[2] for cmd, _ in started]
        self.assertEqual(
            mods,
            ["workflow.ticket_worker", "agents.scorer.service", "agents.signal_collector.service"],
        )
        for _, proc in started:
            proc.terminate.assert_called_once()


if __name__ == "__main__":
    unittest.main(verbosity=2)
