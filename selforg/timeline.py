"""Append-only per-step timing log using a monotonic clock alongside wall time."""
from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
import time
from typing import Any, Callable


def summarize_tool_args(name: str, args: Any, command_chars: int = 300) -> dict[str, Any]:
    if not isinstance(args, dict):
        return {}
    out: dict[str, Any] = {}
    for key in ("file_path", "path", "cwd", "task_id", "key", "to"):
        val = args.get(key)
        if val is not None and not isinstance(val, (dict, list)):
            out[key] = str(val)[:300]
    cmd = args.get("command") if args.get("command") is not None else args.get("cmd")
    if cmd is not None:
        text = str(cmd)
        out["command"] = text[:command_chars]
        out["command_chars"] = len(text)
    if isinstance(args.get("edits"), list):
        out["edits_count"] = len(args["edits"])
    if isinstance(args.get("content"), str):
        out["content_chars"] = len(args["content"])
    return out


def _text_preview(text: Any, limit: int = 200) -> str | None:
    if text is None:
        return None
    s = str(text).replace("\n", " ").strip()
    return s[:limit] if s else None


class Timeline:
    """Writes one JSON line per recorded step; monotonic t_mono never jumps on host sleep."""

    def __init__(self, run_dir: Path | str, *, clock: Callable[[], float] | None = None,
                 wall_clock: Callable[[], float] | None = None, enabled: bool = True):
        self.path = Path(run_dir) / "timeline.jsonl"
        self.clock = clock or time.monotonic
        self.wall_clock = wall_clock or time.time
        self.enabled = enabled
        self.start_mono = self.clock()
        self.seq = 0
        if self.enabled and self.path.is_file():
            with self.path.open(encoding="utf-8") as fh:
                self.seq = sum(1 for line in fh if line.strip())
        self.agent_seq: dict[str, int] = {}
        self.agent_tool_steps: dict[str, int] = {}
        self.inflight: dict[tuple[str, str], dict[str, Any]] = {}

    def reset_clock(self) -> None:
        self.start_mono = self.clock()

    def record(self, kind: str, *, agent_id: str = "harness", attempt: int = 0,
               step: int | None = None, **fields: Any) -> dict[str, Any]:
        self.seq += 1
        aseq = self.agent_seq.get(agent_id, 0) + 1
        self.agent_seq[agent_id] = aseq
        mono_now = self.clock()
        wall_now = self.wall_clock()
        rec: dict[str, Any] = {
            "seq": self.seq,
            "agent_seq": aseq,
            "t_mono": round(mono_now - self.start_mono, 6),
            "wall_ts": round(wall_now, 6),
            "wall_iso": dt.datetime.fromtimestamp(wall_now, dt.timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            "agent_id": agent_id,
            "attempt": attempt,
            "kind": kind,
        }
        if step is not None:
            rec["step"] = step
        rec.update({k: v for k, v in fields.items() if v is not None})
        if self.enabled:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        return rec

    def tool_call_started(self, agent_id: str, attempt: int, call_id: Any,
                          name: str, args: Any) -> dict[str, Any]:
        step = self.agent_tool_steps.get(agent_id, 0) + 1
        self.agent_tool_steps[agent_id] = step
        cid = str(call_id) if call_id is not None else f"auto-{attempt}-{step}"
        now_mono = self.clock()
        self.inflight[(agent_id, cid)] = {
            "tool": name, "start_mono": now_mono, "step": step, "attempt": attempt,
        }
        return self.record(
            "tool_call", agent_id=agent_id, attempt=attempt, step=step,
            call_id=cid, tool=name, args=summarize_tool_args(name, args),
        )

    def tool_call_finished(self, agent_id: str, attempt: int, call_id: Any,
                           name: str | None = None, is_error: bool | None = None,
                           output: Any = None) -> dict[str, Any]:
        now_mono = self.clock()
        cid = str(call_id) if call_id is not None else ""
        info = self.inflight.pop((agent_id, cid), None) if cid else None
        duration_ms = round((now_mono - info["start_mono"]) * 1000.0, 3) if info is not None else None
        step = info["step"] if info is not None else self.agent_tool_steps.get(agent_id, 0)
        tool = (info["tool"] if info is not None else None) or name or None
        return self.record(
            "tool_result", agent_id=agent_id, attempt=attempt, step=step or None,
            call_id=cid or None, tool=tool, duration_ms=duration_ms,
            is_error=is_error if is_error is not None else None,
            output_preview=_text_preview(output),
        )

    def clear_inflight(self, agent_id: str, attempt: int | None = None) -> int:
        keys = [k for k in self.inflight if k[0] == agent_id and (attempt is None or self.inflight[k]["attempt"] == attempt)]
        for k in keys:
            del self.inflight[k]
        return len(keys)
