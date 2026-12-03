#!/usr/bin/env python3
"""Rewrite old-home paths in COPIED env files (.env*, bmtm-backup.conf) for the move to user bmtm.

Used by ops/migrate-to-user.sh. Stdlib only. Never prints a value: only file paths and
key names. A value like LAB_ENGINE_PATH=<old>/bmtm-lab-engine would otherwise win over
BMTM_HOME, and user bmtm cannot read the old home.

  migrate_env_paths.py plan    --old OLD --new NEW FILE...   read-only: keys that would change / stay
  migrate_env_paths.py rewrite --old OLD --new NEW FILE...   in place, only files under NEW (copies)
  migrate_env_paths.py check   --old OLD --new NEW FILE...   exit 1 if a value still holds an OLD path

Rewritten: OLD as the start of a value or of a list element (after , : ;), plain or quoted:
KEY=OLD/x, KEY="OLD/x", export KEY='OLD/x', KEY=OLD/a,OLD/b. Comments are left alone.
"""
from __future__ import annotations

import argparse
import os
import re
import sys
import tempfile

LINE = re.compile(r"^(\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=)(.*)$")


def _patterns(old: str):
    o = re.escape(old.rstrip("/"))
    start = re.compile(r"(^\s*[\"']?|[,:;]\s*[\"']?)" + o + r"(?=/|[,:;\"'\s]|$)")
    anywhere = re.compile(r"(?<![\w.~-])" + o + r"(?=[/\s\"'`:;,)]|$)")
    return start, anywhere


def _scan(text: str, old: str, new: str):
    """-> (new_text, changed_keys, leftover_keys, missing_keys)"""
    start, anywhere = _patterns(old)
    new = new.rstrip("/")
    out, changed, left, missing = [], [], [], []
    for line in text.splitlines(keepends=True):
        body = line.rstrip("\r\n")
        m = LINE.match(body)
        if not m:
            out.append(line)
            continue
        head, key, value = m.group(1), m.group(2), m.group(3)
        value2 = start.sub(lambda g: g.group(1) + new, value)
        if value2 != value:
            changed.append(key)
        if anywhere.search(value2):
            left.append(key)
        for part in re.split(r"[,:;]", value2.strip().strip("\"'")):
            part = part.strip().strip("\"'")
            if part.startswith(new + "/") and not any(c in part for c in "*?[") and not os.path.exists(part):
                missing.append(key)
                break
        out.append(head + value2 + line[len(body):])
    return "".join(out), changed, left, missing


def _inside(path: str, home: str) -> bool:
    return os.path.realpath(path).startswith(os.path.realpath(home.rstrip("/")) + os.sep)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("mode", choices=("plan", "rewrite", "check"))
    ap.add_argument("--old", required=True)
    ap.add_argument("--new", required=True)
    ap.add_argument("files", nargs="+")
    a = ap.parse_args(argv)
    if not (a.old.startswith("/") and a.new.startswith("/")) or a.old.rstrip("/") == a.new.rstrip("/"):
        print("--old dan --new harus path absolut yang berbeda", file=sys.stderr)
        return 2
    bad = 0
    for f in a.files:
        if a.mode == "rewrite" and not _inside(f, a.new):
            print(f"{f}: di luar {a.new}; hanya salinan yang boleh ditulis ulang, file ini tidak diubah",
                  file=sys.stderr)
            return 2
        with open(f, encoding="utf-8", errors="surrogateescape") as fh:
            text = fh.read()
        new_text, changed, left, missing = _scan(text, a.old, a.new)
        if a.mode == "plan" and changed:
            print(f"{f}: akan diganti {a.old} -> {a.new}: {' '.join(changed)}")
        if a.mode == "rewrite" and changed:
            st = os.stat(f)
            fd, tmp = tempfile.mkstemp(dir=os.path.dirname(os.path.abspath(f)), prefix=".env-rewrite.")
            try:
                with os.fdopen(fd, "w", encoding="utf-8", errors="surrogateescape") as fh:
                    fh.write(new_text)
                os.chmod(tmp, st.st_mode & 0o7777)
                if os.geteuid() == 0:
                    os.chown(tmp, st.st_uid, st.st_gid)
                os.replace(tmp, f)
            finally:
                if os.path.exists(tmp):
                    os.remove(tmp)
            print(f"{f}: diganti {a.old} -> {a.new}: {' '.join(changed)}")
        if left:
            print(f"{f}: masih berisi {a.old}: {' '.join(left)}", file=sys.stderr)
            bad = 1
        if a.mode == "check" and missing:
            print(f"PERINGATAN {f}: path tujuan belum ada: {' '.join(missing)}", file=sys.stderr)
    return 1 if (bad and a.mode == "check") else 0


if __name__ == "__main__":
    sys.exit(main())
