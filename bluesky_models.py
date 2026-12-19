"""Bluesky measurement domain models and lifecycle specifications for ISIS SANS instruments.

Implements the fundamental conceptual architecture proposed in Bluesky_plan.md:
  1. Measurement is a first-class entity with identity, revision, lifecycle state,
     acquisition parameters, sample environment parameters, and metadata.
  2. Decoupled instrument configuration and modular experimental parameters.
  3. Dynamic experiment definition as an editable collection of measurements.
  4. Explicit lifecycle states distinguishing STOPPED (early termination with valid data)
     from ABORTED (early termination with discarded data).
  5. Metadata hierarchy: Experiment -> Measurement -> AcquisitionAttempt -> AcquisitionSegment -> DataFiles.
  6. Seamless bidirectional conversion to/from legacy sans_sequencer Sequence structures,
     guaranteeing downstream Mantid reduction metadata preservation (ID, MEAS:ID, MEAS:SUBID).
"""
from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, List, Optional, Sequence as TypingSequence, Tuple

from .blocktree import assign_meas_ids, assign_step_meas_ids, iter_steps
from .models import (
    Duration,
    DurationUnit,
    InstrumentSetupBlock,
    LoopBlock,
    RunType,
    Sample,
    SampleBlock,
    SampleEnvironmentBlock,
    Sequence,
    WaitBlock,
)


class MeasurementMode(str, Enum):
    """Acquisition mode defining how the instrument acquires neutron data."""
    SANS = "SANS"
    TRANS = "TRANS"
    SANS_TRANS = "SANS/TRANS"
    CONTINUOUS_SCAN = "CONTINUOUS_SCAN"
    POINT = "POINT"


class MeasurementState(str, Enum):
    """Lifecycle state of a scientific measurement."""
    PENDING = "PENDING"
    PREPARING = "PREPARING"
    READY = "READY"
    ACQUIRING = "ACQUIRING"
    PAUSED = "PAUSED"
    STOPPED = "STOPPED"      # Early termination, recorded data remains valid
    ABORTED = "ABORTED"      # Early termination, recorded data is discarded
    FAILED = "FAILED"        # Error during preparation or acquisition
    COMPLETED = "COMPLETED"  # Successfully finished
    SKIPPED = "SKIPPED"      # Explicitly skipped from execution


# Valid state machine transitions
_VALID_TRANSITIONS: Dict[MeasurementState, Tuple[MeasurementState, ...]] = {
    MeasurementState.PENDING: (
        MeasurementState.PREPARING,
        MeasurementState.SKIPPED,
        MeasurementState.ABORTED,
    ),
    MeasurementState.PREPARING: (
        MeasurementState.READY,
        MeasurementState.FAILED,
        MeasurementState.ABORTED,
    ),
    MeasurementState.READY: (
        MeasurementState.ACQUIRING,
        MeasurementState.FAILED,
        MeasurementState.ABORTED,
    ),
    MeasurementState.ACQUIRING: (
        MeasurementState.PAUSED,
        MeasurementState.STOPPED,
        MeasurementState.ABORTED,
        MeasurementState.FAILED,
        MeasurementState.COMPLETED,
    ),
    MeasurementState.PAUSED: (
        MeasurementState.ACQUIRING,
        MeasurementState.STOPPED,
        MeasurementState.ABORTED,
        MeasurementState.FAILED,
    ),
    MeasurementState.STOPPED: (
        MeasurementState.PENDING,  # Retry
    ),
    MeasurementState.ABORTED: (
        MeasurementState.PENDING,  # Retry
    ),
    MeasurementState.FAILED: (
        MeasurementState.PENDING,  # Retry
    ),
    MeasurementState.COMPLETED: (),
    MeasurementState.SKIPPED: (
        MeasurementState.PENDING,  # Un-skip
    ),
}


class InvalidStateTransitionError(RuntimeError):
    """Raised when an illegal lifecycle state transition is attempted."""


@dataclass(frozen=True)
class AcquisitionSpec:
    """Specifies acquisition conditions and termination threshold."""
    duration: Duration
    target_counts: Optional[int] = None
    tolerance: Optional[float] = None

    def __post_init__(self) -> None:
        if self.target_counts is not None and self.target_counts <= 0:
            raise ValueError(f"target_counts must be positive, got {self.target_counts}")

    def to_dict(self) -> Dict[str, Any]:
        result: Dict[str, Any] = {
            "duration": {
                "value": self.duration.value,
                "unit": self.duration.unit.value,
            }
        }
        if self.target_counts is not None:
            result["target_counts"] = self.target_counts
        if self.tolerance is not None:
            result["tolerance"] = self.tolerance
        return result

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> AcquisitionSpec:
        dur_data = data["duration"]
        duration = Duration(
            value=float(dur_data["value"]),
            unit=DurationUnit(dur_data["unit"]),
        )
        return cls(
            duration=duration,
            target_counts=data.get("target_counts"),
            tolerance=data.get("tolerance"),
        )


@dataclass(frozen=True)
class EnvironmentParameter:
    """Modular representation of a sample environment parameter (magnet, furnace, changer, etc.)."""
    name: str
    value: Any
    unit: str = ""
    tolerance: Optional[float] = None
    wait_for_stability: bool = True

    def to_dict(self) -> Dict[str, Any]:
        result: Dict[str, Any] = {
            "name": self.name,
            "value": self.value,
            "unit": self.unit,
            "wait_for_stability": self.wait_for_stability,
        }
        if self.tolerance is not None:
            result["tolerance"] = self.tolerance
        return result

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> EnvironmentParameter:
        return cls(
            name=str(data["name"]),
            value=data["value"],
            unit=str(data.get("unit", "")),
            tolerance=data.get("tolerance"),
            wait_for_stability=bool(data.get("wait_for_stability", True)),
        )


@dataclass(frozen=True)
class ContinuousScanSpec:
    """Specification for acquiring neutron events continuously while ramping a parameter."""
    parameter: str
    start: float
    stop: float
    rate: float
    unit: str

    def __post_init__(self) -> None:
        if self.rate <= 0:
            raise ValueError(f"scan rate must be strictly positive, got {self.rate}")
        if self.start == self.stop:
            raise ValueError(f"scan start ({self.start}) and stop ({self.stop}) must differ")

    @property
    def estimated_duration_seconds(self) -> float:
        return abs(self.stop - self.start) / self.rate

    def to_dict(self) -> Dict[str, Any]:
        return {
            "parameter": self.parameter,
            "start": self.start,
            "stop": self.stop,
            "rate": self.rate,
            "unit": self.unit,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> ContinuousScanSpec:
        return cls(
            parameter=str(data["parameter"]),
            start=float(data["start"]),
            stop=float(data["stop"]),
            rate=float(data["rate"]),
            unit=str(data["unit"]),
        )


@dataclass
class AcquisitionSegment:
    """Uninterrupted data acquisition segment (e.g., between pause and resume)."""
    segment_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    segment_index: int = 0
    start_time: float = field(default_factory=time.time)
    stop_time: Optional[float] = None
    data_files: List[str] = field(default_factory=list)
    run_numbers: List[int] = field(default_factory=list)
    metadata: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "segment_id": self.segment_id,
            "segment_index": self.segment_index,
            "start_time": self.start_time,
            "stop_time": self.stop_time,
            "data_files": list(self.data_files),
            "run_numbers": list(self.run_numbers),
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> AcquisitionSegment:
        return cls(
            segment_id=data.get("segment_id", str(uuid.uuid4())),
            segment_index=int(data.get("segment_index", 0)),
            start_time=float(data.get("start_time", time.time())),
            stop_time=data.get("stop_time"),
            data_files=list(data.get("data_files", [])),
            run_numbers=list(data.get("run_numbers", [])),
            metadata=dict(data.get("metadata", {})),
        )


@dataclass
class AcquisitionAttempt:
    """Represents an execution attempt for a measurement."""
    attempt_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    attempt_index: int = 1
    measurement_id: str = ""
    revision: int = 1
    state: MeasurementState = MeasurementState.PENDING
    start_time: Optional[float] = None
    stop_time: Optional[float] = None
    segments: List[AcquisitionSegment] = field(default_factory=list)
    error_message: Optional[str] = None

    def new_segment(self) -> AcquisitionSegment:
        seg = AcquisitionSegment(segment_index=len(self.segments))
        self.segments.append(seg)
        return seg

    def to_dict(self) -> Dict[str, Any]:
        return {
            "attempt_id": self.attempt_id,
            "attempt_index": self.attempt_index,
            "measurement_id": self.measurement_id,
            "revision": self.revision,
            "state": self.state.value,
            "start_time": self.start_time,
            "stop_time": self.stop_time,
            "segments": [s.to_dict() for s in self.segments],
            "error_message": self.error_message,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> AcquisitionAttempt:
        return cls(
            attempt_id=data.get("attempt_id", str(uuid.uuid4())),
            attempt_index=int(data.get("attempt_index", 1)),
            measurement_id=str(data.get("measurement_id", "")),
            revision=int(data.get("revision", 1)),
            state=MeasurementState(data.get("state", MeasurementState.PENDING.value)),
            start_time=data.get("start_time"),
            stop_time=data.get("stop_time"),
            segments=[AcquisitionSegment.from_dict(s) for s in data.get("segments", [])],
            error_message=data.get("error_message"),
        )


@dataclass
class Measurement:
    """First-class scientific measurement entity with revisioning and lifecycle management.

    Addresses the core requirements of Bluesky_plan.md:
      - Stable identifier (measurement_id) independent of execution queue position.
      - Explicit revision tracking when modified.
      - Declarative specification of acquisition conditions, environment, and instrument setup.
      - Independent lifecycle states (PENDING, PREPARING, READY, ACQUIRING, PAUSED,
        STOPPED, ABORTED, FAILED, COMPLETED).
      - Traceable execution attempts and segments referencing resulting NeXus data files.
    """
    measurement_id: str
    mode: MeasurementMode
    sample_name: str
    acquisition: AcquisitionSpec
    revision: int = 1
    name: str = ""
    sample_id: str = ""
    sample_uuid: str = ""
    background_name: str = ""
    background_uuid: str = ""
    meas_id: str = ""
    environment: Dict[str, EnvironmentParameter] = field(default_factory=dict)
    instrument_config: Dict[str, Any] = field(default_factory=dict)
    scan_spec: Optional[ContinuousScanSpec] = None
    state: MeasurementState = MeasurementState.PENDING
    attempts: List[AcquisitionAttempt] = field(default_factory=list)
    metadata: Dict[str, Any] = field(default_factory=dict)
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)

    def __post_init__(self) -> None:
        if self.revision < 1:
            raise ValueError(f"revision must be >= 1, got {self.revision}")
        if not self.measurement_id:
            raise ValueError("measurement_id cannot be empty")
        if not self.name:
            self.name = f"{self.sample_name}_{self.mode.value}"
        if not self.sample_id:
            self.sample_id = self.sample_name
        if not self.meas_id:
            self.meas_id = str(uuid.uuid4())

    def _transition_to(self, new_state: MeasurementState) -> None:
        valid = _VALID_TRANSITIONS.get(self.state, ())
        if new_state not in valid:
            raise InvalidStateTransitionError(
                f"Cannot transition measurement '{self.measurement_id}' from {self.state.value} to {new_state.value}. "
                f"Valid next states: {[s.value for s in valid]}"
            )
        self.state = new_state
        self.updated_at = time.time()
        if self.attempts:
            self.attempts[-1].state = new_state

    # --- Lifecycle State Machine Transitions ---

    def prepare(self) -> AcquisitionAttempt:
        """Move from PENDING to PREPARING; creates a new AcquisitionAttempt."""
        self._transition_to(MeasurementState.PREPARING)
        attempt = AcquisitionAttempt(
            attempt_index=len(self.attempts) + 1,
            measurement_id=self.measurement_id,
            revision=self.revision,
            state=MeasurementState.PREPARING,
            start_time=time.time(),
        )
        self.attempts.append(attempt)
        return attempt

    def ready(self) -> None:
        """Hardware and environment prepared; ready to begin acquisition."""
        self._transition_to(MeasurementState.READY)

    def start_acquire(self) -> AcquisitionSegment:
        """Begin active data collection."""
        self._transition_to(MeasurementState.ACQUIRING)
        if not self.attempts:
            self.prepare()
        return self.attempts[-1].new_segment()

    def pause(self) -> None:
        """Temporarily suspend acquisition while preserving state."""
        self._transition_to(MeasurementState.PAUSED)
        if self.attempts and self.attempts[-1].segments:
            self.attempts[-1].segments[-1].stop_time = time.time()

    def resume(self) -> AcquisitionSegment:
        """Resume acquisition after pause; starts a new segment."""
        self._transition_to(MeasurementState.ACQUIRING)
        return self.attempts[-1].new_segment()

    def stop(self) -> None:
        """End acquisition early; recorded data remains valid."""
        self._transition_to(MeasurementState.STOPPED)
        now = time.time()
        if self.attempts:
            self.attempts[-1].stop_time = now
            if self.attempts[-1].segments and self.attempts[-1].segments[-1].stop_time is None:
                self.attempts[-1].segments[-1].stop_time = now

    def abort(self, reason: str = "") -> None:
        """Abort acquisition; recorded data is invalidated."""
        self._transition_to(MeasurementState.ABORTED)
        now = time.time()
        if self.attempts:
            self.attempts[-1].stop_time = now
            self.attempts[-1].error_message = reason
            if self.attempts[-1].segments and self.attempts[-1].segments[-1].stop_time is None:
                self.attempts[-1].segments[-1].stop_time = now

    def fail(self, error: str) -> None:
        """Mark acquisition as failed due to error."""
        self._transition_to(MeasurementState.FAILED)
        now = time.time()
        if self.attempts:
            self.attempts[-1].stop_time = now
            self.attempts[-1].error_message = error
            if self.attempts[-1].segments and self.attempts[-1].segments[-1].stop_time is None:
                self.attempts[-1].segments[-1].stop_time = now

    def complete(self) -> None:
        """Successfully finished acquisition."""
        self._transition_to(MeasurementState.COMPLETED)
        now = time.time()
        if self.attempts:
            self.attempts[-1].stop_time = now
            if self.attempts[-1].segments and self.attempts[-1].segments[-1].stop_time is None:
                self.attempts[-1].segments[-1].stop_time = now

    def skip(self) -> None:
        """Omit measurement from execution."""
        self._transition_to(MeasurementState.SKIPPED)

    def retry(self) -> None:
        """Reset terminal measurement back to PENDING for re-execution."""
        self._transition_to(MeasurementState.PENDING)

    # --- Revision Management ---

    def create_revision(
        self,
        acquisition: Optional[AcquisitionSpec] = None,
        environment: Optional[Dict[str, EnvironmentParameter]] = None,
        instrument_config: Optional[Dict[str, Any]] = None,
        scan_spec: Optional[ContinuousScanSpec] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> Measurement:
        """Creates an updated revision of this measurement.

        Preserves measurement_id and historical attempts while bumping revision
        number and creating a fresh PENDING lifecycle state for the new revision.
        """
        now = time.time()
        new_env = dict(self.environment)
        if environment is not None:
            new_env.update(environment)

        new_config = dict(self.instrument_config)
        if instrument_config is not None:
            new_config.update(instrument_config)

        new_meta = dict(self.metadata)
        if metadata is not None:
            new_meta.update(metadata)

        return Measurement(
            measurement_id=self.measurement_id,
            mode=self.mode,
            sample_name=self.sample_name,
            acquisition=acquisition if acquisition is not None else self.acquisition,
            revision=self.revision + 1,
            name=self.name,
            sample_id=self.sample_id,
            sample_uuid=self.sample_uuid,
            background_name=self.background_name,
            background_uuid=self.background_uuid,
            meas_id=self.meas_id,
            environment=new_env,
            instrument_config=new_config,
            scan_spec=scan_spec if scan_spec is not None else self.scan_spec,
            state=MeasurementState.PENDING,
            attempts=list(self.attempts),
            metadata=new_meta,
            created_at=self.created_at,
            updated_at=now,
        )

    # --- Serialization ---

    def to_dict(self) -> Dict[str, Any]:
        result: Dict[str, Any] = {
            "measurement_id": self.measurement_id,
            "revision": self.revision,
            "name": self.name,
            "mode": self.mode.value,
            "sample_name": self.sample_name,
            "sample_id": self.sample_id,
            "sample_uuid": self.sample_uuid,
            "background_name": self.background_name,
            "background_uuid": self.background_uuid,
            "meas_id": self.meas_id,
            "acquisition": self.acquisition.to_dict(),
            "environment": {k: v.to_dict() for k, v in self.environment.items()},
            "instrument_config": dict(self.instrument_config),
            "state": self.state.value,
            "attempts": [a.to_dict() for a in self.attempts],
            "metadata": dict(self.metadata),
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }
        if self.scan_spec is not None:
            result["scan_spec"] = self.scan_spec.to_dict()
        return result

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> Measurement:
        scan_spec = (
            ContinuousScanSpec.from_dict(data["scan_spec"])
            if data.get("scan_spec") is not None
            else None
        )
        return cls(
            measurement_id=str(data["measurement_id"]),
            mode=MeasurementMode(data["mode"]),
            sample_name=str(data["sample_name"]),
            acquisition=AcquisitionSpec.from_dict(data["acquisition"]),
            revision=int(data.get("revision", 1)),
            name=str(data.get("name", "")),
            sample_id=str(data.get("sample_id", "")),
            sample_uuid=str(data.get("sample_uuid", "")),
            background_name=str(data.get("background_name", "")),
            background_uuid=str(data.get("background_uuid", "")),
            meas_id=str(data.get("meas_id", "")),
            environment={
                k: EnvironmentParameter.from_dict(v)
                for k, v in data.get("environment", {}).items()
            },
            instrument_config=dict(data.get("instrument_config", {})),
            scan_spec=scan_spec,
            state=MeasurementState(data.get("state", MeasurementState.PENDING.value)),
            attempts=[AcquisitionAttempt.from_dict(a) for a in data.get("attempts", [])],
            metadata=dict(data.get("metadata", {})),
            created_at=float(data.get("created_at", time.time())),
            updated_at=float(data.get("updated_at", time.time())),
        )


@dataclass
class Experiment:
    """An experiment is a collection of measurements with execution rules and revision tracking.

    Implements the Experiment Service responsibility outlined in Bluesky_plan.md:
      - Independent of the physical execution queue.
      - Supports dynamic insertion, reordering, updating, and removal of measurements.
      - Stable measurement identifiers and revision history.
    """
    name: str
    experiment_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    instrument: str = "LARMOR"
    measurements: List[Measurement] = field(default_factory=list)
    metadata: Dict[str, Any] = field(default_factory=dict)
    created_at: float = field(default_factory=time.time)

    def add_measurement(self, measurement: Measurement, index: Optional[int] = None) -> None:
        """Add a measurement at the specified index or append to end."""
        if any(m.measurement_id == measurement.measurement_id for m in self.measurements):
            raise ValueError(f"Measurement '{measurement.measurement_id}' already exists in experiment")
        if index is None:
            self.measurements.append(measurement)
        else:
            self.measurements.insert(index, measurement)

    def get_measurement(self, measurement_id: str) -> Optional[Measurement]:
        for m in self.measurements:
            if m.measurement_id == measurement_id:
                return m
        return None

    def update_measurement(self, updated: Measurement) -> None:
        """Update a measurement by matching measurement_id (replacing with new revision)."""
        for i, m in enumerate(self.measurements):
            if m.measurement_id == updated.measurement_id:
                self.measurements[i] = updated
                return
        raise KeyError(f"Measurement '{updated.measurement_id}' not found in experiment")

    def remove_measurement(self, measurement_id: str) -> Measurement:
        """Remove and return measurement with given ID."""
        for i, m in enumerate(self.measurements):
            if m.measurement_id == measurement_id:
                return self.measurements.pop(i)
        raise KeyError(f"Measurement '{measurement_id}' not found in experiment")

    def reorder_measurements(self, ordered_ids: TypingSequence[str]) -> None:
        """Reorder measurements to match the provided list of IDs."""
        id_map = {m.measurement_id: m for m in self.measurements}
        if set(id_map.keys()) != set(ordered_ids):
            raise ValueError("ordered_ids must contain exactly all current measurement IDs")
        self.measurements = [id_map[mid] for mid in ordered_ids]

    def get_pending_measurements(self) -> List[Measurement]:
        """Returns all measurements eligible for execution."""
        return [m for m in self.measurements if m.state == MeasurementState.PENDING]

    def get_active_measurement(self) -> Optional[Measurement]:
        """Returns the currently active (PREPARING, READY, ACQUIRING, PAUSED) measurement."""
        active_states = {
            MeasurementState.PREPARING,
            MeasurementState.READY,
            MeasurementState.ACQUIRING,
            MeasurementState.PAUSED,
        }
        for m in self.measurements:
            if m.state in active_states:
                return m
        return None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "experiment_id": self.experiment_id,
            "instrument": self.instrument,
            "measurements": [m.to_dict() for m in self.measurements],
            "metadata": dict(self.metadata),
            "created_at": self.created_at,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> Experiment:
        return cls(
            name=str(data["name"]),
            experiment_id=data.get("experiment_id", str(uuid.uuid4())),
            instrument=str(data.get("instrument", "LARMOR")),
            measurements=[Measurement.from_dict(m) for m in data.get("measurements", [])],
            metadata=dict(data.get("metadata", {})),
            created_at=float(data.get("created_at", time.time())),
        )


# --- Legacy Sequence Interoperability Adapter ---


def sequence_to_experiment(sequence: Sequence, experiment_name: str = "Legacy SANS Sequence") -> Experiment:
    """Adapts an existing sans_sequencer Sequence into a Bluesky Experiment.

    Translates flattened steps into first-class Measurement entities while preserving:
      - Physical sample UUIDs ('ID')
      - Condition and loop-cycle specific measurement UUIDs ('MEAS:ID')
      - Background solvent/cell reference UUIDs ('MEAS:SUBID')
      - Sample environment rack temperatures
      - Optical aperture and sample geometry configurations
    """
    samples_by_id = (
        sequence.samples
        if isinstance(sequence.samples, dict)
        else {s.id: s for s in sequence.samples}
    )
    step_meas_ids = assign_step_meas_ids(sequence.blocks, samples_by_id)

    instrument = getattr(sequence.setup, "instrument_name", "") or getattr(sequence.setup, "instrument", "") or "LARMOR"

    experiment = Experiment(
        name=experiment_name,
        instrument=instrument,
    )

    current_env: Dict[str, EnvironmentParameter] = {}
    current_config: Dict[str, Any] = {
        "aperture": getattr(sequence.setup, "aperture", ""),
        "thickness": getattr(sequence.setup, "thickness", None),
    }

    # Track temperatures per rack
    for rack, block_name in getattr(sequence.setup, "rack_temperature_blocks", {}).items():
        current_env[f"temp_{rack}"] = EnvironmentParameter(
            name=f"temp_{rack}",
            value=20.0,
            unit="C",
        )

    meas_counter = 0

    for step in iter_steps(sequence.blocks):
        block = step.block
        if isinstance(block, SampleEnvironmentBlock):
            for rack, temp in block.setpoints.items():
                current_env[f"temp_{rack}"] = EnvironmentParameter(
                    name=f"temp_{rack}",
                    value=temp,
                    unit="C",
                    wait_for_stability=block.equilibration is not None,
                )
        elif isinstance(block, InstrumentSetupBlock):
            settings = block.settings()
            current_config.update(settings)
        elif isinstance(block, SampleBlock):
            meas_counter += 1
            sample = samples_by_id.get(block.sample_id)
            if sample is None:
                continue

            mode = MeasurementMode.SANS
            if sample.run_type == RunType.TRANS:
                mode = MeasurementMode.TRANS
            elif sample.run_type == RunType.SANS_TRANS:
                mode = MeasurementMode.SANS_TRANS

            step_env = dict(current_env)
            step_env["sample_position"] = EnvironmentParameter(
                name="sample_position",
                value=sample.rack_position,
                unit=f"rack_{sample.rack}",
            )

            instrument_cfg = dict(current_config)
            if sample.thickness is not None:
                instrument_cfg["sample_thickness"] = sample.thickness

            loop_coords = tuple(it for _, it in step.loop_path)
            meas_id_str = step_meas_ids.get((block.id, loop_coords)) or block.meas_id or str(uuid.uuid4())

            measurement = Measurement(
                measurement_id=f"m-{meas_counter:04d}",
                mode=mode,
                sample_name=sample.name,
                sample_id=sample.id,
                sample_uuid=sample.sample_uuid,
                background_name=sample.background,
                background_uuid=sample.background_uuid,
                meas_id=meas_id_str,
                acquisition=AcquisitionSpec(duration=sample.duration),
                environment=step_env,
                instrument_config=instrument_cfg,
                metadata={
                    "legacy_block_id": block.id,
                    "rack": sample.rack,
                    "loop_path": [idx for _, idx in step.loop_path],
                },
            )
            experiment.add_measurement(measurement)

    return experiment
