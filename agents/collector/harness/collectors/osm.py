"""
OpenStreetMap businesses through the Overpass API (free, ODbL licence).

Instead of downloading whole country files (hundreds of MB of roads and
buildings), we ask Overpass only for named business places per country:
shops, offices, crafts, industry, companies, factories, clinics, banks...

Overpass is a shared free service: one query at a time, and we pause
between countries. count_all() asks only for the counts (for the stats).

Licence (ODbL): if the data is published, it must stay under ODbL and
credit "© OpenStreetMap contributors".

Output: data/raw/osm_businesses/<YYYY-MM-DD>.jsonl
"""

import time

from harness import storage
from harness.collectors import http_api

SOURCE = "osm_businesses"
OVERPASS_URL = "https://overpass-api.de/api/interpreter"
# Public mirrors, tried in order when the main server is busy (502/504)
OVERPASS_MIRRORS = [
    OVERPASS_URL,
    "https://overpass.private.coffee/api/interpreter",
    "https://maps.mail.ru/osm/tools/overpass/api/interpreter",
]
COUNTRIES = ["EG", "SA", "AE", "KW"]

AMENITY = "restaurant|cafe|fast_food|pharmacy|clinic|hospital|dentist|doctors|bank|fuel|car_rental|marketplace"
BUILDING = "industrial|warehouse|commercial|office|retail"
# part "places": hotels, industrial sites, schools and sport centres, which the first query does not ask for
TOURISM = "hotel|hostel|motel|guest_house|apartment|resort"
AMENITY_PLACES = ("school|college|university|kindergarten|driving_school|language_school|training|veterinary|car_wash|"
                  "money_transfer|bureau_de_change|events_venue|conference_centre|cinema|ice_cream|food_court")
LEISURE = "fitness_centre|sports_centre|resort|water_park|marina"


def query_body(code, output):
    return (
        '[out:json][timeout:900];\n'
        'area["ISO3166-1"="' + code + '"][admin_level=2]->.a;\n'
        '(\n'
        '  nwr["name"]["shop"](area.a);\n'
        '  nwr["name"]["office"](area.a);\n'
        '  nwr["name"]["craft"](area.a);\n'
        '  nwr["name"]["industrial"](area.a);\n'
        '  nwr["name"]["company"](area.a);\n'
        '  nwr["name"]["healthcare"](area.a);\n'
        '  nwr["name"]["man_made"="works"](area.a);\n'
        '  nwr["name"]["amenity"~"^(' + AMENITY + ')$"](area.a);\n'
        '  nwr["name"]["building"~"^(' + BUILDING + ')$"](area.a);\n'
        ');\n' + output
    )


def places_body(code, output):
    return (
        '[out:json][timeout:900];\n'
        'area["ISO3166-1"="' + code + '"][admin_level=2]->.a;\n'
        '(\n'
        '  nwr["name"]["tourism"~"^(' + TOURISM + ')$"](area.a);\n'
        '  nwr["name"]["landuse"="industrial"](area.a);\n'
        '  nwr["name"]["amenity"~"^(' + AMENITY_PLACES + ')$"](area.a);\n'
        '  nwr["name"]["leisure"~"^(' + LEISURE + ')$"](area.a);\n'
        ');\n' + output
    )


def ask(body):
    status = 0
    data = {}
    for url in OVERPASS_MIRRORS:
        status, data = http_api.request_json(url, method="POST", form={"data": body}, timeout=1000, retries=2)
        if status == 200:
            data["_overpass_url"] = url
            return status, data
    return status, data


def kind_of(tags):
    for key in ["shop", "office", "craft", "industrial", "company", "healthcare", "amenity", "man_made", "building",
                "tourism", "leisure", "landuse"]:
        if key in tags:
            return key + "=" + tags[key]
    return ""


def count_all():
    counts = {}
    for code in COUNTRIES:
        status, data = ask(query_body(code, "out count;"))
        total = None
        if status == 200:
            for element in data.get("elements", []):
                if element.get("type") == "count":
                    total = int(element["tags"]["total"])
        counts[code] = total
        time.sleep(10)
    return {"counts": counts}


def run(countries=None, part="businesses"):
    """part: "businesses" (the first query) or "places" (hotels, industrial sites, schools, sport centres)."""
    body = {"businesses": query_body, "places": places_body}[part]
    if countries is None:
        countries = COUNTRIES
    summary = {"source": SOURCE, "countries": {}, "rows": 0, "errors": []}
    for code in countries:
        status, data = ask(body(code, "out center tags;"))
        if status != 200:
            summary["errors"].append(code + ": status " + str(status) + " " + str(data.get("error", ""))[:200])
            continue
        records = []
        for element in data.get("elements", []):
            tags = element.get("tags", {})
            lon = element.get("lon")
            lat = element.get("lat")
            if lon is None and "center" in element:
                lon = element["center"]["lon"]
                lat = element["center"]["lat"]
            records.append({
                "osm_type": element["type"],
                "osm_id": element["id"],
                "country": code,
                "name": tags.get("name"),
                "name_ar": tags.get("name:ar"),
                "name_en": tags.get("name:en"),
                "kind": kind_of(tags),
                "phone": tags.get("phone") or tags.get("contact:phone"),
                "website": tags.get("website") or tags.get("contact:website"),
                "email": tags.get("email") or tags.get("contact:email"),
                "city": tags.get("addr:city"),
                "lon": lon,
                "lat": lat,
                "tags": tags,
            })
        saved = storage.save_records(SOURCE, records, data.get("_overpass_url", OVERPASS_URL) + " (country " + code + ")", "", "overpass_api")
        summary["countries"][code] = saved
        summary["rows"] = summary["rows"] + saved
        time.sleep(15)
    summary["collected_at"] = storage.now_utc()
    return summary
