"""Crash recovery: autosave files, start points and the "is our run still counting?" check.

Two files live in the recovery directory (recovery_dir()):

run_checkpoint.json
    Written by the *worker process* (atomically) at every step boundary of a
    run: the sequence being run, the current position (step + loop
    iterations), each step's status and -- on a live run -- the DAE run that
    is counting (run number, title, target duration). It is deleted when a
    run completes or is aborted by the user and kept when the run stops with
    an error or is interrupted (GUI or worker crash), so the next start of the
    application can continue from the same point.

document_autosave.json
    Written by the GUI a couple of seconds after every edit: the sequence as
    being edited (including edits made while a run is paused), with the file
    it belongs to. Cleared on save / clean exit.

No Qt here: the worker uses this module as well as the GUI.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .blocktree import Step, iter_steps
from .models import Block, InstrumentSetupBlock, LoopBlock, SampleBlock, SampleEnvironmentBlock, Sequence

CHECKPOINT_FILE = "run_checkpoint.json"
DOCUMENT_FILE = "document_autosave.json"
CHECKPOINT_FORMAT = 1

# DAE states in which a run exists and is (or can continue) counting.
COUNTING_STATES = ("RUNNING", "WAITING", "VETOING", "PAUSED", "PAUSING", "RESUMING", "BEGINNING")


# ------------------------------------------------------------------- files


def recovery_dir() -> Path:
    """Per-user folder for recovery files ($SANS_SEQUENCER_RECOVERY_DIR overrides)."""
    override = os.environ.get("SANS_SEQUENCER_RECOVERY_DIR")
    if override:
        base = Path(override)
    elif sys.platform.startswith("win"):
        base = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local")) / "sans_sequencer" / "recovery"
    else:
        base = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local" / "state")) / "sans_sequencer" / "recovery"
    base.mkdir(parents=True, exist_ok=True)
    return base


def checkpoint_path() -> Path:
    return recovery_dir() / CHECKPOINT_FILE


def document_path() -> Path:
    return recovery_dir() / DOCUMENT_FILE


def atomic_write_json(path: Path, data: Dict[str, Any]) -> None:
    """Write via a temporary file + rename so a crash never leaves half a file."""
    path = Path(path)
    fd, tmp = tempfile.mkstemp(prefix=path.name, suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=1)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def read_json(path: Path) -> Optional[Dict[str, Any]]:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def remove(path: Path) -> None:
    try:
        Path(path).unlink()
    except FileNotFoundError:
        pass


def pid_alive(pid: Optional[int]) -> bool:
    if not pid:
        return False
    if sys.platform == "win32":
        try:
            import ctypes
            kernel32 = ctypes.windll.kernel32
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            SYNCHRONIZE = 0x00100000
            handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION | SYNCHRONIZE, False, int(pid))
            if handle:
                kernel32.CloseHandle(handle)
                return True
            return False
        except Exception:
            return False
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except (OSError, ValueError):
        return False
    return True


def worker_running(pid: Optional[int]) -> bool:
    """A worker process of a previous session is still alive (pid not reused by something else)."""
    if not pid_alive(pid):
        return False
    # On Linux and systems with /proc:
    cmdline = Path(f"/proc/{int(pid)}/cmdline")
    if cmdline.exists():
        try:
            return b"multiprocessing" in cmdline.read_bytes()
        except OSError:
            return True
    # On Windows: verify process image name is python
    if sys.platform == "win32":
        try:
            import ctypes
            from ctypes import wintypes
            kernel32 = ctypes.windll.kernel32
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
            if handle:
                try:
                    buf = ctypes.create_unicode_buffer(1024)
                    size = wintypes.DWORD(len(buf))
                    if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                        name = buf.value.lower()
                        return "python" in name
                finally:
                    kernel32.CloseHandle(handle)
        except Exception:
            pass
    return True


def now() -> float:
    return time.time()


# ------------------------------------------------------------ start points


@dataclass(frozen=True)
class StartPoint:
    """Where to (re)start: a block plus the iteration (0-based) of each loop
    that encloses it. If `block_id` is itself a loop, its own iteration may be
    given too (start at the top of that iteration)."""

    block_id: str
    loop_iterations: Dict[str, int] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {"block_id": self.block_id, "loop_iterations": dict(self.loop_iterations)}

    @staticmethod
    def from_dict(data: Dict[str, Any]) -> "StartPoint":
        return StartPoint(str(data["block_id"]), {str(k): int(v) for k, v in (data.get("loop_iterations") or {}).items()})


def find_path(blocks: List[Block], block_id: str) -> Optional[List[Block]]:
    """Blocks from the top level down to `block_id` (inclusive), or None."""
    for block in blocks:
        if block.id == block_id:
            return [block]
        if isinstance(block, LoopBlock):
            sub = find_path(block.children, block_id)
            if sub is not None:
                return [block] + sub
    return None


def enclosing_loops(blocks: List[Block], block_id: str) -> List[LoopBlock]:
    """Loops containing `block_id`, outermost first (plus the block if it is a loop)."""
    path = find_path(blocks, block_id) or []
    return [b for b in path if isinstance(b, LoopBlock)]


def _subtree_ids(block: Block) -> set:
    ids = {block.id}
    if isinstance(block, LoopBlock):
        for child in block.children:
            ids |= _subtree_ids(child)
    return ids


def step_index(blocks: List[Block], start: StartPoint, steps: Optional[List[Step]] = None) -> Optional[int]:
    """Index into list(iter_steps(blocks)) of the first step at `start`, or None."""
    path = find_path(blocks, start.block_id)
    if path is None:
        return None
    wanted = {loop.id: start.loop_iterations.get(loop.id, 0) for loop in path if isinstance(loop, LoopBlock)}
    inside = _subtree_ids(path[-1])
    steps = list(iter_steps(blocks)) if steps is None else steps
    for i, step in enumerate(steps):
        if step.block.id not in inside:
            continue
        iterations = {loop.id: it for loop, it in step.loop_path}
        if all(iterations.get(loop_id) == it for loop_id, it in wanted.items()):
            return i
    return None


def start_point_for_step(step: Step) -> StartPoint:
    return StartPoint(step.block.id, {loop.id: it for loop, it in step.loop_path})


def next_start_point(blocks: List[Block], position: StartPoint) -> Optional[StartPoint]:
    """The step after `position` in execution order (None at the end)."""
    steps = list(iter_steps(blocks))
    i = step_index(blocks, position, steps)
    if i is None or i + 1 >= len(steps):
        return None
    return start_point_for_step(steps[i + 1])


def setpoints_before(blocks: List[Block], start: StartPoint) -> Dict[str, float]:
    """Rack setpoints in effect when execution reaches `start` (in order, with loops)."""
    steps = list(iter_steps(blocks))
    i = step_index(blocks, start, steps)
    current: Dict[str, float] = {}
    for step in steps[: i if i is not None else 0]:
        if isinstance(step.block, SampleEnvironmentBlock):
            current.update(step.block.setpoints)
    return current


def setup_before(blocks: List[Block], start: StartPoint) -> Optional[InstrumentSetupBlock]:
    """The Instrument setup step in effect when execution reaches `start`
    (None if no setup step comes before it)."""
    steps = list(iter_steps(blocks))
    i = step_index(blocks, start, steps)
    found = None
    for step in steps[: i if i is not None else 0]:
        if isinstance(step.block, InstrumentSetupBlock):
            found = step.block
    return found


def runs_before(sequence: Sequence, start: Optional[StartPoint]) -> int:
    """Runs (not marked done) that come before `start` and so will not be measured."""
    if start is None:
        return 0
    steps = list(iter_steps(sequence.blocks))
    i = step_index(sequence.blocks, start, steps)
    if i is None:
        return 0
    return sum(
        1 for s in steps[:i]
        if isinstance(s.block, SampleBlock) and not s.block.done and s.block.sample_id in sequence.samples
    )


def validate_start(blocks: List[Block], start: StartPoint) -> Optional[str]:
    """Problem with a start point, or None."""
    path = find_path(blocks, start.block_id)
    if path is None:
        return "the selected step is no longer in the sequence"
    for loop in (b for b in path if isinstance(b, LoopBlock)):
        it = start.loop_iterations.get(loop.id, 0)
        if not 0 <= it < loop.repeat_count:
            return f"loop iteration {it + 1} is outside 1–{loop.repeat_count}"
    if step_index(blocks, start) is None:
        return "there is nothing to run from that point (empty loop?)"
    return None


# ------------------------------------------------------------- checkpoint


def read_checkpoint() -> Optional[Dict[str, Any]]:
    data = read_json(checkpoint_path())
    if not data or data.get("format") != CHECKPOINT_FORMAT or "sequence" not in data:
        return None
    return data


def clear_checkpoint() -> None:
    remove(checkpoint_path())


def read_document_autosave() -> Optional[Dict[str, Any]]:
    data = read_json(document_path())
    return data if data and "sequence" in data else None


def write_document_autosave(data: Dict[str, Any]) -> None:
    atomic_write_json(document_path(), data)


def clear_document_autosave() -> None:
    remove(document_path())


def resume_point(checkpoint: Dict[str, Any], blocks: List[Block]) -> Tuple[Optional[StartPoint], str]:
    """Where a checkpointed run should continue, and a short explanation.

    A step that was in progress is run again from its start -- unless its DAE
    run is still counting, which the caller adopts instead. A step that had
    finished continues with the step after it.
    """
    position = checkpoint.get("position")
    if not position:
        first = list(iter_steps(blocks))[:1]
        return (start_point_for_step(first[0]) if first else None), "the run stopped before its first step"
    point = StartPoint.from_dict(position)
    if find_path(blocks, point.block_id) is None:
        return None, "the step that was running is no longer in the sequence"
    if position.get("finished"):
        nxt = next_start_point(blocks, point)
        if nxt is None:
            return None, "the last step had finished: nothing is left to run"
        return nxt, "continuing with the step after the last one that finished"
    return point, "the step that was in progress"


@dataclass(frozen=True)
class RunCheck:
    ok: bool
    message: str


def check_active_run(active_run: Optional[Dict[str, Any]], runstate: str, run_number: Any) -> RunCheck:
    """Compare the run recorded in the checkpoint with what the DAE reports now."""
    state = (runstate or "").upper()
    try:
        current = int(str(run_number).strip())
    except (TypeError, ValueError):
        current = None
    if active_run:
        expected = active_run.get("run_number")
        try:
            expected = int(str(expected).strip())
        except (TypeError, ValueError):
            expected = None
        title = active_run.get("title") or ""
        if state in COUNTING_STATES and expected is not None and current == expected:
            return RunCheck(True, f"run {expected} ({title}) is still {state}")
        if state in COUNTING_STATES:
            return RunCheck(
                False,
                f"run {expected} ({title}) was counting when the sequencer stopped, but the DAE is now "
                f"{state} with run {current if current is not None else '?'}.",
            )
        return RunCheck(
            False,
            f"run {expected} ({title}) was counting when the sequencer stopped, but it is no longer running: "
            f"the DAE is {state or 'not responding'}.",
        )
    if state == "SETUP":
        return RunCheck(True, "no run was counting and the DAE is in SETUP")
    if state in COUNTING_STATES:
        return RunCheck(
            False,
            f"no run was recorded as counting, but the DAE is {state} with run "
            f"{current if current is not None else '?'} (perhaps begun just before the crash, or by someone else).",
        )
    return RunCheck(False, f"the DAE is {state or 'not responding'}; a live run needs it in SETUP.")


# -------------------------------------------------- Temporal Workflow Recovery


@dataclass
class TemporalRecoverySession:
    """Represents the recovery state of a durable Temporal experiment workflow.

    Replaces the legacy file-based checkpoint (run_checkpoint.json) and OS PID
    sniffing with durable workflow state queries and server-side execution tracking.
    """

    workflow_id: str
    state: str  # "running" | "paused" | "aborted" | "completed" | "error"
    current_block_id: Optional[str] = None
    loop_stack: List[Tuple[str, int]] = field(default_factory=list)
    statuses: Dict[str, str] = field(default_factory=dict)
    sequence: Optional[Sequence] = None
    active_run: Optional[Dict[str, Any]] = None

    def to_checkpoint_dict(self) -> Dict[str, Any]:
        """Convert Temporal workflow query state into a dictionary compatible
        with the GUI recovery dialogs and resumption handlers."""
        loop_iterations = {loop_id: it for loop_id, it in self.loop_stack}
        position = {
            "block_id": self.current_block_id or "",
            "loop_iterations": loop_iterations,
            "finished": self.current_block_id is None,
        }
        from .sequence_io import sequence_to_dict

        return {
            "format": CHECKPOINT_FORMAT,
            "temporal_workflow_id": self.workflow_id,
            "state": self.state,
            "sequence": sequence_to_dict(self.sequence) if self.sequence else None,
            "position": position,
            "statuses": dict(self.statuses),
            "active_run": self.active_run,
            "instrument": self.sequence.setup.instrument_name if self.sequence else "LARMOR",
            "mode": "genie" if self.sequence and self.sequence.setup.instrument_name else "mock",
        }

    @staticmethod
    def from_query_status(workflow_id: str, status: Dict[str, Any]) -> "TemporalRecoverySession":
        from .sequence_io import sequence_from_dict

        seq_dict = status.get("sequence")
        sequence = sequence_from_dict(seq_dict) if seq_dict else None
        return TemporalRecoverySession(
            workflow_id=workflow_id,
            state=status.get("state", "running"),
            current_block_id=status.get("current_block_id"),
            loop_stack=status.get("loop_stack") or [],
            statuses=status.get("statuses") or {},
            sequence=sequence,
            active_run=status.get("active_run"),
        )


def temporal_resume_point(
    session: TemporalRecoverySession, blocks: List[Block]
) -> Tuple[Optional[StartPoint], str]:
    """Determine where execution should continue from a Temporal recovery session."""
    if not session.current_block_id:
        first = list(iter_steps(blocks))[:1]
        return (start_point_for_step(first[0]) if first else None), "Temporal workflow has not started any step yet"

    loop_iterations = {loop_id: it for loop_id, it in session.loop_stack}
    point = StartPoint(session.current_block_id, loop_iterations)
    if find_path(blocks, point.block_id) is None:
        return None, "the step currently recorded in Temporal is no longer in the sequence"

    return point, f"resuming Temporal workflow from active block {point.block_id}"

