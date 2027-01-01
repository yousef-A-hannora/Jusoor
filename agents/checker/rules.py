"""Fixed rules for a gold company: is every field well formed, and do the fields agree with each other? No LLM, no network.

    clean(company)     repairs that need no judgement: {field: new value}
    problems(company)  [Problem(field, rule, detail)]: what a person or an LLM should look at

Two kinds of rule. FINAL: nothing in the record can repair the value (a phone with a digit missing), it is cleared. Every
other rule only says "suspicious" and the LLM (reviewer.py) decides, so it may be a little too strict.
The patterns come from reading 300 gold companies of every source (December 2026)."""

import html
import re
from collections import namedtuple
from functools import lru_cache

from shared.mapping.build_mapping import TOO_COMMON, CityMapper, strong

Problem = namedtuple("Problem", "field rule detail")
FINAL = {"phone_format", "phone_fake", "email_fake", "address_is_url"}
FIELDS = ("company_name", "industry", "city", "phone", "email", "address", "description")

# ---------------------------------------------------------------- phone
PHONES = {      # national numbers that exist: mobile, landline by area, 9200 / 800 / 600 service numbers
    "EG": ("20", r"1[0125]\d{8}|2\d{8}|3\d{7}|13\d{7}|[4-9]\d{8}"),
    "SA": ("966", r"5\d{8}|1[1-7]\d{7}|9200\d{5}|800\d{7}"),
    "AE": ("971", r"5[024568]\d{7}|[234679]\d{7}|600\d{6}|800\d{2,9}"),
    "KW": ("965", r"[24569]\d{7}"),
}
FAKE_DIGITS = re.compile(r"(\d)\1{6,}|1234567|7654321|0123456")


def phone_country(phone):
    """The target country whose number this is, or None."""
    for country, (code, national) in PHONES.items():
        if re.fullmatch(r"\+" + code + "(" + national + ")", phone or ""):
            return country
    return None


def clean_phone(phone):
    """The right number is inside, only its beginning is wrong: +9710 4 2618715 (the 0 of the national form was left),
    +996 55 286 1114 (966 with two digits swapped), the country code twice. No digit is ever added."""
    if not phone or phone_country(phone):
        return phone
    for code, national in PHONES.values():
        swapped = "996" if code == "966" else code
        found = re.fullmatch(r"\+(?:00)?(?:" + code + "0+|" + code + "0*" + code + "|" + swapped + ")(" + national + ")", phone)
        if found:
            return "+" + code + found.group(1)
    return phone


def phone_problems(c):
    phone = c.get("phone")
    if not phone:
        return
    if FAKE_DIGITS.search(phone):
        yield Problem("phone", "phone_fake", "placeholder digits")
        return
    country = phone_country(phone)
    if country is None and c["country"] in PHONES:
        yield Problem("phone", "phone_format", "no such number in EG, SA, AE or KW")
    elif country and c["country"] in PHONES and country != c["country"]:
        yield Problem("phone", "phone_country", f"a number of {country}, the company is in {c['country']}")


# ---------------------------------------------------------------- email
FAKE_EMAIL = re.compile(r"@(\.|.*\.\.)|@(your-?(web)?(site|domain|company|email)|example|domain|email|mysite|website|company|"
                        r"test|sentry|wixpress|sample)\.|^(no-?reply|donotreply|example|test|user|username|your-?(name|e?mail))@|"
                        r"\.(png|jpe?g|gif|webp|svg|css|js)$", re.I)


def clean_email(email):
    """info@.company.com"""
    return re.sub(r"@\.+(?=[^@.]+\.)", "@", email) if email else email


def email_problems(c):
    email = c.get("email")
    if email and FAKE_EMAIL.search(email):
        yield Problem("email", "email_fake", "template, no-reply or broken address")


# ---------------------------------------------------------------- text
PAGE_WORDS = (r"home ?page|home|about( us)?|contact( us)?|welcome|index|untitled|main|default|blog|shop|store|products?|services?|"
              r"login|menu|n/?a|none|null|no|yes|test|unknown|company|الرئيسية|الصفحة الرئيسية|من نحن|اتصل بنا|تواصل معنا|"
              r"خدماتنا|منتجاتنا|مرحبا|غير معروف|لا يوجد")
PAGE_NAME = re.compile(r"^\W*(" + PAGE_WORDS + r")\W*$|^welcome to\b|^مرحبا بكم", re.I)
MARKUP = re.compile(r"<[a-z/!][^>]*>|\[/?:?[a-z]{2}\]|\[:\]|\{\{|\}\}|&(#\d+|[a-z]+);|\\u[0-9a-f]{4}|\[/?[a-z]+_[a-z_]+", re.I)
MOJIBAKE = re.compile(r"\ufffd|Ã.|â€|Ø.Ù|Ù.Ø|Ø§|Ù„|\?{4,}")
NOT_ABOUT = re.compile(r"lorem ipsum|this is my website|page not found|\b404 (error|not)|enable javascript|access denied|domain (name )?(is )?for sale|"
                       r"(site|page|website|currently|still) (is )?under construction|^under construction|coming soon|just another wordpress|skip to (main )?content|we use cookies|"
                       r"accept (all )?cookies|buy this domain|account (is )?suspended|قيد الإنشاء|الصفحة غير موجودة|قريبا جدا", re.I)
WORD = re.compile(r"[^\W\d_]+")


def random_text(text):
    """Letters without words: 'asdkjh qwrtp', 'xxxxxxx'."""
    words = WORD.findall(re.sub(r"([a-z])([A-Z])", r"\1 \2", text))
    if not words:
        return True
    if re.search(r"([^\W\d_])\1{4,}", text):
        return True
    long = [w for w in words if len(w) >= 5 and re.fullmatch(r"[a-z]+", w.lower())]
    odd = [w for w in long if not w.isupper() and (not re.search(r"[aeiouy]", w.lower()) or re.search(r"[bcdfghjklmnpqrstvwxz]{6,}", w.lower()))]
    return bool(long) and len(odd) * 2 > len(long)


def clean_text(text):
    """Entities, tags and translation-plugin marks out. '[:en]Name[:ar]الاسم[:]' keeps the first language."""
    if not text or not MARKUP.search(text):
        return text
    out = html.unescape(html.unescape(text))
    language = re.match(r"\s*\[:[a-z]{2}\](.*?)(\[:|$)", out, re.S)
    if language and language.group(1).strip():
        out = language.group(1)
    out = re.sub(r"<[a-z/!][^>]*>|\[/?:?[a-z]{2}\]|\[:\]", " ", out, flags=re.I)
    return re.sub(r"\s+", " ", out).strip()


def text_problems(c):
    name, text = c["company_name"], c.get("description") or ""
    if PAGE_NAME.search(name):
        yield Problem("company_name", "name_is_page", "a page title, not a company")
    elif not re.search(r"[^\W\d_]", name) or random_text(name) and len(name) > 8:
        yield Problem("company_name", "name_no_words", "no readable name")
    elif re.search(r"https?://|www\.", name, re.I):
        yield Problem("company_name", "name_is_url", "a web address")
    elif len(name) > 120 or len(re.split(r"\s[»–-]\s|\|", name)) > 2:
        yield Problem("company_name", "name_is_title", "a long page title, the name is only a part of it")
    elif strong(name) in place_names(c["country"]):
        yield Problem("company_name", "name_is_place", "only the name of a place")
    for field, value in (("company_name", name), ("description", text), ("industry", c.get("industry") or "")):
        if MOJIBAKE.search(value):
            yield Problem(field, "broken_encoding", "characters broken by a wrong encoding")
        elif MARKUP.search(value):
            yield Problem(field, "markup", "HTML or template code")
    if text and NOT_ABOUT.search(text):
        yield Problem("description", "not_about_company", "text of a web page or a placeholder")
    elif text and random_text(text):
        yield Problem("description", "random_text", "no readable words")
    if re.search(r"https?://|www\.", c.get("address") or "", re.I):
        yield Problem("address", "address_is_url", "a link, not an address")


# ---------------------------------------------------------------- place
OTHER_COUNTRIES = re.compile(r"\b(?:in|across|throughout|based in|from) (?:the )?(india|pakistan|china|turkey|bangladesh|nigeria|kenya|"
                             r"germany|france|italy|spain|canada|australia|malaysia|indonesia|philippines|sri lanka|nepal|jordan|"
                             r"lebanon|iraq|syria|morocco|tunisia|algeria|libya|sudan|yemen|oman|qatar|bahrain|usa|united states|"
                             r"united kingdom|uk)\b", re.I)
OWN = {"EG": r"egypt|cairo|مصر|القاهرة", "SA": r"saudi|ksa|kingdom|riyadh|jeddah|السعودية|المملكة|الرياض|جدة",
       "AE": r"uae|u\.a\.e|emirates|dubai|abu dhabi|sharjah|الإمارات|الامارات|دبي|أبوظبي", "KW": r"kuwait|الكويت"}
CITY_JUNK = re.compile(r"[()@|/:;]|\d{3,}|https?|exhibitor|unknown|n/a|null", re.I)


NOT_PLACES = {strong(w) for w in ("kuwait", "الكويت", "egypt", "eastern", "western", "northern", "southern", "central", "north",
                                  "south", "east", "west", "الشرقية", "الغربية", "capital", "العاصمة", "industrial area", "النور", "السلام")}
ALSO_IN = {("SA", strong("Badr"))}          # a town with the same name in this country too


@lru_cache(maxsize=1)
def cities():
    return CityMapper()


@lru_cache(maxsize=None)
def place_names(country):
    """strong(name) -> region, for the cities, areas and regions of one country."""
    return {key: target[1] for (land, key), target in cities().keys.items() if land == country and len(key) >= 3}


def places_in(text, country):
    """Regions of the country whose places the text names."""
    names, words, found = place_names(country), strong(text).split(), set()
    for size in (3, 2, 1):
        for i in range(len(words) - size + 1):
            key = " ".join(words[i:i + size])
            if key in names and key not in TOO_COMMON and key not in NOT_PLACES and len(key) >= 4:
                found.add(names[key])
    return found


def place_problems(c):
    country, city, text = c["country"], c.get("city"), c.get("description") or ""
    region = None
    if city:
        if CITY_JUNK.search(city) or len(city) > 60 or not re.search(r"[^\W\d_]{2}", city):
            yield Problem("city", "city_format", "not a plain city name")
        else:
            key = strong(city)
            region = place_names(country).get(key) if country in OWN else None
            if region is None and country in OWN and (country, key) not in ALSO_IN:
                other = [k for k in OWN if k != country and place_names(k).get(key)]
                if other:
                    yield Problem("city", "city_country", f"a place in {other[0]}, the company is in {country}")
    if region:
        named = places_in(text, country)
        if named and region not in named:
            yield Problem("description", "place_mismatch", f"the description names a place in {', '.join(sorted(named))}, city is {city}")
    foreign = OTHER_COUNTRIES.search(text)
    if foreign and country in OWN and not re.search(OWN[country], text, re.I):
        yield Problem("description", "foreign_country", f"about {foreign.group(1)}, the company is in {country}")


# ---------------------------------------------------------------- industry against name and description
TOPICS = {name: re.compile(pattern, re.I) for name, pattern in {
    "food": r"restaurant|cafe|coffee|bakery|burger|pizza|shawarma|catering|dining|sweets|مطعم|مقهى|كافيه|مخبز|حلويات",
    "hotel": r"hotel|hostel|resort|chalet|aparthotel|serviced apartment|furnished apartment|travel|tourism|فندق|شقق فندقية|منتجع|سياحة|شاليه",
    "medical": r"clinic|medical|dental|dentist|\bhospitals?\b|pharmac|physiotherap|laborator|healthcare|عيادة|طبي|مستشفى|صيدلية|أسنان|مختبر",
    "legal": r"law firm|legal|lawyer|attorney|advocate|محام|قانوني",
    "property": r"real[ _-]estate|propert(y|ies)|عقار",
    "vehicle": r"\bcars?\b|car[ _](repair|rental|dealer)|automotive|vehicle|auto parts|spare parts|سيارات|قطع غيار",
    "school": r"school|kindergarten|nursery school|elementary|preschool|مدرسة|حضانة|روضة",
    "animal": r"veterinar|\bpets?\b|بيطري",
    "plants": r"\bplants?\b (and|nursery)|gardening|landscap|نباتات|مشتل",
    "fitness": r"fitness|\bgym\b|لياقة|جيم",
    "print": r"printing|advertis|signage|طباعة|دعاية|إعلان",
    "library": r"\blibrary\b",
}.items()}
BROAD = re.compile(r"business and professional|shopping|retail|professional.service|hospitality|building=|office=|marketplace|online store", re.I)


def topics(text):
    return {name for name, pattern in TOPICS.items() if pattern.search(text or "")}


def topic_problems(c):
    industry = c.get("industry") or ""
    said = topics(industry)
    if not said or BROAD.search(industry):
        return
    told = topics((c.get("description") or "") + " " + c["company_name"])
    if told and not said & told:
        yield Problem("industry", "topic_mismatch", f"industry says {', '.join(sorted(said))}, name and description say {', '.join(sorted(told))}")


# ---------------------------------------------------------------- all
def clean(c):
    """Repairs that need no judgement. Empty when there is nothing to do."""
    new = {"phone": clean_phone(c.get("phone")), "email": clean_email(c.get("email")), "company_name": clean_text(c["company_name"]),
           "description": clean_text(c.get("description"))}
    if len(new["company_name"] or "") < 2:
        del new["company_name"]
    if c.get("description") and len(new["description"] or "") < 15:
        del new["description"]
    return {field: value for field, value in new.items() if value != c.get(field)}


def problems(c):
    out, seen = [], set()
    for check in (phone_problems, email_problems, text_problems, place_problems, topic_problems):
        for problem in check(c):
            if (problem.field, problem.rule) not in seen:
                seen.add((problem.field, problem.rule))
                out.append(problem)
    return out
