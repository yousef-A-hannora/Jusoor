"""Every setting the code reads is in .env.example (or on the short list below), and nothing there is out of date.

    python -m tests.test_env_example"""

import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
READS = [r"os\.environ(?:\.get|\.pop|\.setdefault)?[\(\[]\s*[\"']([A-Z][A-Z0-9_]+)", r"os\.getenv\(\s*[\"']([A-Z][A-Z0-9_]+)",
         r"\bsetting\(\s*[\"']([A-Z][A-Z0-9_]+)", r"\$\{([A-Z][A-Z0-9_]+)"]
# Not for .env.example, with the reason
LEFT_OUT = {
    "deploy/.env.example has them": "POSTGRES_PASSWORD PG_PORT PG_VOLUME API_PORT DATA_LLM_BASE_URL "
                                    "DATA_LLM_API_KEY DATA_LLM_MODEL LLM_DAILY_USD LLM_CLIENT_USD LLM_TOTAL_USD LLM_LAST_DAY ORACLE_REGION ORACLE_MODEL_REGIONS",
    "set by code, scripts or images": "PYTHONPATH PYTHONIOENCODING PYTHONUNBUFFERED PGDATA ENV_ARGS SCRAPLING_MCP_COMMAND "
                                      "SCRAPLING_MCP_ARGS JUSOOR_OPERATOR_PID_FILE JUSOOR_CALL_LOG JUSOOR_DEVIN_MODEL OUTPUT_DIR "
                                      "JUSOOR_MANAGED_WORKER",
    "deploy/server scripts: have defaults, or come from SSH": "BACKUP_REMOTE KEEP_DAYS KEEP_LOCAL LOCAL_DIR PROJECT_DIR SSH_ORIGINAL_COMMAND",
    "folders and names nobody needs to move": "JUSOOR_DATA_DIR JUSOOR_HARNESS_DIR APP_NAME APP_VERSION",
    "fine tuning, see the code": "JUSOOR_TICK JUSOOR_AUTO_WORKERS_LIST SIGNAL_RECHECK_DAYS SIGNAL_RECHECK_QUIET_DAYS "
                                 "SILVER_BACKFILL_THRESHOLD JUSOOR_REDISCOVER_SECONDS MAX_RESPONSE_BYTES REQUEST_TIMEOUT SEARCH_PAUSE_SECONDS "
                                 "SITE_DELAY_SECONDS LLM_TOOL_MODE LLM_TEMPERATURE LLM_MAX_TOKENS LLM_TIMEOUT AGENT_MAX_STEPS "
                                 "AGENT_MAX_PAGES AGENT_TRIAL_DETAILS AGENT_TOOL_RESULT_CHARS AGENT_CONTEXT_CHARS",
    "the enricher's old worker, not used": "MAX_ATTEMPTS WORKER_CONCURRENCY WORKER_POLL_SECONDS ENRICHER_ADAPTIVE",
    "must stay as they are (RULES.md: robots.txt, no disguise)": "USER_AGENT SOCIAL_ENABLED SOCIAL_CIRCUIT_THRESHOLD "
                                                               "SOCIAL_COOLDOWN_SECONDS USE_STEALTHY_SOCIAL",
}


def used():
    names = set()
    files = subprocess.run(["git", "ls-files"], cwd=ROOT, capture_output=True, text=True, encoding="utf-8", check=True).stdout.split("\n")
    for name in files:
        if name.endswith((".py", ".yml", ".sh")) and (ROOT / name).exists():
            text = (ROOT / name).read_text(encoding="utf-8", errors="replace")
            for pattern in READS:
                names.update(re.findall(pattern, text))
    for name in ("shared/config.py", "agents/enricher/config.py"):               # pydantic settings: field name = variable
        text = (ROOT / name).read_text(encoding="utf-8")
        names.update(x.upper() for x in re.findall(r"^    ([a-z][a-z_]+): (?:str|int|float|bool|SecretStr|Literal)", text, re.M))
    return names


if __name__ == "__main__":
    shown = set(re.findall(r"^#? ?([A-Z][A-Z0-9_]+)=", (ROOT / ".env.example").read_text(encoding="utf-8"), re.M))
    left_out = set(" ".join(LEFT_OUT.values()).split())
    code = used()
    assert not code - shown - left_out, "add to .env.example: " + ", ".join(sorted(code - shown - left_out))
    assert not shown - code, "in .env.example but no code reads it: " + ", ".join(sorted(shown - code))
    assert not shown & left_out, "in both: " + ", ".join(sorted(shown & left_out))
    print(f"test_env_example: ok ({len(shown)} settings)")
