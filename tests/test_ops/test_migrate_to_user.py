"""ops/migrate-to-user.sh: --dry-run prints the plan and changes nothing; real runs need root.

Runs against a fake old layout in a temp folder. Every command that could change the
system is replaced by a stub that records its call; a dry-run must call none of them.
"""
import os
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
MUTATING = ("useradd", "usermod", "passwd", "runuser", "rsync", "install", "chown", "chmod", "mkdir", "cp",
            "mv", "rm", "tar", "systemctl", "crontab", "pm2", "npm", "ln", "ionice", "tee", "sh")

pytestmark = pytest.mark.skipif(os.geteuid() == 0, reason="a dry-run as root would read the real system")
U = "bmtmtest"   # a user that does not exist (the suite also runs on the VPS as the real bmtm)


@pytest.fixture
def sandbox(tmp_path):
    old = tmp_path / "old-root"
    app = old / "crypto-screener"
    (app / "data/lab").mkdir(parents=True)
    (app / ".venv/bin").mkdir(parents=True)
    (app / ".venv/pyvenv.cfg").write_text("home = /usr/bin\nversion = 3.12.3\n")
    (app / ".venv/bin/python").write_text("#!/bin/sh\nexit 0\n")
    (app / ".venv/bin/python").chmod(0o755)
    (app / ".env").write_text(f"TRADING_JWT_SECRET=value-must-not-print\nLAB_ENGINE_PATH={old}/engine-dir-x\n")
    sqlite3.connect(app / "data/lab/lab.db").close()
    sqlite3.connect(app / "bmtm_trading.db").close()
    for d in ("crypto-screener-fe/.next", "bmtm-lab-engine", "bmtm-v2/venv/bin", "deploy/state"):
        (old / d).mkdir(parents=True)
    shutil.copy(app / ".venv/pyvenv.cfg", old / "bmtm-v2/venv/pyvenv.cfg")
    shutil.copy(app / ".venv/bin/python", old / "bmtm-v2/venv/bin/python")
    (old / "bmtm_webhook_evidence-1.log").write_text("x\n")
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    calls = tmp_path / "calls.txt"
    for name in MUTATING:
        f = stubs / name
        f.write_text(f'#!/bin/bash\necho "{name} $*" >> "{calls}"\nexit 0\n')
        f.chmod(0o755)
    env = {"PATH": f"{stubs}:{os.environ.get('PATH', '/usr/bin:/bin')}", "HOME": str(tmp_path), "LC_ALL": "C",
           "BMTM_USER": U, "BMTM_HOME": str(tmp_path / "srv" / U), "BMTM_OLD_HOME": str(old),
           "PY": sys.executable}
    return tmp_path, env, calls


def migrate(*args, env):
    return subprocess.run(["bash", "ops/migrate-to-user.sh", *args], cwd=REPO, env=env,
                          capture_output=True, text=True, timeout=120)


@pytest.mark.parametrize("cmd, expect", [
    ("prepare", ["useradd --create-home --home-dir", f"usermod -aG adm {U}", f"rsync -a --chown={U}:{U}",
                 "-m venv", "pip install", "npm install -g", f"systemctl enable pm2-{U}",
                 "pm2 install pm2-logrotate", "pm2 set pm2-logrotate:retain 30", "bin/bmtm-deploy",
                 "migrate_env_paths.py rewrite", "akan diganti", "LAB_ENGINE_PATH"]),
    ("cutover", ["/etc/cron.d/bmtm-backup", "pm2 stop bmtm-lab-worker", "pm2 stop bmtm-api", "pm2 save",
                 "lab.db", "bmtm_trading.db", "pm2 start", "--only bmtm-api", f"crontab -u {U}",
                 "migrate_env_paths.py rewrite", "LAB_ENGINE_PATH"]),
    ("rollback", [f"crontab -u {U}", "pm2 stop bmtm-lab-worker bmtm-web bmtm-api", "pm2 start bmtm-api",
                  "rsync -rlpt"]),
    ("finalize", ["pm2 delete bmtm-api bmtm-lab-worker bmtm-web", "tar -C", "rm -rf", "BMTM-SUDAH-PINDAH"]),
])
def test_dry_run_prints_the_plan_and_changes_nothing(sandbox, cmd, expect):
    tmp, env, calls = sandbox
    r = migrate(cmd, "--dry-run", env=env)
    out = r.stdout + r.stderr
    assert r.returncode == 0, out
    for e in expect:
        assert e in out, (e, out)
    assert not calls.exists(), calls.read_text()                   # no mutating command ran
    assert not (tmp / "srv").exists()                                # nothing created
    assert "value-must-not-print" not in out and "engine-dir-x" not in out   # .env values never printed


def test_real_run_needs_root_and_bmtm_home_must_be_bmtms(sandbox):
    tmp, env, calls = sandbox
    r = migrate("prepare", env=env)
    assert r.returncode == 1 and "jalankan sebagai root" in r.stderr
    r = migrate("prepare", "--dry-run", env={**env, "BMTM_HOME": str(tmp / "srv" / "someone-else")})
    assert r.returncode == 1 and f"harus berakhiran /{U}" in r.stderr
    r = migrate("prepare", "--dry-run", env={**env, "BMTM_HOME": "/srv"})
    assert r.returncode == 1 and "tidak valid" in r.stderr
    r = migrate("prepare", "--dry-run", env={**env, "BMTM_HOME": str(Path(env["BMTM_OLD_HOME"]) / U)})
    assert r.returncode == 1 and "tidak boleh di dalam" in r.stderr
    assert not calls.exists()


def test_usage_without_subcommand():
    r = subprocess.run(["bash", "ops/migrate-to-user.sh"], cwd=REPO, capture_output=True, text=True)
    assert r.returncode == 2 and "prepare" in r.stdout and "rollback" in r.stdout
