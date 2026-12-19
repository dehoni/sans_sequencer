# Pull Request

## Title
`feat: migrate experiment orchestration and recovery to Temporal durable workflows`

---

## Description

### Executive Summary
This Pull Request introduces **Temporal (`temporalio`)** as the durable workflow orchestration layer for the ISIS SANS sequencer, fundamentally simplifying the experiment management lifecycle while retaining the existing ISIS IBEX/genie instrument control and Mantid reduction infrastructure.

The core architectural principle implemented is:
> **An experiment is a durable, dynamically editable workflow. A measurement is an independently managed scientific operation. Acquisition is a hardware activity with its own lifecycle.**

By separating orchestration from presentation, hardware control, and reduction, we eliminate the fragility of bespoke IPC multiprocessing queues, process supervisors, and ad-hoc disk checkpoint files.

---

### Key Architectural Changes

1. **Phase 1 — Durable Experiment Workflow (`worker/temporal/workflow.py`)**:
   - Implemented `ExperimentWorkflow` to deterministically traverse the composite block tree.
   - Added Temporal Updates (`@workflow.update def update_sequence`) enabling live sequence mutation while running or paused.
   - Implemented Temporal Signals (`@workflow.signal`) for `pause`, `resume`, `abort`, `skip_step`, and `skip_loop`.
   - Implemented Temporal Queries (`@workflow.query`) for `get_status`, `get_current_block_id`, and `get_statuses` to provide complete real-time workflow observability.

2. **Phase 2 — Hardware Activities Layer (`worker/temporal/activities.py`)**:
   - Encapsulated instrument driver actions into discrete Temporal Activities (`InstrumentActivities`): `do_setup`, `instrument_setup`, `set_temperature`, `run_sans`, `run_trans`, `run_sans_trans`, `wait_for`, `adopt_run`.
   - Replaced custom polling loops with native `activity.heartbeat()` for responsive, cooperative cancellation.
   - Added duration parsing helper handling `DurationUnit` enum conversion.

3. **Phase 3 — GUI Thin-Client Integration (`worker/temporal/engine.py`, `ui/main_window.py`)**:
   - Implemented `TemporalExecutionEngine` as a drop-in replacement for the multiprocessing `ProcessExecutionEngine`.
   - Hosts an asynchronous `TemporalWorkerThread` bridging Temporal workflow events onto standard Qt signals (`block_started`, `block_finished`, `paused`, `run_finished`, `reconnected`).
   - Wired `MainWindow` to use `TemporalExecutionEngine` by default while maintaining backward compatibility.

4. **Phase 4 — Durable Recovery & Decommissioning Legacy Subsystems (`recovery.py`, `__main__.py`)**:
   - Replaced fragile disk-based `run_checkpoint.json` and Win32/Linux OS PID sniffing (`worker_running`) with Temporal server-backed workflow state tracking.
   - Implemented `TemporalRecoverySession` and `temporal_resume_point` in `recovery.py` to query active Temporal workflow executions and seamlessly reconnect UI state.
   - Updated `MainWindow.check_for_recovery` and `recover_from_checkpoint` to automatically discover and attach to running Temporal workflows upon start-up.
   - Removed legacy `supervise()` loop and `--supervise` CLI arguments from `__main__.py`, delegating fault tolerance to Temporal's native distributed durability.

5. **Documentation & Tests**:
   - Updated `ARCHITECTURE.md` with Section 6 covering Temporal design principles, primitive mappings, and execution flow diagrams.
   - Updated `README.md` with features and architecture breakdown.
   - Added `tests/test_temporal.py` and expanded `tests/test_recovery.py` to verify activities, workflow signals/queries, engine interface, and session serialization.

---

### Verification and Test Results

The entire automated test suite was executed across both Python 3.13 and Python 3.14 environments:
```bash
pytest
```
**Results:**
- **51 passed, 1 skipped** (Mantid runtime check) in 0.94 seconds.
- 100% test pass rate across all existing models, block tree traversal, importer, security whitelist, script generation, and new Temporal orchestration components.
