"""Checks of shared/mapping (no database, no internet). Run: python -m tests.test_mapping"""
import csv

from shared.mapping.build_mapping import OUT, CityMapper, IndustryMapper, build_rows

INDUSTRY = {
    "cafe": "restaurants_cafes", "coffee_shop": "restaurants_cafes", "amenity=cafe": "restaurants_cafes",
    "Dining and Drinking > Cafe, Coffee, and Tea House > Café": "restaurants_cafes",
    "Construction & Contracting": "construction", "contractor": "construction", "Plumber": "construction",
    "retirement_home": "healthcare", "plastic_and_reconstructive_surgery": "healthcare",
    "hair_replacement": "healthcare", "broadcasting_media_production": "media", "sport": "fitness_sports",
    "medical_supply_store": "medical_supplies", "Business and Professional Services > Office > Law Office": "legal",
    "muslim_place_of_worship": "public_places", "WPHeader": "unknown", "": "unknown", "zzz qqq": "unknown",
}
CITY = [
    ("EG", "القاهرة", "cairo"), ("EG", "Cairo", "cairo"), ("EG", "مدينة نصر", "cairo"), ("EG", "مركز المنصورة", "mansoura"),
    ("EG", "المحلة الكبرى قسم 2", "mahalla"), ("EG", "6 October City", "october"), ("EG", "الدقهلية", None),
    ("SA", "الرياض", "riyadh"), ("SA", "Ar Riyadh", "riyadh"), ("SA", "Buraydah ", "buraydah"), ("SA", "جده", "jeddah"),
    ("SA", "رياض الخبراء", "riyadh_al_khabra"), ("SA", "ظهران الجنوب", "dhahran_al_janub"),
    ("AE", "abu-dhabi", "abu_dhabi"), ("AE", "أبو ظبي", "abu_dhabi"), ("AE", "Дубай", "dubai"), ("AE", "Dubai, UAE", "dubai"),
    ("KW", "حولى", "hawalli"), ("KW", "Al Kuwayt", "kuwait_city"), ("KW", "Nowhere", None), ("BH", "Manama", None),
]


def main():
    done = 0

    def ok(condition, what):
        nonlocal done
        assert condition, what
        done += 1

    im, cm = IndustryMapper(), CityMapper()
    for value, want in INDUSTRY.items():
        ok(im.map(value)[0] == want, f"{value!r}: {im.map(value)} is not {want}")
    ids = {i[0] for i in im.industries}
    ok({r[0] for r in im.rules} <= ids and len(ids) == len(im.industries), "rule or id problem")
    for industry_id, name, *_ in im.industries:
        ok(im.map(name)[0] == industry_id, f"the standard name {name!r} must map to itself")
    for country, value, want in CITY:
        ok(cm.map(country, value)[0] == want, f"{country} {value!r}: {cm.map(country, value)} is not {want}")
    ok(cm.map("EG", "الدقهلية")[1:3] == ("dakahlia", "region"), "a governorate name gives the region only")
    ok(cm.map("EG", "مركز بدر", (30.6, 30.7), 117)[3] == "review", "companies far from the city need a person")
    ok(cm.map("EG", "Cairo", (25.0, 32.0), 2)[3] == "high", "a plain name on a few companies is trusted")
    ok(cm.map("SA", "المدينة الصناعية بالاحساء")[0] != "madinah", "'the city' in a longer value is not Madinah")
    ok(cm.map("AE", "Dubai - Sharjah")[0] is None, "two cities in one value: no guess")

    rows = build_rows([("cafe", 3)], [("EG", "Cairo", 5, 30.0, 31.2), ("EG", "xx", 1, None, None)])
    ok(rows["industry_map"] == [("cafe", "restaurants_cafes", "high", 3)], "industry row")
    ok(rows["city_map"][0] == ("EG", "Cairo", "cairo", "cairo", "name", "high", 5, None, None), "city row")
    ok(rows["city_map"][1][2:6] == (None, None, "none", "none"), "unknown city stays empty")

    # the CSV files in git are what the rules give today
    with open(OUT / "industry_map.csv", encoding="utf-8", newline="") as f:
        stale = [r["raw_industry"] for r in csv.DictReader(f) if im.map(r["raw_industry"])[0] != r["industry_id"]]
    ok(not stale, f"run build_mapping build: {stale[:5]}")
    print(f"test_mapping: {done} ok")


if __name__ == "__main__":
    main()
