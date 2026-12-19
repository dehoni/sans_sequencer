"""Verification tests for Bluesky execution engine, dynamic queue scheduling, and device simulation."""
from __future__ import annotations

import pytest

from sans_sequencer.bluesky_devices import (
    DeviceRegistry,
    SimulatedDAE,
    SimulatedFurnace,
    SimulatedMagnet,
    SimulatedSampleChanger,
)
from sans_sequencer.bluesky_executor import (
    BlueskyExecutor,
    DynamicExperimentQueue,
)
from sans_sequencer.bluesky_models import (
    AcquisitionSpec,
    ContinuousScanSpec,
    Duration,
    DurationUnit,
    EnvironmentParameter,
    Experiment,
    Measurement,
    MeasurementMode,
    MeasurementState,
)


def test_simulated_devices_capabilities() -> None:
    changer = SimulatedSampleChanger()
    status = changer.set("CT")
    assert status.done and status.success
    assert changer.read()["sample_changer"]["value"] == "CT"

    with pytest.raises(ValueError, match="Invalid sample changer position"):
        changer.set("INVALID_POS")

    furnace = SimulatedFurnace(name="temp_T", min_temp=5.0, max_temp=80.0)
    furnace.set(37.5)
    assert furnace.read()["temp_T"]["value"] == 37.5
    assert furnace.wait_for_stability() is True

    with pytest.raises(ValueError, match="outside safe bounds"):
        furnace.set(150.0)

    magnet = SimulatedMagnet(max_field=5.0)
    magnet.set(1.5)
    assert magnet.read()["magnetic_field"]["value"] == 1.5

    with pytest.raises(ValueError, match="exceeds maximum"):
        magnet.set(10.0)


def test_normal_measurement_execution_and_document_stream() -> None:
    registry = DeviceRegistry.create_simulated_larmor()
    executor = BlueskyExecutor(registry=registry)

    meas = Measurement(
        measurement_id="m-001",
        mode=MeasurementMode.SANS,
        sample_name="Protein_Solution",
        sample_uuid="uuid-prot-01",
        background_uuid="uuid-buff-01",
        meas_id="meas-cycle-1",
        acquisition=AcquisitionSpec(duration=Duration(100.0, DurationUnit.SECONDS)),
        environment={
            "sample_position": EnvironmentParameter("sample_position", "BT"),
            "temp_T": EnvironmentParameter("temp_T", 22.0, "C"),
        },
        instrument_config={"aperture": "Medium"},
    )

    result = executor.execute_measurement(meas)

    # 1. State machine completion
    assert result.state == MeasurementState.COMPLETED
    assert len(result.attempts) == 1
    assert result.attempts[0].state == MeasurementState.COMPLETED
    assert len(result.attempts[0].segments) == 1

    # 2. NeXus data file association
    seg = result.attempts[0].segments[0]
    assert len(seg.run_numbers) == 1
    assert len(seg.data_files) == 1
    assert seg.data_files[0].startswith("NDXLARMOR")
    assert seg.data_files[0].endswith(".nxs")

    # 3. Document stream inspection
    start_docs = executor.document_stream.get_by_type("start")
    assert len(start_docs) == 1
    assert start_docs[0]["sample_uuid"] == "uuid-prot-01"
    assert start_docs[0]["meas_id"] == "meas-cycle-1"
    assert start_docs[0]["background_uuid"] == "uuid-buff-01"

    descriptor_docs = executor.document_stream.get_by_type("descriptor")
    assert len(descriptor_docs) == 1

    event_docs = executor.document_stream.get_by_type("event")
    assert len(event_docs) == 1
    assert event_docs[0]["data"]["sample_position"] == "BT"
    assert event_docs[0]["data"]["temp_T"] == 22.0

    stop_docs = executor.document_stream.get_by_type("stop")
    assert len(stop_docs) == 1
    assert stop_docs[0]["exit_status"] == "success"
    assert len(stop_docs[0]["data_files"]) == 1


def test_insert_measurement_during_acquisition() -> None:
    exp = Experiment(name="Dynamic Insertion Test", instrument="LARMOR")
    m1 = Measurement("m-1", MeasurementMode.SANS, "S1", AcquisitionSpec(Duration(10.0, DurationUnit.SECONDS)))
    m2 = Measurement("m-2", MeasurementMode.SANS, "S2", AcquisitionSpec(Duration(10.0, DurationUnit.SECONDS)))
    exp.add_measurement(m1)
    exp.add_measurement(m2)

    queue = DynamicExperimentQueue(experiment=exp)

    # Run M1
    res1 = queue.step()
    assert res1.measurement_id == "m-1"
    assert res1.state == MeasurementState.COMPLETED

    # While M1 has completed and before M2 runs, user dynamically inserts M3 before M2
    m3 = Measurement("m-3", MeasurementMode.SANS, "S3_URGENT", AcquisitionSpec(Duration(10.0, DurationUnit.SECONDS)))
    queue.insert_measurement(m3, index=1)

    # Next step must execute M3, not M2
    res2 = queue.step()
    assert res2.measurement_id == "m-3"
    assert res2.state == MeasurementState.COMPLETED

    # Final step executes M2
    res3 = queue.step()
    assert res3.measurement_id == "m-2"
    assert res3.state == MeasurementState.COMPLETED


def test_modify_pending_measurement_revision() -> None:
    exp = Experiment(name="Dynamic Revision Test")
    m1 = Measurement(
        "m-1",
        MeasurementMode.SANS,
        "S1",
        AcquisitionSpec(Duration(10.0, DurationUnit.SECONDS)),
        environment={"temp_T": EnvironmentParameter("temp_T", 20.0, "C")},
    )
    exp.add_measurement(m1)

    queue = DynamicExperimentQueue(experiment=exp)

    # Modify pending measurement before execution
    modified = queue.modify_pending(
        "m-1",
        acquisition=AcquisitionSpec(Duration(60.0, DurationUnit.SECONDS)),
        environment={"temp_T": EnvironmentParameter("temp_T", 45.0, "C")},
    )

    assert modified.revision == 2
    assert modified.acquisition.duration.value == 60.0

    # Execute updated revision
    res = queue.step()
    assert res.revision == 2
    assert res.acquisition.duration.value == 60.0
    assert res.environment["temp_T"].value == 45.0
    assert res.state == MeasurementState.COMPLETED


def test_skip_pending_measurement() -> None:
    exp = Experiment(name="Skip Test")
    m1 = Measurement("m-1", MeasurementMode.SANS, "S1", AcquisitionSpec(Duration(10.0, DurationUnit.SECONDS)))
    m2 = Measurement("m-2", MeasurementMode.SANS, "S2", AcquisitionSpec(Duration(10.0, DurationUnit.SECONDS)))
    exp.add_measurement(m1)
    exp.add_measurement(m2)

    queue = DynamicExperimentQueue(experiment=exp)
    queue.skip_pending("m-2")

    # Only M1 runs
    completed = queue.run_all()
    assert len(completed) == 1
    assert completed[0].measurement_id == "m-1"
    assert exp.get_measurement("m-2").state == MeasurementState.SKIPPED


def test_stop_measurement_preserves_valid_data() -> None:
    registry = DeviceRegistry.create_simulated_larmor()
    executor = BlueskyExecutor(registry=registry)

    meas = Measurement(
        measurement_id="m-stop-test",
        mode=MeasurementMode.SANS,
        sample_name="Stop_Sample",
        acquisition=AcquisitionSpec(duration=Duration(600.0, DurationUnit.SECONDS)),
    )

    executor.request_stop()
    res = executor.execute_measurement(meas)

    assert res.state == MeasurementState.STOPPED
    # NeXus file is retained
    assert len(res.attempts[0].segments[0].data_files) == 1
    assert res.attempts[0].segments[0].data_files[0].endswith(".nxs")

    stop_docs = executor.document_stream.get_by_type("stop")
    assert stop_docs[0]["exit_status"] == "stopped"


def test_abort_measurement_discards_data() -> None:
    registry = DeviceRegistry.create_simulated_larmor()
    executor = BlueskyExecutor(registry=registry)

    meas = Measurement(
        measurement_id="m-abort-test",
        mode=MeasurementMode.SANS,
        sample_name="Abort_Sample",
        acquisition=AcquisitionSpec(duration=Duration(600.0, DurationUnit.SECONDS)),
    )

    executor.request_abort(reason="Beam loss")
    res = executor.execute_measurement(meas)

    assert res.state == MeasurementState.ABORTED
    assert res.attempts[0].error_message == "Beam loss"
    # NeXus data file is discarded/empty across all segments
    all_data_files = [f for seg in res.attempts[0].segments for f in seg.data_files]
    assert len(all_data_files) == 0

    stop_docs = executor.document_stream.get_by_type("stop")
    assert stop_docs[0]["exit_status"] == "aborted"
    assert stop_docs[0]["reason"] == "Beam loss"


def test_continuous_scan_execution() -> None:
    registry = DeviceRegistry.create_simulated_larmor()
    executor = BlueskyExecutor(registry=registry)

    scan_spec = ContinuousScanSpec(
        parameter="magnetic_field",
        start=-1.0,
        stop=1.0,
        rate=0.05,
        unit="T",
    )

    meas = Measurement(
        measurement_id="m-scan",
        mode=MeasurementMode.CONTINUOUS_SCAN,
        sample_name="Magnetic_Nanoparticles",
        acquisition=AcquisitionSpec(duration=Duration(40.0, DurationUnit.SECONDS)),
        scan_spec=scan_spec,
    )

    res = executor.execute_measurement(meas)
    assert res.state == MeasurementState.COMPLETED

    magnet = registry.get("magnetic_field")
    trajectory = magnet.read_trajectory()
    assert len(trajectory) == 2
    assert trajectory[0]["field"] == -1.0
    assert trajectory[1]["field"] == 1.0


def test_invalid_device_configuration_fails_safely() -> None:
    registry = DeviceRegistry.create_simulated_larmor()
    executor = BlueskyExecutor(registry=registry)

    meas = Measurement(
        measurement_id="m-fail",
        mode=MeasurementMode.SANS,
        sample_name="Bad_Pos_Sample",
        acquisition=AcquisitionSpec(duration=Duration(10.0, DurationUnit.SECONDS)),
        environment={
            "sample_position": EnvironmentParameter("sample_position", "NON_EXISTENT_RACK"),
        },
    )

    res = executor.execute_measurement(meas)
    assert res.state == MeasurementState.FAILED
    assert "Invalid sample changer position" in res.attempts[0].error_message
    assert registry.dae.active_run is None  # DAE safely not running

    stop_docs = executor.document_stream.get_by_type("stop")
    assert stop_docs[0]["exit_status"] == "failed"
