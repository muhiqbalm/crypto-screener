"""ops/migrate_env_paths.py: /root paths in the COPIED .env files become $BMTM_HOME paths;
the originals are never written, values are never printed (key names only), and a value
that still points into /root fails the check."""
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
TOOL = REPO / "ops/migrate_env_paths.py"
OLD = "/root"

ENV = """# komentar /root/biarkan
TRADING_JWT_SECRET=s3cr3t-value-xyz
LAB_ENGINE_PATH=/root/bmtm-lab-engine
LAB_ENGINE_PYTHON="/root/bmtm-v2/venv/bin/python"
export LAB_DATA_DIR='/root/crypto-screener/data/lab/cache/perp'
LAB_LIVECHECK_APP_GLOBS=/root/.pm2/logs/bmtm-api-out*.log*,/root/bmtm_webhook_evidence*.log
SOME_URL=https://example.com/root/path
"""
VALUE_BITS = ("s3cr3t", "bmtm-lab-engine", "venv/bin/python", "cache/perp", "webhook_evidence",
              "example.com", "TRADING_JWT_SECRET", "SOME_URL")


def tool(*args):
    return subprocess.run([sys.executable, str(TOOL), *args], capture_output=True, text=True, timeout=60)


@pytest.fixture
def files(tmp_path):
    home = tmp_path / "srv" / "bmtm"
    orig = tmp_path / "old-root" / "crypto-screener" / ".env"
    orig.parent.mkdir(parents=True)
    orig.write_text(ENV)
    dst = home / "crypto-screener" / ".env"
    dst.parent.mkdir(parents=True)
    shutil.copy(orig, dst)
    dst.chmod(0o600)
    return home, orig, dst


def test_rewrite_changes_the_copy_only_and_prints_key_names(files):
    home, orig, dst = files
    r = tool("rewrite", "--old", OLD, "--new", str(home), str(dst))
    assert r.returncode == 0, r.stderr
    h = str(home)
    assert dst.read_text() == (
        "# komentar /root/biarkan\n"
        "TRADING_JWT_SECRET=s3cr3t-value-xyz\n"
        f"LAB_ENGINE_PATH={h}/bmtm-lab-engine\n"
        f'LAB_ENGINE_PYTHON="{h}/bmtm-v2/venv/bin/python"\n'
        f"export LAB_DATA_DIR='{h}/crypto-screener/data/lab/cache/perp'\n"
        f"LAB_LIVECHECK_APP_GLOBS={h}/.pm2/logs/bmtm-api-out*.log*,{h}/bmtm_webhook_evidence*.log\n"
        "SOME_URL=https://example.com/root/path\n")
    assert orig.read_text() == ENV                                  # original untouched
    assert stat.S_IMODE(dst.stat().st_mode) == 0o600                # mode kept
    out = r.stdout + r.stderr
    for key in ("LAB_ENGINE_PATH", "LAB_ENGINE_PYTHON", "LAB_DATA_DIR", "LAB_LIVECHECK_APP_GLOBS"):
        assert key in out
    for bit in VALUE_BITS:
        assert bit not in out, bit                                  # no value (nor unchanged key) printed
    r = tool("check", "--old", OLD, "--new", h, str(dst))
    assert r.returncode == 0 and "masih berisi" not in r.stderr
    assert not any(bit in r.stdout + r.stderr for bit in VALUE_BITS)
    # idempotent: a second rewrite changes nothing
    before = dst.read_text()
    assert tool("rewrite", "--old", OLD, "--new", h, str(dst)).returncode == 0 and dst.read_text() == before


def test_leftover_root_value_fails_the_check_with_key_names_only(files):
    home, orig, dst = files
    dst.write_text(ENV + "BOOT_CMD=cd /root && ./start-secret.sh\n")
    assert tool("rewrite", "--old", OLD, "--new", str(home), str(dst)).returncode == 0
    r = tool("check", "--old", OLD, "--new", str(home), str(dst))
    out = r.stdout + r.stderr
    assert r.returncode == 1 and "BOOT_CMD" in out
    assert "start-secret" not in out and "cd /root" not in out
    assert orig.read_text() == ENV


def test_rewrite_refuses_files_outside_the_new_home(files):
    home, orig, dst = files
    r = tool("rewrite", "--old", OLD, "--new", str(home), str(orig))
    assert r.returncode == 2 and "di luar" in r.stderr
    assert orig.read_text() == ENV


def test_plan_reads_the_original_without_writing(files):
    home, orig, dst = files
    before = orig.stat().st_mtime_ns
    r = tool("plan", "--old", OLD, "--new", str(home), str(orig))
    assert r.returncode == 0 and "LAB_ENGINE_PATH" in r.stdout
    assert not any(bit in r.stdout + r.stderr for bit in VALUE_BITS)
    assert orig.read_text() == ENV and orig.stat().st_mtime_ns == before
