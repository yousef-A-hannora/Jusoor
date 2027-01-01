"""Numbers an admin changes on the dashboard (/admin.html). They are read for every use, so a change counts at once.

free_leads: leads a client on the free plan gets, once. lead_batch: companies of one search, and of every "more"."""

RULES = {"free_leads": (200, 0, 100_000), "lead_batch": (20, 1, 100)}          # name: (default, lowest, highest)


def get(conn, name):
    row = conn.execute("SELECT value FROM app.settings WHERE name = %s", (name,)).fetchone()
    return row["value"] if row else RULES[name][0]


def all_of(conn):
    return {name: get(conn, name) for name in RULES}


def save(conn, values, user_id=None):
    with conn.transaction():
        for name, value in values.items():
            _, lowest, highest = RULES[name]
            if not lowest <= value <= highest:
                raise ValueError(f"{name} must be from {lowest} to {highest}")
            conn.execute("""INSERT INTO app.settings (name, value, updated_by) VALUES (%s, %s, %s)
                            ON CONFLICT (name) DO UPDATE SET value = EXCLUDED.value, updated_by = EXCLUDED.updated_by, updated_at = now()""",
                         (name, value, user_id))
    return all_of(conn)
