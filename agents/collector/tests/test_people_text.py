"""Decision makers in the visible text of a company's pages. The layouts are from real saved pages, the names are invented.

    python -m tests.test_people_text        (from agents/collector; no internet, no database)"""

import sys

from harness.collector import people, structured

FAIL = []
ABOUT = "https://nilesteel.com.eg/about-us"
HOME = "https://nilesteel.com.eg/"


def check(cond, msg):
    print(("ok   " if cond else "FAIL ") + msg)
    if not cond:
        FAIL.append(msg)


def found(body, url=ABOUT, name="Nile Steel"):
    html = f'<html><head><meta property="og:site_name" content="{name}"></head><body>{body}</body></html>'
    return {p["full_name"]: p["job_title"] for p in people.extract(html, url)}


print("-- the usual layouts")
check(found("<h2>Our Team</h2><div><h4>Karim Nabil</h4><p>Procurement Manager</p></div><div><h4>Mona Adel</h4><p>Founder &amp; CEO</p></div>")
      == {"Karim Nabil": "Procurement Manager", "Mona Adel": "Founder & CEO"}, "cards: name, then title")
check(found("<h2>Leadership</h2><div><span>General Manager</span><h3>Karim Nabil</h3></div><div><span>Managing Director</span><h3>Mona Adel</h3></div>")
      == {"Karim Nabil": "General Manager", "Mona Adel": "Managing Director"}, "cards: title, then name")
check(found("<h2>Management team</h2><h3>Karim Nabil</h3><p>CEO</p><h3>Mona Adel</h3><p>CFO</p>")
      == {"Karim Nabil": "CEO", "Mona Adel": "CFO"}, "one flat list, name first")
check(found("<h2>Management team</h2><p>CEO</p><h3>Karim Nabil</h3><p>CFO</p><h3>Mona Adel</h3>")
      == {"Karim Nabil": "CEO", "Mona Adel": "CFO"}, "one flat list, title first")
check(found("<h2>Our founder</h2><p>Karim Nabil, Founder &amp; CEO</p>") == {"Karim Nabil": "Founder & CEO"}, "name and title in one line")
check(found("<h2>About us</h2><p>Mr. Karim Nabil – General Manager</p>") == {"Karim Nabil": "General Manager"}, "a dash, and Mr. is not the name")
check(found("<p>Karim Nabil</p><p>CEO, Nile Steel</p>", HOME) == {"Karim Nabil": "CEO"}, "the title names this company: enough on any page")

print("-- Arabic")
check(found("<h2>فريق العمل</h2><div><h4>كريم نبيل</h4><p>مدير المشتريات</p></div>") == {"كريم نبيل": "مدير المشتريات"}, "name and title")
check(found("<h2>من نحن</h2><p>المؤسس والرئيس التنفيذي</p><p>م. محمد عادل السيد</p>") == {"محمد عادل السيد": "المؤسس والرئيس التنفيذي"},
      "title first, and the short form of engineer is not the name")
check(found("<h2>من نحن</h2><p>المؤسسات المالية</p><p>محمد عادل</p>") == {}, "institutions are not a founder")
check(people.role_group("مؤسسة النيل") is None and people.role_group("حلول لنمو أعمالك") is None, "role_group: whole words in Arabic")
check(people.role_group("المؤسس") == "owner" and people.role_group("مالك الشركة") == "owner", "role_group: founder and owner still count")
check(found("<h2>فريق العمل</h2><div><h4>خدمات الصيانة</h4><p>مدير المشتريات</p></div>") == {}, "a service is not a name")

print("-- people of other companies are left out")
check(found('<h2>Our Team</h2><div class="testimonial-item"><h4>Karim Nabil</h4><p>CEO</p></div>') == {}, "a card called testimonial")
check(found("<h2>Our Team</h2><p>x</p><h2>What our clients say</h2><div><h4>Karim Nabil</h4><p>CEO</p></div>") == {}, "a section of clients' opinions")
check(found("<h2>من نحن</h2><h2>آراء عملائنا</h2><div><h4>كريم نبيل</h4><p>مدير عام</p></div>") == {}, "the same in Arabic")
check(found("<h2>About us</h2><div><p>“They delivered on time.”</p><h4>Karim Nabil</h4><p>Operations Manager</p></div>") == {}, "a quotation above the name")
check(found("<h2>About us</h2><div><h4>Karim Nabil</h4><p>CEO, Gulf Investment Group</p></div>") == {}, "the title names another company")
check(found("<h2>About us</h2><div><h4>Karim Nabil</h4><p>Finance Manager</p><p>Delta Foods Company</p></div>") == {}, "another company under the title")
check(found("<div><h4>Karim Nabil</h4><p>CEO</p></div>", HOME) == {}, "a home page that does not say who he is")
check(found("<h2>Our Team</h2><blockquote><p>Karim Nabil</p><p>CEO</p></blockquote>") == {}, "a blockquote")
check(found('<h2>About us</h2><div class="post-author"><p>Karim Nabil</p><p>Director</p></div>') == {}, "the author of an article")

print("-- not a decision maker, or not a person")
check(found("<h2>Our Team</h2><div><h4>Karim Nabil</h4><p>Accountant</p></div>") == {}, "an employee")
check(found("<h2>Our Team</h2><div><h4>Karim Nabil</h4><p>Assistant to the CEO</p></div>") == {}, "an assistant")
check(found("<h2>Our Team</h2><div><h4>Supply Chain Management</h4><p>Procurement</p></div>") == {}, "a department")
check(found("<h2>Our Team</h2><div><h4>Quality Policy</h4><p>General Manager</p></div>") == {}, "a page name is not a person")
check(found("<h2>Our Team</h2><div><h4>John Doe</h4><p>CEO</p></div>") == {}, "the sample person of a template")
check(found("<h2>Our Team</h2><p>Lorem ipsum dolor sit amet</p><div><h4>Karim Nabil</h4><p>CEO</p></div>") == {}, "a page with a template's text")
check(found("<h2>Our Team</h2><div><h4>Nile Steel</h4><p>Managing Director</p></div>") == {}, "the company's own name")
check(found("<h2>Our Team</h2><div><h4>Karim Nabil</h4><p>Our CEO makes sure that every order leaves the factory on time</p></div>") == {}, "a sentence about the CEO")

print("-- wrong answers seen on real pages")
check(found("<h2>About us</h2><div><h4>Carbon Footprint Reporting</h4><p>Owner Engineering Services</p></div>") == {}, "two services")
check(found("<h2>About us</h2><div><h4>Authorised Hikvision</h4><p>Partner</p></div>") == {}, "a partner badge")
check(found("<h2>About us</h2><div><h4>Staff Accountant</h4><p>Business Owner</p></div>") == {}, "a job is not a name")
check(found("<h2>Our Team</h2>" + "".join(f"<div><h4>{n} Tahir</h4><p>Founder &amp; CEO</p></div>" for n in ("Karim", "Fahad", "Talha"))) == {},
      "three people with the same top title: a template that nobody finished")
check(found("<h2>Our Team</h2>" + "".join(f"<div><h4>{n} Tahir</h4><p>Sales Manager</p></div>" for n in ("Karim", "Fahad", "Talha")))
      == {n + " Tahir": "Sales Manager" for n in ("Karim", "Fahad", "Talha")}, "three sales managers are possible")
check(found("<h2>Our Team</h2><div><h4>Karim Nabil</h4><p>(Managing Director)</p></div>") == {"Karim Nabil": "Managing Director"}, "a title in brackets")

for name, title in (("About Obaid Gas", "Managing Director"), ("Name Name", "General Manager"), ("Lubricants Pioneer", "Founder"),
                    ("Strategic Objectives", "CEO"), ("مهندس برمجيات وتجربة مستخدم", "المؤسس")):
    check(found(f"<h2>About us</h2><div><h4>{name}</h4><p>{title}</p></div>") == {}, "not a person: " + name)
check(found("<h2>Our Team</h2><h4>Karim Nabil</h4><p>Chief Executive Officer (CEO)</p>") == {"Karim Nabil": "Chief Executive Officer (CEO)"},
      "brackets inside a title stay")

for text, title in (("CEO of", "CEO"), ("(Founder and CEO", "Founder and CEO"), ("· CEO", "CEO")):
    check(found(f"<h2>Our Team</h2><div><h4>Karim Nabil</h4><p>{text}</p></div>") == {"Karim Nabil": title}, "a clean title: " + text)
check(found("<h2>Our Team</h2><div><h4>Karim Nabil</h4><p>Owner Relations</p></div>") == {}, "relations with owners is not an owner")

print("-- the link to the team page")
for path, label in (("/team", "Team"), ("/meet-the-team", "Meet the team"), ("/our-people", "People"), ("/chairman-message", "Chairman's message"),
                    ("/leadership", "x"), ("/ar/p7", "فريق العمل"), ("/ar/p8", "كلمة رئيس مجلس الإدارة")):
    home = f'<html><body><a href="/services">Waste management</a><a href="/steam-boilers">Steam</a><a href="{path}">{label}</a></body></html>'
    check(structured.contact_links(home, HOME, 1, structured.TEAM_WORDS) == ["https://nilesteel.com.eg" + path], "found: " + path)

print("-- contact details only from the person's own card")
CARDS = """<h2>Our Team</h2><div class="c"><h4>Karim Nabil</h4><p>CEO</p><a href="mailto:karim@nilesteel.com.eg">mail</a>
 <a href="tel:+201001234567">call</a><a href="https://www.linkedin.com/in/karim-n">in</a></div>
 <div class="c"><h4>Mona Adel</h4><p>CFO</p></div><footer><a href="tel:+20222222222">call us</a><a href="mailto:info@nilesteel.com.eg">m</a></footer>"""
got = {p["full_name"]: p for p in people.extract("<html><body>" + CARDS + "</body></html>", "https://nilesteel.com.eg/our-team")}
check(got.get("Karim Nabil", {}).get("email") == "karim@nilesteel.com.eg" and got["Karim Nabil"].get("phone") == "+201001234567"
      and got["Karim Nabil"].get("profile_url") == "https://www.linkedin.com/in/karim-n", "his email, phone and profile link")
check(set(got.get("Mona Adel", {"x": 1})) == {"full_name", "job_title"}, "nothing from the neighbour or the footer for her")

print("-- with structured data")
BOTH = """<html><head><script type="application/ld+json">{"@type": "Organization", "name": "Nile Steel", "url": "https://nilesteel.com.eg",
 "founder": {"@type": "Person", "name": "Mona Adel", "jobTitle": "Founder"}}</script></head><body><h2>Our Team</h2>
 <div><h4>Mona Adel</h4><p>Founder</p></div><div><h4>Karim Nabil</h4><p>General Manager</p></div></body></html>"""
check([p["full_name"] for p in people.extract(BOTH, ABOUT)] == ["Mona Adel", "Karim Nabil"], "both are read, nobody twice")
check(people.extract("", ABOUT) == [] and people.extract("<html></html>", ABOUT) == [], "an empty page")

if FAIL:
    print(f"\nFAILED ({len(FAIL)})")
    sys.exit(1)
print("\nall people text tests passed")
