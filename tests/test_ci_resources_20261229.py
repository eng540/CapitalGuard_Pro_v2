"""Reviewer blockers on the CI/resources batch (2026-12-29).

1. The weekly schedule in synthetic-encrypted-pg-recovery.yml runs on the
   default-branch ref, so a concurrency group keyed only by workflow+ref
   is shared with pushes to main and the two cancel each other. The event
   name must be part of the group key.
2. records_index_archive rewrote the monthly archive from scratch, so a
   rerun after a source record was deleted silently dropped the archived
   copy. Reruns must merge: previously archived members survive.
"""
from __future__ import annotations

import hashlib
import importlib.util
import os
import re
import tarfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _group_expression(workflow: str) -> str:
    text = (ROOT / ".github" / "workflows" / workflow).read_text()
    match = re.search(r"^\s*group:\s*(.+)$", text, re.MULTILINE)
    assert match, workflow
    return match.group(1).strip()


def _render_group(expression: str, *, event: str, ref: str, run_id: str) -> str:
    """Evaluate the subset of GitHub expression syntax our groups use."""
    inner = expression.removeprefix("${{").removesuffix("}}").strip()
    # Split literal separators outside ${{ }} segments.
    parts = re.split(r"(\$\{\{.*?\}\})", expression)
    rendered = []
    for part in parts:
        if not part.startswith("${{"):
            rendered.append(part)
            continue
        expr = part[3:-2].strip()
        expr = expr.replace("github.workflow", "'WF'")
        expr = expr.replace("github.event_name", repr(event))
        expr = expr.replace("github.ref", repr(ref))
        expr = expr.replace("github.run_id", repr(run_id))
        expr = expr.replace("&&", " and ").replace("||", " or ")
        rendered.append(str(eval(expr, {"__builtins__": {}}, {})))  # noqa: S307
    assert inner  # expression was present
    return "".join(rendered)


def test_schedule_and_push_to_main_have_distinct_concurrency_groups() -> None:
    expr = _group_expression("synthetic-encrypted-pg-recovery.yml")
    main_ref = "refs/heads/main"
    schedule = _render_group(expr, event="schedule", ref=main_ref, run_id="1")
    push = _render_group(expr, event="push", ref=main_ref, run_id="2")
    assert schedule != push
    # Same event + ref still supersedes itself (the resource rule).
    push_newer = _render_group(expr, event="push", ref=main_ref, run_id="3")
    assert push == push_newer
    schedule_newer = _render_group(expr, event="schedule", ref=main_ref, run_id="4")
    assert schedule == schedule_newer
    # PR and manual dispatch stay isolated too.
    pr = _render_group(expr, event="pull_request", ref="refs/pull/7/merge", run_id="5")
    dispatch = _render_group(expr, event="workflow_dispatch", ref=main_ref, run_id="6")
    dispatch2 = _render_group(expr, event="workflow_dispatch", ref=main_ref, run_id="7")
    assert len({schedule, push, pr, dispatch, dispatch2}) == 5


def _load_archive_tool():
    spec = importlib.util.spec_from_file_location(
        "records_index_archive", ROOT / "scripts" / "records_index_archive.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _old_record(root: Path, name: str, body: str) -> Path:
    path = root / name
    path.write_text(body, encoding="utf-8")
    old = time.time() - 30 * 86400
    os.utime(path, (old, old))
    return path


def test_archive_rerun_after_source_deletion_keeps_archived_record(tmp_path: Path) -> None:
    tool = _load_archive_tool()
    kept = _old_record(tmp_path, "kept.md", "kept body\n")
    _old_record(tmp_path, "deleted-later.md", "archived then deleted\n")

    written = tool.cmd_archive(tmp_path, days=7)
    assert len(written) == 1
    dest = written[0]

    # Source deleted (owner-approved cleanup), a new old record appears in
    # the same month, and the tool reruns.
    (tmp_path / "deleted-later.md").unlink()
    _old_record(tmp_path, "new-old.md", "new body\n")
    # Same month as the first run: force mtimes into the archive's month.
    stamp = kept.stat().st_mtime
    os.utime(tmp_path / "new-old.md", (stamp, stamp))

    written = tool.cmd_archive(tmp_path, days=7)
    assert written == [dest]
    with tarfile.open(dest, "r:gz") as tar:
        names = tar.getnames()
        bodies = {
            name: tar.extractfile(name).read().decode()
            for name in names
            if name != "MANIFEST.sha256"
        }
        manifest = tar.extractfile("MANIFEST.sha256").read().decode()
    assert bodies == {
        "kept.md": "kept body\n",
        "deleted-later.md": "archived then deleted\n",
        "new-old.md": "new body\n",
    }
    for line in manifest.strip().splitlines():
        digest, name = line.split("  ", 1)
        assert digest == hashlib.sha256(bodies[name].encode()).hexdigest()


def test_archive_rerun_updates_changed_source_without_duplicates(tmp_path: Path) -> None:
    tool = _load_archive_tool()
    record = _old_record(tmp_path, "record.md", "version one\n")
    dest = tool.cmd_archive(tmp_path, days=7)[0]
    stamp = record.stat().st_mtime
    record.write_text("version two\n", encoding="utf-8")
    os.utime(record, (stamp, stamp))
    tool.cmd_archive(tmp_path, days=7)
    with tarfile.open(dest, "r:gz") as tar:
        assert tar.getnames().count("record.md") == 1
        assert tar.extractfile("record.md").read().decode() == "version two\n"


def _rewrite_archive(dest: Path, members: dict[str, bytes]) -> None:
    import io

    with tarfile.open(dest, "w:gz") as tar:
        for name, data in sorted(members.items()):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))


def _archive_members(dest: Path) -> dict[str, bytes]:
    with tarfile.open(dest, "r:gz") as tar:
        return {
            name: tar.extractfile(name).read()
            for name in tar.getnames()
        }


def _assert_rerun_refused_and_archive_kept(tmp_path: Path, dest: Path) -> None:
    tool = _load_archive_tool()
    before = dest.read_bytes()
    try:
        tool.cmd_archive(tmp_path, days=7)
    except Exception:
        pass
    else:
        raise AssertionError("corrupt archive was silently accepted")
    assert dest.read_bytes() == before


def test_archive_rerun_refuses_wrong_manifest_hash(tmp_path: Path) -> None:
    tool = _load_archive_tool()
    _old_record(tmp_path, "record.md", "archived body\n")
    dest = tool.cmd_archive(tmp_path, days=7)[0]
    members = _archive_members(dest)
    members["MANIFEST.sha256"] = ("0" * 64 + "  record.md\n").encode()
    _rewrite_archive(dest, members)
    _assert_rerun_refused_and_archive_kept(tmp_path, dest)


def test_archive_rerun_refuses_missing_manifest(tmp_path: Path) -> None:
    tool = _load_archive_tool()
    _old_record(tmp_path, "record.md", "archived body\n")
    dest = tool.cmd_archive(tmp_path, days=7)[0]
    members = _archive_members(dest)
    del members["MANIFEST.sha256"]
    _rewrite_archive(dest, members)
    _assert_rerun_refused_and_archive_kept(tmp_path, dest)


def test_archive_rerun_refuses_corrupt_tar(tmp_path: Path) -> None:
    tool = _load_archive_tool()
    _old_record(tmp_path, "record.md", "archived body\n")
    dest = tool.cmd_archive(tmp_path, days=7)[0]
    dest.write_bytes(b"this is not a gzip tar archive")
    _assert_rerun_refused_and_archive_kept(tmp_path, dest)
