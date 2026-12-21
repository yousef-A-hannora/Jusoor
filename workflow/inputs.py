"""Client inputs of the workflow: a website, a text brief or a CSV of clients."""

import csv
import re
from pathlib import Path

from shared.schemas.input_schemas import CompanyInput


def client_input(**fields):
    """(CompanyInput, None), or (None, reason) when the input is too thin to profile (one bad client must not stop
    the others)."""
    try:
        return CompanyInput(**fields), None
    except ValueError as error:
        errors = getattr(error, "errors", None)
        message = errors()[0]["msg"] if callable(errors) and errors() else str(error)
        return None, message.removeprefix("Value error, ")[:200]


def inputs_from_args(args):
    """(label, CompanyInput or None, reason when None) for each client. Fully empty CSV rows are skipped."""
    if args.website:
        yield (args.website, *client_input(website_url=args.website))
    if args.text:
        brief = Path(args.text).read_text(encoding="utf-8")
        yield (Path(args.text).stem, *client_input(company_description=brief))
    if args.csv:
        with open(args.csv, encoding="utf-8-sig", newline="") as handle:
            for number, row in enumerate(csv.DictReader(handle), start=2):
                row = {k.strip().lower(): (v or "").strip() for k, v in row.items() if k}
                if not any(row.values()):
                    continue
                name = row.get("company_name") or row.get("name") or ""
                description = "\n".join(x for x in [
                    "Company name: " + name if name else "",
                    "Country: " + row["country"] if row.get("country") else "",
                    row.get("description", "")] if x)
                products = [p.strip() for p in re.split(r"[;,|]", row.get("products_services", "")) if p.strip()]
                yield ((name or row.get("website") or "CSV line " + str(number)),
                       *client_input(website_url=row.get("website") or None, company_description=description or None,
                                     business_domain=row.get("business_domain") or None,
                                     products_services=products))
