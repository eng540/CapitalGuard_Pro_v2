#!/usr/bin/env python3
"""Index + compressed-archive tool for local record directories.

Resource rule 2026-12-29 (audit 2026-12-28: hidden_files 3.4GB, thousands
of cycle records, no index, growth 74-93 files/day). This tool NEVER
deletes anything: record deletion is an owner decision, not approved.

What it does, given a records directory:
  index    write <dir>/INDEX.md: every top-level file (name, size, mtime)
           and top-level directory (recursive size, file count), totals,
           and the largest entries -- so growth is measured, not guessed.
  archive  pack top-level *.md records older than --days into
           <dir>/archive/records-YYYY-MM.tar.gz (grouped by record month)
           with a SHA-256 manifest inside each archive, then verify each
           archive by listing it back. Originals stay in place; the
           archive is the precondition for any future owner-approved
           deletion, and proves the records survive compression intact.

Usage:
  records_index_archive.py index   <dir>
  records_index_archive.py archive <dir> [--days 7]
  records_index_archive.py both    <dir> [--days 7]
"""
from __future__ import annotations

import argparse
import hashlib
import io
import os
import sys
import tarfile
import time
from datetime import datetime, timezone
from pathlib import Path


def human(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.1f}{unit}" if unit != "B" else f"{n}B"
        n /= 1024
    return f"{n}GB"


def dir_stats(path: Path) -> tuple[int, int]:
    total = count = 0
    for dp, _dn, fn in os.walk(path):
        for f in fn:
            try:
                total += os.path.getsize(os.path.join(dp, f))
                count += 1
            except OSError:
                pass
    return total, count


def cmd_index(root: Path) -> Path:
    files, dirs = [], []
    for entry in sorted(root.iterdir(), key=lambda p: p.name):
        if entry.name in ("INDEX.md", "archive"):
            continue
        if entry.is_dir() and not entry.is_symlink():
            size, count = dir_stats(entry)
            dirs.append((entry.name, size, count))
        elif entry.is_file():
            st = entry.stat()
            files.append((entry.name, st.st_size, st.st_mtime))
    total = sum(s for _, s, _ in files) + sum(s for _, s, _ in dirs)
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    lines = [
        "# Records index",
        "",
        f"Generated {now} by scripts/records_index_archive.py (no deletion).",
        f"Top-level files: {len(files)}; top-level directories: {len(dirs)}; "
        f"total measured size: {human(total)}.",
        "",
        "## Largest top-level entries",
        "",
        "| entry | size | files |",
        "|---|---|---|",
    ]
    ranked = sorted(
        [(n, s, 1) for n, s, _ in files] + dirs, key=lambda x: -x[1]
    )[:25]
    lines += [f"| {n} | {human(s)} | {c} |" for n, s, c in ranked]
    lines += ["", "## Top-level files (newest first)", "",
              "| file | size | modified |", "|---|---|---|"]
    for name, size, mtime in sorted(files, key=lambda x: -x[2]):
        when = datetime.fromtimestamp(mtime, timezone.utc).strftime("%Y-%m-%d %H:%M")
        lines.append(f"| {name} | {human(size)} | {when} UTC |")
    lines += ["", "## Top-level directories", "",
              "| directory | size | files |", "|---|---|---|"]
    lines += [f"| {n} | {human(s)} | {c} |" for n, s, c in sorted(dirs, key=lambda x: -x[1])]
    out = root / "INDEX.md"
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"index: {out} files={len(files)} dirs={len(dirs)} total={human(total)}")
    return out


def cmd_archive(root: Path, days: int) -> list[Path]:
    cutoff = time.time() - days * 86400
    by_month: dict[str, list[Path]] = {}
    for entry in sorted(root.glob("*.md")):
        if entry.name == "INDEX.md":
            continue
        st = entry.stat()
        if st.st_mtime < cutoff:
            month = datetime.fromtimestamp(st.st_mtime, timezone.utc).strftime("%Y-%m")
            by_month.setdefault(month, []).append(entry)
    if not by_month:
        print(f"archive: no top-level .md older than {days}d")
        return []
    archive_dir = root / "archive"
    archive_dir.mkdir(exist_ok=True)
    written = []
    for month, paths in sorted(by_month.items()):
        dest = archive_dir / f"records-{month}.tar.gz"
        # Merge, never blindly replace: a record archived by an earlier
        # run whose source was later deleted (owner-approved cleanup)
        # must survive a rerun. Existing members are carried over; a
        # same-named source still present wins with its current bytes.
        # A corrupt existing archive raises here, before anything is
        # written, instead of being silently overwritten.
        members: dict[str, tuple[tarfile.TarInfo, bytes]] = {}
        if dest.exists():
            with tarfile.open(dest, "r:gz") as tar:
                for member in tar.getmembers():
                    if member.name == "MANIFEST.sha256" or not member.isfile():
                        continue
                    extracted = tar.extractfile(member)
                    if extracted is None:
                        raise ValueError(f"unreadable member {member.name} in {dest}")
                    members[member.name] = (member, extracted.read())
        for p in paths:
            info = tarfile.TarInfo(p.name)
            info.size = p.stat().st_size
            info.mtime = int(p.stat().st_mtime)
            members[p.name] = (info, p.read_bytes())
        manifest = [
            f"{hashlib.sha256(data).hexdigest()}  {name}"
            for name, (_info, data) in sorted(members.items())
        ]
        # Write beside the destination and rename, so a failed run can
        # never leave a truncated archive in place of a good one.
        tmp = dest.with_suffix(".tar.gz.tmp")
        try:
            with tarfile.open(tmp, "w:gz") as tar:
                for name, (info, data) in sorted(members.items()):
                    info.size = len(data)
                    tar.addfile(info, io.BytesIO(data))
                info = tarfile.TarInfo("MANIFEST.sha256")
                payload = ("\n".join(manifest) + "\n").encode()
                info.size = len(payload)
                info.mtime = int(time.time())
                tar.addfile(info, io.BytesIO(payload))
            with tarfile.open(tmp, "r:gz") as tar:
                names = tar.getnames()
            assert len(names) == len(members) + 1, (dest, len(names), len(members))
            os.replace(tmp, dest)
        finally:
            tmp.unlink(missing_ok=True)
        raw = sum(len(data) for _info, data in members.values())
        print(f"archive: {dest} records={len(members)} raw={human(raw)} "
              f"packed={human(dest.stat().st_size)} verified-listing=ok originals-kept")
        written.append(dest)
    return written


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("command", choices=("index", "archive", "both"))
    ap.add_argument("directory")
    ap.add_argument("--days", type=int, default=7)
    args = ap.parse_args()
    root = Path(args.directory).expanduser()
    if not root.is_dir():
        print(f"not a directory: {root}", file=sys.stderr)
        return 2
    if args.command in ("archive", "both"):
        cmd_archive(root, args.days)
    if args.command in ("index", "both"):
        cmd_index(root)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
