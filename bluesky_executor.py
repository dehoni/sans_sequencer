"""Bluesky-based measurement executor and dynamic two-level queue scheduler for ISIS SANS.

Implements Sections 4, 5, 6, and 11 of Bluesky_plan.md:
  1. Measurement Executor: translates declarative Measurement objects into coordinated device operations.
  2. Document stream generation: emits Event Model documents (start, descriptor, event, stop)
     correlating scientific metadata (ID, MEAS:ID, MEAS:SUBID) with DAE run numbers and NeXus files.
  3. Dynamic Two-Level Queue Scheduler:
     - Level 1: Scientific Experiment Queue (dynamic insertion, revisioning, reordering).
     - Level 2: Execution Queue with minimal look-ahead window, isolating running acquisitions
       from dynamic queue modifications.
  4. Explicit interruption semantics: PAUSE, RESUME, STOP (retains valid data), ABORT (discards data).
"""
from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

from .bluesky_devices import DeviceParameter, DeviceRegistry, ScannableParameter
from .bluesky_models import (
    AcquisitionSegment,
    Experiment,
    Measurement,
    MeasurementMode,
    MeasurementState,
)


@dataclass
class DocumentStream:
    """Collects Bluesky Event Model documents for inspection, streaming, and auditing."""
    documents: List[Dict[str, Any]] = field(default_factory=list)

    def emit(self, doc_type: str, doc: Dict[str, Any]) -> None:
        self.documents.append({"doc_type": doc_type, "doc": doc})

    def get_by_type(self, doc_type: str) -> List[Dict[str, Any]]:
        return [entry["doc"] for entry in self.documents if entry["doc_type"] == doc_type]


class BlueskyExecutor:
    """Executes declarative Measurement objects against hardware or simulated backends.

    Coordinates device parameter setpoints, stability verification, DAE run counting,
    segment tracking, and Event Model document emission.
    """

    def __init__(self, registry: Optional[DeviceRegistry] = None) -> None:
        self.registry: DeviceRegistry = registry or DeviceRegistry.create_simulated_larmor()
        self.document_stream: DocumentStream = DocumentStream()
        self._interrupted: Optional[str] = None  # "stop", "abort", "pause"
        self._abort_reason: str = ""

    def execute_measurement(self, measurement: Measurement) -> Measurement:
        """Executes one measurement through its full lifecycle."""
        try:
            return self._do_execute_measurement(measurement)
        finally:
            self._interrupted = None
            self._abort_reason = ""

    def _do_execute_measurement(self, measurement: Measurement) -> Measurement:
        # 1. PREPARING
        attempt = measurement.prepare()
        run_uid = str(uuid.uuid4())
        start_time = time.time()

        start_doc = {
            "uid": run_uid,
            "time": start_time,
            "measurement_id": measurement.measurement_id,
            "revision": measurement.revision,
            "name": measurement.name,
            "mode": measurement.mode.value,
            "sample_name": measurement.sample_name,
            "sample_uuid": measurement.sample_uuid,
            "meas_id": measurement.meas_id,
            "background_uuid": measurement.background_uuid,
            "environment": {k: v.to_dict() for k, v in measurement.environment.items()},
            "instrument_config": dict(measurement.instrument_config),
            "plan_name": "sans_measurement_plan",
        }
        self.document_stream.emit("start", start_doc)

        try:
            # Check abort before physical movements
            if self._interrupted == "abort":
                reason_str = self._abort_reason or "Aborted prior to preparation"
                measurement.abort(reason=reason_str)
                self.document_stream.emit("stop", {"uid": run_uid, "time": time.time(), "exit_status": "aborted", "reason": reason_str})
                return measurement

            # 2. Set environment parameters and sample position
            for param_name, param_spec in measurement.environment.items():
                dev = self.registry.get(param_name)
                if dev is not None:
                    status = dev.set(param_spec.value)
                    if param_spec.wait_for_stability:
                        dev.wait_for_stability()

            # 3. READY
            measurement.ready()

            # Check abort before acquisition
            if self._interrupted == "abort":
                reason_str = self._abort_reason or "Aborted prior to acquisition"
                measurement.abort(reason=reason_str)
                self.document_stream.emit("stop", {"uid": run_uid, "time": time.time(), "exit_status": "aborted", "reason": reason_str})
                return measurement

            # 4. ACQUIRING: Start DAE run
            dae_run = self.registry.dae.begin_run(
                title=measurement.name,
                mode=measurement.mode.value,
                duration=measurement.acquisition.duration,
            )
            segment = measurement.start_acquire()
            segment.run_numbers.append(dae_run.run_number)

            # Descriptor and Event documents
            data_keys = {}
            event_data = {}
            timestamps = {}
            now = time.time()

            for name, dev in self.registry.all_devices().items():
                desc = dev.describe()
                data_keys.update(desc)
                read_res = dev.read()
                for k, v in read_res.items():
                    event_data[k] = v.get("value")
                    timestamps[k] = v.get("timestamp", now)

            descriptor_uid = str(uuid.uuid4())
            self.document_stream.emit("descriptor", {"uid": descriptor_uid, "run_start": run_uid, "data_keys": data_keys})
            self.document_stream.emit("event", {"descriptor": descriptor_uid, "time": now, "data": event_data, "timestamps": timestamps})

            # Check for continuous scan execution
            if measurement.mode == MeasurementMode.CONTINUOUS_SCAN and measurement.scan_spec is not None:
                scan_dev = self.registry.get(measurement.scan_spec.parameter)
                if isinstance(scan_dev, ScannableParameter):
                    scan_dev.prepare_trajectory(measurement.scan_spec)
                    scan_dev.start_trajectory()

            # Check for interruption during acquisition
            if self._interrupted == "pause":
                measurement.pause()
                return measurement
            elif self._interrupted == "stop":
                self.registry.dae.stop_run()
                segment.data_files.append(dae_run.data_file)
                measurement.stop()
                self.document_stream.emit("stop", {
                    "uid": run_uid,
                    "time": time.time(),
                    "exit_status": "stopped",
                    "data_files": list(segment.data_files),
                    "run_numbers": list(segment.run_numbers),
                })
                return measurement
            elif self._interrupted == "abort":
                self.registry.dae.abort_run()
                measurement.abort(reason=self._abort_reason or "User aborted acquisition")
                self.document_stream.emit("stop", {
                    "uid": run_uid,
                    "time": time.time(),
                    "exit_status": "aborted",
                    "reason": self._abort_reason,
                })
                return measurement

            # 5. COMPLETE: Normal finish
            ended_run = self.registry.dae.end_run()
            segment.data_files.append(ended_run.data_file)
            measurement.complete()

            self.document_stream.emit("stop", {
                "uid": run_uid,
                "time": time.time(),
                "exit_status": "success",
                "data_files": list(segment.data_files),
                "run_numbers": list(segment.run_numbers),
            })

        except Exception as ex:
            measurement.fail(str(ex))
            if self.registry.dae.active_run is not None:
                self.registry.dae.abort_run()
            self.document_stream.emit("stop", {
                "uid": run_uid,
                "time": time.time(),
                "exit_status": "failed",
                "error": str(ex),
            })

        return measurement

    # --- Interruption Hooks ---

    def request_pause(self) -> None:
        self._interrupted = "pause"

    def request_stop(self) -> None:
        self._interrupted = "stop"

    def request_abort(self, reason: str = "") -> None:
        self._interrupted = "abort"
        self._abort_reason = reason


class DynamicExperimentQueue:
    """Two-level experiment queue scheduler implementing dynamic runtime modifications.

    Level 1: Authoritative scientific experiment definition. Users can insert, modify,
             reorder, and delete measurements during live execution.
    Level 2: Execution runner maintaining a small look-ahead window (default 1).
    """

    def __init__(self, experiment: Experiment, executor: Optional[BlueskyExecutor] = None) -> None:
        self.experiment = experiment
        self.executor = executor or BlueskyExecutor()
        self.active_measurement: Optional[Measurement] = None
        self.completed_measurements: List[Measurement] = []

    def insert_measurement(self, measurement: Measurement, index: Optional[int] = None) -> None:
        """Dynamically inserts a measurement into the pending queue while another may be running."""
        self.experiment.add_measurement(measurement, index=index)

    def modify_pending(self, measurement_id: str, **kwargs: Any) -> Measurement:
        """Modifies a pending measurement, creating a new revision."""
        target = self.experiment.get_measurement(measurement_id)
        if target is None:
            raise KeyError(f"Measurement '{measurement_id}' not found")
        if target.state != MeasurementState.PENDING:
            raise RuntimeError(f"Cannot modify measurement in state '{target.state.value}'; only PENDING can be modified")

        new_rev = target.create_revision(**kwargs)
        self.experiment.update_measurement(new_rev)
        return new_rev

    def skip_pending(self, measurement_id: str) -> None:
        """Skip a pending measurement."""
        target = self.experiment.get_measurement(measurement_id)
        if target is None:
            raise KeyError(f"Measurement '{measurement_id}' not found")
        if target.state != MeasurementState.PENDING:
            raise RuntimeError(f"Cannot skip measurement in state '{target.state.value}'")
        target.skip()

    def step(self) -> Optional[Measurement]:
        """Executes the next pending measurement in the queue."""
        pending = self.experiment.get_pending_measurements()
        if not pending:
            return None

        meas = pending[0]
        self.active_measurement = meas
        result = self.executor.execute_measurement(meas)
        self.active_measurement = None
        if result.state in (MeasurementState.COMPLETED, MeasurementState.STOPPED):
            self.completed_measurements.append(result)
        return result

    def run_all(self) -> List[Measurement]:
        """Runs all pending measurements to completion."""
        results: List[Measurement] = []
        while True:
            meas = self.step()
            if meas is None:
                break
            results.append(meas)
        return results
