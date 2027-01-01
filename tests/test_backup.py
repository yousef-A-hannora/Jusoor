"""deploy/server/backup.sh with stand-ins for docker, rclone and git: the second copy, outside Oracle."""

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "deploy/server/backup.sh"
pytestmark = pytest.mark.skipif(sys.platform == "win32" or not shutil.which("bash"), reason="a Linux server's script")
FAKES = {
    "docker": 'case "$*" in *pg_dump*) echo data;; *) cat > /dev/null; for i in $(seq 12); do echo "$i; TABLE DATA x"; done;; esac',
    "git": "echo abc",
    "crontab": "echo line",
    "rclone": 'echo "$*" >> "$CALLS"; case "$1" in listremotes) printf "%s\\n" $REMOTES;; esac; '
              '[ -n "$BROKEN" ] && case "$*" in *"$BROKEN"*) exit 1;; esac; exit 0',
}


@pytest.fixture
def run(tmp_path):
    tools, project = tmp_path / "bin", tmp_path / "project"
    tools.mkdir(), (project / "deploy").mkdir(parents=True)
    (project / "deploy/.env").write_text("A=1")
    for name, body in FAKES.items():
        (tools / name).write_text("#!/bin/bash\n" + body + "\n")
        (tools / name).chmod(0o755)
    calls, script = tmp_path / "calls", tmp_path / "backup.sh"
    script.write_text(SCRIPT.read_text(encoding="utf-8"), encoding="utf-8")          # a Windows checkout has other line ends

    def go(**env):
        calls.write_text("")
        done = subprocess.run(["bash", str(script)], capture_output=True, text=True, env={
            **os.environ, "PATH": os.pathsep.join([str(tools), *os.get_exec_path()]), "BROKEN": "", "CALLS": str(calls), "LOCAL_DIR": str(tmp_path / "local"),
            "PROJECT_DIR": str(project), "REMOTES": "oracle: jusoor-backup: jusoor-gdrive:", **env})
        return done, calls.read_text(), list((tmp_path / "local").glob("20*"))
    return go


def test_every_backup_goes_to_both_places_and_is_read_back(run):
    done, calls, local = run()
    assert done.returncode == 0, done.stderr
    for place in ("jusoor-backup:", "jusoor-gdrive:"):
        assert [line for line in calls.splitlines() if line.startswith("copy ") and f" {place}daily/" in line]
        assert f"delete {place}daily --min-age 14d" in calls
        assert [line for line in calls.splitlines() if line.startswith("check ") and place in line and "--download" in line]
    assert len(local) == 1 and "done: 12 tables" in done.stdout


def test_when_drive_fails_the_first_copy_stays_and_the_log_says_it(run):
    done, calls, local = run(BROKEN="jusoor-gdrive:")
    assert done.returncode != 0 and "FAILED" in done.stdout and "jusoor-gdrive:" in done.stdout
    assert len(local) == 1, "the copy on the server is not removed"
    assert "delete jusoor-backup:daily" in calls and "delete jusoor-gdrive:" not in calls, "old copies on Drive stay when the new one is not there"


def test_when_oracle_fails_the_copy_still_goes_to_drive(run):
    done, calls, local = run(BROKEN="jusoor-backup:")
    assert done.returncode != 0 and "FAILED" in done.stdout and len(local) == 1
    assert "delete jusoor-gdrive:daily" in calls and "delete jusoor-backup:" not in calls


def test_a_server_without_drive_makes_only_the_first_copy(run):
    done, calls, _ = run(REMOTES="oracle: jusoor-backup:")
    assert done.returncode == 0 and "copy" in calls and "jusoor-gdrive:" not in calls
