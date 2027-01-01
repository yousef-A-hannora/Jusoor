"""The quality check of gold companies. No internet, the LLM is a stand-in. Run: python -m tests.test_checker
The database part runs when JUSOOR_TEST_PG_DSN points to an empty test database (it is wiped)."""

import asyncio
import os

from agents.checker import reviewer, rules, run, store

GOOD = {"company_id": 1, "company_key": "k", "company_name": "Nile Pipes Co.", "country": "EG", "city": "Cairo", "industry": "Building Materials",
        "phone": "+20223456780", "email": "info@nilepipes.com", "address": "12 Tahrir St, Cairo", "domain": "nilepipes.com",
        "description": "Nile Pipes makes PVC pipes for contractors in Cairo.", "lat": None, "data_level": "gold"}


def found(**change):
    company = {**GOOD, **change}
    return {p.rule for p in rules.problems({**company, **rules.clean(company)})}


def test_rules():
    assert found() == set()
    # real records of the database: what must be found
    for change, rule in [
        (dict(phone="+2015412373"), "phone_format"), (dict(phone="+202164442200"), "phone_format"),
        (dict(country="SA", city="Riyadh", phone="+966500000000", description="A factory in Riyadh."), "phone_fake"),
        (dict(country="SA", city=None, phone="+201026569682", description="A news agency."), "phone_country"),
        (dict(email="contact@yourwebsite.com"), "email_fake"), (dict(email="noreply@diamondsalon.store"), "email_fake"),
        (dict(company_name="Home"), "name_is_page"), (dict(company_name="الرئيسية"), "name_is_page"), (dict(company_name="No"), "name_is_page"),
        (dict(company_name="www.amo.com.sa"), "name_is_url"), (dict(company_name="Giza"), "name_is_place"),
        (dict(country="SA", city="الرياض", phone=None, description="Italian dining in Al-Khubar with weekend hours."), "place_mismatch"),
        (dict(country="SA", phone=None, city="Dubai (GITEX Exhibitor)"), "city_format"),
        (dict(country="AE", phone=None, city="Khobar", description="Trading company."), "city_country"),
        (dict(country="KW", phone=None, city=None, description="Offering commercial vehicles in India for every need."), "foreign_country"),
        (dict(country="AE", phone=None, city="Dubai", industry="shop=car_repair", description="Professional fitness solutions."), "topic_mismatch"),
        (dict(description="Lorem ipsum dolor sit amet."), "not_about_company"), (dict(description="xkcdrtw qwrtpsdf zzxcvbnm"), "random_text"),
        (dict(description="Our service youâ€™re going to like."), "broken_encoding"), (dict(address="https://goo.gl/maps/x"), "address_is_url"),
    ]:
        assert rule in found(**change), (change, found(**change))
    # and what must not
    for change in [
        dict(phone="+201004446031"), dict(phone="+2033023184", city="Alexandria", description="A factory for plastic bags."),
        dict(country="SA", city="Dammam", phone="+966920010679", description="Listed under construction and manufacturing."),
        dict(country="AE", city="Dubai", phone="+97180037823", description="Real estate developer in Dubai."),
        dict(company_name="Home Fitness For Ladies"), dict(company_name="3P"), dict(company_name="WorldSchoolFinder"),
        dict(country="KW", city="Ahmadi", phone="+96596879465", description="Kuwait-based oil and gas services."),
        dict(country="SA", city="Badr", phone="+966551147305", industry="Restaurant", description="Broast restaurant."),
    ]:
        assert found(**change) == set(), (change, found(**change))


def test_repairs_without_llm():
    assert rules.clean({**GOOD, "phone": "+971042618715"})["phone"] == "+97142618715"
    assert rules.clean({**GOOD, "phone": "+996552861114"})["phone"] == "+966552861114"
    assert rules.clean({**GOOD, "phone": "+2015412373"}) == {}                      # a digit is missing: never invented
    assert rules.clean({**GOOD, "email": "info@.nilepipes.com"})["email"] == "info@nilepipes.com"
    assert rules.clean({**GOOD, "company_name": "[:en]Modern Co[:ar]الحديثة[:]"})["company_name"] == "Modern Co"
    assert rules.clean({**GOOD, "description": "Pipes &amp; tubes for <b>contractors</b>"})["description"] == "Pipes & tubes for contractors"


def test_cures_are_checked():
    ok = lambda field, value, **change: reviewer.valid_cure(field, value, {**GOOD, **change})
    assert ok("company_name", "Nile Pipes", company_name="Home") == "Nile Pipes"
    assert ok("company_name", "Al Miqat Hardware", company_name="www.x.com", domain="almiqathardware.com") == "Al Miqat Hardware"
    assert ok("company_name", "Delta Steel", company_name="Home") is None           # not in the record
    assert ok("company_name", "Home", company_name="Welcome") is None
    assert ok("description", "Nile Pipes makes PVC pipes") and ok("description", "The best pipes of Egypt, since 1950") is None
    assert ok("city", "Giza") is None and ok("city", "Cairo", city="S14, Plot 345") == "Cairo"
    assert ok("industry", "plastics & packaging") == "Plastics & Packaging" and ok("industry", "Space travel") is None
    assert ok("phone", "+201001234567") is None


def answer(**fields):
    async def ask(system, data, **options):
        ask.calls += 1
        return {"fields": {f: fields.get(f, {"decision": "keep"}) for f in data["fields"]}}
    ask.calls = 0
    return ask


def check(company, ask, known=None):
    return [c[:3] for c in asyncio.run(reviewer.check({**GOOD, **company}, ask, known))]


def test_check():
    ask = answer(company_name={"decision": "cure", "value": "Nile Pipes"}, description={"decision": "clear", "reason": "x"})
    assert check({}, ask) == [] and ask.calls == 0                                  # a good record costs nothing
    assert check({"phone": "+2015412373"}, ask) == [("phone", "cleared", None)] and ask.calls == 0
    assert check({"company_name": "Home"}, ask) == [("company_name", "cured", "Nile Pipes")] and ask.calls == 1
    assert check({"company_name": "Home"}, answer(company_name={"decision": "cure", "value": "Delta Steel"})) == [("company_name", "cleared", None)]
    # the tagline is wrong, not the industry: the name does not confirm it
    ask2 = answer(industry={"decision": "cure", "value": "Fitness & Sports"})
    shop = {"company_name": "800 QuickFit", "industry": "shop=car_repair", "description": "Professional fitness solutions in Cairo."}
    assert check(shop, ask2) == [("description", "cleared", None)]
    ask2 = answer(industry={"decision": "cure", "value": "Hospitals & Clinics"})
    clinic = {"company_name": "Tam Dental Clinic", "industry": "gym", "description": "Dental clinic in Cairo."}
    assert check(clinic, ask2) == [("industry", "cured", "Hospitals & Clinics")]
    ask2 = answer(industry={"decision": "cure", "value": "Hotels & Lodging"})
    hotel = {"company_name": "Dhow Palace Hotel", "industry": "restaurant", "description": "Luxury hotel in Cairo."}
    assert check(hotel, ask2) == [("industry", "cured", "Hotels & Lodging")]
    ask2 = answer(industry={"decision": "cure", "value": "Real Estate"})
    guess = {"industry": "Medical Supplies & Equipment", "description": "Real estate broker in Cairo."}
    assert check({**guess, "industry_source": "search_category"}, ask2) == [("industry", "cured", "Real Estate")]
    assert check({**guess, "industry_source": "page"}, ask2) == [("description", "cleared", None)]
    known = {("company_name", "Home"): ("cured", "Nile Pipes")}
    assert check({"company_name": "Home"}, ask, known) == [("company_name", "cured", "Nile Pipes")] and ask.calls == 1
    async def second(system, data, model=None, **options):                          # the first model fails, the backup answers
        return {} if model == reviewer.MODEL else {"fields": {"company_name": {"decision": "cure", "value": "Nile Pipes"}}}
    assert check({"company_name": "Home"}, second) == [("company_name", "cured", "Nile Pipes")]
    for bad in ({}, {"fields": {}}, {"fields": {"company_name": {"decision": "maybe"}}}):
        async def broken(*a, **k):
            return bad
        try:
            check({"company_name": "Home"}, broken)
            raise SystemExit("an unusable answer must raise")
        except ValueError:
            pass


def test_level():
    now, failed = store.changed(GOOD, [("phone", "cleared", None, "phone_format", "")])
    assert failed and now["data_level"] == "silver" and now["phone"] is None and now["outreach_readiness"] == "high"
    now, failed = store.changed(GOOD, [("company_name", "cleared", None, "name_is_page", "")])
    assert failed and now["data_level"] == "silver" and now["company_name"] == GOOD["company_name"]
    now, failed = store.changed(GOOD, [("city", "cured", "Giza", "x", "")])
    assert not failed and now["data_level"] == "gold" and now["city"] == "Giza"


def test_database(dsn):
    from agents.embedder import service as embedder
    from shared import mq
    from shared.db.setup import connect, setup
    conn = connect(dsn)
    for schema in ("app", "work", "crawl", "staging", "core", "gold", "silver", "bronze", "analytics", "meta", "discovery"):
        conn.execute("DROP SCHEMA IF EXISTS " + schema + " CASCADE")
    setup(conn)
    vectors = setup(conn)

    def add(key, **change):
        c = {**GOOD, **change}
        return conn.execute("""INSERT INTO core.companies (company_key, normalized_name, company_name, country, city, industry, phone, email,
                               address, domain, description, data_level, outreach_readiness) VALUES (%s, 'n', %s, %s, %s, %s, %s, %s, %s, %s, %s,
                               'gold', 'high') RETURNING company_id""", (key, c["company_name"], c["country"], c["city"], c["industry"], c["phone"],
                               c["email"], c["address"], c["domain"], c["description"])).fetchone()["company_id"]

    def row(i):
        return conn.execute("SELECT * FROM core.companies WHERE company_id = %s", (i,)).fetchone()

    good, home, phone = add("a"), add("b", company_name="Home"), add("c", phone="+2015412373")
    ask = answer(company_name={"decision": "cure", "value": "Nile Pipes"})
    before = [row(i) for i in (good, home, phone)]
    assert run.summary(asyncio.run(run.run(dsn, dry_run=True, ask=ask))) == {"ok": 1, "cured": 1, "silver": 1}
    assert [row(i) for i in (good, home, phone)] == before                          # a dry run changes nothing
    asyncio.run(run.run(dsn, ask=ask))
    assert row(good) == before[0] and row(home)["company_name"] == "Nile Pipes" and row(home)["data_level"] == "gold"
    assert row(phone)["phone"] is None and row(phone)["data_level"] == "silver"
    change = conn.execute("SELECT * FROM core.quality_changes WHERE company_id = %s", (phone,)).fetchone()
    assert change["old_value"] == "+2015412373" and change["rule"] == "phone_format"          # the old value is kept
    assert conn.execute("SELECT to_level FROM analytics.level_changes WHERE company_id = %s", (phone,)).fetchone()["to_level"] == "silver"
    assert asyncio.run(run.run(dsn, ask=ask)) == []                                 # nothing left to check

    # the collector reads the same wrong phone again: gold for a moment, refused without the LLM
    conn.execute("UPDATE core.companies SET phone = '+2015412373', data_level = 'gold' WHERE company_id = %s", (phone,))
    asyncio.run(run.run(dsn, ask=ask))
    assert row(phone)["data_level"] == "silver" and row(phone)["phone"] is None

    # through the embedder: a bad company gets no vector and no follow-up, a good one gets both
    if vectors:
        embedder.model.embed_companies = lambda texts, **options: [[0.1] * 768 for _ in texts]
        real, reviewer.llm.ask_json = reviewer.llm.ask_json, ask
        bad, fine = add("d", phone="+20000000000"), add("e", company_name="Welcome")
        mq.put_many(conn, "embed", [(bad, 0), (fine, 0)])
        service = embedder.make_service(dsn)
        asyncio.run(service.drain())
        service.conn.close()
        reviewer.llm.ask_json = real
        have = {r["company_id"] for r in conn.execute("SELECT company_id FROM core.company_embeddings")}
        assert fine in have and bad not in have and row(bad)["data_level"] == "silver" and row(fine)["company_name"] == "Nile Pipes"
        assert [r["key"] for r in conn.execute("SELECT key FROM work.jobs WHERE kind = 'follow_up'")] == [str(fine)]
        assert embedder.fill_missing(dsn) == 2 and embedder.fill_missing(dsn) == 0    # the two checked before
    else:
        print("skip vectors (no pgvector in this Postgres)")
    conn.close()


if __name__ == "__main__":
    for test in (test_rules, test_repairs_without_llm, test_cures_are_checked, test_check, test_level):
        test()
        print("ok  ", test.__name__)
    if os.environ.get("JUSOOR_TEST_PG_DSN"):
        test_database(os.environ["JUSOOR_TEST_PG_DSN"])
        print("ok   test_database")
    else:
        print("skip test_database (set JUSOOR_TEST_PG_DSN to an empty test database)")
    print("all checker tests passed")
