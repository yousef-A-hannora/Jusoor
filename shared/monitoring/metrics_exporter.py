import os
import time
from prometheus_client import REGISTRY, start_http_server
from prometheus_client.core import GaugeMetricFamily
from shared.db.setup import connect

UTC_TODAY = "(now() AT TIME ZONE 'utc')::date"
QUERIES = [   # metric name, label columns, SQL returning the labels and n
    ("jusoor_queue_jobs", ["kind", "state"],
     "SELECT kind, state, count(*) AS n FROM work.jobs GROUP BY 1, 2"),
    ("jusoor_queue_oldest_wait_seconds", ["kind"],
         ("SELECT kind, extract(epoch FROM now() - min(run_after))::float AS n FROM work.jobs "
            "WHERE state = 'queued' AND run_after <= now() GROUP BY 1")),
    ("jusoor_tickets", ["status"], "SELECT status, count(*) AS n FROM app.tickets GROUP BY 1"),
    ("jusoor_leads", [], "SELECT count(*) AS n FROM app.ticket_leads"),
    ("jusoor_llm_spend_usd_today", ["agent"],
     f"SELECT agent, sum(usd)::float AS n FROM work.llm_spend WHERE day = {UTC_TODAY} GROUP BY 1"),
]

class JusoorCollector:
    def collect(self):
        up = GaugeMetricFamily("jusoor_database_up", "1 when the database answers")
        try:
            with connect() as conn:
                results = [(name, labels, conn.execute(sql).fetchall()) for name, labels, sql in QUERIES]
        except Exception:
            up.add_metric([], 0)
            yield up
            return
        up.add_metric([], 1)
        yield up
        for name, labels, rows in results:
            family = GaugeMetricFamily(name, name, labels=labels)
            for row in rows:
                family.add_metric([row[label] for label in labels], row["n"])
            yield family

if __name__ == "__main__":
    REGISTRY.register(JusoorCollector())
    start_http_server(int(os.environ.get("METRICS_PORT", "9464")))
    while True:
        time.sleep(3600)