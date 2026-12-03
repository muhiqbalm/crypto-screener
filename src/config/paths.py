"""Where BMTM lives on the server: every path hangs off one root, ``BMTM_HOME``.

Stdlib only: imported by the API, the Lab worker and the engine child process
(bmtm-v2 venv, no pydantic). Nothing here creates a directory, so a dev laptop
and the tests work without /srv existing.

Server layout (docs/ops/migrasi-user-bmtm.md); BMTM_HOME is the home of user bmtm:

  $BMTM_HOME/crypto-screener       backend live (.venv, .env, data/, output/, bmtm_trading.db)
  $BMTM_HOME/crypto-screener-fe    frontend live
  $BMTM_HOME/bmtm-lab-engine       Lab engine code              (LAB_ENGINE_PATH)
  $BMTM_HOME/bmtm-v2/venv          Lab engine Python venv       (LAB_ENGINE_PYTHON)
  $BMTM_HOME/deploy, fe-build      bmtm-deploy work folders
  $BMTM_HOME/backups               daily/weekly/deploy backups
  $BMTM_HOME/logs                  bmtm-deploy.log, bmtm-backup.log, bmtm-watchdog.log
  $BMTM_HOME/.pm2                  PM2_HOME (logs/ holds the app logs)

Explicit per-path variables (LAB_ENGINE_PATH, LAB_LIVECHECK_APP_GLOBS,
LAB_DEPLOY_LOG_PATH, ...) are read by the callers and always win.
"""
from __future__ import annotations

import os
from pathlib import Path

DEFAULT_BMTM_HOME = "/srv/bmtm"

# Before the move to user bmtm these logs were written to /var/log. They are read
# there only when the new file does not exist yet, so an instance still running
# the old way keeps its deploy/backup history.
LEGACY_DEPLOY_LOG = "/var/log/bmtm-deploy.log"
LEGACY_BACKUP_LOG = "/var/log/bmtm-backup.log"


def bmtm_home() -> Path:
    """$BMTM_HOME, default /srv/bmtm."""
    raw = os.environ.get("BMTM_HOME", "").strip()
    return Path(raw) if raw else Path(DEFAULT_BMTM_HOME)


def lab_engine_dir() -> Path:
    return bmtm_home() / "bmtm-lab-engine"


def lab_engine_python() -> Path:
    return bmtm_home() / "bmtm-v2" / "venv" / "bin" / "python"


def logs_dir() -> Path:
    return bmtm_home() / "logs"


def backups_dir() -> Path:
    return bmtm_home() / "backups"


def _unique(items):
    out = []
    for i in items:
        if i not in out:
            out.append(i)
    return out


def _home_dirs() -> list[Path]:
    """$BMTM_HOME, then the home of the user running this process (PM2 and the
    evidence logs default to it, so a process that still runs from the old home
    finds its own logs until the move)."""
    dirs = [bmtm_home()]
    try:
        dirs.append(Path.home())
    except RuntimeError:  # no home directory
        pass
    return _unique(dirs)


def pm2_log_dirs() -> list[Path]:
    """PM2 log folders: $PM2_HOME/logs (when set), then <home>/.pm2/logs."""
    dirs = [Path(os.environ["PM2_HOME"]) / "logs"] if os.environ.get("PM2_HOME") else []
    dirs += [h / ".pm2" / "logs" for h in _home_dirs()]
    return _unique(dirs)


def livecheck_app_globs() -> tuple[str, ...]:
    """bmtm-api PM2 out/error logs + the 2026-11-06 webhook evidence extracts."""
    globs = []
    for d in pm2_log_dirs():
        globs += [str(d / "bmtm-api-out*.log*"), str(d / "bmtm-api-error*.log*")]
    globs += [str(h / "bmtm_webhook_evidence*.log") for h in _home_dirs()]
    return tuple(_unique(globs))


def _new_or_legacy(new: Path, legacy: str) -> str:
    return legacy if not new.exists() and Path(legacy).exists() else str(new)


def deploy_log() -> str:
    """$BMTM_HOME/logs/bmtm-deploy.log (written by bmtm-deploy)."""
    return _new_or_legacy(logs_dir() / "bmtm-deploy.log", LEGACY_DEPLOY_LOG)


def backup_log() -> str:
    """$BMTM_HOME/logs/bmtm-backup.log (written by bmtm-backup.sh)."""
    return _new_or_legacy(logs_dir() / "bmtm-backup.log", LEGACY_BACKUP_LOG)
