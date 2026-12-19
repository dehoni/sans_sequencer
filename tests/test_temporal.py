"""Tests for Temporal workflow, activities, engine, and recovery integration."""
import pytest
from sans_sequencer.models import (
    DEFAULT_RACKS,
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
    WaitBlock,
)
from sans_sequencer.recovery import TemporalRecoverySession, temporal_resume_point
from sans_sequencer.sequence_io import sequence_to_dict
from sans_sequencer.worker.temporal.activities import InstrumentActivities
from sans_sequencer.worker.temporal.engine import TemporalExecutionEngine
from sans_sequencer.worker.temporal.workflow import ExperimentWorkflow


def test_instrument_activities_initialization():
    activities = InstrumentActivities(mode="mock", instrument="LARMOR")
    driver = activities._get_driver()
    assert driver is not None
    assert driver.__class__.__name__ == "MockDriver"


def test_instrument_activities_execution():
    import asyncio

    async def _run():
        activities = InstrumentActivities(mode="mock", instrument="LARMOR")
        config = {
            "instrument_name": "LARMOR",
            "detector_distances": {},
            "rack_init_options": {},
            "rack_temperature_blocks": {},
            "rack_position_formats": {},
            "run_mode_blocks": {},
        }
        await activities.do_setup(config)
        await activities.set_temperature({"rack": "T", "value": 25.0})
        await activities.wait_for({"duration": {"value": 1.0, "unit": "seconds"}})
        await activities.on_pause()
        await activities.on_resume()
        await activities.on_run_finished("completed")

    asyncio.run(_run())


def test_experiment_workflow_signals_and_queries():
    workflow = ExperimentWorkflow()
    assert workflow.get_current_block_id() is None
    status = workflow.get_status()
    assert status["state"] == "running"
    assert status["current_block_id"] is None

    # Pause & Resume signals
    workflow.pause()
    assert workflow.get_status()["state"] == "paused"
    workflow.resume()
    assert workflow.get_status()["state"] == "running"

    # Abort signal
    workflow.abort()
    assert workflow.get_status()["state"] == "aborted"

    # Skip signals
    workflow.skip_step()
    assert workflow._state["skip_step"] is True
    workflow.skip_loop("loop_1")
    assert workflow._state["skip_loop_target"] == "loop_1"


def test_experiment_workflow_update_sequence():
    workflow = ExperimentWorkflow()
    sample = Sample(
        name="Buffer", rack="T", rack_position="1", duration=Duration(10.0, DurationUnit.SECONDS), run_type=RunType.SANS
    )
    block = SampleBlock(sample_id=sample.id, meas_id="m1")
    seq = Sequence(
        setup=SetupConfig(instrument_name="LARMOR"),
        samples={sample.id: sample},
        blocks=[block],
    )
    res = workflow.update_sequence(sequence_to_dict(seq))
    assert res["status"] == "updated"
    assert res["block_count"] == 1
    assert block.id in workflow._state["blocks_by_id"]


def test_temporal_execution_engine_interface():
    engine = TemporalExecutionEngine(target_host="localhost:7233")
    assert hasattr(engine, "worker_ready")
    assert hasattr(engine, "block_started")
    assert hasattr(engine, "block_finished")
    assert hasattr(engine, "paused")
    assert hasattr(engine, "log_message")
    assert hasattr(engine, "run_finished")
    assert hasattr(engine, "run_error")
    assert hasattr(engine, "reconnected")

    # Methods callable without throwing
    engine.pause()
    engine.resume()
    engine.abort()
    engine.skip_step()
    engine.skip_loop("loop_1")
    assert engine.exitcode is None


def test_temporal_recovery_session_serialization():
    s = Sample(
        name="SampleA", rack="B", rack_position="2", duration=Duration(30.0, DurationUnit.SECONDS), run_type=RunType.TRANS
    )
    sb = SampleBlock(sample_id=s.id, meas_id="m2")
    seq = Sequence(
        setup=SetupConfig(instrument_name="LARMOR"),
        samples={s.id: s},
        blocks=[sb],
    )
    session = TemporalRecoverySession(
        workflow_id="sans-exp-42",
        state="paused",
        current_block_id=sb.id,
        loop_stack=[("loop_outer", 1)],
        statuses={sb.id: "running"},
        sequence=seq,
        active_run={"run_number": 9876, "title": "SampleA TRANS"},
    )
    ckpt = session.to_checkpoint_dict()
    assert ckpt["temporal_workflow_id"] == "sans-exp-42"
    assert ckpt["state"] == "paused"
    assert ckpt["position"]["block_id"] == sb.id
    assert ckpt["position"]["loop_iterations"] == {"loop_outer": 1}

    # Reconstruct session from query status
    reconstructed = TemporalRecoverySession.from_query_status(
        "sans-exp-42",
        {
            "state": "paused",
            "current_block_id": sb.id,
            "loop_stack": [("loop_outer", 1)],
            "statuses": {sb.id: "running"},
            "sequence": sequence_to_dict(seq),
            "active_run": {"run_number": 9876, "title": "SampleA TRANS"},
        },
    )
    assert reconstructed.workflow_id == "sans-exp-42"
    assert reconstructed.state == "paused"
    assert reconstructed.current_block_id == sb.id
    assert reconstructed.sequence is not None
    assert reconstructed.active_run == {"run_number": 9876, "title": "SampleA TRANS"}

    point, desc = temporal_resume_point(reconstructed, seq.blocks)
    assert point is not None
    assert point.block_id == sb.id
    assert point.loop_iterations == {"loop_outer": 1}
    assert "resuming Temporal workflow" in desc
