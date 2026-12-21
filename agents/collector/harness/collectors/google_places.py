"""
Google Maps through the official Google Places API (New), Text Search.

Needs GOOGLE_MAPS_API_KEY (Google Cloud project with "Places API (New)"
enabled and billing on; Google gives a monthly free usage credit).
We do NOT scrape google.com/maps pages: that breaks Google's terms and
their bot protection, and the API gives the same business fields cleanly.

Each query (e.g. "logistics company in Riyadh") returns up to 20 places per
page, 3 pages max (60 places). Fields requested (FieldMask) decide the price:
we ask for id, name, address, types, website, phone, location, rating,
rating count and business status.

Terms to respect (Google Maps Platform): only the place_id may be stored
without time limit; other Places content may be cached for a limited time
(lat/lng up to 30 days). So every record gets "_cache_until" and the
warehouse keeps place_id as the lasting key; refresh with the API.
"""

import time
from datetime import datetime, timedelta, timezone

from harness import config
from harness import storage
from harness.collectors import http_api

SOURCE = "google_places"
URL = "https://places.googleapis.com/v1/places:searchText"
FIELD_MASK = ",".join([
    "places.id", "places.displayName", "places.formattedAddress", "places.primaryType", "places.types",
    "places.websiteUri", "places.nationalPhoneNumber", "places.location", "places.rating",
    "places.userRatingCount", "places.businessStatus", "nextPageToken",
])

BUSINESS_TYPES = ["logistics company", "food distributor", "manufacturing factory", "software company",
                  "wholesale supplier", "construction company", "medical supplies company", "marketing agency"]
CITIES = {"EG": ["Cairo", "Alexandria"], "SA": ["Riyadh", "Jeddah", "Dammam"],
          "AE": ["Dubai", "Abu Dhabi", "Sharjah"], "KW": ["Kuwait City"]}


def run(max_pages=3, types=None):
    if config.GOOGLE_MAPS_API_KEY == "":
        return {"source": SOURCE, "skipped": True, "why": "needs GOOGLE_MAPS_API_KEY", "rows": 0}
    if types is None:
        types = BUSINESS_TYPES
    headers = {"X-Goog-Api-Key": config.GOOGLE_MAPS_API_KEY, "X-Goog-FieldMask": FIELD_MASK}
    cache_until = (datetime.now(timezone.utc) + timedelta(days=30)).strftime("%Y-%m-%d")
    summary = {"source": SOURCE, "queries": 0, "rows": 0, "errors": []}
    seen = set()

    for code in CITIES:
        for city in CITIES[code]:
            for business_type in types:
                query = business_type + " in " + city
                token = None
                page = 0
                while page < max_pages:
                    body = {"textQuery": query, "pageSize": 20}
                    if token:
                        body["pageToken"] = token
                    status, data = http_api.request_json(URL, method="POST", body=body, headers=headers)
                    summary["queries"] = summary["queries"] + 1
                    if status != 200:
                        summary["errors"].append(query + ": " + str(status) + " " + str(data.get("error", ""))[:150])
                        if status in (401, 403):
                            return summary
                        break
                    records = []
                    for place in data.get("places", []):
                        if place["id"] in seen:
                            continue
                        seen.add(place["id"])
                        location = place.get("location") or {}
                        records.append({
                            "place_id": place["id"],
                            "name": (place.get("displayName") or {}).get("text"),
                            "address": place.get("formattedAddress"),
                            "primary_type": place.get("primaryType"),
                            "types": place.get("types"),
                            "website": place.get("websiteUri"),
                            "phone": place.get("nationalPhoneNumber"),
                            "lat": location.get("latitude"),
                            "lon": location.get("longitude"),
                            "rating": place.get("rating"),
                            "rating_count": place.get("userRatingCount"),
                            "business_status": place.get("businessStatus"),
                            "country": code,
                            "city_searched": city,
                            "query": query,
                            "_cache_until": cache_until,
                        })
                    summary["rows"] = summary["rows"] + storage.save_records(SOURCE, records, URL + " q=" + query, "", "google_places_api")
                    token = data.get("nextPageToken")
                    page = page + 1
                    if not token:
                        break
                    time.sleep(2)
    summary["collected_at"] = storage.now_utc()
    return summary
