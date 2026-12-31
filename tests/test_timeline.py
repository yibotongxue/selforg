from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from selforg.timeline import Timeline, summarize_tool_args


class TimelineTests(unittest.TestCase):
    def test_monotonic_clock_ignores_wall_clock_jumps(self):
        mono = [100.0]
        wall = [1_800_000_000.0]

        def clock():
            return mono[0]

        def wclock():
            return wall[0]

        with tempfile.TemporaryDirectory() as td:
            tl = Timeline(td, clock=clock, wall_clock=wclock)
            tl.reset_clock()
            tl.record("run_start", organization="single")

            mono[0] = 101.0
            tl.tool_call_started("agent-1", 1, "c1", "bash", {"command": "ls -la", "timeout": 5})
            wall[0] += 3600.0  # host sleeps for an hour between start and end
            mono[0] = 101.125
            rec = tl.tool_call_finished("agent-1", 1, "c1", "bash", is_error=False, output="ok\nfile.txt")
            self.assertAlmostEqual(rec["t_mono"], 1.125)
            self.assertAlmostEqual(rec["duration_ms"], 125.0)
            self.assertEqual(rec["output_preview"], "ok file.txt")

            rows = [json.loads(line) for line in Path(tl.path).read_text().splitlines()]
            self.assertEqual([r["seq"] for r in rows], [1, 2, 3])
            self.assertEqual(rows[0]["t_mono"], 0.0)
            self.assertAlmostEqual(rows[2]["wall_ts"] - rows[0]["wall_ts"], 3600.0)
            self.assertIn("wall_iso", rows[0])

    def test_out_of_order_tool_completion_and_inflight_cleanup(self):
        mono = [0.0]
        with tempfile.TemporaryDirectory() as td:
            tl = Timeline(td, clock=lambda: mono[0])
            mono[0] = 0.0
            r1 = tl.tool_call_started("agent-1", 1, "a", "bash", {"command": "sleep 1"})
            mono[0] = 0.1
            r2 = tl.tool_call_started("agent-1", 1, "b", "read", {"file_path": "/app/x.py"})
            self.assertEqual((r1["step"], r2["step"]), (1, 2))

            mono[0] = 0.15
            end_b = tl.tool_call_finished("agent-1", 1, "b", "read")
            self.assertEqual((end_b["step"], end_b["tool"]), (2, "read"))
            self.assertAlmostEqual(end_b["duration_ms"], 50.0)

            self.assertEqual(tl.clear_inflight("agent-1", 1), 1)
            self.assertEqual(tl.inflight, {})
            orphan = tl.tool_call_finished("agent-1", 1, "a", "bash")
            self.assertIsNone(orphan.get("duration_ms"))
            self.assertEqual(orphan["tool"], "bash")

    def test_summarize_tool_args_keeps_metadata_without_bodies(self):
        out = summarize_tool_args("Write", {"file_path": "/app/src/a.py", "content": "SECRET" * 100})
        self.assertEqual(out["file_path"], "/app/src/a.py")
        self.assertEqual(out["content_chars"], 600)
        self.assertNotIn("content", out)

        long_cmd = "python - <<'PY'\n" + ("print(1)\n" * 100)
        out = summarize_tool_args("bash", {"command": long_cmd})
        self.assertEqual(len(out["command"]), 300)
        self.assertEqual(out["command_chars"], len(long_cmd))

    def test_seq_continues_when_appending_to_existing_file(self):
        with tempfile.TemporaryDirectory() as td:
            t1 = Timeline(td)
            t1.record("run_start")
            t2 = Timeline(td)
            rec = t2.record("run_end")
            self.assertEqual(rec["seq"], 2)
            rows = Path(t2.path).read_text().splitlines()
            self.assertEqual(len(rows), 2)


if __name__ == "__main__":
    unittest.main()
