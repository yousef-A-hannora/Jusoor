-- Mapping tables: a raw industry or city value -> one standard value. core.companies is never changed.
-- Filled by `python -m shared.mapping.build_mapping load`.
CREATE SCHEMA IF NOT EXISTS ref;

CREATE TABLE IF NOT EXISTS ref.industries (
    industry_id TEXT PRIMARY KEY,
    name_en     TEXT NOT NULL,
    name_ar     TEXT NOT NULL,
    segment     TEXT NOT NULL CHECK (segment IN ('b2b', 'local', 'public', 'unknown'))
);
CREATE TABLE IF NOT EXISTS ref.industry_map (
    raw_industry TEXT PRIMARY KEY,
    industry_id  TEXT NOT NULL REFERENCES ref.industries,
    confidence   TEXT NOT NULL CHECK (confidence IN ('high', 'medium', 'none')),
    companies    INTEGER NOT NULL              -- companies with this value when the map was built
);
CREATE TABLE IF NOT EXISTS ref.regions (
    country TEXT NOT NULL, region_id TEXT NOT NULL, name_en TEXT NOT NULL, name_ar TEXT NOT NULL,
    PRIMARY KEY (country, region_id)
);
CREATE TABLE IF NOT EXISTS ref.cities (
    country TEXT NOT NULL, city_id TEXT NOT NULL, name_en TEXT NOT NULL, name_ar TEXT NOT NULL,
    region_id TEXT NOT NULL, lat REAL NOT NULL, lon REAL NOT NULL,
    PRIMARY KEY (country, city_id),
    FOREIGN KEY (country, region_id) REFERENCES ref.regions
);
CREATE TABLE IF NOT EXISTS ref.city_map (
    country         TEXT NOT NULL,
    raw_city        TEXT NOT NULL,
    city_id         TEXT,                      -- NULL when the value names only a region, or is not mapped
    region_id       TEXT,
    match           TEXT NOT NULL CHECK (match IN ('name', 'area', 'contains', 'region', 'none')),
    confidence      TEXT NOT NULL CHECK (confidence IN ('high', 'medium', 'review', 'none')),
    companies       INTEGER NOT NULL,
    nearest_city_id TEXT,                      -- only a hint for people, from the coordinates; the view does not use it
    nearest_km      REAL,
    PRIMARY KEY (country, raw_city),
    FOREIGN KEY (country, city_id) REFERENCES ref.cities
);

-- Every company with its standard industry and city next to the original values.
-- Dropped first, so that a column added to core.companies later does not break the next load.
DROP VIEW IF EXISTS ref.companies_standard;
CREATE VIEW ref.companies_standard AS
SELECT c.*,
       i.industry_id, i.name_en AS industry_std, i.name_ar AS industry_std_ar, i.segment AS industry_segment,
       t.city_id, t.name_en AS city_std, t.name_ar AS city_std_ar,
       r.region_id, r.name_en AS region_std, r.name_ar AS region_std_ar
FROM core.companies c
LEFT JOIN ref.industry_map im ON im.raw_industry = c.industry
LEFT JOIN ref.industries   i  ON i.industry_id = im.industry_id AND i.segment <> 'unknown'
LEFT JOIN ref.city_map     cm ON cm.country = c.country AND cm.raw_city = c.city AND cm.confidence IN ('high', 'medium')
LEFT JOIN ref.cities       t  ON t.country = cm.country AND t.city_id = cm.city_id
LEFT JOIN ref.regions      r  ON r.country = cm.country AND r.region_id = cm.region_id;
