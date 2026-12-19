"""Verification tests for Bluesky measurement domain models, lifecycle state machine, and legacy adapter."""
from __future__ import annotations

import pytest

from sans_sequencer.bluesky_models import (
    AcquisitionAttempt,
    AcquisitionSegment,
    AcquisitionSpec,
    ContinuousScanSpec,
    EnvironmentParameter,
    Experiment,
    InvalidStateTransitionError,
    Measurement,
    MeasurementMode,
    MeasurementState,
    sequence_to_experiment,
)
from sans_sequencer.models import (
    Duration,
    DurationUnit,
    InstrumentSetupBlock,
    LoopBlock,
    RunType,
    Sample,
    SampleBlock,
    SampleEnvironmentBlock,
    Sequence,
    SetupConfig,
)


def test_measurement_mode_and_state_enums() -> None:
    assert MeasurementMode.SANS.value == "SANS"
    assert MeasurementMode.TRANS.value == "TRANS"
    assert MeasurementMode.SANS_TRANS.value == "SANS/TRANS"
    assert MeasurementMode.CONTINUOUS_SCAN.value == "CONTINUOUS_SCAN"

    assert MeasurementState.PENDING.value == "PENDING"
    assert MeasurementState.PREPARING.value == "PREPARING"
    assert MeasurementState.READY.value == "READY"
    assert MeasurementState.ACQUIRING.value == "ACQUIRING"
    assert MeasurementState.PAUSED.value == "PAUSED"
    assert MeasurementState.STOPPED.value == "STOPPED"
    assert MeasurementState.ABORTED.value == "ABORTED"
    assert MeasurementState.COMPLETED.value == "COMPLETED"


def test_acquisition_spec_invariants_and_serialization() -> None:
    dur = Duration(300.0, DurationUnit.SECONDS)
    spec = AcquisitionSpec(duration=dur, target_counts=50000, tolerance=0.01)
    assert spec.duration.value == 300.0
    assert spec.target_counts == 50000

    # Serialization roundtrip
    d = spec.to_dict()
    restored = AcquisitionSpec.from_dict(d)
    assert restored.duration.value == spec.duration.value
    assert restored.duration.unit == spec.duration.unit
    assert restored.target_counts == spec.target_counts
    assert restored.tolerance == spec.tolerance

    # Negative target_counts must raise
    with pytest.raises(ValueError, match="target_counts must be positive"):
        AcquisitionSpec(duration=dur, target_counts=-10)


def test_environment_parameter_serialization() -> None:
    param = EnvironmentParameter(
        name="magnetic_field",
        value=0.15,
        unit="T",
        tolerance=0.001,
        wait_for_stability=True,
    )
    d = param.to_dict()
    restored = EnvironmentParameter.from_dict(d)
    assert restored.name == "magnetic_field"
    assert restored.value == 0.15
    assert restored.unit == "T"
    assert restored.tolerance == 0.001
    assert restored.wait_for_stability is True


def test_continuous_scan_spec_validation() -> None:
    scan = ContinuousScanSpec(
        parameter="magnetic_field",
        start=-1.0,
        stop=1.0,
        rate=0.02,
        unit="T",
    )
    assert scan.estimated_duration_seconds == pytest.approx(100.0)

    # Invariants
    with pytest.raises(ValueError, match="scan rate must be strictly positive"):
        ContinuousScanSpec(parameter="field", start=0.0, stop=1.0, rate=-0.1, unit="T")

    with pytest.raises(ValueError, match="must differ"):
        ContinuousScanSpec(parameter="field", start=1.0, stop=1.0, rate=0.1, unit="T")

    # Roundtrip
    d = scan.to_dict()
    restored = ContinuousScanSpec.from_dict(d)
    assert restored.parameter == "magnetic_field"
    assert restored.start == -1.0
    assert restored.stop == 1.0
    assert restored.rate == 0.02


def test_measurement_lifecycle_happy_path() -> None:
    meas = Measurement(
        measurement_id="m-0001",
        mode=MeasurementMode.SANS,
        sample_name="Fe3O4",
        acquisition=AcquisitionSpec(duration=Duration(600.0, DurationUnit.SECONDS)),
    )
    assert meas.state == MeasurementState.PENDING
    assert len(meas.attempts) == 0

    # PENDING -> PREPARING
    attempt = meas.prepare()
    assert meas.state == MeasurementState.PREPARING
    assert len(meas.attempts) == 1
    assert attempt.attempt_index == 1
    assert attempt.state == MeasurementState.PREPARING

    # PREPARING -> READY
    meas.ready()
    assert meas.state == MeasurementState.READY

    # READY -> ACQUIRING
    seg = meas.start_acquire()
    assert meas.state == MeasurementState.ACQUIRING
    assert len(attempt.segments) == 1
    assert seg.segment_index == 0
    assert seg.stop_time is None

    # ACQUIRING -> COMPLETED
    meas.complete()
    assert meas.state == MeasurementState.COMPLETED
    assert seg.stop_time is not None
    assert attempt.stop_time is not None


def test_measurement_pause_and_resume_segments() -> None:
    meas = Measurement(
        measurement_id="m-0002",
        mode=MeasurementMode.SANS,
        sample_name="Polystyrene",
        acquisition=AcquisitionSpec(duration=Duration(300.0, DurationUnit.SECONDS)),
    )
    meas.prepare()
    meas.ready()
    seg1 = meas.start_acquire()
    assert meas.state == MeasurementState.ACQUIRING

    # Pause
    meas.pause()
    assert meas.state == MeasurementState.PAUSED
    assert seg1.stop_time is not None

    # Resume
    seg2 = meas.resume()
    assert meas.state == MeasurementState.ACQUIRING
    assert len(meas.attempts[-1].segments) == 2
    assert seg2.segment_index == 1
    assert seg2.stop_time is None

    meas.complete()
    assert meas.state == MeasurementState.COMPLETED
    assert seg2.stop_time is not None


def test_measurement_stop_vs_abort_semantics() -> None:
    # STOPPED preserves valid recorded data
    meas_stop = Measurement(
        measurement_id="m-stop",
        mode=MeasurementMode.SANS,
        sample_name="Sample_A",
        acquisition=AcquisitionSpec(duration=Duration(600.0, DurationUnit.SECONDS)),
    )
    meas_stop.prepare()
    meas_stop.ready()
    seg = meas_stop.start_acquire()
    seg.run_numbers.append(12345)
    seg.data_files.append("NXS12345.nxs")

    meas_stop.stop()
    assert meas_stop.state == MeasurementState.STOPPED
    assert meas_stop.attempts[0].stop_time is not None
    assert len(meas_stop.attempts[0].segments[0].data_files) == 1  # Data kept

    # Retry resets back to PENDING
    meas_stop.retry()
    assert meas_stop.state == MeasurementState.PENDING

    # ABORTED discards recorded data
    meas_abort = Measurement(
        measurement_id="m-abort",
        mode=MeasurementMode.SANS,
        sample_name="Sample_B",
        acquisition=AcquisitionSpec(duration=Duration(600.0, DurationUnit.SECONDS)),
    )
    meas_abort.prepare()
    meas_abort.ready()
    meas_abort.start_acquire()
    meas_abort.abort(reason="Beam trip detected")
    assert meas_abort.state == MeasurementState.ABORTED
    assert meas_abort.attempts[0].error_message == "Beam trip detected"

    # Retry resets back to PENDING
    meas_abort.retry()
    assert meas_abort.state == MeasurementState.PENDING


def test_invalid_state_transitions() -> None:
    meas = Measurement(
        measurement_id="m-err",
        mode=MeasurementMode.SANS,
        sample_name="Sample_Err",
        acquisition=AcquisitionSpec(duration=Duration(100.0, DurationUnit.SECONDS)),
    )
    # Direct jump from PENDING to COMPLETED is disallowed
    with pytest.raises(InvalidStateTransitionError, match="Cannot transition"):
        meas.complete()

    # Direct pause from PENDING is disallowed
    with pytest.raises(InvalidStateTransitionError, match="Cannot transition"):
        meas.pause()


def test_measurement_revision_tracking() -> None:
    meas_v1 = Measurement(
        measurement_id="m-0042",
        revision=1,
        mode=MeasurementMode.SANS,
        sample_name="Fe3O4",
        acquisition=AcquisitionSpec(duration=Duration(600.0, DurationUnit.SECONDS)),
        environment={"magnetic_field": EnvironmentParameter("magnetic_field", 0.1, "T")},
    )
    assert meas_v1.revision == 1

    # User modifies field to 0.15 T and duration to 900 s
    meas_v2 = meas_v1.create_revision(
        acquisition=AcquisitionSpec(duration=Duration(900.0, DurationUnit.SECONDS)),
        environment={"magnetic_field": EnvironmentParameter("magnetic_field", 0.15, "T")},
    )
    assert meas_v2.measurement_id == "m-0042"
    assert meas_v2.revision == 2
    assert meas_v2.acquisition.duration.value == 900.0
    assert meas_v2.environment["magnetic_field"].value == 0.15
    assert meas_v2.state == MeasurementState.PENDING

    # Revision must be >= 1
    with pytest.raises(ValueError, match="revision must be >= 1"):
        Measurement(
            measurement_id="m-bad",
            revision=0,
            mode=MeasurementMode.SANS,
            sample_name="X",
            acquisition=AcquisitionSpec(duration=Duration(10.0, DurationUnit.SECONDS)),
        )


def test_measurement_serialization_roundtrip() -> None:
    meas = Measurement(
        measurement_id="m-0099",
        revision=3,
        name="Silicon_Test",
        mode=MeasurementMode.TRANS,
        sample_name="Silicon",
        sample_uuid="uuid-1234",
        background_uuid="uuid-5678",
        meas_id="meas-9999",
        acquisition=AcquisitionSpec(duration=Duration(120.0, DurationUnit.SECONDS)),
        environment={"temp_T": EnvironmentParameter("temp_T", 25.0, "C")},
        instrument_config={"aperture": "Small", "sample_thickness": 2.0},
        metadata={"project": "SANS-TEST"},
    )
    meas.prepare()
    meas.ready()
    meas.start_acquire()
    meas.complete()

    d = meas.to_dict()
    restored = Measurement.from_dict(d)

    assert restored.measurement_id == meas.measurement_id
    assert restored.revision == 3
    assert restored.name == "Silicon_Test"
    assert restored.mode == MeasurementMode.TRANS
    assert restored.sample_uuid == "uuid-1234"
    assert restored.meas_id == "meas-9999"
    assert restored.acquisition.duration.value == 120.0
    assert restored.environment["temp_T"].value == 25.0
    assert restored.instrument_config["aperture"] == "Small"
    assert restored.state == MeasurementState.COMPLETED
    assert len(restored.attempts) == 1
    assert len(restored.attempts[0].segments) == 1


def test_experiment_crud_and_reordering() -> None:
    exp = Experiment(name="Field Dependence Study", instrument="LARMOR")

    m1 = Measurement("m-1", MeasurementMode.SANS, "S1", AcquisitionSpec(Duration(10.0, DurationUnit.SECONDS)))
    m2 = Measurement("m-2", MeasurementMode.SANS, "S2", AcquisitionSpec(Duration(10.0, DurationUnit.SECONDS)))
    m3 = Measurement("m-3", MeasurementMode.SANS, "S3", AcquisitionSpec(Duration(10.0, DurationUnit.SECONDS)))

    exp.add_measurement(m1)
    exp.add_measurement(m3)
    # Insert m2 between m1 and m3
    exp.add_measurement(m2, index=1)

    assert [m.measurement_id for m in exp.measurements] == ["m-1", "m-2", "m-3"]
    assert exp.get_measurement("m-2") is m2

    # Update measurement with new revision
    m2_rev2 = m2.create_revision(acquisition=AcquisitionSpec(Duration(30.0, DurationUnit.SECONDS)))
    exp.update_measurement(m2_rev2)
    assert exp.get_measurement("m-2").revision == 2
    assert exp.get_measurement("m-2").acquisition.duration.value == 30.0

    # Reorder measurements
    exp.reorder_measurements(["m-3", "m-1", "m-2"])
    assert [m.measurement_id for m in exp.measurements] == ["m-3", "m-1", "m-2"]

    # Active and pending checks
    assert len(exp.get_pending_measurements()) == 3
    assert exp.get_active_measurement() is None

    exp.get_measurement("m-3").prepare()
    assert exp.get_active_measurement().measurement_id == "m-3"

    # Remove
    removed = exp.remove_measurement("m-1")
    assert removed.measurement_id == "m-1"
    assert len(exp.measurements) == 2

    # Serialization roundtrip
    d = exp.to_dict()
    restored_exp = Experiment.from_dict(d)
    assert restored_exp.name == "Field Dependence Study"
    assert len(restored_exp.measurements) == 2
    assert restored_exp.measurements[0].measurement_id == "m-3"


def test_sequence_to_experiment_adapter() -> None:
    # Build legacy Sequence with paired SANS and TRANS and temperature
    sample_a = Sample(
        name="Fe3O4_Colloid",
        rack="T",
        rack_position="A",
        duration=Duration(300.0, DurationUnit.SECONDS),
        run_type=RunType.SANS,
        thickness=1.0,
        background="Water_Buffer",
        background_uuid="bg-uuid-999",
    )
    sample_trans = Sample(
        name="Fe3O4_Trans",
        rack="T",
        rack_position="A",
        duration=Duration(60.0, DurationUnit.SECONDS),
        run_type=RunType.TRANS,
        thickness=1.0,
        sample_uuid=sample_a.sample_uuid,
    )

    env_block = SampleEnvironmentBlock(
        setpoints={"T": 35.0, "B": 20.0},
        equilibration=Duration(60.0, DurationUnit.SECONDS),
    )
    setup_block = InstrumentSetupBlock(aperture="Medium", thickness=1.0)
    sb_sans = SampleBlock(sample_id=sample_a.id)
    sb_trans = SampleBlock(sample_id=sample_trans.id)

    loop = LoopBlock(children=[env_block, sb_trans, sb_sans], repeat_count=2)

    seq = Sequence(
        samples={sample_a.id: sample_a, sample_trans.id: sample_trans},
        blocks=[setup_block, loop],
        setup=SetupConfig(instrument_name="LARMOR"),
    )

    exp = sequence_to_experiment(seq, experiment_name="Adapter Test Experiment")

    assert exp.name == "Adapter Test Experiment"
    assert exp.instrument == "LARMOR"
    # Loop repeats twice: (sb_trans, sb_sans) * 2 = 4 measurements
    assert len(exp.measurements) == 4

    m_trans_1 = exp.measurements[0]
    m_sans_1 = exp.measurements[1]
    m_trans_2 = exp.measurements[2]
    m_sans_2 = exp.measurements[3]

    # Verify modes
    assert m_trans_1.mode == MeasurementMode.TRANS
    assert m_sans_1.mode == MeasurementMode.SANS

    # Verify Mantid reduction metadata preservation:
    # Physical sample UUID ('ID') is preserved
    assert m_trans_1.sample_uuid == sample_a.sample_uuid
    assert m_sans_1.sample_uuid == sample_a.sample_uuid

    # Paired TRANS and SANS in cycle 1 share same MEAS:ID
    assert m_trans_1.meas_id == m_sans_1.meas_id

    # Cycle 2 has its own unique MEAS:ID distinct from Cycle 1
    assert m_trans_2.meas_id == m_sans_2.meas_id
    assert m_trans_1.meas_id != m_trans_2.meas_id

    # Background reference UUID ('MEAS:SUBID') is preserved
    assert m_sans_1.background_uuid == "bg-uuid-999"

    # Environment parameters
    assert m_sans_1.environment["temp_T"].value == 35.0
    assert m_sans_1.environment["sample_position"].value == "A"
    assert m_sans_1.environment["sample_position"].unit == "rack_T"

    # Durations
    assert m_trans_1.acquisition.duration.value == 60.0
    assert m_sans_1.acquisition.duration.value == 300.0


def test_metadata_hierarchy_attempt_and_segments() -> None:
    attempt = AcquisitionAttempt(
        measurement_id="m-meta",
        revision=1,
    )
    seg1 = attempt.new_segment()
    seg1.run_numbers.append(1001)
    seg1.data_files.append("NDXLARMOR00001001.nxs")

    seg2 = attempt.new_segment()
    seg2.run_numbers.append(1002)
    seg2.data_files.append("NDXLARMOR00001002.nxs")

    assert len(attempt.segments) == 2
    assert attempt.segments[0].run_numbers == [1001]
    assert attempt.segments[1].data_files == ["NDXLARMOR00001002.nxs"]

    d = attempt.to_dict()
    restored = AcquisitionAttempt.from_dict(d)
    assert len(restored.segments) == 2
    assert restored.segments[0].run_numbers == [1001]
    assert restored.segments[1].run_numbers == [1002]
