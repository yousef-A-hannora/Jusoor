"""Decision makers in the visible text of a company's page: a name next to a job title. Used by people.extract().

When in doubt it returns nothing: a client's CEO shown as our company's CEO is worse than no name. A person counts only when
- one block of the page is a name and the block beside it is nothing but a decision-making title ("Name, Title" in one line too)
- the page says that they belong to this company: a team, management or about page or section, or the title names the company
- nothing around them says otherwise: opinions of clients, a quotation, an article's author, another company's name."""

import re
from urllib.parse import unquote, urlparse

from harness.collector import structured

MAX_TITLE, MAX_CARD = 80, 1500
WORD = re.compile(r"[^\W\d_]+(?:['’.\-][^\W\d_]+)*")

# ---------- where on the page ----------
OURS = re.compile(r"\b(team|leadership|leaders|management|board of|directors|founders?|chairman|about|who we are|our people|"
                  r"(ceo|chairman|president|director|manager|owner)['’]?s? message|message from)\b|"
                  r"فريق|الإدارة|الادارة|مجلس|من نحن|عن الشركة|كلمة|المؤسس(?!ا|ة|ي)|قيادة|قادة", re.I)
THEIRS = re.compile(r"\b(testimonials?|reviews?|clients?|customers?|feedback|partners|trusted by|success stories|case stud|"
                    r"blog|news|articles?|events?|says?|saying|said)\b|"
                    r"آراء|اراء|أراء|عملاؤ|عملائ|عملاء|شهادات|قالوا|يقول|تقييم|شركاؤ|شركائ|مقال|أخبار|اخبار|المدونة", re.I)
THEIR_BOX = re.compile(r"testimon|review|client|customer|quote|feedback|rating|opinion|comment|author|blog|post-|article|news|"
                       r"case-?stud", re.I)
OTHER_PAGE = re.compile(r"/(blog|news|articles?|posts?|press|events?|testimonials?|reviews?|case-?stud\w*|products?|jobs?|careers?|"
                        r"category|tag|author|مقالات|اخبار|أخبار|المدونة)(/|$)|/20\d\d/", re.I)
QUOTATION = re.compile(r"^[“\"«‟❝★⭐]|[★⭐]{2}")
COMPANY_NAME = re.compile(r"\b(company|group|holding|ltd|llc|inc|corp|corporation|est|co|industries|enterprises)\b\.?|"
                          r"(^|\s)(شركة|مجموعة|مؤسسة|مصنع)\s", re.I)
TOP = re.compile(r"\b(ceo|chief executive|founder|managing director|general manager|chairman|president)\b|رئيس|مؤسس|المدير العام", re.I)
TEMPLATE = re.compile(r"lorem ipsum|dolor sit amet|هذا النص هو مثال|لوريم ايبسوم", re.I)

# ---------- a title: every word is one of these, and one of them is a person ----------
PERSONS = set("""ceo cfo cto coo cmo cio cco gm md founder cofounder owner coowner proprietor partner president chairman chairwoman
 chairperson director manager officer head buyer member
 مؤسس مالك رئيس رئيسة مدير مديرة شريك عضو نائب منتدب""".split())
TITLE_WORDS = PERSONS | set("""co chief executive managing general deputy vice senior sr group board directors department dept
 procurement purchasing sourcing supply chain logistics operations operating operation sales marketing commercial finance financial
 business development export import trade factory plant production manufacturing quality technical technology information it
 engineering projects project administration administrative regional country area human resources hr strategy strategic investment
 legal and of the for founding creative corporate affairs customer maintenance warehouse
 تنفيذي تنفيذية عام عامة ادارة مجلس قسم مبيعات تسويق مشتريات عمليات تشغيل مالي مالية مصنع انتاج تصدير استيراد تجاري تجارية
 فني فنية تقني تقنية موارد بشرية تطوير اعمال مشاريع مشروعات جودة سلاسل سلسلة امداد لوجستي لوجستية شركة اقليمي هندسة شؤون""".split())

# ---------- a name ----------
HONORIFIC = re.compile(r"^(?:(?:mr|mrs|ms|miss|eng|engr|dr|prof|sheikh|shaikh|capt|h\.?e)\b\.?|(?:م|د|أ|ا|أ\.د)\s?[./]|"
                       r"(?:المهندسة?|الدكتورة?|دكتورة?|الأستاذة?|الاستاذة?|الشيخ|السيدة?|مهندسة?)\s)\s*", re.I)
PARTICLES = {"al", "el", "bin", "ibn", "bint", "ben", "abu", "abou", "abd", "de", "van", "von", "der", "da", "ur", "bu"}
NOT_NAME = set("""a an all and any are at best book by call care center centre certified city client clients company complete contact core
 custom customer data delivery design digital discover doe download email energy equipment est excellence experience expert experts
 explore fast find food for free from full get global group gulf high history home how in industrial industries industry
 innovation integrated join latest learn llc location ltd message mission more new office online open our policy portfolio
 power premium privacy product products professional profile quality quick read safety saudi secure see service smart solution
 solutions spare start statement steel story success support sustainability system systems team terms the to top trading trust trusted
 us value values view vision want we welcome what why with work world years you your arabia egypt dubai riyadh jeddah cairo kuwait
 emirates uae abu-dhabi dhabi sharjah qatar bahrain oman authorised authorized official exclusive dealer agent
 accountant staff assistant engineer consultant specialist designer developer supervisor analyst coordinator secretary intern
 architect technician representative about name names objectives goals objective pioneer pioneers lubricants reporting carbon training planning monitoring testing consulting installation""".split()) | {w for w in TITLE_WORDS if w.isascii()}
SAMPLES = {"john doe", "jane doe", "john smith", "jane smith", "your name", "full name", "first last", "name surname"}
# Arabic has no capital letters: the first word must be a given name (or a Mr./Eng. stands before it).
GIVEN = set("""محمد احمد محمود مصطفى علي عمر عمرو خالد كريم كرم حسن حسين حسام ابراهيم اسماعيل يوسف عبدالله عبدالرحمن عبدالعزيز عبدالعال
 عبداللطيف عبدالحميد عبدالفتاح عبدالمنعم عبدالكريم عبدالملك عبدالمجيد عبدالسلام عبدالوهاب عبدالقادر عبدالناصر عبدالهادي عبدالاله
 عبدالمحسن عبد سعد سعيد سعود سلطان سلمان سليمان سامي سامح سمير سيد السيد شريف طارق طلال عادل عاطف عامر عباس عصام عماد فهد فيصل فؤاد فادي
 فارس ماجد مازن مالك مجدي محسن مدحت مروان معتز منصور مهند مؤمن موسى ناصر نادر نبيل نايف هاني هشام هيثم وائل وليد ياسر ياسين
 يحيى زياد زكريا رامي رضا رياض راشد رائد بدر بندر بسام باسم بلال تركي تامر ثامر جمال جابر جاسم جورج حاتم حازم حمد حمدي حمزة انس
 ايمن ايهاب اسامة اشرف امجد امير امين انور اكرم اياد ايهم صالح صلاح ضياء طه عثمان غسان غازي قاسم قيس لؤي مشاري مشعل متعب
 مبارك مساعد نواف نزار نضال هادي وسام وجدي بيتر مينا مايكل جرجس عابد عارف سامر سيف شادي شاكر شهاب عبدالرحيم عبدالباسط
 فاطمة عائشة مريم منى مها مي نورة نورا نور نهى نادية نجلاء هبة هند هدى هالة وفاء ياسمين رانيا ريم ريهام رنا ساره سارة سلمى سمر
 شيماء اسماء امل امال اماني ايمان ايناس الاء بسمة جيهان حنان خلود داليا دعاء دينا رشا زينب عبير غادة لمى لمياء ليلى""".split())
AR_NOT_NAME = set("""خدمات خدمة شركة شركات مؤسسة مصنع مصانع مجموعة حلول منتجات مشاريع اتصل تواصل الجودة رؤيتنا رسالتنا قيمنا اهدافنا
 الرئيسية المزيد فريق العمل الادارة ادارة مجلس كلمة عن من نحن في على الى لدينا عملاء عملائنا مدير رئيس مؤسس المدير الرئيس
 المؤسس قسم""".split())

# ---------- the page as a row of texts ----------
HEADING = {"h1": 1, "h2": 2, "h3": 3, "h4": 4, "h5": 5, "h6": 6}


def tidy(text):
    return re.sub(r"\s+", " ", str(text or "").replace("\u200f", "").replace("\u200e", "").replace("ـ", "")).strip()


def ar(word):
    """One spelling for the usual Arabic variants, without the article."""
    word = re.sub("[أإآ]", "ا", re.sub("[\u064b-\u0652]", "", word))
    return re.sub(r"^(وال|ال)(?=\w{2})", "", word)


def same(word):
    word = word.lower().strip(".'’-")
    return ar(word) if re.search("[\u0600-\u06ff]", word) else word.replace("-", "").replace(".", "")


class Text:
    def __init__(self, text, element):
        self.text, self.element = text, element
        self.path = [element, *element.iterancestors()]


def texts_of(doc):
    """Every piece of text in reading order. A heading is one piece, also when a part of it is in another colour."""
    out = []

    def add(text, element):
        text = tidy(text)
        if text:
            out.append(Text(text, element))

    def walk(element):
        if not isinstance(element.tag, str) or element.tag in ("script", "style", "noscript", "template", "nav", "footer", "form", "svg"):
            return
        if element.tag in HEADING and len(element) and not element.xpath(".//br|.//div|.//p"):
            add(element.text_content(), element)
            return
        add(element.text, element)
        for child in element:
            walk(child)
            add(child.tail, element)

    body = doc.find(".//body")
    if body is not None:
        walk(body)
    return out


def own_words(doc, url):
    """Words of this company's name, and its domain name."""
    names = [structured._meta(doc, "og:site_name", "application-name")]
    names += [structured._text(o.get("name")) for o in structured.json_ld_objects(doc) if structured.is_org(o)][:3]
    host = urlparse(url).netloc.lower().removeprefix("www.")
    words = {same(w) for name in names if name for w in WORD.findall(name)}
    return words - {"the", "and", "co", "company", "group", ""}, host.split(".")[0].replace("-", "")


def title_of(text, own):
    """(title, it names this company) when the text is nothing but a decision-making title, else None."""
    from harness.collector.people import role_group
    if not 2 <= len(text) <= MAX_TITLE or re.search(r"[@:?!\d“”\"]", text):
        return None
    words, host = own
    found = list(WORD.finditer(re.sub(r"\b[Cc]o-(?=\w)", "co", text) if "o-" in text else text))
    source = re.sub(r"\b[Cc]o-(?=\w)", "co", text) if "o-" in text else text
    cut = next((i for i, m in enumerate(found) if not title_word(m[0])), len(found))
    rest = [same(m[0]) for m in found[cut:]]
    if rest and not (words and all(w in words or w in ("co", "company", "group", "شركة") for w in rest) or "".join(rest) == host):
        return None
    head = [person_or(m[0]) for m in found[:cut]]
    if not any(head):
        return None
    if len(found) == 1 and same(found[0][0]) in ("partner", "member", "buyer", "head", "officer"):
        return None                                  # "Partner" is also a badge
    if text.startswith("(") and text.endswith(")"):
        text = text[1:-1].strip()
    title = text if not rest else re.sub(r"[\s,|/·•–—-]+$|\s+(of|at|for|في)$", "", source[:found[cut].start()].strip(" ,|/·•–—-")).strip()
    title = re.sub(r"^[\s,|/·•–—-]+|[\s,|/·•–—-]+$|\s+(of|at|for|في)$", "", title, flags=re.I)
    if title.count("(") != title.count(")"):
        title = title.replace("(", "").replace(")", "").strip()
    return (title, bool(rest)) if role_group(title) else None


def title_word(word):
    return any(w in TITLE_WORDS for w in variants(word))


def person_or(word):
    return any(w in PERSONS for w in variants(word))


def variants(word):
    base = same(word)
    return {base, *(p for p in re.split(r"[-.]", word.lower()) if p and "-" in word), ar(base[1:]) if base.startswith("و") else base}


def name_of(text, own):
    """The person's name when the text is nothing but a name, else None."""
    text = tidy(text).strip(" ,|·•–—-")
    bare = HONORIFIC.sub("", text)
    polite = bare != text
    bare = HONORIFIC.sub("", bare).strip()
    if not 5 <= len(bare) <= 60 or re.search(r"[^\w\s.'’\-]|\d|_", bare) or bare.lower() in SAMPLES:
        return None
    words = bare.split()
    if not 2 <= len(words) <= 5 or " ".join(same(w) for w in words) in SAMPLES:
        return None
    known, host = own
    if all(same(w) in known for w in words) or "".join(same(w) for w in words) == host:
        return None
    if re.search("[\u0600-\u06ff]", bare):
        plain = [re.sub("[أإآ]", "ا", w) for w in words]
        if any(w in AR_NOT_NAME or not re.fullmatch("[\u0621-\u064a]+", w) for w in plain):
            return None
        engineer = re.match("مهندس", text)            # also a job: "software engineer"
        return bare if (polite and not engineer) or plain[0] in GIVEN else None
    if any(w.lower().strip(".") in NOT_NAME for w in words):
        return None
    if not all(w[0].isupper() or w.lower() in PARTICLES for w in words) or not re.search("[A-Za-z]{3}", bare):
        return None
    return bare


def one_line(text, own):
    """(name, title, names the company) from "Name, Title", "Name – Title" or "Title: Name"."""
    if len(text) > 120:
        return None
    for sign in re.finditer(r"\s*[,|·•:–—]\s*|\s+-\s+", text):
        left, right = text[:sign.start()], text[sign.end():]
        for name, title in ((left, right), (right, left)):
            who, what = name_of(name, own), title_of(title, own)
            if who and what:
                return who, what[0], what[1]
    return None


# ---------- who belongs to the company ----------
def sections(texts, own):
    """For every text: "ours", "theirs" or None, from the last heading (or short line) that says it."""
    state, level, out = None, 9, []
    for item in texts:
        tag = next((e.tag for e in item.path[:3] if e.tag in HEADING), None)
        rank = HEADING.get(tag, 9)
        if len(item.text) <= 70 and not name_of(item.text, own) and not title_of(item.text, own) and not one_line(item.text, own):
            if THEIRS.search(item.text) and (tag or len(item.text) <= 40):
                state, level = "theirs", rank
            elif OURS.search(item.text) and (tag or len(item.text) <= 40):
                state, level = "ours", rank
            elif tag and rank <= level:
                state, level = None, rank
        out.append(state)
    return out


def together(a, b):
    """The smallest element that holds both."""
    others = set(b.path)
    return next(e for e in a.path if e in others)


def in_their_box(element):
    for up in [element, *element.iterancestors()][:9]:
        if up.tag in ("blockquote", "cite", "article"):
            return True
        if up.tag not in ("body", "html", "main") and THEIR_BOX.search((up.get("class") or "") + " " + (up.get("id") or "")):
            return True
    return False


def details(card, name_only_here):
    if not name_only_here:
        return {}
    out = {}
    for href in card.xpath(".//a/@href"):
        href = href.strip()
        if href.lower().startswith("mailto:"):
            out.setdefault("email", unquote(href[7:].split("?")[0]).strip())
        elif href.lower().startswith("tel:"):
            out.setdefault("phone", unquote(href[4:]).strip())
        elif re.match(r"https?://([a-z]+\.)?linkedin\.com/in/", href, re.I):
            out.setdefault("profile_url", href)
    return out


def extract(html, url):
    """[{full_name, job_title, email?, phone?, profile_url?}] as published; people.clean() checks them again."""
    doc = structured.parse(html)
    path = unquote(urlparse(url).path)
    if doc is None or OTHER_PAGE.search(path):
        return []
    own, texts = own_words(doc, url), texts_of(doc)
    if any(TEMPLATE.search(t.text) for t in texts):
        return []
    titles = {i: t for i, t in ((i, title_of(item.text, own)) for i, item in enumerate(texts)) if t}
    lines = {i: t for i, t in ((i, one_line(item.text, own)) for i, item in enumerate(texts)) if t}
    if not titles and not lines:
        return []
    names = {i: n for i, n in ((i, name_of(texts[i].text, own)) for j in titles for i in (j - 1, j + 1) if 0 <= i < len(texts)) if n}
    where = sections(texts, own)
    page_is_ours = bool(OURS.search(path.replace("-", " ").replace("_", " ").replace("/", " ")))
    pairs = [(i, i, who, what, names_us) for i, (who, what, names_us) in lines.items()]
    for i, (what, names_us) in titles.items():
        beside = [j for j in (i - 1, i + 1) if j in names]
        if len(beside) == 2:                          # a name on both sides: the closer one, or the order of the list
            near = [len(together(texts[i], texts[j]).xpath("ancestor::*")) for j in beside]
            if near[0] != near[1]:
                beside = [beside[near.index(max(near))]]
            else:
                box = together(texts[i], texts[i - 1])
                first = next(k for k, t in enumerate(texts) if box in t.path and (k in titles or k in names))
                beside = [i + 1 if first in titles else i - 1]
        if beside:
            pairs.append((i, beside[0], names[beside[0]], what, names_us))
    people, used = [], set()
    shared = [t[1].lower() for t in lines.values()] + [t[0].lower() for t in titles.values()]
    for i, j, who, what, names_us in sorted(pairs):
        box = texts[i].element if i == j else together(texts[i], texts[j])
        if TOP.search(what) and shared.count(what.lower()) >= 3:
            continue                                  # one CEO for every card: a template that nobody finished
        if j in used or where[min(i, j)] == "theirs" or in_their_box(box) or in_their_box(texts[j].element):
            continue
        if not (names_us or page_is_ours or where[min(i, j)] == "ours"):
            continue
        inside = [k for k, t in enumerate(texts) if box in t.path]
        while True:                                   # the whole card: as far up as it is still about this one person
            up = box.getparent()
            if up is None or up.tag in ("body", "html", "main", "section"):
                break
            more = [k for k, t in enumerate(texts) if up in t.path]
            if any((k in titles or k in lines) and k != i for k in more) or sum(len(texts[k].text) for k in more) > MAX_CARD:
                break
            if len(more) > len(inside) + 8:
                break
            box, inside = up, more
        alone = not any((k in titles or k in lines) and k != i for k in inside)
        around = [k for k in (inside if alone else (min(i, j) - 1, max(i, j) + 1)) if 0 <= k < len(texts) and k not in (i, j)]
        if any(QUOTATION.search(texts[k].text) for k in {*around, max(0, min(i, j) - 1)} - {i, j}):
            continue
        after = max(i, j) + 1
        if after in around and len(texts[after].text) <= 60 and COMPANY_NAME.search(texts[after].text) \
                and not {same(w) for w in WORD.findall(texts[after].text)} & own[0]:
            continue
        used.add(j)
        people.append({"full_name": who, "job_title": what, **details(box, alone and box.tag not in ("body", "html", "main"))})
    return people
