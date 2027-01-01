"""
Settings for the Jusoor data harness.

Everything that can change is read from an environment variable with a
safe default. Keys are never written in the code.
"""

import os
import sys

# Root of the harness (the folder that contains "harness/")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# `shared` is in the repo root. The collector starts with only its own folder on the path; last, so nothing is hidden.
sys.path.append(os.path.dirname(os.path.dirname(ROOT)))

DATA_DIR = os.environ.get("JUSOOR_DATA_DIR", os.path.join(ROOT, "data"))
RAW_DIR = os.path.join(DATA_DIR, "raw")              # records (JSONL / Parquet)
SNAPSHOT_DIR = os.path.join(DATA_DIR, "snapshots")   # proof: the page we read
INBOX_DIR = os.path.join(DATA_DIR, "inbox")          # files a person drops in
REPORT_DIR = os.path.join(DATA_DIR, "reports")       # verification + stats
STAGED_DIR = os.path.join(DATA_DIR, "staged")         # crawler rows that passed the pipeline gate (harness/pipeline.py)
WAREHOUSE_PATH = os.path.join(ROOT, "warehouse", "jusoor.duckdb")
SOURCES_FILE = os.path.join(ROOT, "sources.yaml")
AGENT_SOURCES_FILE = os.path.join(ROOT, "sources.agent.yaml")   # rules written by the open-model agent
AGENT_PROMPT_DIR = os.path.join(ROOT, "agents")

# Hard limit for everything under data/ (raw + snapshots). 1000 MB by default (raised from 300 MB on 13 Dec 2026).
BUDGET_MB = float(os.environ.get("JUSOOR_BUDGET_MB", "5000"))

# Be polite: seconds to wait between two requests to the same website
DELAY_SECONDS = float(os.environ.get("JUSOOR_DELAY", "2.0"))
TIMEOUT_SECONDS = 30

# We say who we are. We do not pretend to be a normal browser.
USER_AGENT = "JusoorResearchBot/1.0 (NTI graduation project; B2B lead research)"

# How the harness starts the Scrapling MCP server (stdio).
# Inside the harness container Scrapling is installed, so "scrapling mcp" works.
def _default_scrapling():
    """`scrapling` on PATH, else the one installed next to this Python (the project .venv)."""
    import shutil
    import sys
    if shutil.which("scrapling"):
        return "scrapling"
    folder = os.path.dirname(sys.executable)
    for name in ("scrapling.exe", "scrapling"):
        if os.path.exists(os.path.join(folder, name)):
            return os.path.join(folder, name)
    return "scrapling"


SCRAPLING_MCP_COMMAND = os.environ.get("SCRAPLING_MCP_COMMAND") or _default_scrapling()
SCRAPLING_MCP_ARGS = os.environ.get("SCRAPLING_MCP_ARGS", "mcp").split()

COUNTRIES = ["EG", "SA", "AE", "KW"]

# ---- Keys (empty = the source that needs it is skipped) ----
FIRECRAWL_API_KEY = os.environ.get("FIRECRAWL_API_KEY", "")
EXA_API_KEY = os.environ.get("EXA_API_KEY", "")
WATHQ_API_KEY = os.environ.get("WATHQ_API_KEY", "")
GOOGLE_MAPS_API_KEY = os.environ.get("GOOGLE_MAPS_API_KEY", "")
HF_TOKEN = os.environ.get("HF_TOKEN", "")
DUBAI_PULSE_CLIENT_ID =os.environ.get("DUBAI_PULSE_CLIENT_ID", "")
DUBAI_PULSE_CLIENT_SECRET = os.environ.get("DUBAI_PULSE_CLIENT_SECRET", "")

# ---- Open-model agent (harness/agent.py): any OpenAI-compatible chat API ----
# Default: Hugging Face Inference Providers with the HF token. Add ":provider"
# to the model name to pick a host (e.g. Qwen/Qwen4-35B-A3B:featherless-ai) or ":fastest".
LLM_BASE_URL = os.environ.get("LLM_BASE_URL", "https://router.huggingface.co/v1")
LLM_API_KEY = os.environ.get("LLM_API_KEY", HF_TOKEN)
LLM_MODEL = os.environ.get("LLM_MODEL", "Qwen/Qwen4-35B-A3B")
LLM_REVIEWER_MODEL = os.environ.get("LLM_REVIEWER_MODEL", LLM_MODEL)
LLM_TOOL_MODE = os.environ.get("LLM_TOOL_MODE", "auto")       # auto | native | json
LLM_TEMPERATURE = float(os.environ.get("LLM_TEMPERATURE", "0.2"))
LLM_MAX_TOKENS = int(os.environ.get("LLM_MAX_TOKENS", "4096"))
LLM_TIMEOUT = int(os.environ.get("LLM_TIMEOUT", "180"))
AGENT_MAX_STEPS = int(os.environ.get("AGENT_MAX_STEPS", "40"))
AGENT_MAX_PAGES = int(os.environ.get("AGENT_MAX_PAGES", "5"))           # cap per run_source call
# agent rules not approved by a person yet: list pages above, and company pages per list page
AGENT_TRIAL_DETAILS = int(os.environ.get("AGENT_TRIAL_DETAILS", "10"))
AGENT_TOOL_RESULT_CHARS = int(os.environ.get("AGENT_TOOL_RESULT_CHARS", "6000"))
AGENT_CONTEXT_CHARS = int(os.environ.get("AGENT_CONTEXT_CHARS", "90000"))
