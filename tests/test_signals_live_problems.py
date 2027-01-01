"""What stopped buying signals on the live server (found 2026-12-31): the service was never started, two feeds were gone,
news matched companies by common words, and Arabic sitemap titles stayed percent-encoded.

    python -m pytest -q tests/test_signals_live_problems.py"""

import re
from pathlib import Path
from urllib.parse import quote

import yaml

from agents.signal_collector import CompanyTarget, EntityMatcher, planner
from agents.signal_collector.connectors.rss_news import parse_feed_xml

ROOT = Path(__file__).resolve().parents[1]


def company(name, country="SA", number=1, domain=None):
    return CompanyTarget(company_id=number, company_key=f"n:{number}", company_name=name, country=country, domain=domain)


def matched(names, text, country="SA", domain=None):
    found = EntityMatcher([company(n, country, i, domain) for i, n in enumerate(names, 1)]).match(text, country_hint=country)
    return found and found.company.company_name


def test_one_word_name_without_a_website_is_not_matched_in_news():
    # real names from core.companies and real headlines of 2026-12-31
    assert matched(["That"], "Iran says new US attack would threaten the whole region, officials said that") is None
    assert matched(["Riyadh"], "Riyadh: Egypt's petroleum exports surge 53.4%") is None
    assert matched(["Airport"], "Driver shot after trying to breach Ben Gurion Airport security") is None
    assert matched(["جديد"], "توب فودز تستثمر 60 مليون جنيه لإنشاء مصنع جديد", "EG") is None
    # with a website, but the name is only a general word
    assert matched(["مصنع"], "توب فودز تستثمر 60 مليون جنيه لإنشاء مصنع جديد", "EG", "masna.example") is None


def test_silver_companies_without_a_website_are_not_loaded_for_news():
    class Conn:
        def execute(self, sql, params):
            self.sql = sql
            return self

        def fetchall(self):
            return []
    conn = Conn()
    EntityMatcher.from_postgres(conn)
    assert "data_level = 'gold' OR domain IS NOT NULL" in conn.sql


def test_two_words_out_of_a_long_name_are_not_a_match():
    long_name = "NAQSH DESIGN - Graphic Designing - Website Development - Logo Designing - Company Profile - Stickers - Business Card - Labels"
    assert matched([long_name], "France ID card website offline after data breach") is None


def test_real_company_names_still_match():
    assert matched(["Almarai"], "Almarai opens a new poultry plant", domain="almarai.com") == "Almarai"
    assert matched(["Juhayna Food Industries"], "Juhayna Food Industries adds a production line", "EG") == "Juhayna Food Industries"
    assert matched(["Edita Food Industries"], "Edita to build a new factory", "EG", "edita.com.eg") == "Edita Food Industries"


def test_arabic_sitemap_titles_are_readable():
    slug = "شركة-جهينة-تفتتح-مصنع"
    xml = ('<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"><url><loc>https://news.example/' + quote(slug)
           + "</loc><lastmod>2026-12-30</lastmod></url></urlset>")
    assert parse_feed_xml(xml)[0].title == slug.replace("-", " ")


def test_feeds_that_answer_404_are_off():
    enabled = {f["name"] for f in planner.load_feeds() if f.get("enabled", True)}
    assert not enabled & {"zawya_mena_rss", "jbt_marel_news_sitemap"}
    assert enabled, "news is still read"


def test_deploy_starts_the_signal_collector_even_when_it_was_never_started():
    script = (ROOT / "deploy/server/deploy.sh").read_text(encoding="utf-8")
    always = re.search(r'^ALWAYS="([^"]*)"', script, re.M)
    assert always and "signal-collector" in always[1].split()
    assert re.search(r"SERVICES=.*\$ALWAYS|SERVICES=\$\(.*ALWAYS", script, re.S)


def test_a_deploy_limits_the_build_cache():
    script = (ROOT / "deploy/server/deploy.sh").read_text(encoding="utf-8")
    live = script[script.index('echo "Live:'):script.index("exit 0")]
    assert re.search(r"^  docker builder prune -f --max-used-space \dGB .*\|\| ", live, re.M), "and a failed cleanup does not fail the deploy"


def test_every_signal_model_on_the_server_is_the_data_model():
    text = (ROOT / "deploy/docker-compose.yml").read_text(encoding="utf-8")
    services = yaml.safe_load(text)["services"]
    for name in ("signal-collector", "scorer"):
        model = services[name]["environment"]["SIGNAL_CHECK_MODEL"]
        assert "DATA_LLM_MODEL" in model, f"{name}: Oracle's gateway refuses any other model"
