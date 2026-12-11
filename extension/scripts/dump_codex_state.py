"""Print the session metadata required by the extension as JSON."""

import argparse
from contextlib import closing
import json
import os
import re
import sqlite3
from pathlib import Path


THREAD_COLUMNS = (
    "id", "source", "cwd", "rollout_path", "title", "created_at", "updated_at",
    "created_at_ms", "updated_at_ms", "parent_thread_id", "git_branch", "git_sha",
    "project_id", "agent_nickname", "agent_path", "first_user_message", "archived", "archived_at",
)


def columns(conn, table):
    return {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}


def source_parent(source):
    try:
        spawn = json.loads(source)["subagent"]["thread_spawn"]
        return spawn.get("parent_thread_id") if isinstance(spawn, dict) else None
    except (ValueError, TypeError, KeyError):
        return None


def read_state(db):
    with closing(sqlite3.connect(db, timeout=5)) as conn:
        conn.execute("PRAGMA query_only = ON")
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN")
        thread_columns = columns(conn, "threads")
        if "id" not in thread_columns:
            raise ValueError("missing threads table")
        fields = ", ".join(
            field if field in thread_columns else f"NULL AS {field}"
            for field in THREAD_COLUMNS
        )
        parents = {}
        if {"parent_thread_id", "child_thread_id"} <= columns(conn, "thread_spawn_edges"):
            parents = dict(conn.execute(
                "SELECT child_thread_id, parent_thread_id FROM thread_spawn_edges"
            ).fetchall())
        projects = []
        if {"project_id", "path"} <= columns(conn, "project_roots"):
            has_names = {"id", "name"} <= columns(conn, "projects")
            query = "SELECT r.project_id AS id, r.path, NULL AS name FROM project_roots r"
            if has_names:
                query = (
                    "SELECT r.project_id AS id, r.path, p.name FROM project_roots r "
                    "LEFT JOIN projects p ON p.id = r.project_id"
                )
            projects = [dict(row) for row in conn.execute(query)]
        threads = []
        for row in conn.execute(f"SELECT {fields} FROM threads"):
            thread = dict(row)
            thread_id = thread["id"]
            thread["parent_thread_id"] = (
                thread["parent_thread_id"] or parents.get(thread_id) or source_parent(thread["source"])
            )
            if thread["source"] in ("vscode", "exec") or thread["parent_thread_id"]:
                threads.append(thread)
        return threads, projects


def read_thread_names(codex_home, warnings):
    index = codex_home / "session_index.jsonl"
    names = {}
    try:
        with index.open(encoding="utf-8") as lines:
            for line in lines:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if isinstance(row, dict) and isinstance(row.get("id"), str) and isinstance(row.get("thread_name"), str):
                    names[row["id"]] = row["thread_name"]
    except FileNotFoundError:
        pass
    except (OSError, UnicodeError) as exc:
        warnings.append(f"{index.name}: {exc}")
    return names


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--codex-home", type=Path, default=os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    args = parser.parse_args()
    threads, projects, warnings = {}, {}, []
    states = sorted(
        args.codex_home.glob("state_*.sqlite"),
        key=lambda db: (int(re.search(r"\d+$", db.stem).group()) if re.search(r"\d+$", db.stem) else -1, db.name),
    )
    for db in states:
        try:
            state_threads, state_projects = read_state(db)
            for thread in state_threads:
                threads[thread["id"]] = thread
            for project in state_projects:
                projects[(project["id"], project["path"])] = project
        except (sqlite3.Error, ValueError) as exc:
            warnings.append(f"{db.name}: {exc}")
    names = read_thread_names(args.codex_home, warnings)
    print(json.dumps({"threads": list(threads.values()), "projects": list(projects.values()), "threadNames": names, "warnings": warnings}))


if __name__ == "__main__":
    main()
