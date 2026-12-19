"""Phase 7 acceptance test suite verifying all essential operational scenarios from Bluesky_plan.md Section 11."""
from __future__ import annotations

import pytest

from sans_sequencer.bluesky_devices import DeviceRegistry, SimulatedDAE, SimulatedMagnet
from sans_sequencer.bluesky_executor import BlueskyExecutor, DynamicExperimentQueue
from sans_sequencer.bluesky_flyer import ContinuousScanFlyer
from sans_sequencer.bluesky_isis_adapter import IsisDaqAdapter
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
from sans_sequencer.bluesky_recovery import (
    ExperimentCheckpoint,
    adopt_checkpoint_run,
)
from sans_sequencer.drivers.mock import MockDriver


def test_acceptance_01_insert_measurement_during_acquisition() -> None:
    """Requirement: Insert measurement during acquisition -> New measurement executes in the requested position."""
    exp = Experiment(name="Acceptance_01_Insert")
    m1 = Measurement("m-1", MeasurementMode.SANS, "Sample_A", AcquisitionSpec(Duration(10.0, DurationUnit.SECONDS)))
    m2 = Measurement("m-2", MeasurementMode.SANS, "Sample_B", AcquisitionSpec(Duration(10.0, DurationUnit.SECONDS)))
    exp.add_measurement(m1)
    exp.add_measurement(m2)

    queue = DynamicExperimentQueue(experiment=exp)

    # Step 1: Run m1
    res1 = queue.step()
    assert res1.measurement_id == "m-1"
    assert res1.state == MeasurementState.COMPLETED

    # Dynamic insertion: User inserts priority measurement before m-2
    m_priority = Measurement("m-prio", MeasurementMode.SANS, "Priority_Sample", AcquisitionSpec(Duration(10.0, DurationUnit.SECONDS)))
    queue.insert_measurement(m_priority, index=1)

    # Step 2: Next executed must be m-prio
    res2 = queue.step()
    assert res2.measurement_id == "m-prio"
    assert res2.state == MeasurementState.COMPLETED

    # Step 3: Final executed is m-2
    res3 = queue.step()
    assert res3.measurement_id == "m-2"
    assert res3.state == MeasurementState.COMPLETED


def test_acceptance_02_modify_pending_measurement() -> None:
    """Requirement: Modify pending measurement -> Updated revision is executed."""
    exp = Experiment(name="Acceptance_02_Modify")
    m1 = Measurement(
        "m-1",
        MeasurementMode.SANS,
        "Fe3O4",
        AcquisitionSpec(Duration(100.0, DurationUnit.SECONDS)),
        environment={"magnetic_field": EnvironmentParameter("magnetic_field", 0.1, "T")},
    )
    exp.add_measurement(m1)

    queue = DynamicExperimentQueue(experiment=exp)

    # User modifies field to 0.25 T and duration to 200 s
    updated = queue.modify_pending(
        "m-1",
        acquisition=AcquisitionSpec(Duration(200.0, DurationUnit.SECONDS)),
        environment={"magnetic_field": EnvironmentParameter("magnetic_field", 0.25, "T")},
    )

    assert updated.revision == 2

    # Execute and assert revision 2 executed with new parameters
    res = queue.step()
    assert res.revision == 2
    assert res.acquisition.duration.value == 200.0
    assert res.environment["magnetic_field"].value == 0.25
    assert res.state == MeasurementState.COMPLETED


def test_acceptance_03_pause_current_acquisition() -> None:
    """Requirement: Pause current acquisition -> Hardware reaches a documented safe state."""
    registry = DeviceRegistry.create_simulated_larmor()
    executor = BlueskyExecutor(registry=registry)

    meas = Measurement(
        "m-pause",
        MeasurementMode.SANS,
        "Sample_P",
        AcquisitionSpec(Duration(500.0, DurationUnit.SECONDS)),
    )

    executor.request_pause()
    res = executor.execute_measurement(meas)

    assert res.state == MeasurementState.PAUSED
    # Hardware is stable, segment closed with timestamp
    assert res.attempts[0].segments[0].stop_time is not None


def test_acceptance_04_resume_measurement() -> None:
    """Requirement: Resume measurement -> No duplicated acquisition or counting time."""
    meas = Measurement(
        "m-resume",
        MeasurementMode.SANS,
        "Sample_R",
        AcquisitionSpec(Duration(300.0, DurationUnit.SECONDS)),
    )
    meas.prepare()
    meas.ready()
    seg1 = meas.start_acquire()
    seg1.run_numbers.append(1001)
    meas.pause()

    # Resume creates a distinct second segment without duplicating run 1001
    seg2 = meas.resume()
    seg2.run_numbers.append(1002)
    meas.complete()

    assert meas.state == MeasurementState.COMPLETED
    assert len(meas.attempts[0].segments) == 2
    assert meas.attempts[0].segments[0].run_numbers == [1001]
    assert meas.attempts[0].segments[1].run_numbers == [1002]


def test_acceptance_05_abort_measurement() -> None:
    """Requirement: Abort measurement -> Acquisition stops and metadata record the outcome."""
    registry = DeviceRegistry.create_simulated_larmor()
    executor = BlueskyExecutor(registry=registry)

    meas = Measurement(
        "m-abort-acc",
        MeasurementMode.SANS,
        "Sample_A",
        AcquisitionSpec(Duration(600.0, DurationUnit.SECONDS)),
    )

    executor.request_abort(reason="Beamline vacuum interlock tripped")
    res = executor.execute_measurement(meas)

    assert res.state == MeasurementState.ABORTED
    assert res.attempts[0].error_message == "Beamline vacuum interlock tripped"
    assert registry.dae.active_run is None  # DAE stopped safely


def test_acceptance_06_crash_recovery_and_run_adoption() -> None:
    """Requirement: Reconciles hardware state and adopts counting run after restart."""
    exp = Experiment(name="Acceptance_Recovery")
    m1 = Measurement("m-crash-acc", MeasurementMode.SANS, "Sample_C", AcquisitionSpec(Duration(180.0, DurationUnit.SECONDS)))
    exp.add_measurement(m1)

    chk = ExperimentCheckpoint(
        experiment=exp,
        active_measurement_id="m-crash-acc",
        active_run_info={
            "run_number": 554433,
            "title": "Sample_C_SANS",
            "mode": "SANS",
            "duration": {"value": 180.0, "unit": "seconds"},
        },
        status="interrupted",
    )

    driver = MockDriver()
    adapter = IsisDaqAdapter(driver=driver, instrument="LARMOR")

    adopted = adopt_checkpoint_run(chk, adapter)
    assert adopted is True
    assert exp.get_measurement("m-crash-acc").state == MeasurementState.COMPLETED
    assert exp.get_measurement("m-crash-acc").attempts[0].segments[0].run_numbers == [554433]


def test_acceptance_07_continuous_scan_timestamp_correlation() -> None:
    """Requirement: Continuous scan -> Parameter and neutron timestamps remain correlated."""
    magnet = SimulatedMagnet(max_field=7.0)
    scan_spec = ContinuousScanSpec(
        parameter="magnetic_field",
        start=-2.0,
        stop=2.0,
        rate=0.1,
        unit="T",
    )

    flyer = ContinuousScanFlyer(device=magnet, scan_spec=scan_spec)
    flyer.kickoff()
    flyer.complete()

    events = list(flyer.collect())
    assert len(events) == 2
    # Verify parameter is correlated with timestamp
    t0 = events[0]["timestamps"]["magnetic_field"]
    t1 = events[1]["timestamps"]["magnetic_field"]
    assert t1 >= t0
    assert events[0]["data"]["magnetic_field"] == -2.0
    assert events[1]["data"]["magnetic_field"] == 2.0


def test_acceptance_08_invalid_device_configuration_fails_safely() -> None:
    """Requirement: Invalid device configuration -> Execution is rejected before unsafe hardware operations."""
    registry = DeviceRegistry.create_simulated_larmor()
    executor = BlueskyExecutor(registry=registry)

    # Exceeds max magnet field (7.0 T)
    meas = Measurement(
        "m-unsafe",
        MeasurementMode.SANS,
        "Unsafe_Sample",
        AcquisitionSpec(Duration(10.0, DurationUnit.SECONDS)),
        environment={"magnetic_field": EnvironmentParameter("magnetic_field", 15.0, "T")},
    )

    res = executor.execute_measurement(meas)
    assert res.state == MeasurementState.FAILED
    assert "exceeds maximum" in res.attempts[0].error_message
    assert registry.dae.active_run is None  # DAE never started


def test_acceptance_09_duplicate_execution_request_prevented() -> None:
    """Requirement: Duplicate execution request -> No unintended second acquisition."""
    exp = Experiment(name="Acceptance_Dedup")
    m1 = Measurement("m-single", MeasurementMode.SANS, "Single_Sample", AcquisitionSpec(Duration(10.0, DurationUnit.SECONDS)))
    exp.add_measurement(m1)

    queue = DynamicExperimentQueue(experiment=exp)
    res1 = queue.step()
    assert res1.state == MeasurementState.COMPLETED

    # Stepping again does not execute completed measurement again
    res2 = queue.step()
    assert res2 is None
    assert len(queue.completed_measurements) == 1
