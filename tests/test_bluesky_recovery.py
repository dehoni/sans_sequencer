"""Verification tests for Bluesky experiment crash recovery and active run adoption."""
from __future__ import annotations

import tempfile
from pathlib import Path

import pytest

from sans_sequencer.bluesky_isis_adapter import IsisDaqAdapter
from sans_sequencer.bluesky_models import (
    AcquisitionSpec,
    Duration,
    DurationUnit,
    Experiment,
    Measurement,
    MeasurementMode,
    MeasurementState,
)
from sans_sequencer.bluesky_recovery import (
    ExperimentCheckpoint,
    adopt_checkpoint_run,
    load_experiment_checkpoint,
    save_experiment_checkpoint,
)
from sans_sequencer.drivers.mock import MockDriver


def test_checkpoint_atomic_serialization_roundtrip() -> None:
    exp = Experiment(name="Recovery Test Experiment", instrument="LARMOR")
    m1 = Measurement("m-rec-1", MeasurementMode.SANS, "Sample_1", AcquisitionSpec(Duration(60.0, DurationUnit.SECONDS)))
    exp.add_measurement(m1)

    with tempfile.TemporaryDirectory() as tmpdir:
        chk_file = str(Path(tmpdir) / "experiment_checkpoint.json")

        run_info = {
            "run_number": 445566,
            "title": "Sample_1_SANS",
            "mode": "SANS",
            "duration": {"value": 60.0, "unit": "seconds"},
        }

        save_experiment_checkpoint(
            path=chk_file,
            experiment=exp,
            active_measurement_id="m-rec-1",
            run_info=run_info,
            status="interrupted",
        )

        loaded = load_experiment_checkpoint(chk_file)
        assert loaded is not None
        assert loaded.experiment.name == "Recovery Test Experiment"
        assert loaded.active_measurement_id == "m-rec-1"
        assert loaded.active_run_info == run_info
        assert loaded.status == "interrupted"


def test_crash_recovery_and_active_run_adoption() -> None:
    exp = Experiment(name="Crash Test", instrument="LARMOR")
    m1 = Measurement("m-crash-1", MeasurementMode.SANS, "Sample_Crash", AcquisitionSpec(Duration(120.0, DurationUnit.SECONDS)))
    exp.add_measurement(m1)

    # Simulate crash checkpoint created when worker process died mid-run
    chk = ExperimentCheckpoint(
        experiment=exp,
        active_measurement_id="m-crash-1",
        active_run_info={
            "run_number": 881122,
            "title": "Sample_Crash_SANS",
            "mode": "SANS",
            "duration": {"value": 120.0, "unit": "seconds"},
        },
        status="interrupted",
    )

    driver = MockDriver()
    adapter = IsisDaqAdapter(driver=driver, instrument="LARMOR")

    # Restarted sequencer adopts the run
    success = adopt_checkpoint_run(chk, adapter)
    assert success is True

    recovered_meas = exp.get_measurement("m-crash-1")
    assert recovered_meas.state == MeasurementState.COMPLETED
    assert len(recovered_meas.attempts) == 1
    assert recovered_meas.attempts[0].segments[0].run_numbers == [881122]
    assert recovered_meas.attempts[0].segments[0].data_files == ["NDXLARMOR00881122.nxs"]
