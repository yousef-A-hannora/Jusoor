"""
Turn a saved page (HTML) into records, with Scrapling's parser (Selector).

A source in sources.yaml describes WHAT to take, the code here does the HOW.

Modes:
  selectors     item_selector + fields (CSS, Scrapling/Scrapy style:
                "a::text", "a::attr(href)")
  article_list  every h2/h3/h4 with a link -> headline, link, teaser
  tables        every <tr> with enough cells -> col_1, col_2, ...
  links         every link whose href contains a pattern -> text, link

Company pages (the "detail" rules of a source): extract_detail reads each field from the whole page.

Field spec (in sources.yaml):
  job_title: "h2 a::text"                       short form
  job_link:  {css: "h2 a::attr(href)", absolute: true}
  tags:      {css: ".tag::text", all: true}
  employees: {css: ".size::text", regex: "([0-9,]+)"}
"""

import re
from collections import Counter

from scrapling.parser import Selector


def clean_text(value):
    if value is None:
        return ""
    return " ".join(str(value).split())


def normalize_spec(spec):
    if isinstance(spec, str):
        return {"css": spec}
    return spec


def plain(html):
    """A sitemap (XML) is read like a list page: without its <?xml ...?> line, which the parser refuses in text, and
    with CDATA links as normal text. A normal page is returned as it is."""
    if html.lstrip("\ufeff \r\n\t")[:5].lower() != "<?xml":
        return html
    html = re.sub(r"^\s*<\?xml.*?\?>", "", html.lstrip("\ufeff"), flags=re.S)
    return re.sub(r"<!\[CDATA\[(.*?)\]\]>", r"\1", html, flags=re.S)


def read_field(item, spec):
    spec = normalize_spec(spec)
    css = spec["css"]
    matches = item.css(css)

    values = []
    for match in matches:
        if hasattr(match, "get_all_text") and "::" not in css:
            text = match.get_all_text(separator=" ", strip=True)
        else:
            text = str(match)
        text = clean_text(text)
        if text == "":
            continue
        if spec.get("absolute"):
            text = item.urljoin(text)
        if spec.get("regex"):
            found = re.search(spec["regex"], text)
            if found is None:
                continue
            if found.groups():
                text = found.group(1)
            else:
                text = found.group(0)
        values.append(text)
        if not spec.get("all"):
            break

    if spec.get("all"):
        return values
    if len(values) == 0:
        return ""
    return values[0]


def extract_selectors(page, rules):
    records = []
    items = page.css(rules["item_selector"])
    required = rules.get("required", [])
    for item in items:
        record = {}
        for name in rules["fields"]:
            record[name] = read_field(item, rules["fields"][name])
        keep = True
        for name in required:
            if record.get(name) in ("", None, []):
                keep = False
        if keep:
            records.append(record)
    return records


def extract_article_list(page, rules):
    records = []
    seen = []
    for heading in page.css("h1, h2, h3, h4"):
        link = None
        found = heading.css("a[href]")
        if len(found) > 0:
            link = found[0]
        else:
            for ancestor in heading.iterancestors():
                if ancestor.tag == "a" and ancestor.attrib.get("href"):
                    link = ancestor
                    break
        if link is None:
            continue
        href = page.urljoin(link.attrib.get("href"))
        if href in seen:
            continue
        headline = clean_text(heading.get_all_text(separator=" ", strip=True))
        if len(headline) < rules.get("min_headline_chars", 15):
            continue
        seen.append(href)

        teaser = ""
        next_p = None
        following = heading.next
        steps = 0
        while following is not None and steps < 3:
            if following.tag == "p":
                next_p = following
                break
            following = following.next
            steps = steps + 1
        if next_p is None:
            parent = heading.parent
            if parent is not None:
                for candidate in parent.css("p"):
                    next_p = candidate
                    break
        if next_p is not None:
            teaser = clean_text(next_p.get_all_text(separator=" ", strip=True))[:500]

        records.append({"headline": headline, "link": href, "teaser": teaser})
    return records


def extract_tables(page, rules):
    records = []
    min_cells = rules.get("min_cells", 2)
    columns = rules.get("columns", [])
    for row in page.css("table tr"):
        cells = row.css("td")
        if len(cells) < min_cells:
            continue
        record = {}
        index = 0
        for cell in cells:
            if index < len(columns):
                name = columns[index]
            else:
                name = "col_" + str(index + 1)
            record[name] = clean_text(cell.get_all_text(separator=" ", strip=True))
            index = index + 1
        records.append(record)
    return records


def extract_links(page, rules):
    records = []
    seen = []
    pattern = rules["href_contains"]
    for link in page.css("a[href]"):
        href = link.attrib.get("href") or ""
        if pattern not in href:
            continue
        text = clean_text(link.get_all_text(separator=" ", strip=True))
        if text == "":
            continue
        full = page.urljoin(href)
        if full in seen:
            continue
        seen.append(full)
        records.append({"text": text, "link": full})
    return records


def extract(html, url, rules):
    page = Selector(content=plain(html), url=url)
    mode = rules.get("mode", "selectors")
    if mode == "selectors":
        return extract_selectors(page, rules)
    if mode == "article_list":
        return extract_article_list(page, rules)
    if mode == "tables":
        return extract_tables(page, rules)
    if mode == "links":
        return extract_links(page, rules)
    raise ValueError("unknown extract mode: " + str(mode))


def extract_detail(html, url, fields):
    """One company's own page: every field is read from the whole page. Returns {name: value}, empties left out."""
    page = Selector(content=plain(html), url=url)
    record = {}
    for name in fields:
        value = read_field(page, fields[name])
        if value not in ("", None, []):
            record[name] = value
    return record


def page_text(html):
    page = Selector(content=plain(html))
    for tag in page.css("script, style, noscript, template"):
        tag._root.getparent().remove(tag._root)
    body = page.css("body")
    if len(body) == 0:
        return clean_text(page.get_all_text(separator=" ", strip=True))
    return body[0].get_all_text(separator="\n", strip=True)


def outline(html, url, max_items=25):
    """
    A short map of a page for the scraper agent, so it can write selectors
    from facts it can see (not from memory): title, headings, the most
    repeated classes, and the most common link paths.
    """
    page = Selector(content=plain(html), url=url)
    title = ""
    found = page.css("title::text")
    if len(found) > 0:
        title = clean_text(found[0])

    headings = []
    for heading in page.css("h1, h2, h3"):
        text = clean_text(heading.get_all_text(separator=" ", strip=True))
        if text != "":
            headings.append(heading.tag + ": " + text[:120])
        if len(headings) >= max_items:
            break

    class_counter = Counter()
    for element in page.css("[class]"):
        for name in (element.attrib.get("class") or "").split():
            class_counter[element.tag + "." + name] = class_counter[element.tag + "." + name] + 1

    path_counter = Counter()
    for link in page.css("a[href]"):
        href = link.attrib.get("href") or ""
        if href.startswith("#") or href.startswith("javascript"):
            continue
        full = page.urljoin(href)
        parts = full.split("/")
        if len(parts) > 4:
            key = "/".join(parts[:5]) + "/..."
        else:
            key = full
        path_counter[key] = path_counter[key] + 1

    return {
        "url": url,
        "title": title,
        "html_chars": len(html),
        "headings": headings,
        "repeated_classes": class_counter.most_common(max_items),
        "link_paths": path_counter.most_common(max_items),
        "tables": len(page.css("table")),
    }
