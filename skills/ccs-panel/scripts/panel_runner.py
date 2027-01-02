#!/usr/bin/env python3
"""Plan, execute and collect independent, read-only review committee seats."""

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
import datetime as dt
from email.utils import parsedate_to_datetime
import fcntl
import hashlib
import importlib.util
import json
import math
import os
from pathlib import Path
import random
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid

PRESETS = {
    "light": "1a + 1s + 1n",
    "code": "2s + 2n",
    "std": "1a + 2s + 3n",
    "deep": "2a + 2s + 3n + 2c",
}
MODELS = {
    "astra": ("codex", "gpt-6.3-astra", "high"),
    "sol": ("codex", "gpt-6.2-sol", "xhigh"),
    "neon": ("agy", "Gemini Neon", "high"),
    "carbon": ("agy", "Gemini Carbon", "high"),
    "helium": ("agy", "Gemini Helium", "high"),
}
ALIASES = {"a": "astra", "s": "sol", "n": "neon", "c": "carbon"}
EFFORTS = {"l": "low", "m": "medium", "med": "medium", "h": "high", "xh": "xhigh"}
EFFORT_ORDER = ("low", "medium", "high", "xhigh")
EFFORT_LABELS = {"low": "Low", "medium": "Medium", "high": "High", "xhigh": "XHigh"}
TERM = re.compile(
    r"^([1-9])(?:\*|×|x)?(astra|sol|neon|carbon|helium|[asnc])"
    r"(?:-(low|med|medium|high|xhigh|xh|[lmh]))?$", re.I,
)
TOKEN = re.compile(r"[^\s+,]+")
LENSES = {
    "theory": "Check first principles, mathematical validity, units and limiting cases.",
    "implementation": "Trace execution paths, invariants, edge cases and reproducibility.",
    "evidence": "Audit raw evidence, provenance, metrics, controls and missing observations.",
    "risk": "Challenge assumptions, boundary conditions, failure modes and operational feasibility.",
    "alternatives": "Compare the strongest competing approaches and identify decisive pivot triggers.",
}
AFFINITY = {
    "astra": ("theory", "risk", "evidence", "alternatives", "implementation"),
    "sol": ("implementation", "evidence", "risk", "theory", "alternatives"),
    "neon": ("evidence", "alternatives", "risk", "theory", "implementation"),
    "carbon": ("risk", "alternatives", "evidence", "implementation", "theory"),
    "helium": ("evidence", "implementation", "risk", "alternatives", "theory"),
}
CALIBRATION = {
    "astra": "Make assumptions explicit; test derivations against counterexamples and raw evidence.",
    "sol": "Trace concrete code/data paths; distinguish reproducible failures from hypothetical ones.",
    "agy": "Cross-check broad interpretations against exact raw evidence; avoid persuasive speculation.",
}
BRIEF_TEMPLATE = """# Neutral Review Brief

## User Goal & Hard Constraints
{topic}

## Verified Facts & Raw File Paths
{files}

## Unverified Assumptions
- [Record assumptions and their provenance.]

## Open Questions
- [State unresolved questions neutrally.]

## Acceptance Criteria
- [State measurable pass/fail/stop criteria.]
"""
DIGEST_START = "<!-- DIGEST_START -->"
DIGEST_END = "<!-- DIGEST_END -->"
SCHEMA = (
    "First-Falsify-Then-Verdict: seek counterexamples before deciding. Give a Verdict and its "
    "validity conditions. For each finding use BLOCKER | RISK_WITH_MITIGATION | "
    "NON_BLOCKING_TRADEOFF, confidence VERIFIED | INFERRED | UNVERIFIED, an exact file:line "
    "quote (or explicitly missing evidence), and a falsification condition. Include the strongest "
    "alternative, pivot trigger, and minimal verification with pass/fail/stop criteria."
)
FAILURE_STATES = {"failed", "wall_timeout", "idle_timeout", "interrupted"}
POLL_SECONDS = 0.05


def parse_spec(spec):
    counts = {}
    for token in TOKEN.findall(spec):
        match = TERM.fullmatch(token)
        if not match:
            raise ValueError(f"Invalid seat term: {token!r}")
        count, model, effort = match.groups()
        model = ALIASES.get(model.lower(), model.lower())
        effort = (effort or MODELS[model][2]).lower()
        effort = EFFORTS.get(effort, effort)
        if model == "carbon" and effort == "xhigh":
            raise ValueError("Carbon supports at most high effort")
        key = (model, effort)
        counts[key] = counts.get(key, 0) + int(count)
    if not 1 <= sum(counts.values()) <= 12:
        raise ValueError("Panel must contain 1–12 seats")
    return [(model, effort, counts[model, effort])
            for model in MODELS for effort in EFFORT_ORDER if (model, effort) in counts]


def parse_raw_args(raw):
    """Consume only a leading preset or complete spec tokens; preserve the topic suffix."""
    tokens = list(TOKEN.finditer(raw))
    if not tokens:
        return None, None, ""
    first = tokens[0].group().lower()
    if first in PRESETS:
        end = tokens[0].end()
        spec = None
        preset = first
    else:
        terms = []
        end = 0
        for match in tokens:
            if not TERM.fullmatch(match.group()):
                break
            terms.append(match.group())
            end = match.end()
        spec = " ".join(terms) or None
        preset = None
    suffix = raw[end:]
    # Strip only roster separators; if no roster was consumed, commas and plus signs belong to the topic.
    suffix = suffix.lstrip(" \t\r\n+,") if end else suffix.lstrip()
    if re.match(r"^--(?:\s|$)", suffix):
        suffix = suffix[2:].lstrip()
    return preset, spec, suffix


def make_seats(mix, web):
    seats = []
    for family, effort, count in mix:
        provider, model, _ = MODELS[family]
        if provider == "agy":
            model = f"{model} ({EFFORT_LABELS[effort]})"
        for _ in range(count):
            seats.append({"id": f"seat-{len(seats) + 1:02d}", "family": family,
                          "provider": provider, "model": model, "effort": effort,
                          "unframed_blind": False, "twin_of": None})
    framed = list(seats)
    if len(seats) >= 6:
        blind = next((s for s in reversed(seats) if s["family"] in ("neon", "carbon")), seats[-1])
        blind.update(unframed_blind=True, lens="unframed")
        framed.remove(blind)
    # Establish a diverse set of primary reviewers before assigning extra seats to shared lenses.
    primary = []
    for seat in framed:
        if not any(p["family"] == seat["family"] for p in primary):
            primary.append(seat)
    for seat in framed:
        if len(primary) == len(LENSES):
            break
        if seat not in primary:
            primary.append(seat)
    used = set()
    for seat in primary:
        lens = next(lens for lens in AFFINITY[seat["family"]] if lens not in used)
        seat["lens"] = lens
        used.add(lens)
    for seat in framed:
        if seat in primary:
            continue
        cross_model = [p for p in primary if p["family"] != seat["family"]]
        candidates = cross_model or primary
        twin = min(candidates, key=lambda p: (
            sum(s["twin_of"] == p["id"] for s in seats), AFFINITY[seat["family"]].index(p["lens"])))
        seat.update(lens=twin["lens"], twin_of=twin["id"])
    for seat in seats:
        seat["web_enabled"] = bool(web and (seat["provider"] == "agy" or
                                              seat["lens"] in ("evidence", "alternatives")))
    return seats


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def atomic_json(path, value):
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                     prefix=f".{path.name}.", delete=False) as stream:
        temporary = Path(stream.name)
        try:
            json.dump(value, stream, indent=2, ensure_ascii=False)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


def inside(path, parent):
    return path == parent or parent in path.parents


def run_path(args, project):
    if args.out_dir:
        root = Path(args.out_dir).expanduser().resolve()
        if root == project or root in project.parents:
            raise ValueError("Use a dedicated run directory")
        return root
    artifact = os.environ.get("ANTIGRAVITY_ARTIFACT_DIR")
    parents = ([Path(artifact).expanduser() / "scratch"] if artifact else []) + [Path(tempfile.gettempdir())]
    for parent in parents:
        parent = parent.resolve()
        if inside(parent, project) or any((p / ".git").exists() for p in (parent, *parent.parents)):
            continue
        stamp = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
        return parent / f"ccs_panel_{stamp}_{uuid.uuid4().hex[:6]}"
    raise ValueError("No default artifact directory outside the project Git tree; specify --out-dir")


def goal_from_brief(brief):
    match = re.search(r"(?im)^#{1,6}\s+User Goal(?:\s*&\s*Hard Constraints)?\s*$", brief)
    if not match:
        return ""
    return re.split(r"(?m)^#{1,6}\s+", brief[match.end():], maxsplit=1)[0].strip()


def raw_file_list(files):
    return "\n".join(f"- {file}" for file in files) or "- [No raw files specified.]"


def blind_text(text, root, project):
    roots = {root, root.resolve()}
    outputs = {path / "outputs" for path in roots}
    outputs.update(path.resolve() for path in tuple(outputs))
    forbidden_outputs = {str(path) for path in outputs}
    forbidden_outputs.update(os.path.relpath(path, project) for path in outputs)
    path_end = r"(?=$|[/\s`'\"),;\]<>])"
    if (any(path in text for path in forbidden_outputs) or
            any(re.search(re.escape(str(path)) + r"(?!/inputs" + path_end + ")", text) for path in roots)):
        raise ValueError("Review input contains the run directory path outside inputs/")
    # Validate first: a project-relative snapshot path may itself contain the absolute run path as a suffix.
    # Replace only standalone absolute input paths, keeping existing relative references intact.
    inputs = sorted((str(path / "inputs") for path in roots), key=len, reverse=True)
    pattern = r"(?<![\w./-])(?:" + "|".join(map(re.escape, inputs)) + ")" + path_end
    relative = os.path.relpath(root.resolve() / "inputs", project)
    return re.sub(pattern, lambda _: relative, text)


def review_instructions(seat):
    framing = "Independently identify the most important review questions." if seat["unframed_blind"] else (
        f"Review lens: {seat['lens']}. {LENSES[seat['lens']]}")
    calibration = CALIBRATION.get(seat["family"], CALIBRATION["agy"])
    return (f"You are an independent blind reviewer. {framing} {calibration}\n"
            "Read only the supplied evidence and relevant project source; never discover other "
            "reviewers' material or conversation history. Do not edit files, run SSH, or contact "
            f"other reviewers.\n{SCHEMA}\n")


def unframed_input(manifest):
    return (f"User goal:\n{manifest['topic'] or '[No user goal supplied.]'}\n\n"
            f"Raw file paths:\n{raw_file_list(manifest['files'])}\n")


def codex_prompt(root, manifest, seat, brief):
    evidence = unframed_input(manifest) if seat["unframed_blind"] else brief
    prompt = (review_instructions(seat) +
              f"Open your report with {DIGEST_START} and {DIGEST_END} surrounding a structured "
              "digest of at most 40 lines, beginning with Verdict: <decision>. Follow with details.\n" +
              ("Cached web search is permitted when needed.\n" if seat["web_enabled"] else "No web search.\n") +
              "\n" + evidence + "\n")
    return blind_text(prompt, root, Path(manifest["project"]))


def agy_descriptor(root, manifest, seat):
    evidence = unframed_input(manifest) if seat["unframed_blind"] else (
        f"Read {root / 'inputs' / 'BRIEF.md'} first.\nRaw file paths:\n{raw_file_list(manifest['files'])}\n")
    prompt = (review_instructions(seat) + "Do not explore brain/ or any other review artifacts.\n"
              "Return a structured digest of at most 45 lines via send_message, beginning with Verdict: <decision>.\n" +
              ("Use search_web if needed.\n" if seat["web_enabled"] else "No web search.\n") +
              f"Project source: {manifest['project']}\n{evidence}")
    same_lens = [candidate["id"] for candidate in manifest["seats"]
                 if candidate["provider"] == "agy" and candidate["lens"] == seat["lens"]]
    ordinal = same_lens.index(seat["id"]) + 1
    role = f"Panel {seat['lens'].title()} Reviewer"
    if ordinal > 1:
        role += f" #{ordinal}"
    return {"seat_id": seat["id"], "TypeName": "research", "Model": seat["model"],
            "Role": role, "Prompt": prompt}


def initial_result(seat):
    return dict(seat, status="pending", seconds=0, rc=None, verdict="", digest="", report="", attempt=0)


def print_plan(root, manifest):
    print(f"Roster ({len(manifest['seats'])}): {manifest['roster']}")
    print(f"Run: {root}")
    print(f"Brief: {root / 'inputs' / 'BRIEF.md'}")
    for seat in manifest["seats"]:
        if seat["provider"] == "agy":
            print("Agy dispatch: " + json.dumps(agy_descriptor(root, manifest, seat), ensure_ascii=False))
    print("Plan: " + json.dumps(manifest, ensure_ascii=False, separators=(",", ":")))


def plan(args):
    project = Path(args.project).expanduser().resolve()
    if not project.is_dir():
        raise ValueError(f"Project directory does not exist: {project}")
    preset, spec, topic = args.preset, args.spec, args.topic
    if args.raw_args is not None:
        if topic is not None:
            raise ValueError("Use either --topic or --raw-args")
        if preset is not None or spec is not None:
            topic = args.raw_args.lstrip()
            if re.match(r"^--(?:\s|$)", topic):
                topic = topic[2:].lstrip()
        else:
            preset, spec, topic = parse_raw_args(args.raw_args)
    preset = preset or ("std" if spec is None else None)
    mix = parse_spec(spec if spec is not None else PRESETS[preset])
    root = run_path(args, project)
    inputs, outputs = root / "inputs", root / "outputs"
    files = []
    for raw in args.files:
        path = (project / Path(raw).expanduser()).resolve()
        if not path.exists():
            raise ValueError(f"Raw path does not exist: {path}")
        if inside(path, root) and not inside(path, inputs):
            raise ValueError("Raw inputs cannot reference the run's review artifacts")
        if str(path) not in files:
            files.append(str(path))
    if args.brief:
        brief = Path(args.brief).expanduser().read_text(encoding="utf-8")
        missing = [file for file in files if file not in brief]
        if missing:
            heading = re.search(r"(?im)^#{1,6}\s+Verified Facts & Raw File Paths\s*$", brief)
            additions = "\n" + raw_file_list(missing) + "\n"
            brief = (brief[:heading.end()] + "\n" + additions + brief[heading.end():] if heading else
                     brief.rstrip() + "\n\n## Verified Facts & Raw File Paths\n" + additions)
        if not topic:
            topic = goal_from_brief(brief)
    else:
        brief = BRIEF_TEMPLATE.format(topic=topic or "[State the user goal and hard constraints.]",
                                      files=raw_file_list(files))
    manifest = {"version": 1, "project": str(project), "topic": topic or "", "files": files,
                "preset": preset, "spec": spec, "web": args.web, "timeout": args.timeout,
                "idle_timeout": args.idle_timeout, "jobs": args.jobs,
                "roster": " + ".join(f"{count}×{family}-{effort}" for family, effort, count in mix),
                "seats": make_seats(mix, args.web)}
    # Validate both framed and unframed evidence, including supplied briefs, before creating artifacts.
    blind_text(brief, root, project)
    blind_text(unframed_input(manifest), root, project)
    if outputs.exists() or outputs.is_symlink() or inputs.is_symlink():
        raise ValueError("Run directory already has review outputs or a symlinked inputs directory")
    if not args.dry_run:
        inputs.mkdir(parents=True, exist_ok=True)
        brief_path = inputs / "BRIEF.md"
        if brief_path.is_symlink():
            raise ValueError("BRIEF.md must be a regular file")
        if brief_path.exists() and (not args.brief or Path(args.brief).expanduser().resolve() != brief_path):
            raise ValueError("Existing inputs/BRIEF.md requires --brief pointing to that file")
        outputs.mkdir()
        (outputs / "members").mkdir()
        (outputs / "agy").mkdir()
        (outputs / ".run.lock").touch()
        brief_path.write_text(brief, encoding="utf-8")
        atomic_json(outputs / "manifest.json", manifest)
        atomic_json(outputs / "summary.json", {"version": 1, "brief_sha256": None,
                    "seats": {s["id"]: initial_result(s) for s in manifest["seats"]}})
    print_plan(root, manifest)
    return 0


@contextmanager
def run_lock(root):
    with (root / "outputs" / ".run.lock").open("r+") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ValueError("Panel is already running or being collected") from exc
        yield


def load_run(root):
    outputs = root / "outputs"
    manifest = read_json(outputs / "manifest.json")
    summary = read_json(outputs / "summary.json")
    if (not isinstance(manifest, dict) or not isinstance(summary, dict) or
            manifest.get("version") != 1 or summary.get("version") != 1 or
            not isinstance(manifest.get("seats"), list) or not isinstance(summary.get("seats"), dict)):
        raise ValueError("Unsupported panel manifest or summary version")
    return manifest, summary


def find_codex_bin():
    override = os.environ.get("CODEX_BIN")
    if override:
        binary = shutil.which(os.path.expanduser(override))
        if binary:
            return str(Path(binary).resolve())
    sibling = Path(__file__).resolve().parents[2] / "drive-codex" / "scripts" / "drive_codex.py"
    try:
        spec = importlib.util.spec_from_file_location("panel_drive_codex", sibling)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module.find_codex_bin()
    except (Exception, SystemExit):
        pass
    binary = shutil.which("codex") or "/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex"
    if not os.path.isfile(binary) or not os.access(binary, os.X_OK):
        raise ValueError("Codex binary not found; set CODEX_BIN or install Codex")
    return binary


def codex_argv(binary, manifest, seat, report):
    return [binary, "-a", "never", "exec", "-C", manifest["project"], "-m", seat["model"],
            "--effort", seat["effort"], "--sandbox", "read-only", "--ephemeral", "--skip-git-repo-check",
            "--no-read-memories", "--web-search", "cached" if seat["web_enabled"] else "disabled",
            "--no-subagents", "--disable", "multi_agent_v2", "--json", "--color", "never", "-o", str(report), "-"]


def terminate_group(proc, grace=3.0):
    """Terminate the detached group even if its leader has exited already."""
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except ProcessLookupError:
        proc.poll()
        return
    deadline = time.monotonic() + grace
    while time.monotonic() < deadline:
        proc.poll()
        try:
            os.killpg(proc.pid, 0)
        except ProcessLookupError:
            return
        time.sleep(min(POLL_SECONDS, max(0, deadline - time.monotonic())))
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    proc.wait(timeout=1)


def event_lines(stream, limit=None):
    """Read new complete JSON object lines and retain a partially written tail."""
    count = 0
    while limit is None or count < limit:
        offset = stream.tell()
        line = stream.readline()
        if not line.endswith(b"\n"):
            stream.seek(offset)
            return
        count += 1
        try:
            event = json.loads(line)
        except (ValueError, UnicodeError):
            continue
        if isinstance(event, dict):
            yield event


def event_error(event):
    kind = event.get("type")
    item = event.get("item") or {}
    if kind in ("error", "turn.failed", "thread.failed", "fatal_error"):
        detail = event.get("error") or event.get("message") or event
    elif kind in ("item.completed", "item.failed") and isinstance(item, dict) and item.get("type") == "error":
        detail = item
    else:
        return "", False
    message = detail if isinstance(detail, str) else json.dumps(detail, ensure_ascii=False)
    # Codex emits nonfatal reconnect notices as error events before resuming the stream.
    fatal = not (kind == "error" and (event.get("fatal") is False or
                                      re.match(r"\s*reconnecting\b", message, re.I)))
    # Keep structured error metadata (including Retry-After headers) in the diagnostics.
    return json.dumps(event, ensure_ascii=False), fatal


def drain_events(reader, errors, diagnostics, limit=None):
    seen = False
    for event in event_lines(reader, limit):
        seen = True
        detail, fatal = event_error(event)
        if detail:
            diagnostics.append(detail)
            if fatal:
                errors.append(detail)
    return seen


def extract_digest(report):
    match = re.search(r"(?ms)^[ \t]*" + re.escape(DIGEST_START) + r"[ \t]*\r?\n(.*?)^[ \t]*" +
                      re.escape(DIGEST_END) + r"[ \t]*\r?$", report)
    digest = match.group(1).strip() if match else ""
    verdict = re.search(r"(?im)^\s*(?:[-*]\s+|#{1,6}\s+)?\**Verdict\**\s*:\s*\**([^\n]+)", digest or report)
    if not verdict:
        verdict = re.search(r"(?im)^#{1,6}\s+Verdict\s*\n\s*([^\n]+)", digest or report)
    return digest, verdict.group(1).strip(" *`\t\r") if verdict else ""


def retry_delay(text, retry_index):
    """Return a jittered retry delay only for transient rate limits."""
    permanent = (r"\b(?:401|403)\b|auth(?:entication|orization)?[ _-]?(?:error|failed|failure|required)|"
                 r"unauthorized|forbidden|invalid[ _-]?(?:api[ _-]?key|model|auth|credential|token)|"
                 r"model[ _-]?(?:not[ _-]?found|unavailable|not[ _-]?supported)|"
                 r"model[^\n]{0,100}(?:does not exist|not found|not supported|unavailable)|"
                 r"quota|billing[ _-]?(?:hard[ _-]?)?limit|insufficient[ _-]?(?:credits|funds)|"
                 r"unsupported[ _-]?model|access[ _-]?denied")
    transient = r"\b429\b|rate[ _-]?limit|too many requests"
    if re.search(permanent, text, re.I) or not re.search(transient, text, re.I):
        return None
    delay = (2 ** retry_index) + random.uniform(0, 0.25)
    for match in re.finditer(r"retry[-_ ]after[\"']?\s*[:=]\s*[\"']?([^\r\n\"'}]+)", text, re.I):
        value = match.group(1).strip()
        numeric = re.match(r"\d+(?:\.\d+)?", value)
        if numeric:
            delay = max(delay, float(numeric.group()))
        else:
            try:
                delay = max(delay, parsedate_to_datetime(value).timestamp() - time.time())
            except (TypeError, ValueError, OverflowError):
                continue
    return delay


def next_attempt(root, seat):
    member = root / "outputs" / "members" / seat["id"]
    member.mkdir(exist_ok=True)
    attempts = [int(path.name[8:]) for path in member.iterdir()
                if path.is_dir() and re.fullmatch(r"attempt-\d+", path.name)]
    number = max(attempts, default=0) + 1
    attempt = member / f"attempt-{number:03d}"
    attempt.mkdir()
    return number, attempt


def run_attempt(root, manifest, seat, binary, prompt, deadline, stop):
    number, attempt = next_attempt(root, seat)
    report = attempt / "report.md"
    prompt_path = attempt / "prompt.md"
    events_path = attempt / "events.jsonl"
    stderr_path = attempt / "stderr.log"
    prompt_path.write_text(prompt, encoding="utf-8")
    report.touch()
    started = time.monotonic()
    status, rc, errors, diagnostics = "failed", None, [], []
    cleanup_failed = False
    with prompt_path.open("rb") as stdin, events_path.open("wb") as stdout, stderr_path.open("wb") as stderr:
        proc = None
        try:
            if stop.is_set():
                status = "interrupted"
            elif started >= deadline:
                status = "wall_timeout"
            else:
                proc = subprocess.Popen(codex_argv(binary, manifest, seat, report), shell=False,
                                        stdin=stdin, stdout=stdout, stderr=stderr, start_new_session=True)
                last_event = time.monotonic()
                with events_path.open("rb") as reader:
                    while True:
                        if drain_events(reader, errors, diagnostics, limit=256):
                            last_event = time.monotonic()
                        rc = proc.poll()
                        now = time.monotonic()
                        if stop.is_set():
                            status = "interrupted"
                        elif now >= deadline:
                            status = "wall_timeout"
                        elif rc is not None:
                            # A final event may have arrived between the tail read and poll().
                            drain_events(reader, errors, diagnostics)
                            if rc == 0 and not errors and report.is_file() and report.read_text(encoding="utf-8", errors="replace").strip():
                                status = "succeeded"
                            else:
                                status = "failed"
                        elif manifest["idle_timeout"] and now - last_event >= manifest["idle_timeout"]:
                            status = "idle_timeout"
                        else:
                            stop.wait(POLL_SECONDS)
                            continue
                        break
        except OSError as exc:
            errors.append(str(exc))
            diagnostics.append(str(exc))
        finally:
            if proc is not None:
                try:
                    terminate_group(proc)
                except (OSError, subprocess.TimeoutExpired) as exc:
                    cleanup_failed = True
                    errors.append(f"Process group cleanup: {exc}")
                    if status == "succeeded":
                        status = "failed"
                rc = proc.poll()
    report_text = report.read_text(encoding="utf-8", errors="replace") if report.is_file() else ""
    digest, verdict = extract_digest(report_text)
    result = dict(initial_result(seat), status=status, seconds=round(time.monotonic() - started, 3),
                  rc=rc, digest=digest, verdict=verdict, report=str(report), attempt=number,
                  error="\n".join(errors), cleanup_failed=cleanup_failed)
    if status == "failed" and not errors:
        result["error"] = "Empty report" if rc == 0 else f"Codex exit code: {rc}"
    atomic_json(attempt / "result.json", result)
    diagnostics.append(stderr_path.read_text(encoding="utf-8", errors="replace"))
    return result, "\n".join(diagnostics)


def run_seat(root, manifest, seat, binary, prompt, stop):
    started = time.monotonic()
    deadline = started + manifest["timeout"]
    for retry_index in range(3):
        result, diagnostics = run_attempt(root, manifest, seat, binary, prompt, deadline, stop)
        if (result["status"] not in ("failed", "idle_timeout") or result["cleanup_failed"] or
                retry_index == 2 or stop.is_set()):
            break
        delay = retry_delay(diagnostics, retry_index)
        if delay is None or delay >= deadline - time.monotonic():
            break
        if stop.wait(delay):
            result = dict(result, status="interrupted")
            break
    return dict(result, seconds=round(time.monotonic() - started, 3), auto_retries=retry_index)


def print_status(summary):
    if not isinstance(summary, dict) or not isinstance(summary.get("seats"), dict):
        raise ValueError("Invalid panel summary")
    print("ID | Model | Status | Sec | RC | Verdict | Report")
    for result in summary["seats"].values():
        fields = (result["id"], result["model"], result["status"], result["seconds"],
                  result["rc"] if result["rc"] is not None else "-", result["verdict"] or "-", result["report"] or "-")
        print(" | ".join(" ".join(str(field).splitlines()) for field in fields))


def exit_for(results):
    succeeded = sum(result["status"] == "succeeded" for result in results)
    return 0 if succeeded == len(results) else (3 if succeeded else 1)


def run_codex(args, root):
    with run_lock(root):
        manifest, summary = load_run(root)
        codex = [seat for seat in manifest["seats"] if seat["provider"] == "codex"]
        if args.command == "retry":
            if args.seat:
                targets = [s for s in codex if s["id"] == args.seat]
                if not targets:
                    raise ValueError(f"Not a Codex seat: {args.seat}")
            else:
                targets = [s for s in codex if summary["seats"][s["id"]]["status"] in FAILURE_STATES]
        else:
            targets = [s for s in codex if summary["seats"][s["id"]]["status"] != "succeeded"]
        if not targets:
            print_status(summary)
            return 0
        brief_bytes = (root / "inputs" / "BRIEF.md").read_bytes()
        checksum = hashlib.sha256(brief_bytes).hexdigest()
        if summary["brief_sha256"] not in (None, checksum):
            raise ValueError("Frozen BRIEF.md has changed; restore the original before resuming")
        brief = brief_bytes.decode("utf-8")
        prompts = {s["id"]: codex_prompt(root, manifest, s, brief) for s in targets}
        binary = find_codex_bin()
        summary["brief_sha256"] = checksum
        outputs = root / "outputs"
        atomic_json(outputs / "summary.json", summary)
        stop = threading.Event()
        received = []

        def on_signal(signum, _frame):
            if not received:
                received.append(signum)
            # Workers own their child groups and always terminate them in finally.
            stop.set()

        handlers = {sig: signal.signal(sig, on_signal) for sig in (signal.SIGINT, signal.SIGTERM)}
        results = []
        try:
            with ThreadPoolExecutor(max_workers=manifest["jobs"]) as pool:
                futures = {pool.submit(run_seat, root, manifest, s, binary, prompts[s["id"]], stop): s
                           for s in targets}
                for future in as_completed(futures):
                    seat = futures[future]
                    try:
                        result = future.result()
                    except Exception as exc:
                        result = dict(initial_result(seat), status="failed", error=str(exc))
                    summary["seats"][seat["id"]] = result
                    results.append(result)
                    atomic_json(outputs / "summary.json", summary)
        finally:
            for sig, handler in handlers.items():
                signal.signal(sig, handler)
        print_status(summary)
        return 128 + received[0] if received else exit_for(results)


def decode_arg_str(value):
    if not isinstance(value, str):
        return ""
    value = value.strip()
    if len(value) >= 2 and value.startswith('"') and value.endswith('"'):
        try:
            decoded = json.loads(value)
        except ValueError:
            pass
        else:
            if isinstance(decoded, str):
                return decoded.strip()
    return value


def transcript_digest(path):
    """Prefer the last model send_message payload; fall back to final assistant prose."""
    sent, final = "", ""
    with path.open("rb") as stream:
        for line in stream:
            try:
                event = json.loads(line)
            except (ValueError, UnicodeError):
                continue
            if not isinstance(event, dict):
                continue
            kind = str(event.get("type", "")).upper()
            if kind != "PLANNER_RESPONSE" and event.get("role") != "assistant" and event.get("source") != "MODEL":
                continue
            calls = event.get("tool_calls") or []
            if kind == "TOOL_CALL":
                calls = [event]
            for call in calls:
                if not isinstance(call, dict):
                    continue
                call = call.get("function") or call
                if call.get("name") != "send_message":
                    continue
                args = call.get("args", call.get("arguments", {}))
                if isinstance(args, str):
                    try:
                        args = json.loads(args)
                    except ValueError:
                        continue
                if isinstance(args, dict):
                    message = args.get("Message") or args.get("message") or args.get("Content") or args.get("content")
                else:
                    message = args
                message = decode_arg_str(message)
                if message:
                    sent = message
            if kind == "PLANNER_RESPONSE" or event.get("role") == "assistant":
                content = event.get("content") or event.get("response")
                if isinstance(content, str) and content.strip():
                    final = content.strip()
    return sent or final


def find_transcript(home, cid):
    homes = [Path(home).expanduser()] if home else [
        Path(os.environ.get("AGY_APP_HOME") or Path.home() / ".gemini" / "antigravity"),
        Path(os.environ.get("AGY_CLI_HOME") or os.environ.get("AGY_HOME") or Path.home() / ".gemini" / "antigravity-cli"),
    ]
    for base in homes:
        for parent in (base / "brain" / cid, base / cid):
            for name in ("transcript_full.jsonl", "transcript.jsonl"):
                for directory in (parent / ".system_generated" / "logs", parent):
                    path = directory / name
                    if path.is_file():
                        return path
    return None


def collect(args, root):
    with run_lock(root):
        manifest, summary = load_run(root)
        seats = summary["seats"]
        mappings = {}
        for mapping in args.agy_seat:
            seat_id, sep, cid = mapping.partition("=")
            if (not sep or not re.fullmatch(r"[A-Za-z0-9_-]+", cid) or seat_id in mappings or
                    seat_id not in seats or seats[seat_id]["provider"] != "agy"):
                raise ValueError(f"Invalid or duplicate Agy seat mapping: {mapping!r}")
            mappings[seat_id] = cid
        outputs = root / "outputs"
        for seat_id, result in seats.items():
            if result["provider"] != "agy":
                continue
            report = outputs / "agy" / f"{seat_id}.md"
            cid = mappings.get(seat_id)
            if cid:
                path = find_transcript(args.agy_home, cid)
                digest = transcript_digest(path) if path else ""
            elif report.is_file():
                digest = report.read_text(encoding="utf-8").strip()
            else:
                continue
            if digest:
                if cid:
                    report.write_text(digest + "\n", encoding="utf-8")
                block, verdict = extract_digest(digest)
                seats[seat_id].update(status="succeeded", digest=block or digest, verdict=verdict,
                                      report=str(report), error="")
            else:
                seats[seat_id].update(status="failed", digest="", verdict="", report="",
                                      error="Transcript or final digest missing")
            if cid:
                seats[seat_id]["conversation_id"] = cid
            atomic_json(outputs / "summary.json", summary)
        sections = ["# Panel Synthesis Input", f"User goal: {manifest['topic']}",
                    "Verify every BLOCKER against raw files; disclose missing seats and resolve dissent claim by claim."]
        for seat in manifest["seats"]:
            result = seats[seat["id"]]
            sections.append(f"## {seat['id']} | {seat['model']} | {seat['lens']} | {result['status']}\n"
                            f"Verdict: {result['verdict'] or '[missing]'}\n"
                            f"Report: {result['report'] or '[missing]'}\n\n"
                            f"{result['digest'] or '[No structured digest available.]'}")
        synthesis = outputs / "SYNTHESIS_INPUT.md"
        synthesis.write_text("\n\n".join(sections) + "\n", encoding="utf-8")
        print_status(summary)
        print(f"Synthesis: {synthesis}")
        return exit_for(list(seats.values()))


def positive_number(raw):
    number = float(raw)
    if not math.isfinite(number) or number <= 0:
        raise argparse.ArgumentTypeError("must be a finite positive number")
    return number


def nonnegative_number(raw):
    number = float(raw)
    if not math.isfinite(number) or number < 0:
        raise argparse.ArgumentTypeError("must be a finite nonnegative number")
    return number


def positive_int(raw):
    number = int(raw)
    if number < 1:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return number


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("plan", allow_abbrev=False)
    p.add_argument("--project", required=True)
    mix = p.add_mutually_exclusive_group()
    mix.add_argument("--preset", choices=PRESETS)
    mix.add_argument("--spec")
    p.add_argument("--raw-args")
    p.add_argument("--topic")
    p.add_argument("--out-dir")
    p.add_argument("--brief")
    p.add_argument("--files", nargs="+", action="extend", default=[])
    p.add_argument("--web", action="store_true")
    p.add_argument("--timeout", type=positive_number, default=1800)
    p.add_argument("--idle-timeout", type=nonnegative_number, default=600)
    p.add_argument("--jobs", type=positive_int, default=3)
    p.add_argument("--dry-run", action="store_true")
    for command in ("run-codex", "status", "retry", "collect"):
        p = sub.add_parser(command, allow_abbrev=False)
        p.add_argument("--run-dir", required=True)
        if command == "retry":
            selection = p.add_mutually_exclusive_group()
            selection.add_argument("--failed", action="store_true")
            selection.add_argument("--seat")
        elif command == "collect":
            p.add_argument("--agy-seat", nargs="+", action="extend", default=[], metavar="ID=CID")
            p.add_argument("--agy-home")
    args = parser.parse_args(argv)
    try:
        if args.command == "plan":
            return plan(args)
        root = Path(args.run_dir).expanduser().resolve()
        if args.command == "status":
            print_status(read_json(root / "outputs" / "summary.json"))
            return 0
        if args.command == "collect":
            return collect(args, root)
        return run_codex(args, root)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
