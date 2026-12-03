"""Ops tools run as user bmtm and stay inside BMTM_HOME (docs/ops/migrasi-user-bmtm.md).

Everything runs in a temp BMTM_HOME; nothing here needs root, PM2, the network or /srv.
"""
import getpass
import importlib.util
import json
import os
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
ME = getpass.getuser()
not_root = pytest.mark.skipif(os.geteuid() == 0, reason="the tools refuse root on purpose")


def run(cmd, home, **env):
    e = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(home), "LC_ALL": "C",
         "BMTM_HOME": str(home), "BMTM_USER": ME, **{k: str(v) for k, v in env.items()}}
    return subprocess.run(cmd, cwd=REPO, env=e, capture_output=True, text=True, timeout=120)


# ── PM2 ecosystem files ───────────────────────────────────────────────────

@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
@pytest.mark.parametrize("home", ["/srv/bmtm", "/opt/x/bmtm"])
def test_ecosystem_apps_live_under_bmtm_home(home):
    env = {**os.environ, "BMTM_HOME": home}
    out = subprocess.run(["node", "-e", "console.log(JSON.stringify(require('./ecosystem.config.js')))"],
                         cwd=REPO, env=env, capture_output=True, text=True, check=True).stdout
    apps = {a["name"]: a for a in json.loads(out)["apps"]}
    assert set(apps) == {"bmtm-api", "bmtm-lab-worker", "bmtm-web"}
    api, worker, web = apps["bmtm-api"], apps["bmtm-lab-worker"], apps["bmtm-web"]
    assert api["cwd"] == worker["cwd"] == f"{home}/crypto-screener"
    assert api["interpreter"] == worker["interpreter"] == f"{home}/crypto-screener/.venv/bin/python"
    assert (api["script"], worker["script"]) == ("main_api.py", "main_lab_worker.py")
    assert api["kill_timeout"] == 30000 and "max_memory_restart" not in api
    assert web["cwd"] == f"{home}/crypto-screener-fe" and web["args"] == "start -- -p 3000 -H 127.0.0.1"
    w = worker["env"]
    assert w["LAB_ENGINE_PATH"] == f"{home}/bmtm-lab-engine"
    assert w["LAB_ENGINE_PYTHON"] == f"{home}/bmtm-v2/venv/bin/python"
    assert w["LAB_DB_PATH"] == f"{home}/crypto-screener/data/lab/lab.db"
    assert w["LAB_LIVECHECK_APP_GLOBS"].split(",")[0] == f"{home}/.pm2/logs/bmtm-api-out*.log*"
    for a in apps.values():
        assert a["env"]["BMTM_HOME"] == home
        assert a["env"]["PATH"].startswith(f"{home}/.local/bin:")
    assert "/root" not in out


# ── user crontab ──────────────────────────────────────────────────────────

def test_user_crontab_runs_the_bmtm_tools():
    lines = [ln for ln in (REPO / "ops/cron/bmtm.crontab").read_text().splitlines()
             if ln.strip() and not ln.startswith("#")]
    jobs = [ln for ln in lines if ln[0].isdigit() or ln[0] == "*"]
    assert len(jobs) == 3
    assert any("/srv/bmtm/bin/bmtm-backup.sh" in j and j.startswith("30 2 * * *") for j in jobs)
    assert any("/srv/bmtm/bin/bmtm-restore-test.sh" in j and j.startswith("15 3 * * 1") for j in jobs)
    assert any("/srv/bmtm/bin/bmtm-watchdog.py" in j and j.startswith("*/2 * * * *") for j in jobs)
    # user crontab lines have no user column (the /etc/cron.d files had "root")
    assert not any(" root " in j for j in jobs)
    assert "BMTM_HOME=/srv/bmtm" in lines and "PM2_HOME=/srv/bmtm/.pm2" in lines


# ── watchdog ──────────────────────────────────────────────────────────────

def _load_watchdog(monkeypatch, home):
    monkeypatch.setenv("BMTM_HOME", str(home))
    spec = importlib.util.spec_from_file_location("bmtm_watchdog_t", REPO / "ops/watchdog/bmtm-watchdog.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_watchdog_paths_come_from_bmtm_home(monkeypatch, tmp_path):
    monkeypatch.delenv("PM2_HOME", raising=False)
    wd = _load_watchdog(monkeypatch, tmp_path)
    assert wd.ENV_FILE == tmp_path / "crypto-screener/.env"
    assert wd.STATE_FILE == tmp_path / "state/bmtm-watchdog.json"
    assert wd.LAB_DB == tmp_path / "crypto-screener/data/lab/lab.db"
    assert wd.PM2_HOME == str(tmp_path / ".pm2")


@not_root
def test_watchdog_reports_an_unreadable_webhook_log(monkeypatch, tmp_path):
    wd = _load_watchdog(monkeypatch, tmp_path)
    log = tmp_path / "webhook.log"
    log.write_text("x\n")
    log.chmod(0)
    monkeypatch.setattr(wd, "WEBHOOK_LOG", log)
    try:
        assert "grup adm" in wd.check_webhook()
    finally:
        log.chmod(0o600)


# ── bmtm-deploy guards ────────────────────────────────────────────────────

@not_root
def test_deploy_refuses_other_users_and_foreign_homes(tmp_path):
    home = tmp_path / "bmtm"
    home.mkdir()
    r = run(["bash", "ops/bmtm-deploy.sh", "status"], home, BMTM_USER="bmtm-someone-else")
    assert r.returncode == 1 and "harus dijalankan sebagai user bmtm-someone-else" in r.stderr
    r = run(["bash", "ops/bmtm-deploy.sh", "status"], tmp_path / "missing")
    assert r.returncode == 1 and "tidak ada atau bukan milik" in r.stderr
    r = run(["bash", "ops/bmtm-deploy.sh", "status"], home, BMTM_HOME="/srv")
    assert r.returncode == 1 and "BMTM_HOME tidak valid" in r.stderr
    assert not (tmp_path / "missing").exists()


# ── backup + restore drill ────────────────────────────────────────────────

def _fake_install(home: Path):
    app = home / "crypto-screener"
    (app / "data/lab/artifacts").mkdir(parents=True)
    (app / ".env").write_text("SOME_KEY=1\n")
    (app / "data/lab/artifacts/a.txt").write_text("a")
    (home / "crypto-screener-fe").mkdir()
    (home / "crypto-screener-fe/.env").write_text("NEXT_PUBLIC_X=1\n")
    for db in (app / "bmtm_trading.db", app / "data/lab/lab.db"):
        c = sqlite3.connect(db)
        c.execute("create table t (x)")
        c.execute("insert into t values (1)")
        c.commit()
        c.close()


@not_root
@pytest.mark.skipif(shutil.which("sha256sum") is None, reason="sha256sum not installed")
def test_backup_and_restore_drill_stay_in_bmtm_home(tmp_path):
    home = tmp_path / "bmtm"
    _fake_install(home)
    r = run(["bash", "ops/backup/bmtm-backup.sh"], home, PY=sys.executable, ALERT_TELEGRAM=0)
    assert r.returncode == 0, r.stderr
    archives = list((home / "backups/daily").glob("bmtm-*.tar.gz"))
    assert len(archives) == 1
    assert " ok " in (home / "logs/bmtm-backup.log").read_text()
    assert list((home / "tmp").iterdir()) == []          # work folder cleaned up, never /tmp
    r = run(["bash", "ops/backup/bmtm-restore-test.sh"], home, PY=sys.executable)
    assert r.returncode == 0, r.stderr + r.stdout
    assert "restore drill OK" in r.stdout and "integrity=ok" in r.stdout


@not_root
def test_backup_refuses_paths_outside_bmtm_home(tmp_path):
    home = tmp_path / "bmtm"
    _fake_install(home)
    r = run(["bash", "ops/backup/bmtm-backup.sh"], home, BACKUP_ROOT=tmp_path / "elsewhere")
    assert r.returncode == 1 and "di luar BMTM_HOME" in r.stderr
    assert not (tmp_path / "elsewhere").exists()
