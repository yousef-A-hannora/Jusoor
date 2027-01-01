"""Maps raw industry and city values of core.companies to standard ones.

    python -m shared.mapping.build_mapping build    read the distinct values (read only), write the CSV files
    python -m shared.mapping.build_mapping load     create the ref.* tables and fill them from the CSV files

Needs JUSOOR_PG_DSN. The original values in core.companies are never changed. New raw values appear while the
collector runs: until the next build + load they simply have no standard value in ref.companies_standard.
"""
import csv
import math
import os
import re
import sys
import unicodedata
from pathlib import Path

import yaml

HERE = Path(__file__).parent
OUT = HERE / "tables"
FAR_KM = 60          # a city value whose companies sit further than this from the standard city needs a person
FEW = 10             # ... but a plain city name on a few companies is trusted: their coordinates are the likely error
TOO_COMMON = {"المدينه", "مدينه", "madinah", "madina"}      # also "the city": not searched for inside longer values
FILES = {
    "industries": ["industry_id", "name_en", "name_ar", "segment"],
    "industry_map": ["raw_industry", "industry_id", "confidence", "companies"],
    "regions": ["country", "region_id", "name_en", "name_ar"],
    "cities": ["country", "city_id", "name_en", "name_ar", "region_id", "lat", "lon"],
    "city_map": ["country", "raw_city", "city_id", "region_id", "match", "confidence", "companies",
                 "nearest_city_id", "nearest_km"],
}


def read_yaml(name):
    return yaml.safe_load((HERE / name).read_text(encoding="utf-8"))


# ---------------------------------------------------------------- industry
class IndustryMapper:
    def __init__(self, spec=None):
        spec = spec or read_yaml("industries.yaml")
        self.industries = [tuple(i) for i in spec["industries"]]
        self.by_name = {i[1].lower(): i[0] for i in self.industries}
        self.rules = [(industry_id, re.compile(pattern)) for industry_id, pattern in spec["rules"]]

    @staticmethod
    def clean(value):
        return re.sub(r"\s+", " ", re.sub(r"[_=>\-;]+", " ", value.lower())).strip()

    def map(self, value):
        """(industry_id, confidence). high: the value itself matched; medium: only a wider group matched, or the
        value lists several industries (the first matching rule wins)."""
        if value.strip().lower() in self.by_name:
            return self.by_name[value.strip().lower()], "high"
        for depth, part in enumerate(reversed(value.split(" > "))):
            text = self.clean(part)
            for industry_id, rule in self.rules:
                if rule.search(text):
                    if industry_id == "unknown":
                        return "unknown", "none"
                    several = " > " not in value and "," in value
                    return industry_id, "medium" if depth or several else "high"
        return "unknown", "none"


# ---------------------------------------------------------------- city
def light(value):
    text = "".join(ch for ch in unicodedata.normalize("NFKD", str(value).lower()) if not unicodedata.combining(ch))
    text = re.sub(r"[ʿʾʻʼ'‘’`´ـ]", "", text)
    text = text.translate(str.maketrans("أإآٱىة", "اااايه"))
    return re.sub(r"\s+", " ", re.sub(r"[\W_]+", " ", text)).strip()


def strong(value):
    """light() without words that only say what kind of place it is, and without the article."""
    text = light(value)
    text = re.sub(r"^(مركز|مدينه|قسم|اماره|محافظه|city of|emirate of|markaz) (?=\S)", "", text)
    text = re.sub(r" (قسم ?\d*|city|governorate|emirate|province|markaz)$", "", text)
    words = [re.sub(r"^ال(?=\w{3})", "", w) for w in text.split()]
    out = " ".join(w for w in words if w not in ("al", "el", "ad", "ar", "as", "at", "az", "an", "ash", "adh"))
    return out or text


def km(a, b):
    la1, lo1, la2, lo2 = map(math.radians, (*a, *b))
    h = math.sin((la2 - la1) / 2) ** 2 + math.cos(la1) * math.cos(la2) * math.sin((lo2 - lo1) / 2) ** 2
    return 12742 * math.asin(math.sqrt(h))


class CityMapper:
    def __init__(self, spec=None):
        self.spec = spec or read_yaml("cities.yaml")
        self.keys = {}       # (country, key) -> (city_id or None, region_id, match)
        self.center = {}     # (country, city_id) -> (lat, lon)
        for country, block in self.spec.items():
            region_of = {}
            for cid, (en, ar, region, lat, lon, *other) in block["cities"].items():
                if region not in block["regions"]:
                    raise ValueError(f"{country}/{cid}: unknown region {region}")
                region_of[cid] = region
                self.center[country, cid] = (lat, lon)
                self._add(country, [en, ar, *other], (cid, region, "name"))
            for cid, names in block.get("areas", {}).items():
                self._add(country, names, (cid, region_of[cid], "area"))
            for region, names in block.get("region_names", {}).items():
                if region not in block["regions"]:
                    raise ValueError(f"{country}: unknown region {region}")
                self._add(country, names, (None, region, "region"))

    def _add(self, country, names, target):
        for name in names:
            for form in (light, strong):
                old = self.keys.setdefault((country, form(name)), target)
                if old[:2] != target[:2] and form is light:
                    raise ValueError(f"{country}: {name!r} points to both {old} and {target}")

    def map(self, country, value, point=None, companies=None):
        """(city_id, region_id, match, confidence)"""
        hit = self.keys.get((country, light(value))) or self.keys.get((country, strong(value)))
        confidence = "high"
        if not hit:
            hit, confidence = self._contains(country, value), "medium"
        if not hit:
            return None, None, "none", "none"
        city, region, match = hit
        match = "contains" if confidence == "medium" else match
        few_plain = match == "name" and companies is not None and companies <= FEW
        if city and point and not few_plain and km(point, self.center[country, city]) > FAR_KM:
            confidence = "review"
        return city, region, match, confidence

    def _contains(self, country, value):
        """ "Dubai, UAE" or "Smart Village, Giza": a full name inside a longer value, when it names one city only."""
        text = f" {light(value)} "
        found = {t[0]: t for (c, key), t in self.keys.items()
                 if c == country and t[0] and t[2] == "name" and len(key) >= 4 and key not in TOO_COMMON and f" {key} " in text}
        return next(iter(found.values())) if len(found) == 1 else None

    def nearest(self, country, point):
        options = [(km(point, p), cid) for (c, cid), p in self.center.items() if c == country]
        return min(options) if options else (None, None)


# ---------------------------------------------------------------- build and load
INDUSTRY_SQL = "SELECT industry, count(*) FROM core.companies WHERE industry IS NOT NULL GROUP BY 1 ORDER BY 2 DESC, 1"
CITY_SQL = """SELECT country, city, count(*), percentile_cont(0.5) WITHIN GROUP (ORDER BY lat),
                     percentile_cont(0.5) WITHIN GROUP (ORDER BY lon)
              FROM core.companies WHERE city IS NOT NULL GROUP BY 1, 2 ORDER BY 3 DESC, 1, 2"""


def build_rows(industries, cities):
    """Pure function (tested without a database): raw rows in, the rows of every table out."""
    im, cm = IndustryMapper(), CityMapper()
    rows = {"industries": im.industries, "industry_map": [], "regions": [], "cities": [], "city_map": []}
    for value, n in industries:
        rows["industry_map"].append((value, *im.map(value), n))
    for country, block in cm.spec.items():
        rows["regions"] += [(country, rid, *names) for rid, names in block["regions"].items()]
        rows["cities"] += [(country, cid, c[0], c[1], c[2], c[3], c[4]) for cid, c in block["cities"].items()]
    for country, value, n, lat, lon in cities:
        point = (lat, lon) if lat is not None and lon is not None else None
        city, region, match, confidence = cm.map(country, value, point, n)
        hint = (None, None)
        if point and confidence in ("none", "review"):
            distance, cid = cm.nearest(country, point)
            hint = (cid, round(distance, 1)) if cid else hint
        rows["city_map"].append((country, value, city, region, match, confidence, n, *hint))
    return rows


def connect():
    import psycopg
    dsn = os.environ.get("JUSOOR_PG_DSN")
    if not dsn:
        sys.exit("JUSOOR_PG_DSN is not set")
    return psycopg.connect(dsn)


def build():
    with connect() as con:
        con.read_only = True
        rows = build_rows(con.execute(INDUSTRY_SQL).fetchall(), con.execute(CITY_SQL).fetchall())
    OUT.mkdir(exist_ok=True)
    for name, header in FILES.items():
        with open(OUT / f"{name}.csv", "w", encoding="utf-8", newline="") as f:
            writer = csv.writer(f, lineterminator="\n")
            writer.writerow(header)
            writer.writerows(rows[name])
        print(f"{name}: {len(rows[name])} rows")


def load():
    with connect() as con:                       # one transaction: all tables change together, or none
        con.execute((HERE / "mapping.sql").read_text(encoding="utf-8"))
        con.execute("TRUNCATE ref.city_map, ref.cities, ref.regions, ref.industry_map, ref.industries")
        for name, header in FILES.items():
            with open(OUT / f"{name}.csv", encoding="utf-8", newline="") as f:
                reader = csv.reader(f)
                assert next(reader) == header, f"{name}.csv has other columns"
                with con.cursor().copy(f"COPY ref.{name} ({', '.join(header)}) FROM STDIN") as copy:
                    for row in reader:
                        # an empty raw value is a real value; an empty id or number is NULL
                        copy.write_row([v if v or h.startswith("raw_") else None for h, v in zip(header, row)])
            print(f"ref.{name}: {con.execute(f'SELECT count(*) FROM ref.{name}').fetchone()[0]} rows")
        # without fresh statistics PostgreSQL picks a very slow plan for a filter on city_id or industry_id
        con.execute("ANALYZE ref.industries, ref.industry_map, ref.regions, ref.cities, ref.city_map")


if __name__ == "__main__":
    commands = {"build": build, "load": load}
    if len(sys.argv) != 2 or sys.argv[1] not in commands:
        sys.exit(__doc__)
    commands[sys.argv[1]]()
