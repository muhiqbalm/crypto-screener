"""BMTM lives under BMTM_HOME (/srv/bmtm), not /root: no non-doc file may hardcode a /root
path (historical docs are allowed). Ops shell scripts must parse and pass shellcheck."""
import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
ROOT_PATH = re.compile(r"(?<![\w.~-])/root(?=[/\s\"'`:;)]|$)")
# file -> why /root may appear there
ALLOWED = {
    "ops/migrate-to-user.sh": "the migration source is the old root layout (BMTM_OLD_HOME default)",
    "ops/lab_baskets_seed.json": "historical provenance text inside seeded data (engine_commit)",
    "tests/test_ops/test_repo_hygiene.py": "this test",
    "tests/test_ops/test_run_as_bmtm.py": "asserts that /root is absent from the PM2 config",
    "tests/test_ops/test_migrate_env_paths.py": "fixture .env holding pre-migration /root values",
}
SKIP_PARTS = {".git", ".venv", "venv", "node_modules", "__pycache__", "data", "output", ".pytest_cache"}


def repo_files() -> list[Path]:
    try:
        out = subprocess.run(["git", "ls-files", "-z"], cwd=REPO, capture_output=True, check=True).stdout
        files = [REPO / f for f in out.decode().split("\0") if f]
        if files:
            return files
    except (OSError, subprocess.CalledProcessError):
        pass
    # bmtm-deploy runs the suite in a copy without .git
    files = []
    for p in REPO.rglob("*"):
        rel = p.relative_to(REPO)
        if any(part in SKIP_PARTS for part in rel.parts) or not p.is_file():
            continue
        if p.name.startswith(".env") and p.name != ".env.example":   # secrets: never read
            continue
        files.append(p)
    return files


def test_no_hardcoded_root_paths_outside_docs():
    bad = []
    for p in repo_files():
        rel = p.relative_to(REPO).as_posix()
        if rel.startswith("docs/") or rel in ALLOWED or not p.is_file():
            continue
        try:
            text = p.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        bad += [f"{rel}:{n}: {line.strip()[:120]}" for n, line in enumerate(text.splitlines(), 1)
                if ROOT_PATH.search(line)]
    assert not bad, "hardcoded /root (derive from BMTM_HOME, docs/ops/migrasi-user-bmtm.md):\n" + "\n".join(bad)


def test_root_path_pattern():
    for hit in ('x = "/root/crypto-screener"', "cd /root && ls", "APP=/root", "'/root/.pm2'"):
        assert ROOT_PATH.search(hit), hit
    for miss in ("~root/.ssh/authorized_keys", "src/root.py", "/rootfs/x", "/srv/bmtm/root-ca"):
        assert not ROOT_PATH.search(miss), miss


SCRIPTS = sorted((REPO / "ops").rglob("*.sh")) + [REPO / "deploy.sh", REPO / "docker-entrypoint.sh"]


@pytest.mark.parametrize("script", SCRIPTS, ids=lambda p: p.relative_to(REPO).as_posix())
def test_shell_scripts_parse(script):
    r = subprocess.run(["bash", "-n", str(script)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


@pytest.mark.skipif(shutil.which("shellcheck") is None, reason="shellcheck not installed")
def test_ops_scripts_pass_shellcheck():
    r = subprocess.run(["shellcheck", "-S", "warning", *map(str, (REPO / "ops").rglob("*.sh"))],
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr
