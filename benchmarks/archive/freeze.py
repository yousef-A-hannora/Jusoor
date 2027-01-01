"""Preserve Gold inputs separately from sanitized jobs before any new benchmark."""

import hashlib
import json
import subprocess
import zipfile
from pathlib import Path

from agents.enricher.evaluation.scoring import MASK_PRESETS, mask_record

ROOT = Path("data/enricher/baseline-fa36eeb")


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def inputs(record):
    original, _ = mask_record(record, "bronze-hard")
    original.company_key = ""
    safe = original.model_copy(deep=True)
    safe.known = {k: v for k, v in original.known.items() if k in ("country", "company_name", "city")}
    safe.missing_fields = MASK_PRESETS["bronze-hard"].copy()
    return original.model_dump(), safe.model_dump()


def main():
    ROOT.mkdir(exist_ok=True, parents=True)
    archive = ROOT / "source.zip"
    if not archive.exists():
        subprocess.run(["git", "archive", "-o", str(archive), "fa36eeb"], check=True)
    with zipfile.ZipFile(archive) as z:
        for name in z.namelist():
            if name.startswith(("agents/enricher/", "shared/", "agents/__init__")) and name.endswith(".py"):
                z.extract(name, ROOT / "source")
    path = Path("data/enricher/gold_benchmark_100")
    manifest = json.loads((path / "manifest.json").read_text("utf8"))
    records = manifest["records"]
    snapshot = path.parent / "gold_100.json"
    assert records == json.loads(snapshot.read_text("utf8")) and len(records) == 100
    ids = [r["company_id"] for r in records]
    assert len(set(ids)) == 100 and manifest["mode"] == "bronze-hard"
    for filename, data in [
        (
            "dataset_hashes",
            {
                "ids": ids,
                "revision": "fa36eeb0dca98c746addcd6e7e685cf42883227b",
                "working_tree": "clean",
                "model": manifest["model"],
                "mode": manifest["mode"],
                "files": {
                    str(f): (hashlib.sha256((ROOT/"source"/f).read_text("utf8").encode()).hexdigest()
                             if f.suffix==".py" else digest(f))
                    for f in (
                        snapshot,
                        path / "manifest.json",
                        path / "query_cache.sqlite",
                        archive,
                        Path("agents/enricher/evaluation/scoring.py"),
                    )
                },
            },
        ),
        ("original_inputs", [inputs(r)[0] for r in records]),
        ("inputs", [inputs(r)[1] for r in records]),
    ]:
        dest = ROOT / (filename + ".json")
        if dest.exists():
            assert json.loads(dest.read_text("utf8")) == data
        else:
            dest.write_text(json.dumps(data, ensure_ascii=False, indent=2), "utf8")


if __name__ == "__main__":
    main()
