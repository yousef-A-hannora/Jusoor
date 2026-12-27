"""Which embedding model finds the right companies in our data?

    python -m agents.embedder.compare_models run bge-m3      embed the companies, save the top 10 of every query
    python -m agents.embedder.compare_models run keywords    the same with plain word matching, to compare with
    python -m agents.embedder.compare_models pool            list the results nobody judged yet, models hidden
    python -m agents.embedder.compare_models score           compare the models with the judgments

Every gold company is searched. Judgments are in benchmark/judgments.json: {query: {company_id: 0, 1 or 2}},
2 = this is such a company, 1 = related, 0 = wrong."""

import json
import math
import sys
import time
from pathlib import Path

import numpy as np

from agents.embedder import model
from shared.db.setup import connect

FOLDER = Path(__file__).parent / "benchmark"
TOP = 10
# buyer types as the profiler writes them, short and long, in English and Arabic
QUERIES = [
    "hotels and resorts",
    "food factories that need packaging",
    "building contractors",
    "hospitals and medical centers",
    "furniture manufacturers that buy wood",
    "companies that bottle water, juice or beverages",
    "freight forwarding and warehousing",
    "electrical panels and cable suppliers",
    "software companies building ERP or accounting systems",
    "farms and agricultural supplies",
    "شركات تنظيف",
    "مصانع بلاستيك وتغليف",
    "مقاولات تكييف وتبريد",
    "مطابع وشركات طباعة",
    "مستحضرات تجميل ومنظفات",
    "شركات أمن وكاميرات مراقبة",
    "مصانع ملابس ومنسوجات",
    "قطع غيار سيارات",
    "شركات توريد أغذية ومطاعم",
    "معدات ثقيلة ورافعات للمواقع",
]


def gold():
    with connect() as conn:
        return conn.execute("SELECT * FROM core.companies WHERE data_level = 'gold' ORDER BY company_id").fetchall()


def unit(vectors):
    vectors = np.array(vectors)
    return vectors / np.linalg.norm(vectors, axis=1, keepdims=True)


def run(name):
    companies = gold()
    if name == "keywords":
        return save(name, {}, companies, by_words(companies))
    start = time.time()
    vectors = unit(model.embed_companies([model.company_text(c) for c in companies], name))
    seconds = time.time() - start
    times = []
    for text in QUERIES:
        start = time.time()
        model.embed_queries([text], name)
        times.append(time.time() - start)
    facts = {"companies_per_second": round(len(companies) / seconds), "ms_per_query": round(1000 * float(np.median(times))),
             "dimensions": vectors.shape[1]}
    save(name, facts, companies, (unit(model.embed_queries(QUERIES, name)) @ vectors.T).tolist())


def by_words(companies):
    """Score = how many words of the query the company's text contains."""
    texts = [model.company_text(c).lower() for c in companies]
    return [[sum(word in text for word in query.lower().split() if len(word) > 3) for text in texts] for query in QUERIES]


def save(name, facts, companies, all_scores):
    result = {**facts, "top": {}, "scores": {}}
    for text, scores in zip(QUERIES, all_scores):
        best = sorted(range(len(companies)), key=lambda i: -scores[i])[:TOP]
        result["top"][text] = [companies[i]["company_id"] for i in best]
        result["scores"][text] = [round(scores[i], 3) for i in best]
    FOLDER.mkdir(exist_ok=True)
    (FOLDER / f"{name}.json").write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
    print(name, {k: v for k, v in result.items() if k not in ("top", "scores")})


def results():
    return {p.stem: json.loads(p.read_text(encoding="utf-8")) for p in sorted(FOLDER.glob("*.json")) if p.stem != "judgments"}


def judgments():
    path = FOLDER / "judgments.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def pool():
    companies = {c["company_id"]: c for c in gold()}
    judged = judgments()
    for text in QUERIES:
        print("\n##", text)
        ids = {i for r in results().values() for i in r["top"][text]}
        for i in sorted(ids):
            if str(i) not in judged.get(text, {}):
                c = companies[i]
                print(i, "|", c["company_name"][:45], "|", c["industry"][-38:], "|", c["description"][:130].replace("\n", " "))


def score():
    judged = judgments()
    print(f"{'model':16}{'P@10':>7}{'P@10 en':>9}{'P@10 ar':>9}{'nDCG@10':>9}{'comp/s':>8}{'ms/query':>10}")
    for name, r in results().items():
        right, ndcg = {}, []
        for text in QUERIES:
            grades = [judged[text][str(i)] for i in r["top"][text]]
            best = sorted(judged[text].values(), reverse=True)[:TOP]
            right[text] = sum(g == 2 for g in grades) / TOP
            ndcg.append(dcg(grades) / dcg(best) if any(best) else 0)
        en, ar = [right[q] for q in QUERIES if q.isascii()], [right[q] for q in QUERIES if not q.isascii()]
        print(f"{name:16}{mean(right.values()):7.2f}{mean(en):9.2f}{mean(ar):9.2f}{mean(ndcg):9.2f}"
              f"{r.get('companies_per_second', 0):8}{r.get('ms_per_query', 0):10}")


def dcg(grades):
    return sum((2 ** g - 1) / math.log2(i + 2) for i, g in enumerate(grades))


def mean(values):
    values = list(values)
    return sum(values) / len(values)


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    {"run": run, "pool": pool, "score": score}[sys.argv[1]](*sys.argv[2:])
