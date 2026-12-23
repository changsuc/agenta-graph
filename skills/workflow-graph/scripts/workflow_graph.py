#!/usr/bin/env python3
"""
workflow_graph.py — Manage <project>/.agy-codex/workflow.json logical workflow DAGs.

Commands:
  infer     Auto-infer a starter workflow.json from Codex SQLite + session_index + rollouts.
  add-node  Add or upsert a logical workflow node (and optional incoming edges).
  add-edge  Add or upsert a directed edge between two nodes.
  merge     Create/upsert a logical merge/decision node connecting multiple upstream branches.
  update    Update fields on an existing node (summary, title, stage, kind, status, session_id).
  show      Print a concise human-readable view of the project's workflow graph.
  validate  Validate schema, dangling references, and DAG acyclicity.
"""

import argparse
import datetime as dt
import fcntl
import glob
import json
import os
import re
import sqlite3
import sys
from collections import defaultdict, deque
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

NODE_KINDS = ("plan", "session", "merge", "milestone", "ops")
EDGE_KINDS = ("flow", "fork", "merge", "ref", "ops")
NODE_AGENTS = ("codex", "agy")
OUTCOMES = ("in_progress", "merged", "rework", "parked", "abandoned")
REVIEW_VERDICTS = ("pass", "caution", "rework", "override")
TODO_STATUSES = ("todo", "doing", "blocked", "done")
TODO_PRIORITIES = ("P0", "P1", "P2")
COMMANDER_ROLES = ("main", "sub")
COMMANDER_STATUSES = ("active", "retired")
STAGE_PREFIX_RE = re.compile(r"^([a-zA-Z]+\d+)[-_](\d+)\b")
OPS_TITLE_HINTS = (
    "AGENTS.md", "JSON", "排队", "连接", "耗时", "状态检查", "报错", "权限", "环境检查", "debug", "troubleshoot"
)


def now_iso() -> str:
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


def workflow_path(project_dir: str) -> Path:
    return Path(os.path.abspath(project_dir)) / ".agy-codex" / "workflow.json"


def todo_path(project_dir: str) -> Path:
    return Path(os.path.abspath(project_dir)) / ".agy-codex" / "todo.json"


def load_todos(project_dir: str) -> Dict[str, Any]:
    path = todo_path(project_dir)
    if not path.exists():
        return {
            "version": 1,
            "project": os.path.abspath(project_dir),
            "updated_at": now_iso(),
            "items": [],
        }
    with path.open("r", encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict):
        sys.exit(f"ERROR: Invalid JSON object in {path}")
    data.setdefault("version", 1)
    data.setdefault("project", os.path.abspath(project_dir))
    data.setdefault("items", [])
    return data


def save_todos(project_dir: str, data: Dict[str, Any]) -> Path:
    path = todo_path(project_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    data["version"] = 1
    data["project"] = os.path.abspath(project_dir)
    data["updated_at"] = now_iso()
    tmp = path.with_suffix(".json.tmp")
    with tmp.open("w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")
    tmp.replace(path)
    return path


def load_workflow(project_dir: str) -> Dict[str, Any]:
    path = workflow_path(project_dir)
    if not path.exists():
        return {
            "version": 1,
            "project": os.path.abspath(project_dir),
            "updated_at": now_iso(),
            "nodes": [],
            "edges": [],
        }
    with path.open("r", encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict):
        sys.exit(f"ERROR: Invalid JSON object in {path}")
    data.setdefault("version", 1)
    data.setdefault("project", os.path.abspath(project_dir))
    data.setdefault("nodes", [])
    data.setdefault("edges", [])
    return data


def save_workflow(project_dir: str, data: Dict[str, Any]) -> Path:
    path = workflow_path(project_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    data["version"] = 1
    data["project"] = os.path.abspath(project_dir)
    data["updated_at"] = now_iso()
    tmp = path.with_suffix(".json.tmp")
    with tmp.open("w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")
    tmp.replace(path)
    return path


def slugify_id(raw: str, fallback: str = "node") -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_-]+", "-", raw.strip().lower()).strip("-")
    return cleaned[:48] if cleaned else fallback


def find_node(data: Dict[str, Any], key: str) -> Optional[Dict[str, Any]]:
    for n in data["nodes"]:
        if n.get("id") == key or (n.get("session_id") and n.get("session_id") == key):
            return n
    # Prefix match on session_id
    for n in data["nodes"]:
        sid = n.get("session_id") or ""
        if sid and len(key) >= 6 and sid.startswith(key):
            return n
    return None


def parse_phases(raw: Optional[str]) -> Optional[List[int]]:
    if not raw:
        return None
    m = re.fullmatch(r"\s*p?(\d+)(?:\s*[-:,]\s*p?(\d+))?\s*", raw, re.I)
    if not m:
        sys.exit(f"ERROR: Invalid --phases format '{raw}'. Use e.g. '1-2' or '3'.")
    start = int(m.group(1))
    end = int(m.group(2)) if m.group(2) else start
    if start < 1 or end < start:
        sys.exit(f"ERROR: Invalid --phases range '{raw}' (must be >= 1 and start <= end).")
    return [start, end]


def upsert_node(data: Dict[str, Any], node: Dict[str, Any]) -> Dict[str, Any]:
    existing = None
    for n in data["nodes"]:
        if n.get("id") == node["id"]:
            existing = n
            break
    if existing is not None:
        for k, v in node.items():
            if v is not None:
                existing[k] = v
        return existing
    clean = {k: v for k, v in node.items() if v is not None}
    data["nodes"].append(clean)
    return clean


def upsert_edge(data: Dict[str, Any], src: str, dst: str, kind: str = "flow", label: Optional[str] = None) -> Dict[str, Any]:
    if src == dst:
        sys.exit(f"ERROR: Self-loop edge not allowed: {src} -> {dst}")
    for e in data["edges"]:
        if e.get("from") == src and e.get("to") == dst:
            e["kind"] = kind
            if label is not None:
                if label:
                    e["label"] = label
                else:
                    e.pop("label", None)
            return e
    edge: Dict[str, Any] = {"from": src, "to": dst, "kind": kind}
    if label:
        edge["label"] = label
    data["edges"].append(edge)
    return edge


def validate_data(data: Dict[str, Any]) -> Tuple[bool, List[str]]:
    errors: List[str] = []
    nodes = data.get("nodes", [])
    edges = data.get("edges", [])
    if not isinstance(nodes, list) or not isinstance(edges, list):
        return False, ["nodes and edges must be lists"]

    node_ids: Set[str] = set()
    for i, n in enumerate(nodes):
        if not isinstance(n, dict):
            errors.append(f"node[{i}] is not an object")
            continue
        nid = n.get("id")
        if not nid or not isinstance(nid, str):
            errors.append(f"node[{i}] missing string id")
            continue
        if nid in node_ids:
            errors.append(f"duplicate node id: {nid}")
        node_ids.add(nid)
        kind = n.get("kind")
        if kind not in NODE_KINDS:
            errors.append(f"node '{nid}' has invalid kind '{kind}' (expected one of {NODE_KINDS})")
        if not n.get("title"):
            errors.append(f"node '{nid}' missing title")
        agent = n.get("agent")
        if agent is not None and agent not in NODE_AGENTS:
            errors.append(f"node '{nid}' has invalid agent '{agent}' (expected one of {NODE_AGENTS})")
        reviews = n.get("reviews")
        if reviews is not None:
            if not isinstance(reviews, list):
                errors.append(f"node '{nid}' reviews must be a list")
            else:
                for ri, rv in enumerate(reviews):
                    if not isinstance(rv, dict):
                        errors.append(f"node '{nid}' reviews[{ri}] is not an object")
                        continue
                    verdict = rv.get("verdict")
                    if verdict not in REVIEW_VERDICTS:
                        errors.append(
                            f"node '{nid}' reviews[{ri}] has invalid verdict '{verdict}' "
                            f"(expected one of {REVIEW_VERDICTS})"
                        )
                    if not rv.get("summary") or not isinstance(rv.get("summary"), str):
                        errors.append(f"node '{nid}' reviews[{ri}] missing string summary")
        spinoffs = n.get("spinoffs")
        if spinoffs is not None:
            if not isinstance(spinoffs, list):
                errors.append(f"node '{nid}' spinoffs must be a list")
            else:
                for si, sp in enumerate(spinoffs):
                    if not isinstance(sp, dict):
                        errors.append(f"node '{nid}' spinoffs[{si}] is not an object")
                        continue
                    if not sp.get("project") or not isinstance(sp.get("project"), str):
                        errors.append(f"node '{nid}' spinoffs[{si}] missing string project")
                    if sp.get("target_node_id") is not None and not isinstance(sp.get("target_node_id"), str):
                        errors.append(f"node '{nid}' spinoffs[{si}] target_node_id must be a string")

    adj: Dict[str, List[str]] = defaultdict(list)
    indeg: Dict[str, int] = {nid: 0 for nid in node_ids}
    for i, e in enumerate(edges):
        if not isinstance(e, dict):
            errors.append(f"edge[{i}] is not an object")
            continue
        src, dst, kind = e.get("from"), e.get("to"), e.get("kind")
        if src not in node_ids:
            errors.append(f"edge[{i}] references unknown 'from' node: {src}")
        if dst not in node_ids:
            errors.append(f"edge[{i}] references unknown 'to' node: {dst}")
        if src == dst:
            errors.append(f"edge[{i}] self-loop on {src}")
        if kind not in EDGE_KINDS:
            errors.append(f"edge[{i}] ({src}->{dst}) has invalid kind '{kind}' (expected one of {EDGE_KINDS})")
        if src in node_ids and dst in node_ids and kind != "ref":
            adj[src].append(dst)
            indeg[dst] += 1

    # Check DAG acyclicity on non-ref edges
    q = deque([nid for nid, d in indeg.items() if d == 0])
    visited = 0
    while q:
        u = q.popleft()
        visited += 1
        for v in adj[u]:
            indeg[v] -= 1
            if indeg[v] == 0:
                q.append(v)
    if visited < len(node_ids):
        errors.append("non-ref edges contain a cycle")

    commanders = data.get("commanders")
    if commanders is not None:
        if not isinstance(commanders, list):
            errors.append("commanders must be a list")
        else:
            cmd_ids: Set[str] = set()
            active_mains: List[str] = []
            active_owner: Dict[str, str] = {}
            for i, c in enumerate(commanders):
                if not isinstance(c, dict):
                    errors.append(f"commander[{i}] is not an object")
                    continue
                cid = c.get("id")
                if not cid or not isinstance(cid, str):
                    errors.append(f"commander[{i}] missing string id")
                    continue
                if cid in cmd_ids:
                    errors.append(f"duplicate commander id: {cid}")
                cmd_ids.add(cid)
                role = c.get("role", "main")
                status = c.get("status", "active")
                if role not in COMMANDER_ROLES:
                    errors.append(f"commander '{cid}' invalid role '{role}'")
                if status not in COMMANDER_STATUSES:
                    errors.append(f"commander '{cid}' invalid status '{status}'")
                if not c.get("title"):
                    errors.append(f"commander '{cid}' missing title")
                if role == "main" and status == "active":
                    active_mains.append(cid)
                if status == "active":
                    for managed in c.get("manages") or []:
                        if managed in active_owner and active_owner[managed] != cid:
                            errors.append(f"node '{managed}' is managed by multiple active commanders: {active_owner[managed]}, {cid}")
                        active_owner[managed] = cid
            if len(active_mains) > 1:
                errors.append(f"multiple active main commanders: {', '.join(active_mains)}")
            for c in commanders:
                if isinstance(c, dict) and c.get("parent_id") and c["parent_id"] not in cmd_ids:
                    errors.append(f"commander '{c.get('id')}' references unknown parent_id '{c['parent_id']}'")

    origin = data.get("origin")
    if origin is not None:
        if not isinstance(origin, dict):
            errors.append("origin must be an object")
        else:
            if not origin.get("project") or not isinstance(origin.get("project"), str):
                errors.append("origin missing string project")
            if not origin.get("node_id") or not isinstance(origin.get("node_id"), str):
                errors.append("origin missing string node_id")

    return len(errors) == 0, errors


def read_codex_sessions_for_project(project_dir: str, include_archived: bool = False) -> List[Dict[str, Any]]:
    codex_home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    index_titles: Dict[str, str] = {}
    idx_path = codex_home / "session_index.jsonl"
    if idx_path.exists():
        with idx_path.open("r", encoding="utf-8", errors="replace") as f:
            for line in f:
                try:
                    obj = json.loads(line)
                    if isinstance(obj, dict) and obj.get("id") and obj.get("thread_name"):
                        index_titles[obj["id"]] = obj["thread_name"]
                except ValueError:
                    pass

    dbs = sorted(
        codex_home.glob("state_*.sqlite"),
        key=lambda p: (int(re.search(r"\d+$", p.stem).group()) if re.search(r"\d+$", p.stem) else -1, p.name),
    )
    if not dbs:
        return []

    target_norm = os.path.normcase(os.path.realpath(project_dir))
    threads_by_id: Dict[str, Dict[str, Any]] = {}
    for db in dbs:
        con = sqlite3.connect(db, timeout=5)
        try:
            con.execute("PRAGMA query_only = ON")
            con.row_factory = sqlite3.Row
            cols = {r["name"] for r in con.execute("PRAGMA table_info(threads)")}
            has_archived = "archived" in cols
            sql = "SELECT id, cwd, source, created_at, updated_at, title, rollout_path"
            sql += ", archived" if has_archived else ", 0 AS archived"
            sql += " FROM threads WHERE source = 'vscode'"
            for r in con.execute(sql):
                cwd = r["cwd"] or ""
                if not cwd:
                    continue
                if os.path.normcase(os.path.realpath(cwd)) != target_norm:
                    continue
                if not include_archived and r["archived"]:
                    continue
                tname = index_titles.get(r["id"]) or (r["title"] or "").strip()
                if tname == "Guardian review":
                    continue
                threads_by_id[r["id"]] = {
                    "id": r["id"],
                    "title": tname or r["id"][:8],
                    "created_at": r["created_at"] or 0,
                    "updated_at": r["updated_at"] or 0,
                    "rollout_path": r["rollout_path"] or "",
                    "archived": bool(r["archived"]),
                }
        finally:
            con.close()

    sessions = sorted(threads_by_id.values(), key=lambda x: (x["created_at"], x["id"]))
    known_ids = {s["id"] for s in sessions}
    for s in sessions:
        refs: List[str] = []
        turns = 0
        rp = s["rollout_path"]
        if rp and os.path.exists(rp):
            try:
                text = Path(rp).read_text(encoding="utf-8", errors="replace")
                turns = text.count('"task_started"')
                for kid in known_ids:
                    if kid != s["id"] and kid in text:
                        refs.append(kid)
            except OSError:
                pass
        s["refs"] = refs
        s["turns"] = turns
    return sessions


def infer_workflow(project_dir: str, include_archived: bool = False) -> Dict[str, Any]:
    sessions = read_codex_sessions_for_project(project_dir, include_archived=include_archived)
    data = {
        "version": 1,
        "project": os.path.abspath(project_dir),
        "updated_at": now_iso(),
        "nodes": [],
        "edges": [],
    }
    if not sessions:
        return data

    # Classify sessions
    id_to_node_id: Dict[str, str] = {}
    stage_groups: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    mainline: List[Dict[str, Any]] = []
    ops_sessions: List[Dict[str, Any]] = []

    for i, s in enumerate(sessions):
        title = s["title"]
        m = STAGE_PREFIX_RE.match(title)
        if m:
            group_key = m.group(1).upper()
            nid = f"{group_key.lower()}-{m.group(2)}"
            if nid in id_to_node_id.values():
                nid = f"{nid}-{s['id'][:4]}"
            id_to_node_id[s["id"]] = nid
            s["_node_id"] = nid
            s["_stage"] = group_key
            stage_groups[group_key].append(s)
            continue

        is_ops = (
            i > 0
            and s["turns"] <= 4
            and (bool(s["refs"]) or any(h.lower() in title.lower() for h in OPS_TITLE_HINTS))
            and not any(k in title for k in ("方案", "Stage", "实现", "架构", "设计", "原型"))
        )
        nid = f"s-{s['id'][:8]}"
        id_to_node_id[s["id"]] = nid
        s["_node_id"] = nid
        if is_ops:
            ops_sessions.append(s)
        else:
            mainline.append(s)

    # Emit mainline nodes
    last_main_id: Optional[str] = None
    for idx, s in enumerate(mainline):
        nid = s["_node_id"]
        kind = "plan" if idx == 0 else "session"
        stage = "Plan" if idx == 0 else None
        upsert_node(data, {
            "id": nid,
            "kind": kind,
            "title": s["title"],
            "stage": stage,
            "session_id": s["id"],
        })
        # Connect from earliest referenced mainline node or previous mainline node
        parent_id = None
        for r in s["refs"]:
            rnid = id_to_node_id.get(r)
            if rnid and any(n["id"] == rnid for n in data["nodes"]):
                parent_id = rnid
                break
        if parent_id is None and last_main_id is not None:
            parent_id = last_main_id
        if parent_id:
            upsert_edge(data, parent_id, nid, kind="flow")
        last_main_id = nid

    # Emit ops nodes attached to their referenced node (or first mainline)
    for s in ops_sessions:
        nid = s["_node_id"]
        upsert_node(data, {
            "id": nid,
            "kind": "ops",
            "title": s["title"],
            "stage": "Ops",
            "session_id": s["id"],
        })
        anchor = None
        for r in s["refs"]:
            rnid = id_to_node_id.get(r)
            if rnid and any(n["id"] == rnid for n in data["nodes"]):
                anchor = rnid
                break
        if anchor is None and mainline:
            anchor = mainline[0]["_node_id"]
        if anchor:
            upsert_edge(data, anchor, nid, kind="ops", label="排障/辅助")

    # Emit grouped parallel stages (e.g. S1 -> Merge -> S2)
    ordered_groups = sorted(
        stage_groups.items(),
        key=lambda kv: min(x["created_at"] for x in kv[1]),
    )
    anchor_id = last_main_id
    for g_idx, (group_key, members) in enumerate(ordered_groups):
        members_sorted = sorted(members, key=lambda x: (x["title"], x["created_at"]))
        member_ids = []
        for s in members_sorted:
            nid = s["_node_id"]
            member_ids.append(nid)
            upsert_node(data, {
                "id": nid,
                "kind": "session",
                "title": s["title"],
                "stage": group_key,
                "session_id": s["id"],
            })
            if anchor_id:
                upsert_edge(data, anchor_id, nid, kind="fork" if len(members_sorted) > 1 else "flow")

        # If another stage follows, insert a logical merge node between stages
        if g_idx < len(ordered_groups) - 1:
            next_key = ordered_groups[g_idx + 1][0]
            merge_id = f"merge-{group_key.lower()}"
            upsert_node(data, {
                "id": merge_id,
                "kind": "merge",
                "title": f"{group_key} 结论收束 → 启动 {next_key}",
                "stage": "Merge",
                "summary": f"汇总 {group_key} 分支结论并决策进入 {next_key}",
            })
            for mid in member_ids:
                upsert_edge(data, mid, merge_id, kind="merge")
            anchor_id = merge_id
        else:
            anchor_id = member_ids[-1] if member_ids else anchor_id

    return data


def cmd_infer(args: argparse.Namespace) -> None:
    data = infer_workflow(args.project, include_archived=args.include_archived)
    if args.write:
        path = workflow_path(args.project)
        if path.exists() and not args.force:
            sys.exit(f"ERROR: {path} already exists. Pass --force to overwrite.")
        saved = save_workflow(args.project, data)
        print(f"WROTE {saved} ({len(data['nodes'])} nodes, {len(data['edges'])} edges)")
    else:
        print(json.dumps(data, ensure_ascii=False, indent=2))


def cmd_add_node(args: argparse.Namespace) -> None:
    data = load_workflow(args.project)
    node_id = args.id or slugify_id(args.title, fallback=(args.session_id or "node")[:8])
    node = upsert_node(data, {
        "id": node_id,
        "kind": args.kind,
        "title": args.title,
        "agent": args.agent,
        "model": args.model,
        "stage": args.stage,
        "session_id": args.session_id,
        "phases": parse_phases(args.phases),
        "summary": args.summary,
        "outcome": args.outcome,
        "status": args.status,
    })
    for upstream in (args.from_nodes or []):
        ref = find_node(data, upstream)
        if not ref:
            sys.exit(f"ERROR: Upstream node not found: {upstream}")
        upsert_edge(data, ref["id"], node["id"], kind=args.edge_kind, label=args.edge_label)
    ok, errs = validate_data(data)
    if not ok:
        sys.exit("ERROR: Validation failed:\n  - " + "\n  - ".join(errs))
    saved = save_workflow(args.project, data)
    print(f"UPSERT NODE '{node['id']}' ({node['kind']}) in {saved}")


def cmd_add_edge(args: argparse.Namespace) -> None:
    data = load_workflow(args.project)
    src = find_node(data, args.from_node)
    dst = find_node(data, args.to_node)
    if not src:
        sys.exit(f"ERROR: Source node not found: {args.from_node}")
    if not dst:
        sys.exit(f"ERROR: Target node not found: {args.to_node}")
    upsert_edge(data, src["id"], dst["id"], kind=args.kind, label=args.label)
    ok, errs = validate_data(data)
    if not ok:
        sys.exit("ERROR: Validation failed:\n  - " + "\n  - ".join(errs))
    saved = save_workflow(args.project, data)
    print(f"UPSERT EDGE {src['id']} --[{args.kind}]--> {dst['id']} in {saved}")


def cmd_merge(args: argparse.Namespace) -> None:
    data = load_workflow(args.project)
    node_id = args.id or slugify_id(args.title, fallback="merge")
    node = upsert_node(data, {
        "id": node_id,
        "kind": "merge",
        "title": args.title,
        "stage": args.stage or "Merge",
        "session_id": args.session_id,
        "summary": args.summary,
        "status": args.status or "decided",
    })
    for upstream in args.from_nodes:
        ref = find_node(data, upstream)
        if not ref:
            sys.exit(f"ERROR: Upstream node not found: {upstream}")
        upsert_edge(data, ref["id"], node["id"], kind="merge", label=args.edge_label)
    ok, errs = validate_data(data)
    if not ok:
        sys.exit("ERROR: Validation failed:\n  - " + "\n  - ".join(errs))
    saved = save_workflow(args.project, data)
    print(f"MERGED {len(args.from_nodes)} branches -> '{node['id']}' in {saved}")


def graph_ledger_path(project_dir: str) -> Path:
    return Path(os.path.abspath(project_dir)) / ".agy-codex" / "graph.jsonl"


OUTCOME_TO_LEDGER = {
    "in_progress": ("in_progress", "in_progress"),
    "merged": ("merge", "merged"),
    "parked": ("park", "parked"),
    "abandoned": ("abandon", "abandoned"),
    "rework": ("audit", "rework"),
}


def sync_outcome_to_graph_ledger(project_dir: str, node: Dict[str, Any], outcome: str) -> Optional[Path]:
    session_id = node.get("session_id")
    pair = OUTCOME_TO_LEDGER.get(outcome)
    if not session_id or not pair:
        return None
    ev, st = pair
    ledger = graph_ledger_path(project_dir)
    last_event = None
    last_status = None
    rollout_path = ""
    if ledger.exists():
        with ledger.open("r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except Exception:
                    continue
                if rec.get("thread_id") == session_id:
                    last_event = rec.get("event")
                    last_status = rec.get("status")
                    if rec.get("rollout_path"):
                        rollout_path = rec["rollout_path"]
    # Avoid duplicate append when called right after `drive_codex.py mark`
    if last_event == ev and last_status == st:
        return None
    if not rollout_path and node.get("agent") == "agy":
        rollout_path = str(Path.home() / ".gemini" / "antigravity-cli" / "brain" / session_id / ".system_generated" / "logs" / "transcript.jsonl")
    ledger.parent.mkdir(parents=True, exist_ok=True)
    record = {
        "ts": now_iso(),
        "project": os.path.abspath(project_dir),
        "git_branch": "",
        "git_head": "",
        "event": ev,
        "thread_id": session_id,
        "agent": node.get("agent") or "codex",
        **({"model": node["model"]} if node.get("model") else {}),
        "parent_id": "agy-main",
        "branch": session_id[:8],
        "title": (node.get("title") or "")[:80],
        "status": st,
        "summary": node.get("summary") or "",
        "rollout_path": rollout_path,
    }
    with ledger.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")
    return ledger


def cmd_update(args: argparse.Namespace) -> None:
    data = load_workflow(args.project)
    node = find_node(data, args.id)
    if not node:
        sys.exit(f"ERROR: Node not found: {args.id}")
    for field in ("title", "kind", "agent", "model", "stage", "summary", "outcome", "status", "session_id"):
        val = getattr(args, field, None)
        if val is not None:
            node[field] = val
    if args.phases is not None:
        node["phases"] = parse_phases(args.phases)
    ok, errs = validate_data(data)
    if not ok:
        sys.exit("ERROR: Validation failed:\n  - " + "\n  - ".join(errs))
    saved = save_workflow(args.project, data)
    print(f"UPDATED NODE '{node['id']}' in {saved}")
    if args.outcome is not None:
        synced = sync_outcome_to_graph_ledger(args.project, node, args.outcome)
        if synced:
            print(f"SYNCED OUTCOME ({args.outcome}) -> {node['session_id']} in {synced}")


def cmd_audit(args: argparse.Namespace) -> None:
    """Attach an auxiliary blind-review / filter verdict to an existing node without adding a standalone node."""
    data = load_workflow(args.project)
    node = find_node(data, args.node)
    if not node:
        sys.exit(f"ERROR: Node not found: {args.node}")
    reviews: List[Dict[str, Any]] = node.setdefault("reviews", [])
    entry: Dict[str, Any] = {
        "id": args.id or f"rev-{len(reviews) + 1}",
        "verdict": args.verdict,
        "reviewer": (args.reviewer or "agy-blind").strip(),
        "summary": args.summary.strip(),
        "updated_at": now_iso(),
    }
    if args.model:
        entry["model"] = args.model.strip()
    if args.session_id:
        entry["session_id"] = args.session_id.strip()
    if args.replace:
        reviews[:] = [r for r in reviews if r.get("id") != entry["id"]]
    reviews.append(entry)
    ok, errs = validate_data(data)
    if not ok:
        sys.exit("ERROR: Validation failed:\n  - " + "\n  - ".join(errs))
    saved = save_workflow(args.project, data)
    print(f"ATTACHED REVIEW '{entry['id']}' ({entry['verdict']}) -> node '{node['id']}' in {saved}")


def next_sibling_dir_name(parent_dir: str, slug: str) -> str:
    """Compute next sibling sub-project directory name using <NN>-<k>-<slug> auto-increment convention."""
    clean_slug = re.sub(r"[^a-zA-Z0-9_-]+", "-", slug.strip()).strip("-")
    if not clean_slug:
        sys.exit(f"ERROR: Invalid --slug '{slug}'")
    parent_path = Path(os.path.abspath(parent_dir))
    base = parent_path.name
    workspace_root = parent_path.parent
    m = re.match(r"^(\d+(?:-\d+)*)-(.+)$", base)
    prefix = m.group(1) if m else base
    pattern = re.compile(rf"^{re.escape(prefix)}-(\d+)(?:-|$)")
    max_k = 0
    if workspace_root.exists():
        for entry in workspace_root.iterdir():
            hit = pattern.match(entry.name)
            if hit:
                max_k = max(max_k, int(hit.group(1)))
    return f"{prefix}-{max_k + 1}-{clean_slug}"


def cmd_spawn_project(args: argparse.Namespace) -> None:
    """Create (or bind) a sibling sub-project with its own Workflow Map and bidirectional spinoff/origin links."""
    parent_abs = Path(os.path.abspath(args.project))
    parent_data = load_workflow(str(parent_abs))
    src_node = find_node(parent_data, args.from_node)
    if not src_node:
        sys.exit(f"ERROR: Source node not found: {args.from_node}")

    if args.dir_name:
        new_dir_name = args.dir_name.strip()
        if not new_dir_name or "/" in new_dir_name or "\\" in new_dir_name or new_dir_name in (".", ".."):
            sys.exit(f"ERROR: Invalid --dir-name '{args.dir_name}' (must be a single sibling folder name)")
    else:
        if not args.slug:
            sys.exit("ERROR: Provide --slug (or --dir-name) for the new sibling sub-project")
        new_dir_name = next_sibling_dir_name(str(parent_abs), args.slug)

    child_abs = parent_abs.parent / new_dir_name
    child_wf = workflow_path(str(child_abs))
    rel_to_child = f"../{new_dir_name}"
    rel_to_parent = f"../{parent_abs.name}"

    if child_wf.exists() and not args.bind_existing:
        sys.exit(
            f"ERROR: Sub-project workflow already exists at {child_wf}. "
            "Pass --bind-existing to link it without overwriting its nodes."
        )

    child_abs.mkdir(parents=True, exist_ok=True)
    origin_entry: Dict[str, Any] = {
        "project": rel_to_parent,
        "node_id": src_node["id"],
        "label": parent_abs.name,
    }

    if child_wf.exists():
        child_data = load_workflow(str(child_abs))
        child_data["origin"] = origin_entry
        target_node_id = args.root_id or (child_data["nodes"][0]["id"] if child_data["nodes"] else "P0")
    else:
        target_node_id = args.root_id or "P0"
        root_title = (args.title or f"{target_node_id}-{args.slug or new_dir_name}").strip()
        root_node: Dict[str, Any] = {
            "id": target_node_id,
            "kind": "plan",
            "title": root_title,
            "stage": "Plan",
        }
        if args.summary:
            root_node["summary"] = args.summary.strip()
        child_data = {
            "version": 1,
            "project": str(child_abs),
            "origin": origin_entry,
            "nodes": [root_node],
            "edges": [],
        }

    ok_child, errs_child = validate_data(child_data)
    if not ok_child:
        sys.exit("ERROR: Child workflow validation failed:\n  - " + "\n  - ".join(errs_child))
    saved_child = save_workflow(str(child_abs), child_data)

    spinoff_entry: Dict[str, Any] = {
        "project": rel_to_child,
        "label": (args.label or new_dir_name).strip(),
        "target_node_id": target_node_id,
    }
    if args.summary:
        spinoff_entry["summary"] = args.summary.strip()

    spinoffs: List[Dict[str, Any]] = src_node.setdefault("spinoffs", [])
    replaced = False
    for idx, existing in enumerate(spinoffs):
        if isinstance(existing, dict) and existing.get("project") == rel_to_child:
            spinoffs[idx] = spinoff_entry
            replaced = True
            break
    if not replaced:
        spinoffs.append(spinoff_entry)

    ok_parent, errs_parent = validate_data(parent_data)
    if not ok_parent:
        sys.exit("ERROR: Parent workflow validation failed:\n  - " + "\n  - ".join(errs_parent))
    saved_parent = save_workflow(str(parent_abs), parent_data)

    print(f"SPAWNED SUB-PROJECT: {child_abs}")
    print(f"CHILD WORKFLOW: {saved_child}")
    print(f"PARENT WORKFLOW: {saved_parent}")
    print(f"LINKED SPINOFF: {parent_abs.name} ({src_node['id']}) -> {new_dir_name} ({target_node_id})")


def cmd_show(args: argparse.Namespace) -> None:
    path = workflow_path(args.project)
    if not path.exists():
        print(f"(no workflow.json at {path})")
        return
    data = load_workflow(args.project)
    print(f"Workflow: {data.get('project')} ({len(data['nodes'])} nodes, {len(data['edges'])} edges)")
    origin = data.get("origin")
    if isinstance(origin, dict) and origin.get("project"):
        olabel = origin.get("label") or origin.get("project")
        print(f"Origin: <- {olabel} ({origin.get('project')}) @ {origin.get('node_id')}")
    print("\nNodes:")
    for n in data["nodes"]:
        sid = f" session={n['session_id'][:8]}" if n.get("session_id") else ""
        if n.get("agent") and n.get("model"):
            agent = f"[{n['agent']}/{n['model']}] "
        elif n.get("agent"):
            agent = f"[{n['agent']}] "
        else:
            agent = ""
        stage = f"[{n['stage']}] " if n.get("stage") else ""
        reviews = n.get("reviews") or []
        rev_tag = f" [audit:{reviews[-1]['verdict']}×{len(reviews)}]" if reviews else ""
        spinoffs = n.get("spinoffs") or []
        sp_tag = (
            " [spinoff: " + ", ".join(str(s.get("label") or s.get("project")) for s in spinoffs if isinstance(s, dict)) + "]"
            if spinoffs
            else ""
        )
        summary = f" — {n['summary']}" if n.get("summary") else ""
        print(f"  - {n['id']} ({n['kind']}): {agent}{stage}{n['title']}{sid}{rev_tag}{sp_tag}{summary}")
    print("\nEdges:")
    for e in data["edges"]:
        lbl = f" ({e['label']})" if e.get("label") else ""
        print(f"  - {e['from']} --[{e['kind']}]--> {e['to']}{lbl}")


def cmd_validate(args: argparse.Namespace) -> None:
    path = workflow_path(args.project)
    if not path.exists():
        sys.exit(f"ERROR: File not found: {path}")
    data = load_workflow(args.project)
    ok, errs = validate_data(data)
    if not ok:
        print("INVALID:")
        for err in errs:
            print(f"  - {err}")
        sys.exit(1)
    print(f"OK: {path} ({len(data['nodes'])} nodes, {len(data['edges'])} edges)")


def cmd_commander(args: argparse.Namespace) -> None:
    data = load_workflow(args.project)
    commanders: List[Dict[str, Any]] = data.setdefault("commanders", [])
    action = args.commander_cmd

    def node_id(ref: str) -> str:
        matched = find_node(data, ref)
        return matched["id"] if matched else ref

    if action == "list":
        if not commanders:
            print(f"(no commanders in {workflow_path(args.project)})")
            return
        for c in commanders:
            icon = "✦" if c.get("role") == "main" else "✧"
            cid = f" conv={c['conversation_id'][:8]}" if c.get("conversation_id") else ""
            parent = f" <- {c['parent_id']}" if c.get("parent_id") else ""
            manages = c.get("manages") or []
            print(f"  {icon} {c['id']} ({c.get('role')}/{c.get('status')}): {c['title']}{cid}{parent} [manages={len(manages)}]")
        return

    if action == "register":
        existing_ids = {c.get("id") for c in commanders}
        cid = args.id
        if not cid and args.role == "sub" and args.conversation_id:
            cid = next((c["id"] for c in commanders if c.get("role") == "sub" and c.get("conversation_id") == args.conversation_id), None)
        if not cid:
            n = len(commanders) + 1
            while f"cmd-{n}" in existing_ids:
                n += 1
            cid = f"cmd-{n}"
        existing = next((c for c in commanders if c.get("id") == cid), None)
        if args.role == "sub" and existing and existing.get("role") == "main":
            sys.exit(f"ERROR: Commander '{cid}' is already a main commander.")
        parent_id = args.parent
        if args.role == "sub" and not parent_id:
            parent_id = (existing or {}).get("parent_id") or next(
                (c["id"] for c in commanders if c.get("role") == "main" and c.get("status") == "active"), None
            )
        # Auto-retire previous active main commander when registering a new active main commander
        if args.role == "main" and args.status == "active":
            for prev in commanders:
                if prev.get("id") != cid and prev.get("role") == "main" and prev.get("status") == "active":
                    prev["status"] = "retired"
                    if not parent_id:
                        parent_id = prev["id"]
        manages = args.manages
        if manages is None and args.role == "sub" and existing:
            manages = existing.get("manages")
        manages = list(dict.fromkeys(node_id(ref) for ref in (manages or [])))
        # Enforce unique active ownership: transfer claimed nodes from other active commanders
        if args.status == "active" and manages:
            claimed = set(manages)
            for other in commanders:
                if other.get("id") != cid and other.get("status") == "active" and other.get("manages"):
                    other["manages"] = [m for m in other["manages"] if node_id(m) not in claimed]
        entry: Dict[str, Any] = {
            "id": cid,
            "title": args.title.strip(),
            "role": args.role,
            "status": args.status,
            "manages": manages,
        }
        if args.conversation_id:
            entry["conversation_id"] = args.conversation_id.strip()
        if parent_id:
            entry["parent_id"] = parent_id
        if args.summary:
            entry["summary"] = args.summary.strip()
        if existing is not None:
            existing.update(entry)
        else:
            commanders.append(entry)
        ok, errs = validate_data(data)
        if not ok:
            sys.exit("ERROR: Validation failed:\n  - " + "\n  - ".join(errs))
        saved = save_workflow(args.project, data)
        print(f"REGISTERED COMMANDER '{cid}' ({args.role}/{args.status}) in {saved}")
        return

    keep_existing_active = getattr(args, "keep_existing_active", False)
    main_fallback = args.id == "@active-main"
    target = None
    if action == "link" and args.id == "@caller":
        caller = os.environ.get("ANTIGRAVITY_CONVERSATION_ID")
        target = next((c for c in commanders if caller and c.get("conversation_id") == caller and c.get("status") == "active"), None)
        if target is None:
            main_fallback = True
            keep_existing_active = True
    if main_fallback:
        target = next((c for c in commanders if c.get("role") == "main" and c.get("status") == "active"), None)
        if target is None:
            print("(no active main commander to link)")
            return
    elif target is None:
        target = next((c for c in commanders if c.get("id") == args.id), None)
        if target is None:
            matching = [c for c in commanders if c.get("conversation_id") == args.id]
            target = next((c for c in matching if c.get("status") == "active"), matching[0] if matching else None)
        if target is None:
            sys.exit(f"ERROR: Commander not found: {args.id}")

    if action == "retire":
        target["status"] = "retired"
        saved = save_workflow(args.project, data)
        print(f"RETIRED COMMANDER '{target['id']}' in {saved}")
        return

    if action == "link":
        existing_nodes_only = getattr(args, "existing_nodes_only", False)
        resolved_nodes: List[str] = []
        for raw_ref in (args.manages or []):
            matched = find_node(data, raw_ref)
            if matched:
                resolved_nodes.append(matched["id"])
            elif not main_fallback and not existing_nodes_only:
                resolved_nodes.append(raw_ref)
        if keep_existing_active:
            owned = {node_id(ref) for c in commanders if c.get("status") == "active" for ref in (c.get("manages") or [])}
            resolved_nodes = [nid for nid in resolved_nodes if nid not in owned]
        if not resolved_nodes:
            return
        new_nodes = list(dict.fromkeys([node_id(ref) for ref in (target.get("manages") or [])] + resolved_nodes))
        changed = new_nodes != (target.get("manages") or [])
        if target.get("status") == "active":
            claimed = set(resolved_nodes)
            for other in commanders:
                if other.get("id") != target["id"] and other.get("status") == "active" and other.get("manages"):
                    kept = [m for m in other["manages"] if node_id(m) not in claimed]
                    if kept != other["manages"]:
                        changed = True
                        other["manages"] = kept
        if not changed:
            return
        target["manages"] = new_nodes
        ok, errs = validate_data(data)
        if not ok:
            sys.exit("ERROR: Validation failed:\n  - " + "\n  - ".join(errs))
        saved = save_workflow(args.project, data)
        print(f"LINKED {len(resolved_nodes)} node(s) -> commander '{target['id']}' in {saved}")
        return


def cmd_todo(args: argparse.Namespace) -> None:
    data = load_todos(args.project)
    items: List[Dict[str, Any]] = data["items"]
    action = args.todo_cmd

    if action == "list":
        filtered = [it for it in items if not args.status or it.get("status") == args.status]
        if not filtered:
            print(f"(no todos in {todo_path(args.project)})")
            return
        for it in filtered:
            mark = "x" if it.get("status") == "done" else ("~" if it.get("status") == "doing" else ("!" if it.get("status") == "blocked" else " "))
            pri = it.get("priority", "P1")
            node = f" -> node:{it['workflow_node_id']}" if it.get("workflow_node_id") else ""
            note = f" — {it['note']}" if it.get("note") else ""
            print(f"  [{mark}] ({pri}) {it['id']}: {it['title']}{node}{note}")
        return

    if action == "add":
        existing_ids = {it.get("id") for it in items}
        tid = args.id
        if not tid:
            n = len(items) + 1
            while f"todo-{n}" in existing_ids:
                n += 1
            tid = f"todo-{n}"
        now = now_iso()
        item: Dict[str, Any] = {
            "id": tid,
            "title": args.title.strip(),
            "status": args.status,
            "priority": args.priority,
            "created_at": now,
            "updated_at": now,
        }
        if args.node:
            item["workflow_node_id"] = args.node
        if args.session_id:
            item["session_id"] = args.session_id
        if args.note:
            item["note"] = args.note
        items.append(item)
        saved = save_todos(args.project, data)
        print(f"ADDED TODO '{tid}' ({item['priority']}, {item['status']}) in {saved}")
        return

    target = next((it for it in items if it.get("id") == args.id), None)
    if target is None:
        sys.exit(f"ERROR: Todo not found: {args.id}")

    if action == "done":
        target["status"] = "done"
        target["updated_at"] = now_iso()
        saved = save_todos(args.project, data)
        print(f"DONE TODO '{args.id}' in {saved}")
        return

    if action == "update":
        if args.title is not None:
            target["title"] = args.title.strip()
        if args.status is not None:
            target["status"] = args.status
        if args.priority is not None:
            target["priority"] = args.priority
        if args.node is not None:
            if args.node:
                target["workflow_node_id"] = args.node
            else:
                target.pop("workflow_node_id", None)
        if args.session_id is not None:
            if args.session_id:
                target["session_id"] = args.session_id
            else:
                target.pop("session_id", None)
        if args.note is not None:
            if args.note:
                target["note"] = args.note
            else:
                target.pop("note", None)
        target["updated_at"] = now_iso()
        saved = save_todos(args.project, data)
        print(f"UPDATED TODO '{args.id}' in {saved}")
        return

    if action == "rm":
        data["items"] = [it for it in items if it.get("id") != args.id]
        saved = save_todos(args.project, data)
        print(f"REMOVED TODO '{args.id}' in {saved}")
        return


def main() -> None:
    parser = argparse.ArgumentParser(description="Manage .agy-codex/workflow.json logical workflow DAGs.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_inf = sub.add_parser("infer", help="Auto-infer a starter workflow.json from existing Codex sessions")
    p_inf.add_argument("--project", required=True)
    p_inf.add_argument("--write", action="store_true", help="Write to <project>/.agy-codex/workflow.json")
    p_inf.add_argument("--force", action="store_true", help="Overwrite existing workflow.json")
    p_inf.add_argument("--include-archived", action="store_true")
    p_inf.set_defaults(func=cmd_infer)

    p_add = sub.add_parser("add-node", help="Add or upsert a workflow node")
    p_add.add_argument("--project", required=True)
    p_add.add_argument("--id", help="Stable node ID (auto-derived if omitted)")
    p_add.add_argument("--kind", default="session", choices=NODE_KINDS)
    p_add.add_argument("--agent", choices=NODE_AGENTS, help="Executor agent type (codex or agy)")
    p_add.add_argument("--model", help="Optional model identifier (e.g. claude-opus-5-5-medium, gemini-4-neon-high)")
    p_add.add_argument("--title", required=True)
    p_add.add_argument("--stage")
    p_add.add_argument("--session-id")
    p_add.add_argument("--phases", help="Optional 1-based inclusive phase range, e.g. '1-2' or '3'")
    p_add.add_argument("--summary")
    p_add.add_argument("--outcome", choices=OUTCOMES, help="Branch outcome/disposition (e.g. abandoned=dead-end X, parked=paused)")
    p_add.add_argument("--status")
    p_add.add_argument("--from", dest="from_nodes", nargs="+", help="Upstream node ID(s) or session ID(s)")
    p_add.add_argument("--edge-kind", default="flow", choices=EDGE_KINDS)
    p_add.add_argument("--edge-label")
    p_add.set_defaults(func=cmd_add_node)

    p_edge = sub.add_parser("add-edge", help="Add or upsert a directed edge")
    p_edge.add_argument("--project", required=True)
    p_edge.add_argument("--from", dest="from_node", required=True)
    p_edge.add_argument("--to", dest="to_node", required=True)
    p_edge.add_argument("--kind", default="flow", choices=EDGE_KINDS)
    p_edge.add_argument("--label")
    p_edge.set_defaults(func=cmd_add_edge)

    p_merge = sub.add_parser("merge", help="Create/upsert a logical merge/decision node")
    p_merge.add_argument("--project", required=True)
    p_merge.add_argument("--id")
    p_merge.add_argument("--title", required=True)
    p_merge.add_argument("--from", dest="from_nodes", nargs="+", required=True)
    p_merge.add_argument("--stage", default="Merge")
    p_merge.add_argument("--session-id")
    p_merge.add_argument("--summary")
    p_merge.add_argument("--status")
    p_merge.add_argument("--edge-label")
    p_merge.set_defaults(func=cmd_merge)

    p_upd = sub.add_parser("update", help="Update an existing node")
    p_upd.add_argument("--project", required=True)
    p_upd.add_argument("--id", required=True, help="Node ID or bound session ID")
    p_upd.add_argument("--title")
    p_upd.add_argument("--kind", choices=NODE_KINDS)
    p_upd.add_argument("--agent", choices=NODE_AGENTS, help="Executor agent type (codex or agy)")
    p_upd.add_argument("--model", help="Optional model identifier (e.g. claude-opus-5-5-medium, gemini-4-neon-high)")
    p_upd.add_argument("--stage")
    p_upd.add_argument("--summary")
    p_upd.add_argument("--outcome", choices=OUTCOMES, help="Branch outcome/disposition (e.g. abandoned=dead-end X, parked=paused)")
    p_upd.add_argument("--status")
    p_upd.add_argument("--session-id")
    p_upd.add_argument("--phases", help="Optional 1-based inclusive phase range, e.g. '1-2' or '3'")
    p_upd.set_defaults(func=cmd_update)

    p_aud = sub.add_parser(
        "audit",
        help="Attach an auxiliary blind-review/filter tag onto an existing node (no extra flowchart node)",
    )
    p_aud.add_argument("--project", required=True)
    p_aud.add_argument("--node", required=True, help="Target node ID or bound session ID")
    p_aud.add_argument("--verdict", required=True, choices=REVIEW_VERDICTS)
    p_aud.add_argument("--summary", required=True, help="1-sentence plain-language blind-audit finding")
    p_aud.add_argument("--reviewer", default="agy-blind", help="Reviewer label (e.g. agy-blind, claude-opus, codex)")
    p_aud.add_argument("--model", help="Optional reviewer model identifier")
    p_aud.add_argument("--session-id", help="Optional stateless auditor conversation/subagent ID")
    p_aud.add_argument("--id", help="Optional review entry ID (defaults to rev-N)")
    p_aud.add_argument("--replace", action="store_true", help="Replace existing review entry with same --id")
    p_aud.set_defaults(func=cmd_audit)

    p_sp = sub.add_parser(
        "spawn-project",
        help="Create (or bind) an independent sibling sub-project Workflow Map tree linked from a node",
    )
    p_sp.add_argument("--project", required=True, help="Parent project root directory")
    p_sp.add_argument("--from-node", required=True, help="Source node ID (or session ID) in parent workflow")
    p_sp.add_argument("--slug", help="Short sub-project slug (auto-numbered as <NN>-<k>-<slug>)")
    p_sp.add_argument("--dir-name", help="Optional explicit sibling directory name (overrides --slug numbering)")
    p_sp.add_argument("--title", help="Starter root node title in child workflow (default: P0-<slug>)")
    p_sp.add_argument("--root-id", help="Starter root node ID in child workflow (default: P0)")
    p_sp.add_argument("--label", help="Compact badge label shown on parent node (default: sibling directory name)")
    p_sp.add_argument("--summary", help="1-sentence summary for the spinoff sub-project")
    p_sp.add_argument("--bind-existing", action="store_true", help="Link an existing sibling workflow.json without overwriting its nodes")
    p_sp.set_defaults(func=cmd_spawn_project)

    p_show = sub.add_parser("show", help="Display the workflow graph")
    p_show.add_argument("--project", required=True)
    p_show.set_defaults(func=cmd_show)

    p_val = sub.add_parser("validate", help="Validate workflow.json")
    p_val.add_argument("--project", required=True)
    p_val.set_defaults(func=cmd_validate)

    p_todo = sub.add_parser("todo", help="Manage <project>/.agy-codex/todo.json items")
    todo_sub = p_todo.add_subparsers(dest="todo_cmd", required=True)

    pt_list = todo_sub.add_parser("list", help="List project todos")
    pt_list.add_argument("--project", required=True)
    pt_list.add_argument("--status", choices=TODO_STATUSES)
    pt_list.set_defaults(func=cmd_todo)

    pt_add = todo_sub.add_parser("add", help="Add a todo item")
    pt_add.add_argument("--project", required=True)
    pt_add.add_argument("--title", required=True)
    pt_add.add_argument("--id")
    pt_add.add_argument("--priority", default="P1", choices=TODO_PRIORITIES)
    pt_add.add_argument("--status", default="todo", choices=TODO_STATUSES)
    pt_add.add_argument("--node", help="Optional linked workflow node ID")
    pt_add.add_argument("--session-id", help="Optional linked Codex session ID")
    pt_add.add_argument("--note")
    pt_add.set_defaults(func=cmd_todo)

    pt_upd = todo_sub.add_parser("update", help="Update an existing todo item")
    pt_upd.add_argument("--project", required=True)
    pt_upd.add_argument("--id", required=True)
    pt_upd.add_argument("--title")
    pt_upd.add_argument("--priority", choices=TODO_PRIORITIES)
    pt_upd.add_argument("--status", choices=TODO_STATUSES)
    pt_upd.add_argument("--node")
    pt_upd.add_argument("--session-id")
    pt_upd.add_argument("--note")
    pt_upd.set_defaults(func=cmd_todo)

    pt_done = todo_sub.add_parser("done", help="Mark a todo item done")
    pt_done.add_argument("--project", required=True)
    pt_done.add_argument("--id", required=True)
    pt_done.set_defaults(func=cmd_todo)

    pt_rm = todo_sub.add_parser("rm", help="Delete a todo item")
    pt_rm.add_argument("--project", required=True)
    pt_rm.add_argument("--id", required=True)
    pt_rm.set_defaults(func=cmd_todo)

    p_cmd = sub.add_parser("commander", help="Manage Commander (Agy) sessions in workflow.json")
    cmd_sub = p_cmd.add_subparsers(dest="commander_cmd", required=True)

    pc_list = cmd_sub.add_parser("list", help="List commanders")
    pc_list.add_argument("--project", required=True)
    pc_list.set_defaults(func=cmd_commander)

    pc_reg = cmd_sub.add_parser("register", help="Register or hand off a commander session")
    pc_reg.add_argument("--project", required=True)
    pc_reg.add_argument("--title", required=True)
    pc_reg.add_argument("--id")
    pc_reg.add_argument("--conversation-id")
    pc_reg.add_argument("--role", default="main", choices=COMMANDER_ROLES)
    pc_reg.add_argument("--status", default="active", choices=COMMANDER_STATUSES)
    pc_reg.add_argument("--parent", help="Parent commander ID (auto-set on main handoff)")
    pc_reg.add_argument("--manages", nargs="+", help="Workflow node IDs managed by this commander")
    pc_reg.add_argument("--summary")
    pc_reg.set_defaults(func=cmd_commander)

    pc_link = cmd_sub.add_parser("link", help="Link workflow node(s) to a commander (transfers active ownership)")
    pc_link.add_argument("--project", required=True)
    pc_link.add_argument("--id", required=True, help="Commander ID, conversation ID, @active-main, or @caller")
    pc_link.add_argument("--manages", nargs="+", required=True)
    pc_link.add_argument("--keep-existing-active", action="store_true", help="Skip nodes already owned by an active commander")
    pc_link.add_argument("--existing-nodes-only", action="store_true", help="Skip references to nodes not present in the workflow")
    pc_link.set_defaults(func=cmd_commander)

    pc_ret = cmd_sub.add_parser("retire", help="Mark a commander retired")
    pc_ret.add_argument("--project", required=True)
    pc_ret.add_argument("--id", required=True)
    pc_ret.set_defaults(func=cmd_commander)

    args = parser.parse_args()
    # Serialize CLI read-modify-write transactions during parallel dispatch.
    read_only = (
        args.cmd in ("show", "validate")
        or (args.cmd == "infer" and not args.write)
        or (args.cmd == "commander" and args.commander_cmd == "list")
        or (args.cmd == "todo" and args.todo_cmd == "list")
    )
    if read_only:
        args.func(args)
    else:
        lock_path = workflow_path(args.project).with_suffix(".lock")
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        with lock_path.open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            args.func(args)


if __name__ == "__main__":
    main()
