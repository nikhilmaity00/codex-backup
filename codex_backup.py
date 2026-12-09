#!/usr/bin/env python3
"""Portable, credential-free snapshots of local Codex CLI conversations."""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import zipfile
from contextlib import closing
from pathlib import Path, PurePosixPath, PureWindowsPath

VERSION = 1
MANIFEST = "manifest.json"
FILE_NAMES = {"session_index.jsonl", "history.jsonl", "state_5.sqlite"}
DIR_NAMES = {"sessions", "archived_sessions"}
DB_PATTERN = re.compile(r"thread_history_[0-9]+\.sqlite\Z")


def codex_home(value: str | None) -> Path:
    return Path(value or os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser().resolve()


def allowed(name: str) -> bool:
    p = PurePosixPath(name)
    if not name or name.startswith("/") or "\\" in name or any(x in {"", ".", ".."} for x in name.split("/")):
        return False
    return (len(p.parts) == 1 and (name in FILE_NAMES or bool(DB_PATTERN.fullmatch(name)))) or (
        len(p.parts) > 1 and p.parts[0] in DIR_NAMES
    )


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def source_files(root: Path) -> list[tuple[str, Path]]:
    found = []
    for name in sorted(FILE_NAMES):
        path = root / name
        if path.is_file() and not path.is_symlink():
            found.append((name, path))
    for path in sorted(root.glob("thread_history_*.sqlite")):
        if DB_PATTERN.fullmatch(path.name) and path.is_file() and not path.is_symlink():
            found.append((path.name, path))
    for dirname in sorted(DIR_NAMES):
        parent = root / dirname
        if parent.is_symlink():
            raise ValueError(f"Refusing symlinked directory: {parent}")
        if parent.is_dir():
            for path in sorted(parent.rglob("*")):
                if path.is_symlink():
                    raise ValueError(f"Refusing symlinked session file: {path}")
                if path.is_file():
                    name = path.relative_to(root).as_posix()
                    if not allowed(name):
                        raise ValueError(f"Unexpected session path: {name}")
                    found.append((name, path))
    return found


def sqlite_snapshot(path: Path) -> bytes:
    with tempfile.TemporaryDirectory() as temp:
        dst = Path(temp) / "snapshot.sqlite"
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as src:
            with closing(sqlite3.connect(dst)) as out:
                src.backup(out)
        return dst.read_bytes()


def backup(root: Path, archive: Path) -> None:
    if not root.is_dir():
        raise ValueError(f"Codex home does not exist: {root}")
    files = source_files(root)
    if not any(name.startswith("sessions/") or name.startswith("archived_sessions/") for name, _ in files):
        if not any(DB_PATTERN.fullmatch(name) for name, _ in files):
            raise ValueError("No Codex conversations found")
    archive = archive.expanduser().resolve()
    archive.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=".codex-backup-", suffix=".zip", dir=archive.parent)
    os.close(fd)
    temp = Path(temp_name)
    try:
        records = {}
        with zipfile.ZipFile(temp, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as out:
            for name, path in files:
                data = sqlite_snapshot(path) if name.endswith(".sqlite") else path.read_bytes()
                records[name] = {"size": len(data), "sha256": digest(data)}
                out.writestr(name, data)
            manifest = {
                "format_version": VERSION,
                "created_at": dt.datetime.now(dt.timezone.utc).isoformat(),
                "source_home": str(root),
                "files": records,
            }
            out.writestr(MANIFEST, json.dumps(manifest, indent=2, sort_keys=True) + "\n")
        os.replace(temp, archive)
    finally:
        temp.unlink(missing_ok=True)
    print(f"Backed up {len(files)} files to {archive}")


def inspect(archive: Path) -> tuple[dict, list[tuple[str, bytes]]]:
    entries = []
    with zipfile.ZipFile(archive) as source:
        infos = source.infolist()
        names = [i.filename for i in infos]
        if len(names) != len(set(names)) or names.count(MANIFEST) != 1:
            raise ValueError("Archive has duplicate or missing manifest entries")
        for info in infos:
            if info.is_dir() or (info.external_attr >> 16) & 0o170000 == 0o120000:
                raise ValueError(f"Archive contains a directory or symlink: {info.filename}")
            if info.filename != MANIFEST and not allowed(info.filename):
                raise ValueError(f"Unsafe or unexpected archive path: {info.filename}")
        manifest = json.loads(source.read(MANIFEST))
        if (manifest.get("format_version") != VERSION or not isinstance(manifest.get("files"), dict)
                or not isinstance(manifest.get("created_at"), str)
                or not isinstance(manifest.get("source_home"), str)):
            raise ValueError("Unsupported archive manifest")
        records = manifest["files"]
        if set(records) != set(names) - {MANIFEST}:
            raise ValueError("Manifest file list does not match archive")
        for name in sorted(records):
            record = records[name]
            if not isinstance(record, dict) or not isinstance(record.get("size"), int) or not isinstance(record.get("sha256"), str):
                raise ValueError(f"Invalid manifest record: {name}")
            data = source.read(name)
            if len(data) != record["size"] or digest(data) != record["sha256"]:
                raise ValueError(f"Checksum mismatch: {name}")
            entries.append((name, data))
    return manifest, entries


def remap_rollout_paths(database: Path, source_home: str, target: Path) -> None:
    """Keep SQLite's rollout pointers valid after moving CODEX_HOME."""
    if not database.exists() or source_home == str(target):
        return
    # Interpret paths using the source OS, not the machine doing the restore.
    source_path = PureWindowsPath if PureWindowsPath(source_home).drive else PurePosixPath
    old = source_path(source_home)
    with closing(sqlite3.connect(database)) as conn, conn:
        try:
            rows = conn.execute("SELECT id, rollout_path FROM threads WHERE rollout_path IS NOT NULL").fetchall()
        except sqlite3.OperationalError:
            return
        for thread_id, rollout_path in rows:
            try:
                relative = source_path(rollout_path).relative_to(old)
            except ValueError:
                continue
            if relative.parts and allowed(relative.as_posix()):
                conn.execute("UPDATE threads SET rollout_path = ? WHERE id = ?", (str(target.joinpath(*relative.parts)), thread_id))


def restore(archive: Path, target: Path, replace: bool, dry_run: bool) -> None:
    manifest, entries = inspect(archive)
    target = target.expanduser().absolute()
    if target.is_symlink():
        raise ValueError(f"Refusing symlinked target: {target}")
    occupied = target.exists() and any(target.iterdir())
    if occupied and not replace:
        raise ValueError(
            f"Target is not empty: {target}. Restore to a separate empty directory using "
            "--codex-home PATH before 'restore', or use --replace to move the entire existing "
            "Codex home aside (including settings and login). Restore does not merge conversations."
        )
    print(f"Archive: {len(entries)} files, created {manifest['created_at']}")
    print(f"Target: {target}")
    if dry_run:
        print("Dry run: no files changed")
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix=".codex-restore-", dir=target.parent))
    previous = None
    try:
        for name, data in entries:
            path = stage.joinpath(*PurePosixPath(name).parts)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        remap_rollout_paths(stage / "state_5.sqlite", manifest["source_home"], target)
        if target.exists():
            if occupied:
                previous = target.with_name(target.name + ".before-restore-" + dt.datetime.now().strftime("%Y%m%d-%H%M%S"))
                if previous.exists():
                    raise ValueError(f"Safety copy already exists: {previous}")
                target.rename(previous)
            else:
                target.rmdir()
        try:
            stage.rename(target)
        except Exception:
            if previous is not None:
                previous.rename(target)
            raise
    finally:
        if stage.exists():
            shutil.rmtree(stage)
    print(f"Restored to {target}")
    if previous is not None:
        print(f"Previous Codex home preserved at {previous}")


def list_local(root: Path) -> None:
    files = source_files(root) if root.is_dir() else []
    rollouts = [name for name, _ in files if name.endswith(".jsonl") and name.startswith(("sessions/", "archived_sessions/"))]
    print(f"Codex home: {root}")
    print(f"Session files: {len(rollouts)}")
    print(f"History databases: {sum(bool(DB_PATTERN.fullmatch(name)) for name, _ in files)}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--codex-home", help="Codex data directory (default: CODEX_HOME or ~/.codex)")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("list", help="Count local session files")
    b = commands.add_parser("backup", help="Create a checksummed ZIP snapshot")
    b.add_argument("archive", nargs="?", help="Output ZIP path")
    i = commands.add_parser("inspect", help="Verify and summarize an archive")
    i.add_argument("archive")
    r = commands.add_parser("restore", help="Restore to an empty Codex home")
    r.add_argument("archive")
    r.add_argument("--dry-run", action="store_true")
    r.add_argument("--replace", action="store_true", help="Move existing Codex home aside before restoring")
    args = parser.parse_args(argv)
    root = codex_home(args.codex_home)
    try:
        if args.command == "list":
            list_local(root)
        elif args.command == "backup":
            name = args.archive or f"codex-backup-{dt.datetime.now().strftime('%Y%m%d-%H%M%S')}.zip"
            backup(root, Path(name))
        elif args.command == "inspect":
            manifest, entries = inspect(Path(args.archive).expanduser())
            print(f"Verified {len(entries)} files from {manifest['created_at']}")
        else:
            restore(Path(args.archive).expanduser(), root, args.replace, args.dry_run)
    except (OSError, ValueError, sqlite3.Error, zipfile.BadZipFile, json.JSONDecodeError) as exc:
        print(f"codex-backup: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
