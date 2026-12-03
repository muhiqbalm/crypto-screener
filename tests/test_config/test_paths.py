"""Server paths come from one root, BMTM_HOME (default /srv/bmtm); explicit env vars win."""
from pathlib import Path

import pytest

from src.config import paths
from src.lab import notify_events
from src.lab import settings as lab_settings
from src.lab.livecheck import store as livecheck_store
from src.lab.weekly import system as weekly_system

PATH_VARS = ("BMTM_HOME", "PM2_HOME", "LAB_ENGINE_PATH", "LAB_ENGINE_PYTHON", "LAB_LIVECHECK_APP_GLOBS",
             "LAB_DEPLOY_LOG_PATH", "LAB_BACKUP_LOG_PATH")


@pytest.fixture
def home(tmp_path, monkeypatch):
    """BMTM_HOME in a temp folder that is never created; no .env, user home elsewhere."""
    for k in PATH_VARS:
        monkeypatch.delenv(k, raising=False)
    h = tmp_path / "srv-bmtm"
    monkeypatch.setenv("BMTM_HOME", str(h))
    monkeypatch.setenv("HOME", str(tmp_path / "user-home"))
    monkeypatch.setattr(lab_settings, "_read_dotenv", lambda p: {})
    monkeypatch.setattr(livecheck_store, "_read_dotenv", lambda p: {})
    monkeypatch.setattr(paths, "LEGACY_DEPLOY_LOG", str(tmp_path / "legacy" / "bmtm-deploy.log"))
    monkeypatch.setattr(paths, "LEGACY_BACKUP_LOG", str(tmp_path / "legacy" / "bmtm-backup.log"))
    lab_settings.get_lab_settings.cache_clear()
    yield h
    lab_settings.get_lab_settings.cache_clear()


def test_default_home_is_srv_bmtm(monkeypatch):
    monkeypatch.delenv("BMTM_HOME", raising=False)
    assert paths.bmtm_home() == Path("/srv/bmtm")
    monkeypatch.setenv("BMTM_HOME", "  ")
    assert paths.bmtm_home() == Path("/srv/bmtm")


def test_layout_derives_from_bmtm_home(home):
    assert paths.bmtm_home() == home
    assert paths.lab_engine_dir() == home / "bmtm-lab-engine"
    assert paths.lab_engine_python() == home / "bmtm-v2" / "venv" / "bin" / "python"
    assert paths.logs_dir() == home / "logs"
    assert paths.backups_dir() == home / "backups"
    assert paths.pm2_log_dirs()[0] == home / ".pm2" / "logs"


def test_lab_engine_defaults_follow_bmtm_home(home):
    s = lab_settings.get_lab_settings()
    assert s.engine_path == str(home / "bmtm-lab-engine")
    assert s.engine_python == str(home / "bmtm-v2" / "venv" / "bin" / "python")
    # data stays next to the code, as before
    assert s.db_path == str(lab_settings.REPO_ROOT / "data" / "lab" / "lab.db")


def test_explicit_lab_engine_vars_win(home, monkeypatch, tmp_path):
    monkeypatch.setenv("LAB_ENGINE_PATH", str(tmp_path / "eng"))
    lab_settings.get_lab_settings.cache_clear()
    s = lab_settings.get_lab_settings()
    assert s.engine_path == str(tmp_path / "eng")
    assert s.engine_python == str(tmp_path / "eng" / "venv" / "bin" / "python")   # old companion default
    monkeypatch.setenv("LAB_ENGINE_PYTHON", "/opt/py/bin/python")
    lab_settings.get_lab_settings.cache_clear()
    assert lab_settings.get_lab_settings().engine_python == "/opt/py/bin/python"


def test_livecheck_app_logs_come_from_bmtm_home(home, tmp_path):
    globs = livecheck_store.livecheck_settings().app_globs
    assert globs[:2] == (str(home / ".pm2/logs/bmtm-api-out*.log*"), str(home / ".pm2/logs/bmtm-api-error*.log*"))
    assert str(home / "bmtm_webhook_evidence*.log") in globs
    # the running user's own PM2 folder is read too (an instance that still runs from its old home)
    assert str(tmp_path / "user-home" / ".pm2/logs/bmtm-api-out*.log*") in globs
    assert len(globs) == len(set(globs))


def test_livecheck_app_globs_dedupe_when_home_is_bmtm_home(home, monkeypatch):
    monkeypatch.setenv("HOME", str(home))
    globs = paths.livecheck_app_globs()
    assert len(globs) == 3 and all(g.startswith(str(home)) for g in globs)


def test_pm2_home_and_explicit_globs_win(home, monkeypatch, tmp_path):
    monkeypatch.setenv("PM2_HOME", str(tmp_path / "pm2"))
    assert paths.pm2_log_dirs()[0] == tmp_path / "pm2" / "logs"
    monkeypatch.setenv("LAB_LIVECHECK_APP_GLOBS", "/a/x*.log, /b/y.log")
    assert livecheck_store.livecheck_settings().app_globs == ("/a/x*.log", "/b/y.log")


def test_deploy_and_backup_logs(home, monkeypatch, tmp_path):
    # nothing exists yet: the new location
    assert notify_events.deploy_log_path() == str(home / "logs" / "bmtm-deploy.log")
    assert weekly_system.backup_log_path() == str(home / "logs" / "bmtm-backup.log")
    # only the pre-move /var/log file exists: read it
    legacy = tmp_path / "legacy"
    legacy.mkdir()
    (legacy / "bmtm-deploy.log").write_text("old\n")
    (legacy / "bmtm-backup.log").write_text("old\n")
    assert notify_events.deploy_log_path() == str(legacy / "bmtm-deploy.log")
    assert weekly_system.backup_log_path() == str(legacy / "bmtm-backup.log")
    # once the new file exists it wins
    (home / "logs").mkdir(parents=True)
    (home / "logs" / "bmtm-deploy.log").write_text("new\n")
    (home / "logs" / "bmtm-backup.log").write_text("new\n")
    assert notify_events.deploy_log_path() == str(home / "logs" / "bmtm-deploy.log")
    assert weekly_system.backup_log_path() == str(home / "logs" / "bmtm-backup.log")
    # explicit env always wins
    monkeypatch.setenv("LAB_DEPLOY_LOG_PATH", "/x/deploy.log")
    monkeypatch.setenv("LAB_BACKUP_LOG_PATH", "/x/backup.log")
    assert notify_events.deploy_log_path() == "/x/deploy.log"
    assert weekly_system.backup_log_path() == "/x/backup.log"


def test_reading_paths_creates_nothing(home):
    lab_settings.get_lab_settings()
    livecheck_store.livecheck_settings()
    paths.deploy_log(), paths.backup_log(), paths.pm2_log_dirs()
    assert not home.exists()
