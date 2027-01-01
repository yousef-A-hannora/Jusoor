"""Package whitelisted reports and the minimal inputs for an offline replay."""

import hashlib
from pathlib import Path
from shutil import copyfile
from zipfile import ZIP_DEFLATED, ZipFile

from benchmarks.reliability.run import ROOT, read, save


def outputs(folder):
    return sorted(
        path
        for path in folder.iterdir()
        if path.is_file()
        and path.suffix in {".json", ".jsonl", ".csv", ".md"}
        and path.name != "report_hashes.json"
    )


def main():
    source = Path(__file__).parent
    for path, name in (
        ("README.md", "EVALUATION_V2.md"),
        ("reports/comparison.md", "BENCHMARK_COMPARISON.md"),
        ("reports/root_causes.md", "ROOT_CAUSE_ANALYSIS.md"),
    ):
        copyfile(source / path, ROOT / name)
    primary = outputs(ROOT)
    confirmation = ROOT / "confirmation"
    if (confirmation / "improved_metrics.json").is_file():
        primary += outputs(confirmation)
        primary += sorted((confirmation / "cold/resumed").glob("*.json"))
    for name in (
        "company_comparison.csv",
        "field_level_comparison.csv",
        "candidate_decisions.jsonl",
    ):
        assert (ROOT / name).stat().st_size
    save(
        ROOT / "report_hashes.json",
        {
            p.relative_to(ROOT).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in primary
        },
    )
    with ZipFile(ROOT / "Jusoor_Evaluation_V2.zip", "w", ZIP_DEFLATED) as bundle:
        for path in primary + [ROOT / "report_hashes.json"]:
            bundle.write(path, path.relative_to(ROOT))
        for file in [
            "tests/evaluation/test_reliability_grading.py",
            "benchmarks/reliability/domain_reviews.json",
        ]:
            bundle.write(file, "code/" + file)
        for folder, pattern in [
            ("benchmarks/reliability", "*.py"),
            ("agents/enricher", "**/*.py"),
            ("shared/schemas", "enrichment_schemas.py"),
        ]:
            for path in sorted(Path(folder).glob(pattern)):
                bundle.write(path, "code/" + path.as_posix())
    # Separate from reports because the raw records contain source text and masked reference labels.
    with ZipFile(ROOT / "Jusoor_Replay_Data.zip", "w", ZIP_DEFLATED) as bundle:
        files = [ROOT / "frozen" / name for name in read(ROOT / "frozen/sha256.json")]
        files += [
            ROOT / "frozen/sha256.json",
            ROOT / "holdout.json",
            ROOT / "experiment_code.zip",
        ]
        files += [
            ROOT / arm / "results.json"
            for arm in ("cold", "warm", "guess", "dns_guess", "holdout_sanitized")
        ]
        if (confirmation / "cold/results.json").is_file():
            files.append(confirmation / "cold/results.json")
        for path in files:
            bundle.write(path, path.relative_to(ROOT))
    for name in ("Jusoor_Evaluation_V2.zip", "Jusoor_Replay_Data.zip"):
        with ZipFile(ROOT / name) as bundle:
            assert bundle.testzip() is None
            print(name, len(bundle.namelist()), (ROOT / name).stat().st_size)


if __name__ == "__main__":
    main()
