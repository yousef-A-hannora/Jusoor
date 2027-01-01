# Industry and city mapping

One standard value for every raw `industry` and `city` in `core.companies`. The original values are never changed.

| File | What it is |
|---|---|
| `industries.yaml` | 53 standard industries (English, Arabic, segment) and the rules. **Edit by hand.** |
| `cities.yaml` | 211 standard cities with region, position and other spellings. **Edit by hand.** |
| `tables/*.csv` | The result, made by `build`. Do not edit: the next `build` replaces it. |
| `mapping.sql` | The `ref.*` tables and the view `ref.companies_standard`. |

```
python -m shared.mapping.build_mapping build     # reads the database, writes tables/*.csv
python -m tests.test_mapping                     # no database needed
python -m shared.mapping.build_mapping load      # fills ref.* in one transaction
```
`JUSOOR_PG_DSN` must be set.

## Use it
```sql
SELECT company_name, industry_std, city_std, region_std
FROM ref.companies_standard
WHERE country = 'EG' AND industry_id = 'construction' AND city_id = 'cairo';
```
The view has every company and every original column, plus `industry_id/_std/_std_ar`, `industry_segment`,
`city_id/_std/_std_ar` and `region_id/_std/_std_ar`. They are NULL when the value is missing or not mapped.

- `industry_segment`: `b2b`, `local` (shops, restaurants, clinics: can still be buyers) or `public` (not companies).
- `confidence`: `high`, `medium` (a wider group, or a city name inside a longer text), `review` (the companies are more
  than 60 km from that city; the view ignores it), `none`.
- Districts count as their city: Nasr City is Cairo, Deira is Dubai. The district name stays in `city`.
- `nearest_city_id` in `ref.city_map` is only a hint for people. The view does not use it.
- "Kuwait" as a city is read as Kuwait City.

The collector adds new raw values all the time. They have no standard value until the next `build` and `load`.
To map more, look at the biggest open values, add them to the YAML file, then build, test and load:
```sql
SELECT country, raw_city, companies, nearest_city_id, nearest_km FROM ref.city_map
WHERE confidence IN ('none', 'review') ORDER BY companies DESC LIMIT 50;
```
