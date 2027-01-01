# The Jusoor server

Everything runs with [`deploy/docker-compose.yml`](../docker-compose.yml) in `/srv/jusoor`. Open to the internet: SSH, and the
website through Caddy (ports 80 and 443; its settings are in `deploy/server/Caddyfile`, only on the server).

Every account starts with the free plan (3 searches a month). To give one another plan:
`docker compose -f deploy/docker-compose.yml exec api python -m shared.plans <email> agency`

| File | What it does |
|---|---|
| [`deploy.sh`](deploy.sh) | puts one commit of `main` live; when the website does not answer, the last version comes back |
| [`backup.sh`](backup.sh) | every day: database and settings, encrypted, to Oracle Object Storage and to Google Drive; the last 14 days are kept |
| [`restore.sh`](restore.sh) | lists the backups, tests one, or brings one back |

## Open the website

The website's own port listens only inside the server. To reach it without Caddy, from your computer:

```bash
ssh -i <private key> -L 8080:127.0.0.1:8000 ubuntu@<server>
```

Then open http://localhost:8080.

## Which model the agents use

**Rule: every agent that works 24/7 to make the data better uses Oracle's models** (verifier, enricher, signal collector, and
any new one: give it `*data-env` in the compose file). The service `oracle-llm` ([`shared/llm_gateway.py`](../../shared/llm_gateway.py))
sends their requests to Oracle. It has no key: the Oracle policy `jusoor-llm` allows only this server to use `generative-ai-chat`.

- These agents spend at most `LLM_DATA_USD` (150) in all days together. After that their jobs wait; nothing is lost. There is
  no limit for one day. Everybody together stops at `LLM_TOTAL_USD` (200): the rest is for the website and its tickets.
- Start it once: `docker compose -f deploy/docker-compose.yml up -d oracle-llm`, with `DATA_LLM_*` in `deploy/.env`.
- What each agent used: `SELECT * FROM work.llm_spend ORDER BY day DESC, usd DESC`.
- It is paid from the Oracle credit. When the trial ends, remove `DATA_LLM_*`: the agents then use the same model as the rest.
- On a new server: change the server's id in the policy.

## Langfuse tracing

Set `LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY`, and `LANGFUSE_BASE_URL` in `/srv/jusoor/deploy/.env`. Compose passes these
settings to the API and worker services. To sync or update the managed prompt versions in that exact Langfuse project, run
`python scripts/sync_langfuse_prompts.py --env-file deploy/.env` from the repo root. Then deploy/restart the code so each process loads the configuration. Current
instrumentation records OpenAI-compatible LLM and embedding calls as generations, including prompt/completion content, model,
usage, latency, and errors. Profile, match, and scoring generations are grouped into Langfuse sessions by ticket ID; enrichment
and embedding jobs use company-scoped sessions. Sessions group traces but do not create one parent trace across queued services.
Parent traces require request middleware and distributed trace-context propagation through the job queue.

Check ingestion by triggering a real profile/match/scoring action and looking in Langfuse's Tracing view for named generations
such as `extract-company-profile`, `score-lead-batch`, or `generate-json`. Input and output content is included, so use a
Langfuse project approved to store that data. Set `LANGFUSE_TRACING_ENABLED=0` to disable tracing.

## Tests and deploy

[`.github/workflows/ci.yml`](../../.github/workflows/ci.yml) runs the tests on every push. A push to `main` that passes them goes live.
It needs these secrets in the GitHub environment `production`:

| Secret | Value |
|---|---|
| `SERVER_HOST` | the server's address |
| `SERVER_SSH_KEY` | the private deploy key; on the server it can only run `deploy.sh` |
| `SERVER_KNOWN_HOSTS` | the output of `ssh-keyscan -t ed25519 <server>` |

## Start again on a new server

You need two things that are **not** on the server: access to the Oracle account or to the Google account, and the two backup passwords. Without the
passwords nobody can read the backups. Keep them in a password manager.

1. Install Docker, rclone and git. Clone this repository to `/srv/jusoor`.
2. In Oracle: My profile > Customer secret keys, make a new key. Then `rclone config`:
   - an `s3` remote named `oracle`: provider `Other`, the key, region `me-riyadh-1`, `no_check_bucket = true`,
     endpoint `https://<namespace>.compat.objectstorage.me-riyadh-1.oraclecloud.com`
   - a `crypt` remote named `jusoor-backup` on `oracle:jusoor-backups` with the two passwords
   Without Oracle: a `drive` remote named `gdrive` with scope `drive.file` and **the same** Google client ID and secret (this scope
   shows only files of that client), a `crypt` remote named `jusoor-gdrive` on `gdrive:jusoor-backups` with the same two
   passwords, and `export BACKUP_REMOTE=jusoor-gdrive:` for the next steps.
3. List the backups with `deploy/server/restore.sh`, then get the settings of the newest one:
   ```bash
   rclone copy jusoor-backup:daily/<backup>/config.tar.gz . && tar -xzf config.tar.gz
   ```
4. `docker compose -f deploy/docker-compose.yml build && docker compose -f deploy/docker-compose.yml up -d postgres`
5. `deploy/server/restore.sh <backup> --replace`
6. `crontab -e` and add the line of `backup.sh` again (it is in `crontab.txt` of the backup).
