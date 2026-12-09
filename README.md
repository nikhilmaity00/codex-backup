# codex-backup

A small Python CLI for moving **local Codex CLI conversations** between devices. It follows the `agy-backup` workflow: list, backup, inspect, dry-run, restore. Python 3.10+ and the standard library are sufficient.

The ZIP contains `sessions/`, `archived_sessions/`, `session_index.jsonl`, `history.jsonl`, `state_5.sqlite`, and any `thread_history_*.sqlite` databases that exist. SQLite databases are copied through SQLite's online backup API. Every archived file has a SHA-256 checksum in `manifest.json`. Login credentials, configuration, plugins, caches, and other Codex state are excluded.

When restoring to a different `CODEX_HOME`, the tool updates absolute rollout file paths in the restored state database.

## Install

```sh
pip install -e /path/to/codex-backup
```

Or run `python /path/to/codex-backup/codex_backup.py` directly.

## Move chats

Quit Codex on both devices before backup and restore, so session files and databases agree.

```sh
codex-backup list
codex-backup backup ~/codex-chats.zip
codex-backup inspect ~/codex-chats.zip
codex-backup restore ~/codex-chats.zip --dry-run
codex-backup restore ~/codex-chats.zip
codex resume --all
```

Use `--codex-home PATH` before the command to select another Codex data directory. `CODEX_HOME` is also supported.

Restore requires an empty destination. If the destination already has chats, `--replace` moves the **entire** existing Codex home to a timestamped sibling directory before restoring. This does not merge chats from two devices. To preserve both sets, restore into a separate empty directory with `--codex-home`, then access it with `CODEX_HOME` set to that directory.

For example, in Windows PowerShell:

```powershell
codex-backup --codex-home "$HOME\.codex-recovered" restore "$HOME\Downloads\codex-chats.zip"
$env:CODEX_HOME = "$HOME\.codex-recovered"
codex resume --all
```

The separate profile may require signing in again. Close that Codex session and run `Remove-Item Env:CODEX_HOME` to return to the default profile in that PowerShell window. Linux and Windows rollout paths are remapped for the destination OS; original project working directories remain unchanged.

The ZIP contains chat content, paths, and potentially sensitive text from conversations. Store and transfer it privately. A restored session may refer to workspace paths or files that do not exist on the new device; this tool does not copy project files or rewrite session content.

Codex's local data format changes over time. This version covers the session and history storage seen in Codex CLI 0.174.0; check a restored archive with `codex resume --all` on the destination.
