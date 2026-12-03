"""ops/add_team_ssh_key.sh writes $BMTM_HOME/.ssh/authorized_keys (user bmtm), 700/600,
with the same validation, backup and idempotency as before. Runs in a temp BMTM_HOME."""
import getpass
import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
ME = getpass.getuser()

pytestmark = [
    pytest.mark.skipif(shutil.which("ssh-keygen") is None, reason="ssh-keygen not installed"),
    pytest.mark.skipif(os.geteuid() == 0, reason="as root the script would chown to the real bmtm user"),
]


@pytest.fixture
def env(tmp_path):
    home = tmp_path / "bmtm"
    home.mkdir()
    for name in ("iqbal", "rosyade"):
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", f"{name}-bmtm",
                        "-f", str(tmp_path / name)], check=True)
    e = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(tmp_path), "LC_ALL": "C",
         "BMTM_HOME": str(home), "BMTM_USER": ME, "BMTM_DEPLOYER": "andra",
         "BMTM_AUTHORIZED_KEYS": str(home / ".ssh/authorized_keys")}
    return tmp_path, home, e


def key(tmp_path, *args, e):
    return subprocess.run(["bash", "ops/add_team_ssh_key.sh", *args], cwd=REPO, env=e,
                          capture_output=True, text=True, timeout=60)


def test_dry_run_then_apply_then_idempotent(env):
    tmp, home, e = env
    ak = home / ".ssh/authorized_keys"
    r = key(tmp, "iqbal", str(tmp / "iqbal.pub"), e=e)
    assert r.returncode == 0 and "Dry-run" in r.stdout and not ak.exists()

    r = key(tmp, "iqbal", str(tmp / "iqbal.pub"), "--apply", e=e)
    assert r.returncode == 0, r.stderr
    assert "OK: key iqbal dipasang" in r.stdout and f"{ME}@" in r.stdout
    lines = ak.read_text().splitlines()
    assert len(lines) == 1 and " bmtm-team:iqbal added=" in lines[0] and lines[0].endswith("by=andra")
    assert stat.S_IMODE(ak.stat().st_mode) == 0o600
    assert stat.S_IMODE(ak.parent.stat().st_mode) == 0o700
    backups = list((home / "backups").glob("ssh-*/BELUM-ADA"))
    assert len(backups) == 1

    r = key(tmp, "iqbal", str(tmp / "iqbal.pub"), "--apply", e=e)
    assert r.returncode == 0 and "Sudah terpasang" in r.stdout
    assert len(ak.read_text().splitlines()) == 1

    r = key(tmp, "rosyade", str(tmp / "rosyade.pub"), "--apply", e=e)
    assert r.returncode == 0, r.stderr
    assert len(ak.read_text().splitlines()) == 2
    assert len(list((home / "backups").glob("ssh-*/authorized_keys"))) == 1   # copy of the 1-line file

    r = key(tmp, "--list", e=e)
    assert r.returncode == 0 and "bmtm-team:iqbal" in r.stdout and "AAAA" not in r.stdout


def test_same_name_other_key_and_private_key_are_refused(env):
    tmp, home, e = env
    assert key(tmp, "iqbal", str(tmp / "iqbal.pub"), "--apply", e=e).returncode == 0
    r = key(tmp, "iqbal", str(tmp / "rosyade.pub"), "--apply", e=e)
    assert r.returncode == 1 and "sudah dipakai key lain" in r.stderr
    r = key(tmp, "rosyade", str(tmp / "rosyade"), "--apply", e=e)      # the private key file
    assert r.returncode == 1 and "PRIVATE KEY" in r.stderr
    assert len((home / ".ssh/authorized_keys").read_text().splitlines()) == 1


def test_refuses_paths_outside_bmtm_home_and_wrong_user(env):
    tmp, home, e = env
    outside = tmp / "elsewhere" / "authorized_keys"
    r = key(tmp, "iqbal", str(tmp / "iqbal.pub"), "--apply", e={**e, "BMTM_AUTHORIZED_KEYS": str(outside)})
    assert r.returncode == 1 and "di luar BMTM_HOME" in r.stderr
    r = key(tmp, "iqbal", str(tmp / "iqbal.pub"), "--apply", e={**e, "BMTM_BACKUP_DIR": str(tmp / "bk")})
    assert r.returncode == 1 and "di luar BMTM_HOME" in r.stderr
    r = key(tmp, "iqbal", str(tmp / "iqbal.pub"), "--apply",
            e={**e, "BMTM_AUTHORIZED_KEYS": str(home / "../x/authorized_keys")})
    assert r.returncode == 1 and "tidak valid" in r.stderr
    real = {k: v for k, v in e.items() if k != "BMTM_AUTHORIZED_KEYS"}
    r = key(tmp, "iqbal", str(tmp / "iqbal.pub"), "--apply", e={**real, "BMTM_USER": "bmtm-someone-else"})
    assert r.returncode == 1 and "jalankan sebagai user bmtm-someone-else" in r.stderr
    assert not outside.exists() and not (tmp / "bk").exists() and not (home / ".ssh").exists()
