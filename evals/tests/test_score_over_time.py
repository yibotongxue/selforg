import json
from pathlib import Path
import tempfile
import unittest

from evals.analysis.score_over_time import (
    align_calls_to_timestamps,
    apply_write_or_edit,
    build_suspend_mapper,
    compare_py_trees,
    extract_traj_calls,
    is_mutating_bash,
    update_cwd_from_bash,
)


class ScoreOverTimeTests(unittest.TestCase):
    def test_align_calls_exact_and_with_missing_events(self):
        calls = [("bash", {"command": "a"}), ("bash", {"command": "b"})]
        evs = [(10.0, "bash"), (11.0, "bash")]
        self.assertEqual(align_calls_to_timestamps(calls, evs), [(10.0, "bash", {"command": "a"}), (11.0, "bash", {"command": "b"})])

        noisy = [(8.0, "bash"), (10.0, "read"), (12.0, "bash")]
        aligned = align_calls_to_timestamps(calls, noisy)
        self.assertEqual(len(aligned), 2)
        self.assertEqual(aligned[0][2]["command"], "a")

    def test_extract_traj_calls_pi_and_claude(self):
        with tempfile.TemporaryDirectory() as td:
            pi = Path(td) / "pi.jsonl"
            pi.write_text(
                '{"type":"session","timestamp":"2026-12-27T00:00:00Z"}\n'
                '{"type":"tool_execution_start","toolName":"bash","args":{"command":"ls"}}\n',
                encoding="utf-8",
            )
            calls, ts = extract_traj_calls(pi, "pi")
            self.assertEqual(calls, [("bash", {"command": "ls"})])
            self.assertIsNotNone(ts)

            cc = Path(td) / "cc.jsonl"
            cc.write_text(
                json.dumps({"type": "assistant", "timestamp": "2026-12-27T00:00:01Z", "message": {"content": [
                    {"type": "thinking", "thinking": "x"},
                    {"type": "tool_use", "name": "Edit", "input": {"file_path": "/app/a.py"}},
                ]}}) + "\n",
                encoding="utf-8",
            )
            calls, _ = extract_traj_calls(cc, "claude")
            self.assertEqual(calls, [("Edit", {"file_path": "/app/a.py"})])

    def test_apply_write_and_edit_schemas(self):
        with tempfile.TemporaryDirectory() as td:
            app = Path(td) / "app"
            tmp = Path(td) / "tmp"
            app.mkdir()
            tmp.mkdir()
            apply_write_or_edit(app, tmp, "Write", {"file_path": "/app/src/a.py", "content": "x = 1\n"})
            self.assertEqual((app / "src/a.py").read_text(), "x = 1\n")
            apply_write_or_edit(app, tmp, "edit", {"path": "/app/src/a.py", "edits": [{"oldText": "x = 1", "newText": "x = 2"}]})
            self.assertEqual((app / "src/a.py").read_text(), "x = 2\n")
            apply_write_or_edit(app, tmp, "Edit", {"file_path": "/app/src/a.py", "old_string": "x = 2", "new_string": "x = 3"})
            self.assertEqual((app / "src/a.py").read_text(), "x = 3\n")
            err = apply_write_or_edit(app, tmp, "Edit", {"file_path": "/app/src/a.py", "old_string": "missing", "new_string": "y"})
            self.assertIsNotNone(err)

    def test_is_mutating_bash_filters_reads_and_tests(self):
        self.assertTrue(is_mutating_bash("cat <<'EOF' > src/a.py\nprint(1)\nEOF"))
        self.assertTrue(is_mutating_bash("python - <<'PY'\nPath('a.py').write_text('x')\nPY"))
        self.assertTrue(is_mutating_bash("sed -i 's/a/b/' src/a.py"))
        self.assertFalse(is_mutating_bash("cd /app && ls -la src && pytest -q"))
        self.assertFalse(is_mutating_bash("grep -R 'pass' src/flask 2>&1 | head -50"))

    def test_build_suspend_mapper_removes_sleep_gap(self):
        # Sleep jump between active t=680 and wall t=3720; checkpoints inside jump map into gap start.
        mapper, jumps = build_suspend_mapper([100.0, 680.0, 3720.0, 3800.0], min_gap_sec=600.0, compressed_to=2.0)
        self.assertEqual(jumps, [(680.0, 3720.0)])
        self.assertAlmostEqual(mapper(680.0), 680.0)
        self.assertAlmostEqual(mapper(3720.0), 682.0)
        self.assertAlmostEqual(mapper(3800.0), 762.0)
        self.assertAlmostEqual(mapper(800.0), 680.0 + 2.0 * 120.0 / 3040.0, places=6)
        self.assertTrue(jumps)

    def test_write_with_relative_cwd(self):
        with tempfile.TemporaryDirectory() as td:
            app = Path(td) / "app"
            tmp = Path(td) / "tmp"
            (app / "pkg" / "src").mkdir(parents=True)
            tmp.mkdir()
            apply_write_or_edit(app, tmp, "Write", {"path": "src/b.py", "content": "y = 1"}, cwd="/app/pkg")
            self.assertEqual((app / "pkg/src/b.py").read_text(), "y = 1")

    def test_update_cwd_from_bash_tracks_readonly_and_write_cd(self):
        c = update_cwd_from_bash("/app", "cd /app/cachetools && cat src/cachetools/keys.py")
        self.assertEqual(c, "/app/cachetools")
        c2 = update_cwd_from_bash(c, "cd ../sqlparse; ls tests/")
        self.assertEqual(c2, "/app/sqlparse")
        c3 = update_cwd_from_bash("/app", "cd cachetools && python - <<'EOF'\nprint(1)\nEOF")
        self.assertEqual(c3, "/app/cachetools")
        self.assertEqual(update_cwd_from_bash("/app", "cd /tmp && cd /nonexistent && ls"), "/nonexistent")

    def test_compare_py_trees_ignores_tests_and_caches(self):
        with tempfile.TemporaryDirectory() as td:
            a = Path(td) / "a"
            b = Path(td) / "b"
            for root in (a, b):
                (root / "tests").mkdir(parents=True)
                (root / "__pycache__").mkdir()
            (a / "src.py").write_text("1")
            (b / "src.py").write_text("1")
            (a / "tests" / "t.py").write_text("agent test")
            (b / "tests" / "t.py").write_text("other test")
            (a / "only_a.py").write_text("a")
            (b / "only_b.py").write_text("b")
            res = compare_py_trees(a, b)
            self.assertEqual(res["equal_files"], 1)
            self.assertEqual(res["only_replay"], 1)
            self.assertEqual(res["only_truth"], 1)


if __name__ == "__main__":
    unittest.main()
