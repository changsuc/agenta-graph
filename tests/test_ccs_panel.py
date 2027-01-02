"""Offline committee planning, isolation, process lifecycle and collection tests."""

import importlib.util
import json
import os
from pathlib import Path
import re
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
SKILL = REPO / "skills" / "ccs-panel"
SCRIPT = SKILL / "scripts" / "panel_runner.py"
module_spec = importlib.util.spec_from_file_location("panel_runner", SCRIPT)
panel = importlib.util.module_from_spec(module_spec)
module_spec.loader.exec_module(panel)

FAKE_CODEX = r'''#!/usr/bin/env python3
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

args = sys.argv[1:]
report = Path(args[args.index("-o") + 1])
attempt = report.parent
seat = attempt.parent.name
mode = json.loads(os.environ.get("PANEL_FAKE_MODES", "{}")).get(seat, "pass")
(attempt / "argv.json").write_text(json.dumps(args))
(attempt / "received.md").write_text(sys.stdin.read())
(attempt / "pid").write_text(str(os.getpid()))

def event(kind="item.completed", **kwargs):
    print(json.dumps(dict(type=kind, **kwargs)), flush=True)

def write_report(verdict="PASS"):
    report.write_text("<!-- DIGEST_START -->\nVerdict: " + verdict + "\n"
                      "VERIFIED raw.csv:1 quote; falsify with test\n<!-- DIGEST_END -->\nLong details here.\n")

if mode == "slow-pass":
    time.sleep(0.65)
if mode == "fail":
    write_report("REWORK")
    event("turn.failed", error={"message": "deterministic failure"})
    sys.exit(7)
if mode == "fatal-zero":
    write_report()
    event("error", message="fatal failure")
    sys.exit(0)
if mode == "empty":
    event("turn.completed")
    sys.exit(0)
if mode == "rate" and attempt.name == "attempt-001":
    write_report("INCOMPLETE")
    print("HTTP 429 Too Many Requests; Retry-After: 0.1", file=sys.stderr, flush=True)
    event("turn.failed", error={"message": "rate_limit_exceeded"})
    sys.exit(1)
if mode == "rate-always":
    event("error", message="HTTP 429 rate limit")
    sys.exit(1)
if mode == "rate-long":
    print("HTTP 429; Retry-After: 60", file=sys.stderr, flush=True)
    sys.exit(1)
if mode == "auth":
    event("error", message="HTTP 429 authentication failed (401)")
    sys.exit(1)
if mode == "reconnect":
    event("error", message="Reconnecting... 1/5")
if mode in ("wall", "stderr", "partial", "grandchild", "hang"):
    if mode == "grandchild":
        code = """import os, signal, sys, time
from pathlib import Path
signal.signal(signal.SIGTERM, signal.SIG_IGN)
p = Path(sys.argv[1])
while True:
    with p.open('a') as f:
        f.write('heartbeat\\n')
    time.sleep(0.04)
"""
        child = subprocess.Popen([sys.executable, "-c", code, str(attempt / "heartbeat")])
        (attempt / "child.pid").write_text(str(child.pid))
    write_report("INCOMPLETE")
    for _ in range(300):
        if mode == "stderr":
            print("still noisy", file=sys.stderr, flush=True)
        elif mode == "partial":
            sys.stdout.write('{"type":"incomplete"')
            sys.stdout.flush()
        else:
            event("item.updated")
        time.sleep(0.04)
    sys.exit(9)
write_report()
event("turn.completed")
'''


class PanelTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.project = self.root / "project"
        self.project.mkdir()
        (self.project / ".git").mkdir()
        self.raw = self.project / "raw.csv"
        self.raw.write_text("x,y\n1,2\n", encoding="utf-8")
        self.workflow = self.project / ".agy-codex" / "workflow.json"
        self.workflow.parent.mkdir()
        self.workflow.write_text('{"nodes": []}\n')
        self.ledger = self.workflow.with_name("graph.jsonl")
        self.ledger.write_text('{"event":"existing"}\n')
        self.workflow_before = (self.workflow.read_bytes(), self.workflow.stat().st_mtime_ns,
                                self.ledger.read_bytes(), self.ledger.stat().st_mtime_ns)
        self.run_dir = self.root / "panel"
        self.outputs = self.run_dir / "outputs"
        self.inputs = self.run_dir / "inputs"
        self.fake = self.root / "mock-codex"
        self.fake.write_text(FAKE_CODEX)
        self.fake.chmod(0o700)
        self.env = dict(os.environ, CODEX_BIN=str(self.fake), PANEL_FAKE_MODES="{}")
        self.env.pop("ANTIGRAVITY_ARTIFACT_DIR", None)

    def tearDown(self):
        self.assertEqual(self.workflow_before, (self.workflow.read_bytes(), self.workflow.stat().st_mtime_ns,
                                                self.ledger.read_bytes(), self.ledger.stat().st_mtime_ns))

    def cli(self, *args, expected=0, modes=None, env=None):
        process = subprocess.run([sys.executable, str(SCRIPT), *map(str, args)],
                                 env=dict(env or self.env, PANEL_FAKE_MODES=json.dumps(modes or {})),
                                 cwd=REPO, capture_output=True, text=True, timeout=20)
        self.assertEqual(process.returncode, expected, f"{process.stdout}\n{process.stderr}")
        self.assertLessEqual(len(process.stdout.splitlines()), 30, process.stdout)
        return process

    def plan(self, *args, expected=0, goal="Inspect the data", dry=False):
        command = ["plan", "--project", self.project, "--out-dir", self.run_dir, "--files", "raw.csv"]
        if goal is not None:
            command.extend(["--topic", goal])
        if dry:
            command.append("--dry-run")
        process = self.cli(*command, *args, expected=expected)
        if expected:
            return process
        manifest = next(json.loads(line[6:]) for line in process.stdout.splitlines() if line.startswith("Plan: "))
        agy = [json.loads(line[14:]) for line in process.stdout.splitlines() if line.startswith("Agy dispatch: ")]
        return manifest, agy, process.stdout

    def run_panel(self, *args, expected=0, modes=None):
        return self.cli("run-codex", "--run-dir", self.run_dir, *args, expected=expected, modes=modes)

    def retry(self, *args, expected=0, modes=None):
        return self.cli("retry", "--run-dir", self.run_dir, *args, expected=expected, modes=modes)

    def summary(self):
        return json.loads((self.outputs / "summary.json").read_text())["seats"]

    def attempt(self, seat="seat-01", number=1):
        return self.outputs / "members" / seat / f"attempt-{number:03d}"

    def start_run(self, modes):
        process = subprocess.Popen([sys.executable, str(SCRIPT), "run-codex", "--run-dir", str(self.run_dir)],
                                   cwd=REPO, env=dict(self.env, PANEL_FAKE_MODES=json.dumps(modes)),
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(self.stop_process, process)
        return process

    @staticmethod
    def stop_process(process):
        if process.poll() is None:
            process.terminate()
            process.communicate(timeout=10)

    def wait_until(self, predicate, timeout=5):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return
            time.sleep(0.02)
        self.fail("Timed out waiting for mock process state")

    def test_presets_deterministic_rosters_and_routing(self):
        expected = {"light": (1, 1, 1, 0), "code": (0, 2, 2, 0),
                    "std": (1, 2, 3, 0), "deep": (2, 2, 3, 2)}
        for preset, counts in expected.items():
            with self.subTest(preset=preset):
                manifest, agy, output = self.plan("--preset", preset, dry=True)
                seats = manifest["seats"]
                self.assertEqual(tuple(sum(s["family"] == family for s in seats)
                                       for family in ("astra", "sol", "neon", "carbon")), counts)
                self.assertEqual(len(seats), sum(counts))
                self.assertEqual(len(agy), counts[2] + counts[3])
                blind = [s for s in seats if s["unframed_blind"]]
                self.assertEqual(len(blind), int(len(seats) >= 6))
                if blind:
                    self.assertIn(blind[0]["family"], ("neon", "carbon"))
                primary = [s for s in seats if not s["unframed_blind"] and not s["twin_of"]]
                self.assertEqual(len({s["lens"] for s in primary}), len(primary))
                by_id = {s["id"]: s for s in seats}
                twins = [s for s in seats if s["twin_of"]]
                self.assertEqual(len(twins), max(0, len(seats) - 6))
                for seat in twins:
                    other = by_id[seat["twin_of"]]
                    self.assertNotEqual(seat["family"], other["family"])
                    self.assertEqual(seat["lens"], other["lens"])
                self.assertIn(f"Roster ({sum(counts)})", output)
                self.assertFalse(self.run_dir.exists())
        default, _, _ = self.plan(dry=True)
        self.assertEqual(default["preset"], "std")
        self.assertEqual(default["timeout"], 1800)
        self.assertEqual(default["idle_timeout"], 600)
        self.assertEqual(default["jobs"], 3)

    def test_spec_grammar_aliases_and_model_names(self):
        mix = panel.parse_spec("1*A-H + 2×astra-high, 1xSOL-MED 1n-xh, 1c-l 1helium-m")
        self.assertEqual(mix, [("astra", "high", 3), ("sol", "medium", 1), ("neon", "xhigh", 1),
                               ("carbon", "low", 1), ("helium", "medium", 1)])
        manifest, _, _ = self.plan("--spec", "1a 1s 1neon-xhigh 1carbon-low 1helium-medium", dry=True)
        self.assertEqual([s["model"] for s in manifest["seats"]], [
            "gpt-6.3-astra", "gpt-6.2-sol", "Gemini Neon (XHigh)", "Gemini Carbon (Low)", "Gemini Helium (Medium)"])
        self.assertEqual([s["effort"] for s in manifest["seats"]], ["high", "xhigh", "xhigh", "low", "medium"])
        self.assertEqual(panel.parse_spec("9a + 3a"), [("astra", "high", 12)])
        self.assertEqual(panel.parse_spec("1n-m,1n-medium,1n-med"), [("neon", "medium", 3)])
        self.assertEqual(panel.parse_spec("1a 1s"), panel.parse_spec("1s,1a"))
        self.assertEqual(len(panel.make_seats(panel.parse_spec("7a"), False)), 7)

    def test_agy_roles_are_distinct_lens_labels_with_numbered_twins(self):
        for flags in (("--preset", "std"), ("--preset", "deep"), ("--spec", "9n")):
            with self.subTest(flags=flags):
                manifest, descriptors, _ = self.plan(*flags, dry=True)
                by_id = {seat["id"]: seat for seat in manifest["seats"]}
                counts = {}
                roles = []
                for descriptor in descriptors:
                    lens = by_id[descriptor["seat_id"]]["lens"]
                    counts[lens] = counts.get(lens, 0) + 1
                    expected = f"Panel {lens.title()} Reviewer"
                    if counts[lens] > 1:
                        expected += f" #{counts[lens]}"
                    role = descriptor["Role"]
                    self.assertEqual(role, expected)
                    self.assertNotIn("outputs/", role)
                    for seat in manifest["seats"]:
                        self.assertNotIn(seat["model"], role)
                    roles.append(role)
                self.assertEqual(len(roles), len(set(roles)))
                self.assertIn("Panel Unframed Reviewer", roles)
                if flags == ("--spec", "9n"):
                    self.assertTrue(any(role.endswith(" #2") for role in roles))

    def test_strict_validation_and_bounds(self):
        for spec in ("", "0a", "10a", "01a", "9a+4s", "2h", "1h-high", "2c-X2C", "n20", "1carbon-xhigh",
                     "1c-xh", "1a-max", "1s2n", "1s typo", "-1s", "1.5n", "1n-high-extra", "1a*", "deep learning"):
            with self.subTest(spec=spec), self.assertRaises(ValueError):
                panel.parse_spec(spec)
        for flags in (("--spec", "2h"), ("--spec", "1c-xh"), ("--preset", "unknown"),
                      ("--preset", "light", "--spec", "1a"), ("--timeout", "0"), ("--timeout", "NaN"),
                      ("--idle-timeout", "-1"), ("--jobs", "0"), ("--files", "missing"), ("--ssh", "server")):
            with self.subTest(flags=flags):
                self.plan(*flags, expected=2)
                self.assertFalse(self.run_dir.exists())
        self.cli("plan", "--project", self.root / "missing", expected=2)

    def test_codex_binary_discovery_uses_override_and_guarded_fallback(self):
        with mock.patch.dict(os.environ, {"CODEX_BIN": str(self.fake)}):
            self.assertEqual(panel.find_codex_bin(), str(self.fake))
        with mock.patch.dict(os.environ, {"CODEX_BIN": "missing-panel-codex"}), \
                mock.patch.object(panel.importlib.util, "spec_from_file_location", side_effect=ImportError), \
                mock.patch.object(panel.shutil, "which", side_effect=lambda name: str(self.fake) if name == "codex" else None):
            self.assertEqual(panel.find_codex_bin(), str(self.fake))

    def test_raw_args_prefix_and_scientific_collisions(self):
        cases = [
            ("1a+2s, 1n -- compare  2c-X2C\nwith 1s", None, "1a 2s 1n", "compare  2c-X2C\nwith 1s"),
            ("std -- deep learning", "std", None, "deep learning"),
            ("-- deep learning  2n", None, None, "deep learning  2n"),
            ("-- 1s orbitals", None, None, "1s orbitals"),
            ("1s orbitals", None, "1s", "orbitals"),
            ("deep learning", "deep", None, "learning"),
            ("2h timeout 1s", None, None, "2h timeout 1s"),
            ("2c-X2C reference 1s", None, None, "2c-X2C reference 1s"),
            ("n20 1a", None, None, "n20 1a"),
            ("1s  2c-X2C  full -- suffix", None, "1s", "2c-X2C  full -- suffix"),
            ("analyze 1a+2s", None, None, "analyze 1a+2s"),
        ]
        for raw, preset, spec, topic in cases:
            with self.subTest(raw=raw):
                self.assertEqual(panel.parse_raw_args(raw), (preset, spec, topic))
        manifest, _, _ = self.plan("--raw-args=1a+1n -- 2h  1s", goal=None, dry=True)
        self.assertEqual(manifest["topic"], "2h  1s")
        self.assertEqual(len(manifest["seats"]), 2)
        manifest, _, _ = self.plan("--preset", "light", "--raw-args=deep learning", goal=None, dry=True)
        self.assertEqual(manifest["topic"], "deep learning")
        self.plan("--raw-args=1c-xhigh -- test", goal=None, expected=2)

    def test_default_run_directory_and_dry_run(self):
        artifact = self.root / "artifacts"
        env = dict(self.env, ANTIGRAVITY_ARTIFACT_DIR=str(artifact))
        args = ("plan", "--project", self.project, "--preset", "light", "--dry-run")
        result = self.cli(*args, env=env)
        path = Path(next(line[5:] for line in result.stdout.splitlines() if line.startswith("Run: ")))
        self.assertEqual(path.parent, artifact / "scratch")
        self.assertRegex(path.name, r"^ccs_panel_\d{8}_\d{6}_[0-9a-f]{6}$")
        self.assertFalse(artifact.exists())
        for env in (self.env, dict(self.env, ANTIGRAVITY_ARTIFACT_DIR=str(self.project / "artifact"))):
            result = self.cli(*args, env=env)
            path = Path(next(line[5:] for line in result.stdout.splitlines() if line.startswith("Run: ")))
            self.assertEqual(path.parent, Path(tempfile.gettempdir()).resolve())
            self.assertFalse(path.exists())

    def test_blind_prompt_and_unframed_assembly(self):
        source = self.root / "neutral.md"
        source.write_text("# Neutral\n## User Goal & Hard Constraints\nUser goal only\n"
                          "## Verified Facts & Raw File Paths\nFRAMING_SENTINEL\n"
                          "## Acceptance Criteria\nMeasure X\n")
        manifest, agy, _ = self.plan("--preset", "std", "--brief", source, "--web", goal="User goal only")
        brief = (self.inputs / "BRIEF.md").read_text()
        self.assertIn(str(self.raw), brief)
        self.assertIn("FRAMING_SENTINEL", brief)
        self.assertTrue((self.outputs / ".run.lock").is_file())
        self.assertEqual(json.loads((self.outputs / "manifest.json").read_text()), manifest)
        for descriptor in agy:
            self.assertEqual(descriptor["TypeName"], "research")
            self.assertNotIn("outputs/", descriptor["Prompt"])
            self.assertNotIn(str(self.outputs), descriptor["Prompt"])
            self.assertIn("search_web", descriptor["Prompt"])
            seat = next(s for s in manifest["seats"] if s["id"] == descriptor["seat_id"])
            if seat["unframed_blind"]:
                self.assertNotIn("BRIEF.md", descriptor["Prompt"])
                self.assertNotIn("FRAMING_SENTINEL", descriptor["Prompt"])
                self.assertIn("User goal only", descriptor["Prompt"])
                self.assertIn(str(self.raw), descriptor["Prompt"])
            else:
                self.assertIn(str(self.inputs / "BRIEF.md"), descriptor["Prompt"])
        self.run_panel()
        for seat in (s for s in manifest["seats"] if s["provider"] == "codex"):
            path = self.attempt(seat["id"])
            prompt = (path / "received.md").read_text()
            self.assertEqual(prompt, (path / "prompt.md").read_text())
            self.assertIn("FRAMING_SENTINEL", prompt)
            self.assertNotIn(str(self.run_dir), prompt)
            self.assertNotIn("outputs/", prompt)
            self.assertNotIn("BRIEF.md", prompt)
            argv = json.loads((path / "argv.json").read_text())
            self.assertEqual(argv, panel.codex_argv(str(self.fake), manifest, seat, path / "report.md")[1:])
        codex_only = dict(manifest, seats=panel.make_seats(panel.parse_spec("6s"), False))
        unframed = next(s for s in codex_only["seats"] if s["unframed_blind"])
        prompt = panel.codex_prompt(self.run_dir, codex_only, unframed, brief)
        self.assertNotIn("FRAMING_SENTINEL", prompt)
        self.assertNotIn("BRIEF.md", prompt)
        self.assertIn("User goal only", prompt)
        self.assertIn(str(self.raw), prompt)

    def test_codex_unframed_retry_and_cached_web_routing(self):
        brief = self.root / "brief.md"
        brief.write_text("## User Goal & Hard Constraints\nRead raw values\n"
                         "## Unverified Assumptions\nCOMMANDER_FRAME\n")
        manifest, _, _ = self.plan("--spec", "6s", "--brief", brief, "--web", goal="Read raw values")
        blind = next(s for s in manifest["seats"] if s["unframed_blind"])
        blind_id = blind["id"]
        self.run_panel(expected=3, modes={blind_id: "fail"})
        for seat in manifest["seats"]:
            path = self.attempt(seat["id"])
            prompt = (path / "received.md").read_text()
            argv = json.loads((path / "argv.json").read_text())
            self.assertEqual(argv[argv.index("--web-search") + 1], "cached" if seat["web_enabled"] else "disabled")
            self.assertEqual("COMMANDER_FRAME" in prompt, not seat["unframed_blind"])
            self.assertNotIn(str(self.run_dir), prompt)
        self.assertTrue(any(s["web_enabled"] for s in manifest["seats"]))
        self.retry("--failed")
        retried = (self.attempt(blind_id, 2) / "received.md").read_text()
        self.assertEqual(retried, (self.attempt(blind_id) / "received.md").read_text())
        self.assertNotIn("BRIEF.md", retried)
        self.assertNotIn("COMMANDER_FRAME", retried)
        self.assertIn("Read raw values", retried)
        self.assertIn(str(self.raw), retried)

    def test_snapshot_paths_and_reject_output_references(self):
        snapshots = self.inputs / "snapshots"
        snapshots.mkdir(parents=True)
        snapshot = snapshots / "remote.csv"
        snapshot.write_text("remote,measurement\n")
        self.plan("--spec", "1s", "--files", snapshot)
        self.run_panel()
        prompt = (self.attempt() / "received.md").read_text()
        self.assertIn(os.path.relpath(snapshot, self.project), prompt)
        self.assertNotIn(str(self.run_dir), prompt)
        other = self.root / "different-run"
        brief = self.root / "leak.md"
        brief.write_text(str(other / "outputs" / "other-review.md"))
        self.cli("plan", "--project", self.project, "--out-dir", other, "--brief", brief, expected=2)
        self.assertFalse(other.exists())

    def test_snapshot_paths_across_filesystem_trees(self):
        snapshot = self.inputs / "snapshots" / "metrics.csv"
        snapshot.parent.mkdir(parents=True)
        snapshot.write_text("metric,value\naccuracy,0.9\n")
        # A lexical project directory in another top-level tree makes this regression portable.
        project = Path("/panel-test-project")
        self.assertEqual(os.path.commonpath((project, self.run_dir)), "/")
        relative = os.path.relpath(snapshot, project)
        self.assertIn(str(self.run_dir), relative)
        self.assertEqual(panel.blind_text(str(snapshot), self.run_dir, project), relative)
        self.assertEqual(panel.blind_text(relative, self.run_dir, project), relative)
        self.assertEqual(panel.blind_text(f"Inputs: {self.inputs}\n", self.run_dir, project),
                         f"Inputs: {os.path.relpath(self.inputs, project)}\n")

        # Exercise plan and the actual stdin prompt with a staged run outside the real project tree.
        self.cli("plan", "--project", REPO, "--out-dir", self.run_dir, "--spec", "1s", "--files", snapshot)
        self.run_panel()
        prompt = (self.attempt() / "received.md").read_text()
        self.assertIn(os.path.relpath(snapshot, REPO), prompt)
        self.assertNotIn(str(self.outputs), prompt)

    def test_blind_text_rejects_absolute_resolved_and_relative_review_paths(self):
        self.inputs.mkdir(parents=True)
        alias = self.root / "run-alias"
        alias.symlink_to(self.run_dir, target_is_directory=True)
        output_target = self.root / "resolved-outputs"
        output_target.mkdir()
        self.outputs.symlink_to(output_target, target_is_directory=True)
        snapshot = alias / "inputs" / "snapshots" / "metrics.csv"
        self.assertEqual(panel.blind_text(str(snapshot), alias, self.project),
                         os.path.relpath(self.inputs / "snapshots" / "metrics.csv", self.project))
        for leak in (alias, self.run_dir, alias / "outputs" / "report.md",
                     self.outputs / "report.md", output_target / "report.md",
                     self.run_dir / "inputs-other" / "report.md",
                     os.path.relpath(self.outputs / "report.md", self.project),
                     os.path.relpath(output_target / "report.md", self.project)):
            with self.subTest(leak=leak), self.assertRaises(ValueError):
                panel.blind_text(f"Read {leak}\n", alias, self.project)

    def test_extract_digest_ignores_inline_markers_and_handles_crlf(self):
        inline = "Example: `<!-- DIGEST_START --> Verdict: REWORK <!-- DIGEST_END -->` in prose."
        for newline in ("\n", "\r\n"):
            with self.subTest(newline=newline):
                report = newline.join((inline, "\t<!-- DIGEST_START --> ", "Verdict: PASS",
                                       "VERIFIED evidence", " <!-- DIGEST_END -->\t", inline))
                self.assertEqual(panel.extract_digest(report), (newline.join(("Verdict: PASS", "VERIFIED evidence")), "PASS"))
                self.assertEqual(panel.extract_digest(inline + newline + "Verdict: CAUTION" + newline),
                                 ("", "CAUTION"))
        self.assertEqual(panel.extract_digest(inline), ("", ""))
        self.assertEqual(panel.extract_digest("<!-- DIGEST_START -->\nVerdict: PASS\n"
                                              "Prose references <!-- DIGEST_END --> inline."), ("", "PASS"))

    def test_all_pass_and_idempotent_resume(self):
        self.plan("--preset", "code", "--jobs", "2")
        self.run_panel()
        summary = self.summary()
        for seat_id in ("seat-01", "seat-02"):
            with self.subTest(seat=seat_id):
                result = summary[seat_id]
                self.assertEqual(result["status"], "succeeded")
                self.assertEqual(result["rc"], 0)
                self.assertEqual(result["verdict"], "PASS")
                self.assertIn("VERIFIED raw.csv:1", result["digest"])
                self.assertNotIn("Long details", result["digest"])
                self.assertEqual(result["attempt"], 1)
                for name in ("prompt.md", "report.md", "stderr.log", "events.jsonl", "result.json"):
                    self.assertTrue((self.attempt(seat_id) / name).is_file())
        self.run_panel(modes={"seat-01": "fail", "seat-02": "fail"})
        self.assertEqual(self.summary(), summary)
        self.assertFalse(self.attempt(number=2).exists())
        self.cli("status", "--run-dir", self.run_dir)
        self.assertFalse(list(self.outputs.glob(".summary.json.*")))

    def test_mixed_failure_siblings_and_manual_retry_are_blind(self):
        self.plan("--spec", "2s", "--jobs", "2")
        self.run_panel(expected=3, modes={"seat-01": "fail", "seat-02": "slow-pass"})
        first = self.summary()
        self.assertEqual(first["seat-01"]["status"], "failed")
        self.assertEqual(first["seat-02"]["status"], "succeeded")
        self.assertIn("REWORK", (self.attempt() / "report.md").read_text())
        self.retry("--failed")
        after = self.summary()
        self.assertEqual(after["seat-01"]["status"], "succeeded")
        self.assertEqual(after["seat-01"]["attempt"], 2)
        self.assertEqual(after["seat-02"], first["seat-02"])
        prompt = (self.attempt(number=2) / "received.md").read_text()
        self.assertEqual(prompt, (self.attempt() / "received.md").read_text())
        self.assertNotIn(str(self.run_dir), prompt)
        self.assertNotIn("outputs/", prompt)
        self.assertNotIn("REWORK", prompt)
        self.retry("--seat", "seat-02")
        self.assertEqual(self.summary()["seat-02"]["attempt"], 2)
        self.retry("--seat", "nonexistent", expected=2)
        (self.inputs / "BRIEF.md").write_text("new framing")
        self.retry("--seat", "seat-01", expected=2)
        self.assertFalse(self.attempt(number=3).exists())

    def test_wall_and_idle_timeouts_distinguish_event_progress(self):
        self.plan("--spec", "3s", "--jobs", "3", "--timeout", "1.3", "--idle-timeout", "0.5")
        self.run_panel(expected=1, modes={"seat-01": "wall", "seat-02": "stderr", "seat-03": "partial"})
        summary = self.summary()
        self.assertEqual(summary["seat-01"]["status"], "wall_timeout")
        self.assertEqual(summary["seat-02"]["status"], "idle_timeout")
        self.assertEqual(summary["seat-03"]["status"], "idle_timeout")
        self.assertGreater(len((self.attempt() / "events.jsonl").read_text().splitlines()), 8)
        self.assertIn("still noisy", (self.attempt("seat-02") / "stderr.log").read_text())
        self.assertIn("INCOMPLETE", (self.attempt() / "report.md").read_text())

    def test_process_group_kills_term_ignoring_grandchild(self):
        self.plan("--spec", "1s", "--timeout", "0.9", "--idle-timeout", "0")
        self.run_panel(expected=1, modes={"seat-01": "grandchild"})
        self.assertEqual(self.summary()["seat-01"]["status"], "wall_timeout")
        heartbeat = self.attempt() / "heartbeat"
        size = heartbeat.stat().st_size
        self.assertGreater(size, 0)
        time.sleep(0.16)
        self.assertEqual(heartbeat.stat().st_size, size)
        # A killed orphan may remain a zombie briefly; the heartbeat verifies that
        # it stopped executing even where process-table inspection is restricted.
        self.assertGreater(int((self.attempt() / "child.pid").read_text()), 0)

    def test_rate_limit_retry_and_nonretryable_errors(self):
        self.plan("--spec", "4s", "--jobs", "4", "--timeout", "9")
        self.run_panel(expected=3, modes={"seat-01": "rate", "seat-02": "auth",
                                         "seat-03": "rate-always", "seat-04": "rate-long"})
        results = self.summary()
        self.assertEqual((results["seat-01"]["status"], results["seat-01"]["attempt"]), ("succeeded", 2))
        self.assertEqual((results["seat-02"]["status"], results["seat-02"]["attempt"]), ("failed", 1))
        self.assertEqual((results["seat-03"]["status"], results["seat-03"]["attempt"]), ("failed", 3))
        self.assertEqual((results["seat-04"]["status"], results["seat-04"]["attempt"]), ("failed", 1))
        self.assertIn("INCOMPLETE", (self.attempt() / "report.md").read_text())
        self.assertEqual((self.attempt() / "received.md").read_text(), (self.attempt(number=2) / "received.md").read_text())
        for message in ("429 quota exhausted", "429 invalid_model", "429 Unauthorized", "429 model not found", "401"):
            self.assertIsNone(panel.retry_delay(message, 0), message)
        self.assertGreaterEqual(panel.retry_delay('429; "Retry-After": "4"', 0), 4)
        diagnostic, fatal = panel.event_error({"type": "error", "message": "HTTP 429", "retry_after": 5})
        self.assertTrue(fatal)
        self.assertGreaterEqual(panel.retry_delay(diagnostic, 0), 5)

    def test_empty_report_and_fatal_events(self):
        self.plan("--spec", "3s", "--jobs", "3")
        self.run_panel(expected=3, modes={"seat-01": "empty", "seat-02": "fatal-zero", "seat-03": "reconnect"})
        results = self.summary()
        self.assertEqual(results["seat-01"]["error"], "Empty report")
        self.assertEqual(results["seat-02"]["status"], "failed")
        self.assertEqual(results["seat-03"]["status"], "succeeded")
        self.assertTrue((self.attempt("seat-02") / "report.md").read_text())

    def test_summary_is_published_before_siblings_finish_and_lock_blocks_writers(self):
        self.plan("--spec", "2s", "--jobs", "2")
        process = self.start_run({"seat-01": "pass", "seat-02": "hang"})
        self.wait_until(lambda: self.summary()["seat-01"]["status"] == "succeeded")
        self.wait_until(lambda: (self.attempt("seat-02") / "pid").exists() and
                        (self.attempt("seat-02") / "pid").stat().st_size > 0)
        self.assertIsNone(process.poll())
        self.assertEqual(self.summary()["seat-02"]["status"], "pending")
        self.cli("status", "--run-dir", self.run_dir)
        self.retry("--seat", "seat-02", expected=2)
        self.cli("collect", "--run-dir", self.run_dir, expected=2)
        process.send_signal(signal.SIGTERM)
        out, err = process.communicate(timeout=8)
        self.assertEqual(process.returncode, 143, out + err)
        self.assertEqual(self.summary()["seat-02"]["status"], "interrupted")
        self.assertLessEqual(len(out.splitlines()), 30)
        self.assertFalse(list(self.outputs.glob(".summary.json.*")))
        pid = int((self.attempt("seat-02") / "pid").read_text())
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)

    def test_sigint_cleans_all_active_groups_and_skips_queued_work(self):
        self.plan("--spec", "3s", "--jobs", "2")
        process = self.start_run({f"seat-{n:02d}": "hang" for n in range(1, 4)})
        pids = [self.attempt(f"seat-{n:02d}") / "pid" for n in (1, 2)]
        self.wait_until(lambda: all(path.exists() and path.stat().st_size > 0 for path in pids))
        process.send_signal(signal.SIGINT)
        out, err = process.communicate(timeout=8)
        self.assertEqual(process.returncode, 130, out + err)
        self.assertTrue(all(s["status"] == "interrupted" for s in self.summary().values()))
        self.assertFalse((self.attempt("seat-03") / "pid").exists())
        for n in (1, 2):
            pid = int((self.attempt(f"seat-{n:02d}") / "pid").read_text())
            with self.assertRaises(ProcessLookupError):
                os.kill(pid, 0)

    def test_atomic_json_replaces_complete_file(self):
        path = self.root / "atomic.json"
        panel.atomic_json(path, {"old": True})
        replace = os.replace

        def check_replace(src, dst):
            self.assertEqual(Path(dst), path)
            self.assertEqual(json.loads(path.read_text()), {"old": True})
            self.assertEqual(json.loads(Path(src).read_text()), {"new": True})
            replace(src, dst)

        with mock.patch.object(panel.os, "replace", side_effect=check_replace) as patched:
            panel.atomic_json(path, {"new": True})
            patched.assert_called_once()
        self.assertEqual(json.loads(path.read_text()), {"new": True})
        self.assertFalse(list(self.root.glob(".atomic.json.*")))

    def test_collect_native_transcripts_and_codex_digest(self):
        self.plan("--spec", "1s+3n")
        self.run_panel()
        home = self.root / "agy-home"
        for cid, events in {
            "research-a": [
                {"type": "USER_INPUT", "content": "Do not harvest this"},
                {"type": "PLANNER_RESPONSE", "source": "MODEL", "tool_calls": [
                    {"name": "send_message", "args": json.dumps({"Message": "Verdict: CAUTION\nBLOCKER evidence A"})}]},
                {"type": "PLANNER_RESPONSE", "source": "MODEL", "content": "Sent."},
            ],
            "research-b": [{"role": "assistant", "content": "Verdict: PASS\nIndependent evidence B"}],
        }.items():
            transcript = home / "brain" / cid / ".system_generated" / "logs" / "transcript.jsonl"
            transcript.parent.mkdir(parents=True)
            transcript.write_text("\n".join(json.dumps(e) for e in events))
        (self.outputs / "agy" / "seat-04.md").write_text("Verdict: REWORK\nManual digest C\n")
        self.cli("collect", "--run-dir", self.run_dir, "--agy-home", home,
                 "--agy-seat", "seat-02=research-a", "seat-03=research-b")
        collected = (self.outputs / "SYNTHESIS_INPUT.md").read_text()
        for evidence in ("VERIFIED raw.csv:1", "BLOCKER evidence A", "Independent evidence B", "Manual digest C"):
            self.assertIn(evidence, collected)
        self.assertNotIn("Long details here", collected)
        self.assertNotIn("Sent.", collected)
        self.assertNotIn("Do not harvest", collected)
        self.assertIn("CAUTION", (self.outputs / "agy" / "seat-02.md").read_text())
        self.cli("collect", "--run-dir", self.run_dir)
        self.cli("collect", "--run-dir", self.run_dir, "--agy-seat", "seat-01=research-a", expected=2)
        self.cli("collect", "--run-dir", self.run_dir, "--agy-home", home, "--agy-seat", "seat-02=../research-a", expected=2)

    def test_collect_prefers_full_transcript_and_decodes_stringified_messages(self):
        self.plan("--spec", "3n")
        home = self.root / "agy-home"
        full_message = "Verdict: PASS\n" + "Verified source evidence.\n" * 100 + "FULL_MESSAGE_TAIL"
        fallback_message = 'Verdict: CAUTION\nQuoted "evidence" with a literal backslash: \\ and a second line.'
        string_arg_message = "Verdict: REWORK\nSerialized argument evidence."

        def write_transcript(path, args):
            path.parent.mkdir(parents=True, exist_ok=True)
            event = {"type": "PLANNER_RESPONSE", "source": "MODEL", "tool_calls": [
                {"name": "send_message", "args": args}]}
            path.write_text(json.dumps(event) + "\n", encoding="utf-8")

        logs = home / "brain" / "research-full" / ".system_generated" / "logs"
        write_transcript(logs / "transcript.jsonl", {"Message": json.dumps("Verdict: REWORK\nTRUNCATED_MESSAGE")})
        write_transcript(logs / "transcript_full.jsonl", {"Message": full_message})
        self.assertEqual(panel.find_transcript(home, "research-full"), logs / "transcript_full.jsonl")
        fallback = home / "brain" / "research-fallback" / ".system_generated" / "logs" / "transcript.jsonl"
        write_transcript(fallback, json.dumps({"Message": json.dumps(fallback_message)}))
        self.assertEqual(panel.find_transcript(home, "research-fallback"), fallback)
        write_transcript(home / "research-string-args" / "transcript.jsonl", json.dumps(string_arg_message))

        self.cli("collect", "--run-dir", self.run_dir, "--agy-home", home, "--agy-seat",
                 "seat-01=research-full", "seat-02=research-fallback", "seat-03=research-string-args")
        summary = self.summary()
        for seat_id, message, verdict in (("seat-01", full_message, "PASS"),
                                          ("seat-02", fallback_message, "CAUTION"),
                                          ("seat-03", string_arg_message, "REWORK")):
            self.assertEqual((self.outputs / "agy" / f"{seat_id}.md").read_text(), message + "\n")
            self.assertEqual((summary[seat_id]["digest"], summary[seat_id]["verdict"]), (message, verdict))
        synthesis = (self.outputs / "SYNTHESIS_INPUT.md").read_text()
        self.assertIn("FULL_MESSAGE_TAIL", synthesis)
        self.assertIn(fallback_message, synthesis)
        self.assertNotIn("TRUNCATED_MESSAGE", synthesis)

    def test_collect_reports_missing_seats(self):
        self.plan("--preset", "light")
        self.run_panel()
        self.cli("collect", "--run-dir", self.run_dir, expected=3)
        collected = (self.outputs / "SYNTHESIS_INPUT.md").read_text()
        self.assertIn("seat-03 | Gemini Neon (High) |", collected)
        self.assertIn("pending", collected)
        self.assertIn("[No structured digest available.]", collected)

    def test_installation_documentation_and_hygiene(self):
        install = (REPO / "scripts" / "install.sh").read_text()
        skills = re.search(r"(?m)^SKILLS=\(([^)]+)\)", install).group(1).split()
        self.assertEqual(skills.count("ccs-panel"), 1)
        self.assertIn("ccs-panel/", (REPO / "README.md").read_text())
        self.assertTrue(SCRIPT.stat().st_mode & stat.S_IXUSR)
        self.assertIn("name: ccs-panel", (SKILL / "SKILL.md").read_text())
        files = [path for path in SKILL.rglob("*") if path.is_file() and path.suffix in (".py", ".md")]
        files += [REPO / "scripts/install.sh", REPO / "README.md", Path(__file__)]
        home_prefix = "/" + "Users" + "/"
        secret = re.compile(r"(?:sk-[A-Za-z0-9_-]{20,}|ghp_[A-Za-z0-9]{20,}|AKIA[A-Z0-9]{16}|-----BEGIN [A-Z ]*PRIVATE KEY-----)")
        for path in files:
            with self.subTest(path=path.name):
                content = path.read_text()
                self.assertNotIn(home_prefix, content)
                self.assertIsNone(secret.search(content))


if __name__ == "__main__":
    unittest.main()
