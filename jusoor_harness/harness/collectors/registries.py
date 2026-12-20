"""
Open company registries (free, no key):

  gleif_lei        GLEIF Legal Entity Identifier records (CC0). Official legal
                   name, legal form, status, registration number at the local
                   register ("registered_as" = commercial registration number in
                   SA/AE/EG/KW), legal and headquarters address.
                   API: https://api.gleif.org/api/v1/lei-records
  wikidata_companies  Companies in Wikidata (CC0): English/Arabic name, industry,
                   official website, founding date, employees, headquarters.
                   SPARQL through the QLever mirror (fast, allows the full
                   "instance of / subclass of business" query); the official
                   query.wikidata.org is the fallback.
"""

import time

from harness import config
from harness import storage
from harness.collectors import http_api

COUNTRIES = ["EG", "SA", "AE", "KW"]
WIKIDATA_COUNTRY = {"EG": "Q79", "SA": "Q851", "AE": "Q878", "KW": "Q817"}
GLEIF_URL = "https://api.gleif.org/api/v1/lei-records"
SPARQL_ENDPOINTS = ["https://qlever.dev/api/wikidata", "https://query.wikidata.org/sparql"]


def address_text(address):
    if not address:
        return ""
    parts = []
    for line in address.get("addressLines") or []:
        parts.append(line)
    for key in ["city", "region", "postalCode"]:
        if address.get(key):
            parts.append(address[key])
    return ", ".join(parts)


def run_gleif(countries=None, page_size=200):
    if countries is None:
        countries = COUNTRIES
    source = "gleif_lei"
    summary = {"source": source, "countries": {}, "rows": 0, "errors": []}
    for code in countries:
        page = 1
        saved = 0
        while True:
            params = {"filter[entity.legalAddress.country]": code, "page[size]": page_size, "page[number]": page}
            status, data = http_api.request_json(GLEIF_URL, params=params)
            if status != 200:
                summary["errors"].append(code + " page " + str(page) + ": " + str(status))
                break
            records = []
            for item in data.get("data", []):
                attributes = item["attributes"]
                entity = attributes["entity"]
                registration = attributes.get("registration", {})
                legal = entity.get("legalAddress") or {}
                hq = entity.get("headquartersAddress") or {}
                other_names = []
                for name in entity.get("otherNames") or []:
                    other_names.append(name.get("name"))
                records.append({
                    "lei": attributes["lei"],
                    "legal_name": (entity.get("legalName") or {}).get("name"),
                    "other_names": other_names,
                    "country": code,
                    "jurisdiction": entity.get("jurisdiction"),
                    "legal_form_id": (entity.get("legalForm") or {}).get("id"),
                    "legal_form_other": (entity.get("legalForm") or {}).get("other"),
                    "category": entity.get("category"),
                    "entity_status": entity.get("status"),
                    "creation_date": entity.get("creationDate"),
                    "registered_at": (entity.get("registeredAt") or {}).get("id"),
                    "registered_as": entity.get("registeredAs"),
                    "legal_city": legal.get("city"),
                    "legal_address": address_text(legal),
                    "hq_city": hq.get("city"),
                    "hq_country": hq.get("country"),
                    "hq_address": address_text(hq),
                    "registration_status": registration.get("status"),
                    "last_update": registration.get("lastUpdateDate"),
                    "next_renewal": registration.get("nextRenewalDate"),
                })
            saved = saved + storage.save_records(source, records, GLEIF_URL + "?country=" + code + "&page=" + str(page), "", "gleif_api")
            last_page = data.get("meta", {}).get("pagination", {}).get("lastPage", page)
            if page >= last_page or len(records) == 0:
                break
            page = page + 1
            time.sleep(1)
        summary["countries"][code] = saved
        summary["rows"] = summary["rows"] + saved
    summary["collected_at"] = storage.now_utc()
    return summary


def wikidata_query(qid):
    return """
PREFIX wd: <http://www.wikidata.org/entity/>
PREFIX wdt: <http://www.wikidata.org/prop/direct/>
PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>
PREFIX schema: <http://schema.org/>
SELECT ?item (SAMPLE(?en) AS ?name_en) (SAMPLE(?ar) AS ?name_ar)
       (GROUP_CONCAT(DISTINCT ?industryLabel; separator="|") AS ?industries)
       (GROUP_CONCAT(DISTINCT ?typeLabel; separator="|") AS ?types)
       (SAMPLE(?website) AS ?official_website) (SAMPLE(?inception) AS ?founded)
       (MAX(?employees) AS ?employees_max) (SAMPLE(?hqLabel) AS ?headquarters)
       (SAMPLE(?isin) AS ?isin_code)
WHERE {
  ?item wdt:P17 wd:""" + qid + """ .
  ?item wdt:P31/wdt:P279* wd:Q4830453 .
  OPTIONAL { ?item rdfs:label ?en . FILTER(LANG(?en) = "en") }
  OPTIONAL { ?item rdfs:label ?ar . FILTER(LANG(?ar) = "ar") }
  OPTIONAL { ?item wdt:P452 ?industry . ?industry rdfs:label ?industryLabel . FILTER(LANG(?industryLabel) = "en") }
  OPTIONAL { ?item wdt:P31 ?type . ?type rdfs:label ?typeLabel . FILTER(LANG(?typeLabel) = "en") }
  OPTIONAL { ?item wdt:P856 ?website }
  OPTIONAL { ?item wdt:P571 ?inception }
  OPTIONAL { ?item wdt:P1128 ?employees }
  OPTIONAL { ?item wdt:P946 ?isin }
  OPTIONAL { ?item wdt:P159 ?hq . ?hq rdfs:label ?hqLabel . FILTER(LANG(?hqLabel) = "en") }
}
GROUP BY ?item
"""


def value_of(binding, name):
    if name not in binding:
        return None
    return binding[name]["value"]


def run_wikidata(countries=None):
    if countries is None:
        countries = COUNTRIES
    source = "wikidata_companies"
    summary = {"source": source, "countries": {}, "rows": 0, "errors": []}
    for code in countries:
        query = wikidata_query(WIKIDATA_COUNTRY[code])
        status = 0
        data = {}
        used = ""
        for endpoint in SPARQL_ENDPOINTS:
            status, data = http_api.request_json(endpoint, params={"query": query},
                                                 headers={"Accept": "application/sparql-results+json"}, timeout=180, retries=2)
            if status == 200:
                used = endpoint
                break
        if status != 200:
            summary["errors"].append(code + ": " + str(status))
            continue
        records = []
        for binding in data["results"]["bindings"]:
            item = value_of(binding, "item")
            employees = value_of(binding, "employees_max")
            records.append({
                "wikidata_id": item.rsplit("/", 1)[-1],
                "country": code,
                "name_en": value_of(binding, "name_en"),
                "name_ar": value_of(binding, "name_ar"),
                "industries": split_list(value_of(binding, "industries")),
                "types": split_list(value_of(binding, "types")),
                "official_website": value_of(binding, "official_website"),
                "founded": (value_of(binding, "founded") or "")[:10] or None,
                "employees": float(employees) if employees else None,
                "headquarters": value_of(binding, "headquarters"),
                "isin": value_of(binding, "isin_code"),
            })
        saved = storage.save_records(source, records, used + " (country " + code + ")", "", "wikidata_sparql")
        summary["countries"][code] = saved
        summary["rows"] = summary["rows"] + saved
        time.sleep(3)
    summary["collected_at"] = storage.now_utc()
    return summary


def split_list(text):
    result = []
    for part in (text or "").split("|"):
        if part != "":
            result.append(part)
    return result
