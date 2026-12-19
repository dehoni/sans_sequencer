"""Atomic checkpointing and crash recovery for Bluesky experiment execution.

Conforms to Section 5, 6, and 11 of Bluesky_plan.md:
  1. Atomic Checkpointing: persists Experiment state, active measurement, and DAE run info.
  2. Crash Liveness & Recovery: detects interrupted execution and verifies hardware DAE state.
  3. Active Run Adoption: if the sequencer crashed while a DAE run was counting, the restarted
     system adopts the counting run without beam time loss, records the NeXus data file,
     and seamlessly resumes the experiment queue.
"""
from __future__ import annotations

import json
import os
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from .bluesky_isis_adapter import IsisDaqAdapter
from .bluesky_models import Experiment, Measurement, MeasurementState
from .drivers.base import ShouldAbort


@dataclass
class ExperimentCheckpoint:
    """Snapshot of an active Bluesky experiment run for crash recovery."""
    experiment: Experiment
    active_measurement_id: Optional[str] = None
    active_run_info: Optional[Dict[str, Any]] = None
    status: str = "running"  # "running", "interrupted", "completed"
    timestamp: float = field(default_factory=time.time)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "experiment": self.experiment.to_dict(),
            "active_measurement_id": self.active_measurement_id,
            "active_run_info": dict(self.active_run_info) if self.active_run_info else None,
            "status": self.status,
            "timestamp": self.timestamp,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> ExperimentCheckpoint:
        exp = Experiment.from_dict(data["experiment"])
        return cls(
            experiment=exp,
            active_measurement_id=data.get("active_measurement_id"),
            active_run_info=data.get("active_run_info"),
            status=str(data.get("status", "running")),
            timestamp=float(data.get("timestamp", time.time())),
        )


def save_experiment_checkpoint(
    path: str,
    experiment: Experiment,
    active_measurement_id: Optional[str] = None,
    run_info: Optional[Dict[str, Any]] = None,
    status: str = "running",
) -> None:
    """Atomically writes experiment checkpoint to disk."""
    checkpoint = ExperimentCheckpoint(
        experiment=experiment,
        active_measurement_id=active_measurement_id,
        active_run_info=run_info,
        status=status,
    )
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)

    data_str = json.dumps(checkpoint.to_dict(), indent=2)
    # Write via temporary file and atomic replace
    fd, tmp_path = tempfile.mkstemp(dir=p.parent, prefix="chk_", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(data_str)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, p)
    except Exception:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
        raise


def load_experiment_checkpoint(path: str) -> Optional[ExperimentCheckpoint]:
    """Loads an experiment checkpoint from disk, returning None if missing or corrupted."""
    p = Path(path)
    if not p.exists():
        return None
    try:
        with open(p, "r", encoding="utf-8") as f:
            data = json.load(f)
        return ExperimentCheckpoint.from_dict(data)
    except Exception:
        return None


def adopt_checkpoint_run(
    checkpoint: ExperimentCheckpoint,
    adapter: IsisDaqAdapter,
    should_abort: ShouldAbort = lambda: False,
) -> bool:
    """Adopts a counting DAE run left active from an interrupted experiment session.

    Returns True if a counting run was successfully adopted and recorded.
    """
    if not checkpoint.active_measurement_id or not checkpoint.active_run_info:
        return False

    meas = checkpoint.experiment.get_measurement(checkpoint.active_measurement_id)
    if meas is None:
        return False

    if meas.state == MeasurementState.COMPLETED:
        return False

    adapter.adopt_running_acquisition(
        measurement=meas,
        info=checkpoint.active_run_info,
        should_abort=should_abort,
    )
    return True
