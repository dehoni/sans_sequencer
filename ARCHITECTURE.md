# System Architecture: sans_sequencer

## 1. System Overview

`sans_sequencer` is a Python/Qt desktop application and headless execution engine designed for Small-Angle Neutron Scattering (SANS) beamlines at the ISIS Neutron and Muon Source (STFC Rutherford Appleton Laboratory). It provides experiment planning, automated run sequence generation, live hardware execution, and fault-tolerant instrument control across multiple instruments:
- **LARMOR** (NDXLARMOR)
- **SANS2D** (NDXSANS2D)
- **ZOOM** (NDXZOOM)
- **LOQ** (placeholder profile)

The primary goal of the system is dynamic, autonomous control of sample changers, temperature controllers (Julabo circulating baths), DAE (Data Acquisition Electronics) modes, and beam-integrated measurement sequences, while guaranteeing resilience against UI crashes or network interruptions.

---

## 2. Architectural Layers and Boundaries

The application is structured into eight distinct layers:

```
+-------------------------------------------------------------------------+
|                         Presentation Layer (ui/)                        |
|   MainWindow, SequenceEditor, SamplesPanel, SetupPanel, ExecutionPanel  |
|      (PySide6 / Qt6 Widgets, Models, ItemDelegates, StatusBanner)       |
+-------------------------------------------------------------------------+
                                    |
                                    v (Qt Signals / Direct Calls)
+-------------------------------------------------------------------------+
|                         Process Bridge (executor.py)                    |
|       ProcessExecutionEngine, EventPumpThread (multiprocessing spawn)   |
+-------------------------------------------------------------------------+
                                    |
                                    v (IPC Queues: Protocol Dataclasses)
+-------------------------------------------------------------------------+
|                   Worker / Execution Layer (worker/runner.py)           |
|         _Executor, _RunState, _Checkpoint, Live Tree Traversal          |
+-------------------------------------------------------------------------+
            |                                         |
            v                                         v
+-----------------------+                 +-------------------------------+
| Script Generation     |                 | Hardware Drivers (drivers/)   |
| (scriptgen.py)        |                 |   InstrumentDriver (ABC)      |
| genie_python renderer |                 |   MockDriver (Dev / Dry-Run)  |
+-----------------------+                 |   GenieDriver (IBEX / SECoP)  |
                                          +-------------------------------+
                                                      |
                                                      v
                                          +-------------------------------+
                                          | Instrument Profile / Hardware |
                                          |   instruments/*.yaml          |
                                          |   ISIS InstrumentScripts      |
                                          |   genie_python / EPICS DAE    |
                                          +-------------------------------+

+-------------------------------------------------------------------------+
|                   Cross-Cutting Support Services                        |
|   - Domain Models & Tree Walk: models.py, blocktree.py                  |
|   - Persistence & Migration: sequence_io.py (v1 -> v7 schema)           |
|   - Crash Recovery & Fault Tolerance: recovery.py (Atomic Checkpoint)   |
|   - Data Ingestion Pipeline: importer.py (Excel / CSV normalization)    |
+-------------------------------------------------------------------------+
```

---

## 3. Core Subsystems and Components

### 3.1 Domain Model (`models.py`, `blocktree.py`)
- **Composite Pattern for Sequence Hierarchy**:
  - `Block` (Abstract Base Class)
    - `SampleBlock`: Leaf representing measurement of a specific sample pool item (`Sample`). Contains runtime metadata (`done`, `meas_id`).
    - `SampleEnvironmentBlock`: Leaf setting temperature setpoints across racks (e.g. `T`, `B`) and optional equilibration wait.
    - `WaitBlock`: Leaf representing passive wall-clock delay.
    - `InstrumentSetupBlock`: Leaf configuring DAE modes (`sans_dae`, `trans_dae`, `sans_trans_dae`), aperture, sample geometry (`Flat Plate`, `Cylinder`, `Disc`), sample dimensions (`width`, `height`, `thickness`), and custom instrument commands.
    - `LoopBlock`: Composite block containing child blocks and a `repeat_count` integer ($\ge 1$).
- **Sample Pool Model (`Sample`)**:
  - Represents a physical sample container placed in a sample changer rack slot (e.g., Rack `T`, slot `A` $\rightarrow$ Position `AT`).
  - Fields: `name`, `rack`, `rack_position`, `duration` (`Duration(value, unit)`), `run_type` (`SANS`, `TRANS`, `SANS_TRANS`), `thickness`, `sample_uuid` (physical sample GUID), `background`, `background_uuid` (guid of solvent/cell reference).
- **Tree Traversal Algorithms (`blocktree.py`)**:
  - `iter_steps(blocks)`: Depth-first generator yielding flattened `Step(block, loop_path)` with full loop iteration coordinates.
  - `iter_blocks(blocks)`: Pre-order non-expanding block iterator.
  - `assign_meas_ids(blocks, samples)`: Pure algorithm mapping each `SampleBlock` to a condition-based measurement UUID (`MEAS:ID`) based on `(sample_uuid, rack_temp, thermal_epoch, setup_signature)`.

### 3.2 Script Generation Subsystem (`scriptgen.py`)
- Translates a `Sequence` either into a list of driver calls (`DriverCallSpec`) or into a standalone executable Python script (`genie_python` syntax).
- Targets the standard ISIS `InstrumentScripts` API:
  - Header: `from instrument.<name> import *`
  - Setup: `g.change_sample_par('Geometry', ...)`
  - Environment: `g.cset(Julabo1_SP=...)`, `g.waitfor_time(minutes=...)`
  - Sample Runs: `do_sans(...)` and `do_trans(...)` with parameters for `title`, `pos`, `thickness`, `dae`, and duration keyword arguments (`seconds`, `minutes`, `uamps`).
- Emits sample metadata tags to EPICS journal: `ID` (`sample_uuid`), `MEAS:ID` (`meas_id`), `MEAS:SUBID` (`background_uuid`).

### 3.3 Hardware Abstraction and Driver Layer (`drivers/`)
- **Abstract Driver Interface (`drivers/base.py: InstrumentDriver`)**:
  - Defines uniform interface for long-running operations with cooperative abortion: `do_setup`, `instrument_setup`, `set_temperature`, `run_sans`, `run_trans`, `run_sans_trans`, `wait_for`, `adopt_run`.
  - Enforces `should_abort: Callable[[], bool]` polling within long hardware waits.
  - Provides hooks for crash recovery notification (`run_listener`, `expected_run`).
- **Mock Driver (`drivers/mock.py: MockDriver`)**:
  - In-memory simulation tracking all driver invocations in `call_trace`.
  - Configurable `sleep_scale` for real-time pacing vs instantaneous unit test execution.
- **Genie Driver (`drivers/genie.py: GenieDriver`)**:
  - Production driver interacting with ISIS IBEX via `genie_python.genie as g`.
  - Dynamically imports instrument scripts via `drivers/instrument_scripts.py`.
  - Manages non-blocking run counting via short polling loops against EPICS PV `DAE:RUNDURATION` and `g.get_uamps()`.
  - Handles DAE run lifecycle: `obj._begin()`, pause/resume synchronization, and `obj._end()`.
- **Driver Factory (`drivers/factory.py`)**:
  - Single construction point (`get_driver(mode, **kwargs)`). Lazy-loads `genie_python` only when mode is `"genie"`.

### 3.4 Worker Process and Execution Engine (`worker/`, `executor.py`)
- **Process Isolation**:
  - The live sequencer executes in a dedicated OS subprocess spawned using `multiprocessing.get_context("spawn")`.
  - Prevents Qt GUI event loop stalls, memory leaks, or GUI crashes from corrupting live beamline data acquisition.
- **IPC Protocol (`worker/protocol.py`)**:
  - Plain dataclasses exchanged across `multiprocessing.Queue`:
    - GUI $\rightarrow$ Worker: `RunSequence`, `UpdateSequence`, `Pause`, `Resume`, `Abort`, `SkipStep`, `SkipLoop`, `JumpTo`, `Shutdown`.
    - Worker $\rightarrow$ GUI: `WorkerReady`, `BlockStarted`, `BlockFinished`, `Paused`, `LogMessage`, `RunFinished`, `RunError`.
- **Live Sequence Editing**:
  - When paused, user edits in the GUI are pushed to the worker via `UpdateSequence`.
  - The executor (`worker/runner.py: _Executor`) re-indexes the tree dynamically between steps, preserving executed positions and updating subsequent steps on the fly.
- **Process Supervision (`__main__.py`)**:
  - Watchdog supervisor (`python -m sans_sequencer --supervise`) automatically restarts crashed GUI instances within a restart window.

### 3.5 Crash Recovery Subsystem (`recovery.py`)
- **Two-File Persistence Model**:
  1. `run_checkpoint.json`: Written atomically by worker at step boundaries and DAE run transitions. Tracks active DAE run number, title, block ID, loop iterations, and execution status.
  2. `document_autosave.json`: Written by GUI with 2000 ms debounce on user modifications.
- **Run Adoption (`adopt_run`)**:
  - If the GUI process terminates unexpectedly, the worker detects GUI parent loss (`_Orphaned`), triggers `on_abandon()`, and leaves the active DAE run counting on the instrument.
  - Upon restart, the sequencer checks the DAE run status. If the expected run is still counting, `adopt_run()` adopts the live run, waits for the remaining duration, and resumes sequence execution without beam time loss.

### 3.6 Data Ingestion Subsystem (`importer.py`)
- Headless spreadsheet ingestion supporting `.xlsx` (via `openpyxl` / `pandas`) and `.csv`.
- Suggests column mappings based on comprehensive header synonym dictionaries.
- Expands single-row physical sample definitions into paired SANS and TRANS measurements.
- Enforces sample position exclusivity (preventing duplicate rack slots).
- Resolves background references and generates stable UUIDs.

---

## 4. Component Interactions and Data Flow

### 4.1 Sequence Execution Flow
```
User (UI)       MainWindow       ProcessExecutionEngine       _EventPump       Worker (runner.py)      InstrumentDriver
   |                 |                     |                      |                   |                     |
   |-- Click Run --->|                     |                      |                   |                     |
   |                 |-- start_run() ----->|                      |                   |                     |
   |                 |                     |-- cmd_q.put(RunSequence) -------------->|                     |
   |                 |                     |                      |                   |-- do_setup() ------>|
   |                 |                     |<-- event_q.put(BlockStarted) ------------|                     |
   |                 |                     |                      |-- emit signal --->|                     |
   |                 |<-- block_started ---|                      |                   |-- run_sans() ------>|
   |                 |   (Update Tree)     |                      |                   |   (Counting loop)   |
   |                 |                     |<-- event_q.put(BlockFinished) -----------|                     |
   |                 |<-- block_finished --|                      |                   |                     |
```

### 4.2 Crash Recovery and Adoption Flow
```
Worker Process                    DAE (Hardware)               GUI Process (Restarted)
     |                                  |                                 |
     |-- Run Counting ----------------->|                                 |
     |   [GUI Crashed / Disappeared]    |                                 |
     |-- on_abandon()                   |                                 |
     |   (Leaves DAE running) --------->|                                 |
     |   Worker exits                   |                                 |
     |                                  |-- Still Counting -------------->|
     |                                  |                                 |-- Reads run_checkpoint.json
     |                                  |                                 |-- Verifies run number on DAE
     |                                  |<-- adopt_run() (New Worker) ----|
     |                                  |    (Wait remaining duration)    |
```

---

## 5. Security and Safety Architecture

1. **Hardware State Safety**:
   - `GenieDriver` verifies that the DAE is in `SETUP` state before beginning a new run to prevent colliding with manual measurements.
   - Long hardware waits are partitioned into 0.5 s polling loops checking `should_abort()` to guarantee responsive stopping.
2. **Execution Safeguards**:
   - Live runs are isolated from GUI threads.
   - Sample position validation checks target positions against configured sample changer lookup tables before moving hardware.
3. **Identified Architectural Weakness**:
   - `InstrumentSetupBlock` supports custom `commands` executed via `exec(compile(command, "<instrument setup>", "exec"), namespace)` in `drivers/genie.py`. This poses an arbitrary code execution risk if untrusted sequence files are loaded.

---

## 6. Temporal Durable Workflow Orchestration (`worker/temporal/`)

### 6.1 Design Principles and Layer Separation
Temporal is adopted as the durable workflow orchestration layer to manage the experiment and measurement lifecycle dynamically, replacing bespoke multiprocessing workers and ad-hoc file checkpoints:
- **Experiment as Durable Workflow**: The experiment is executed as a long-running, deterministic Temporal workflow (`ExperimentWorkflow`) that survives process failures, network drops, and UI restarts.
- **Measurement as Managed Operation**: Each measurement is an independently tracked step.
- **Acquisition as Hardware Activity**: Hardware commands (`do_setup`, `set_temperature`, `run_sans`, `wait_for`) execute as Temporal Activities (`InstrumentActivities`) with native heartbeats and cancellation.
- **Separation of Concerns**: Complete isolation between:
  1. *Presentation Layer*: Qt GUI communicates as a thin client via `TemporalExecutionEngine`.
  2. *Orchestration Layer*: Temporal Server and Worker coordinating tree evaluation, looping, updates, and signals.
  3. *Instrument Control Layer*: Activities delegating to existing IBEX/Genie drivers.
  4. *Data Reduction Layer*: Downstream workflows triggered upon measurement completion.

### 6.2 Primitives and Dynamic Lifecycle Management
| Capability | Implementation |
| :--- | :--- |
| **Workflow Definition** | `ExperimentWorkflow.run`: Iterates the composite block tree dynamically. |
| **Dynamic Editing** | `@workflow.update def update_sequence`: Safely mutates upcoming blocks while execution is in progress or paused. |
| **Lifecycle Signals** | `@workflow.signal` for `pause`, `resume`, `abort`, `skip_step`, `skip_loop`. |
| **State Observability** | `@workflow.query def get_status`: Replaces file checkpoints by exposing current block ID, loop coordinates, and statuses. |
| **Hardware Activity** | `InstrumentActivities`: Wraps `InstrumentDriver` with `asyncio.to_thread` and `activity.heartbeat()`. |
| **Durable Recovery** | `TemporalRecoverySession` (`recovery.py`): Queries server-side workflow execution to reconnect live runs without OS PID sniffing or local disk checkpoints. |

### 6.3 Temporal Execution and Recovery Flow
```
GUI (TemporalExecutionEngine)            Temporal Server / Worker                 Hardware Driver / DAE
            |                                       |                                       |
            |-- start_workflow(ExperimentWorkflow)->|                                       |
            |                                       |-- execute_activity(instrument_setup)->|
            |                                       |                                       |-- g.cset() / DAE setup
            |                                       |<-- activity completed ----------------|
            |                                       |-- execute_activity(run_sans) -------->|
            |                                       |   [Heartbeat loop]                    |-- do_sans() counting
            |   [GUI Crashed or Closed]             |                                       |
            |                                       |                                       |
   (GUI Restarted)                                  |                                       |
            |-- check_for_active_workflow() ------->|                                       |
            |<-- query(get_status) -----------------|                                       |
            |-- Reconnect & attach live UI -------->| (Workflow never stopped)              |
```

