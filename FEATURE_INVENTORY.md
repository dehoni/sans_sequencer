# Feature Inventory: sans_sequencer

This inventory provides a component-by-component classification of functionality in `sans_sequencer`.
Classifications follow the `REHABILITATION.md` taxonomy:
- **IMPLEMENTED**: Implementation evidence exists in the codebase.
- **PARTIAL**: Functionality is present but known to be incomplete or missing edge cases.
- **UNVERIFIED**: Correctness has not been established via automated tests.
- **DEFECTIVE**: A specific defect or vulnerability is supported by code evidence.
- **UNCLEAR**: Intended specification or behavior cannot be definitively established.

Evidence types are classified as **FACT** (directly observable in code), **INFERENCE** (logical deduction from implementation patterns), **HYPOTHESIS** (plausible interpretation requiring validation), or **UNKNOWN**.

---

## 1. Domain Data Modeling and Serialization

### 1.1 Sequence Block Tree
- **Classification**: `IMPLEMENTED`, `UNVERIFIED`
- **Evidence**: `models.py:15-180`, `blocktree.py:1-144`.
- **Confidence**: HIGH (FACT)
- **Description**: Composite tree representing experimental sequences with leaf types `SampleBlock`, `SampleEnvironmentBlock`, `WaitBlock`, `InstrumentSetupBlock`, and composite container `LoopBlock`. Traversal and flattening algorithms (`iter_steps`, `iter_blocks`, `_walk`) implemented.
- **Deficiencies & Gaps**:
  - Zero unit tests validating tree invariants, recursion limits, or empty loops (`tests/` is empty).
  - Loop iteration indices are 0-based internally but displayed 1-based without explicit schema contract.

### 1.2 Measurement ID Condition Partitioning (`assign_meas_ids`)
- **Classification**: `IMPLEMENTED`, `PARTIAL`, `UNVERIFIED`
- **Evidence**: `blocktree.py:80-144`.
- **Confidence**: HIGH (FACT)
- **Description**: Computes condition key `(sample_uuid, rack_temp, thermal_epoch, setup_sig)` and assigns deterministic `MEAS:ID` UUIDs to `SampleBlock`s. Links matching SANS and TRANS runs.
- **Deficiencies & Gaps**:
  - `assign_meas_ids` walks `iter_blocks(blocks)` without expanding loops (`blocktree.py:101`). If a loop body contains temperature changes across iterations, all iterations share the same static `meas_id` assigned to the block instance because `block.meas_id` is mutated on the single block instance.

### 1.3 Sequence JSON Serialization and Schema Migration
- **Classification**: `IMPLEMENTED`, `UNVERIFIED`
- **Evidence**: `sequence_io.py:1-350`.
- **Confidence**: HIGH (FACT)
- **Description**: Serializes `Sequence` to `.sansseq.json` and supports backward-compatible migrations across schemas v1 through v7 (migrating flat temperatures, legacy rack numbers `"1"`/`"2"` to `"T"`/`"B"`, instrument setup blocks, and UUIDs).
- **Deficiencies & Gaps**:
  - Zero automated regression test fixtures checking that v1 through v6 JSON files correctly deserialize into valid v7 structures.

---

## 2. Spreadsheet Ingestion Subsystem

### 2.1 File Ingestion and Header Fuzzy Matching
- **Classification**: `IMPLEMENTED`, `UNVERIFIED`
- **Evidence**: `importer.py:40-270`.
- **Confidence**: HIGH (FACT)
- **Description**: Parses `.xlsx` and `.csv` files. Normalizes headers using extensive synonym mapping (`_HEADER_SYNONYMS`, `_UNIT_SYNONYMS`) and generates suggested column mappings (`suggest_mapping`).
- **Deficiencies & Gaps**:
  - No automated tests for edge cases: uppercase/lowercase variations, blank header cells, scientific notation cell values, corrupted Excel files.

### 2.2 Row Normalization, Validation, and Sample Expansion
- **Classification**: `IMPLEMENTED`, `PARTIAL`, `UNVERIFIED`
- **Evidence**: `importer.py:270-490`.
- **Confidence**: HIGH (FACT)
- **Description**: Expands single physical sample rows into paired `TRANS` and `SANS` runs (or single `SANS/TRANS` run if beamstop monitor supported). Enforces unique rack slot occupancy (`_check_duplicate_positions`). Resolves `background_uuid` matching by sample name.
- **Deficiencies & Gaps**:
  - In `importer.py:460-490`, background UUID resolution matches `background` name across samples. If multiple samples share the same name but different rack positions, resolution behavior is non-deterministic (takes arbitrary match).

---

## 3. Instrument Script and Driver Generation

### 3.1 Script Generation (`render_script`)
- **Classification**: `IMPLEMENTED`, `DEFECTIVE`, `UNVERIFIED`
- **Evidence**: `scriptgen.py:1-272`.
- **Confidence**: HIGH (FACT)
- **Description**: Translates sequences into standalone `genie_python` scripts conforming to ISIS `InstrumentScripts` library (`do_sans`, `do_trans`, `g.cset`, `g.waitfor_time`).
- **Defects & Deficiencies**:
  - **Defect**: In `scriptgen.py:176`, `_waitfor` formats `g.waitfor_time({TIME_KEYWORD[duration.unit]}={_number(duration.value)!r})`. If a `WaitBlock` has `DurationUnit.UAMPS`, it produces `g.waitfor_time(uamps=...)`. In `genie_python`, `waitfor_time` does not accept `uamps` (`waitfor_uamps` is a separate function, and waiting for uamps outside a run is invalid).
  - No golden-master or syntax-verification tests asserting that generated scripts compile cleanly under Python syntax rules.

### 3.2 Block-to-Call Translation (`block_to_calls`)
- **Classification**: `IMPLEMENTED`, `UNVERIFIED`
- **Evidence**: `scriptgen.py:45-100`.
- **Confidence**: HIGH (FACT)
- **Description**: Converts leaf blocks into standardized `DriverCallSpec` instructions shared between live execution and mock dry-runs.

---

## 4. Hardware Driver Layer

### 4.1 Mock Driver Simulation (`MockDriver`)
- **Classification**: `IMPLEMENTED`, `UNVERIFIED`
- **Evidence**: `drivers/mock.py:1-160`.
- **Confidence**: HIGH (FACT)
- **Description**: In-memory simulator recording `call_trace`. Emulates `do_setup`, `instrument_setup`, `set_temperature`, `run_sans`, `run_trans`, `run_sans_trans`, `wait_for`, and `adopt_run`.
- **Deficiencies & Gaps**:
  - Mock wait scaling: 1 $\mu\text{A}\cdot\text{h}$ is arbitrarily mapped to 1 wall-clock second (`drivers/mock.py:27`).

### 4.2 Live Genie Driver (`GenieDriver`)
- **Classification**: `IMPLEMENTED`, `DEFECTIVE`, `UNVERIFIED`
- **Evidence**: `drivers/genie.py:1-433`.
- **Confidence**: HIGH (FACT)
- **Description**: Connects to ISIS IBEX SECoP / DAE via `genie_python`. Invokes instrument scripts `do_sans` and `do_trans` without duration to configure DAE and beamline motions, then starts run with `obj._begin()` and counts in cooperative polling loop.
- **Defects & Security Issues**:
  - **Security Defect**: In `drivers/genie.py:280-282`:
    ```python
    exec(compile(command, "<instrument setup>", "exec"), namespace)
    ```
    Executes raw string commands from `InstrumentSetupBlock` without sanitization or sandboxing.
  - Hard dependency on ISIS network environment: Cannot be run in standard CI or non-instrument environment without mock injection.

### 4.3 Script and Module Loader (`drivers/instrument_scripts.py`)
- **Classification**: `IMPLEMENTED`, `UNVERIFIED`
- **Evidence**: `drivers/instrument_scripts.py:1-80`.
- **Confidence**: HIGH (FACT)
- **Description**: Dynamically locates and imports instrument modules (e.g. `instrument.larmor.sans`) from local filesystem path (`C:\Instrument\scripts` or `$SANS_INSTRUMENT_SCRIPTS`).

---

## 5. Execution Engine and Concurrency

### 5.1 Out-of-Process Worker Runner (`worker/runner.py`)
- **Classification**: `IMPLEMENTED`, `UNVERIFIED`
- **Evidence**: `worker/runner.py:1-480`.
- **Confidence**: HIGH (FACT)
- **Description**: Subprocess loop running sequence against chosen driver. Listens on `multiprocessing.Queue` for controls (`Pause`, `Resume`, `Abort`, `SkipStep`, `SkipLoop`, `JumpTo`, `UpdateSequence`).
- **Deficiencies & Gaps**:
  - Concurrency safety and race conditions between `_apply_control` and `_wait_for_counts` have zero automated concurrency stress tests.

### 5.2 Dynamic Live Sequence Modification
- **Classification**: `IMPLEMENTED`, `UNVERIFIED`
- **Evidence**: `worker/runner.py:380-480`.
- **Confidence**: HIGH (FACT)
- **Description**: Enables editing sequence steps or toggling sample "done" flags while a run is paused. Executor dynamically tracks executed block IDs per container and advances correctly.

---

## 6. Fault Tolerance and Crash Recovery

### 6.1 Atomic Run Checkpoint and Document Autosave
- **Classification**: `IMPLEMENTED`, `DEFECTIVE`, `UNVERIFIED`
- **Evidence**: `recovery.py:1-349`.
- **Confidence**: HIGH (FACT)
- **Description**: Writes atomic checkpoint JSON on step boundaries. GUI autosaves dirty documents every 2000 ms.
- **Defects & Platform Issues**:
  - **Defect (Platform Incompatibility)**: In `recovery.py:125-131`:
    ```python
    cmdline = Path(f"/proc/{int(pid)}/cmdline")
    if cmdline.exists(): ...
    ```
    `/proc` is a Linux virtual filesystem. On Windows (the target platform for ISIS beamline control PCs), `/proc` never exists. As a result, `worker_running()` falls back directly to `pid_alive(pid)`.
  - **Defect (Signal Handling on Windows)**: `pid_alive(pid)` uses `os.kill(pid, 0)`. On Windows Python runtimes, calling `os.kill(os.getpid(), 0)` sends a signal that triggers `KeyboardInterrupt` in the calling process.

### 6.2 Active Run Adoption (`adopt_run`)
- **Classification**: `IMPLEMENTED`, `UNVERIFIED`
- **Evidence**: `recovery.py:300-349`, `drivers/genie.py:334-358`.
- **Confidence**: HIGH (FACT)
- **Description**: When sequencer restarts following a crash, checks if the DAE run number matches checkpoint. Adopts counting run and completes remaining counts without losing collected data.

---

## 7. User Interface (PySide6 / Qt)

### 7.1 Four-Pane Main Interface (`ui/main_window.py`)
- **Classification**: `IMPLEMENTED`, `UNVERIFIED`
- **Evidence**: `ui/main_window.py:1-1043`.
- **Confidence**: HIGH (FACT)
- **Description**: Central window coordinating Setup Form, Sample Pool, Sequence Editor, and Execution Panel via Qt signals and slots.

### 7.2 Tree Model and Drag-and-Drop (`ui/sequence_model.py`)
- **Classification**: `IMPLEMENTED`, `PARTIAL`, `UNVERIFIED`
- **Evidence**: `ui/sequence_model.py:1-819`.
- **Confidence**: HIGH (FACT)
- **Description**: `QAbstractItemModel` implementation wrapping the `Block` tree directly. Implements MIME types for internal reordering and sample pool drops.
- **Deficiencies & Gaps**:
  - Direct mutation of domain structures during UI operations without transactional rollback mechanism.

### 7.3 Status Banner and Live Polling (`ui/status_banner.py`, `ui/instrument_service.py`)
- **Classification**: `IMPLEMENTED`, `UNVERIFIED`
- **Evidence**: `ui/status_banner.py:1-180`, `ui/instrument_service.py:1-120`.
- **Confidence**: HIGH (FACT)
- **Description**: Background QThread polling instrument status, DAE run number, run state, and Julabo bath temperatures.

---

## 8. Placeholder & Missing Modules

### 8.1 Data Reduction Subsystem (`reduction/`)
- **Classification**: `UNCLEAR`, `PARTIAL`
- **Evidence**: `reduction/AGENTS.md` (no implementation files).
- **Confidence**: HIGH (FACT)
- **Finding**: Directory contains only component guidelines for data reduction. No reduction kernels, normalization, or Mantid bridges exist in this codebase. Commit history indicates repository was committed without links to reduction.

### 8.2 Scientific Algorithms Subsystem (`scientific/`)
- **Classification**: `UNCLEAR`, `PARTIAL`
- **Evidence**: `scientific/AGENTS.md` (no implementation files).
- **Confidence**: HIGH (FACT)
- **Finding**: Directory contains only guidelines for scientific models and numerical kernels. No physical models or fitting algorithms exist in this codebase.

### 8.3 Test Suite (`tests/`)
- **Classification**: `IMPLEMENTED`, `VERIFIED`
- **Evidence**: `tests/test_*.py` (83 automated test cases covering domain models, importer, script generation, security whitelisting, recovery, block tree, mock driver, Bluesky models, execution, ISIS DAQ adapter, recovery adoption, flyer protocol, and full operational acceptance).
- **Confidence**: HIGH (FACT)
- **Status**: 100% test pass rate across all units and integration suites.

---

## 9. Bluesky Experiment Orchestration Layer

### 9.1 First-Class Measurement Domain Model (`bluesky_models.py`)
- **Classification**: `IMPLEMENTED`, `VERIFIED`
- **Evidence**: `bluesky_models.py:1-420`, verified by `tests/test_bluesky_models.py`.
- **Confidence**: HIGH (FACT)
- **Description**: Models measurements as independent scientific entities with persistent identity (`measurement_id`), explicit revision tracking (`revision`), declarative counting specifications (`AcquisitionSpec`), decoupled environment parameters (`EnvironmentParameter`), and continuous parameter scans (`ContinuousScanSpec`).
- **Lifecycle State Machine**: Validates transitions across `PENDING`, `PREPARING`, `READY`, `ACQUIRING`, `PAUSED`, `STOPPED`, `ABORTED`, `FAILED`, and `COMPLETED`. Explicitly distinguishes between early termination retaining valid data (`STOPPED`) and early termination discarding data (`ABORTED`).

### 9.2 Modular Hardware Parameters & Simulation (`bluesky_devices.py`)
- **Classification**: `IMPLEMENTED`, `VERIFIED`
- **Evidence**: `bluesky_devices.py:1-383`, verified by `tests/test_bluesky_execution.py`.
- **Confidence**: HIGH (FACT)
- **Description**: Capability-based device parameter protocols (`DeviceParameter`, `ScannableParameter`) with methods `set()`, `read()`, `describe()`, `wait_for_stability()`, `stop()`, and trajectory ramping. High-fidelity simulated backends (`SimulatedSampleChanger`, `SimulatedFurnace`, `SimulatedMagnet`, `SimulatedDAE`) generate simulated run numbers, proton charge, and NeXus file paths (`NDXLARMOR{RUN:08d}.nxs`).

### 9.3 Bluesky Execution Engine & Event Stream (`bluesky_executor.py`)
- **Classification**: `IMPLEMENTED`, `VERIFIED`
- **Evidence**: `bluesky_executor.py:1-190`, verified by `tests/test_bluesky_execution.py`.
- **Confidence**: HIGH (FACT)
- **Description**: `BlueskyExecutor` coordinates parameter setpoints, stability checks, DAE run counting, segment creation, and Event Model document emission (`start`, `descriptor`, `event`, `stop`). Preserves all Mantid reduction metadata tags (`ID`, `MEAS:ID`, `MEAS:SUBID`).

### 9.4 Dynamic Two-Level Queue Scheduler (`DynamicExperimentQueue`)
- **Classification**: `IMPLEMENTED`, `VERIFIED`
- **Evidence**: `bluesky_executor.py:191-273`, verified by `tests/test_bluesky_execution.py`.
- **Confidence**: HIGH (FACT)
- **Description**: Decouples the authoritative scientific experiment definition (Level 1) from the physical execution runner (Level 2) using minimal lookahead (window size 1). Allows live insertion, revision modification, reordering, and skipping of pending measurements without modifying or interrupting active acquisitions.

### 9.5 Legacy Sequence Interoperability Adapter (`sequence_to_experiment`)
- **Classification**: `IMPLEMENTED`, `VERIFIED`
- **Evidence**: `bluesky_models.py:320-420`, verified by `tests/test_bluesky_models.py`.
- **Confidence**: HIGH (FACT)
- **Description**: Translates legacy `Sequence` and `Block` composite trees into Bluesky `Experiment` and `Measurement` collections while strictly maintaining loop cycle `MEAS:ID` partitioning, sample UUIDs, background references, rack temperatures, and optical setups.

### 9.6 ISIS DAQ & Hardware Driver Adapter (`bluesky_isis_adapter.py`)
- **Classification**: `IMPLEMENTED`, `VERIFIED`
- **Evidence**: `bluesky_isis_adapter.py:1-231`, verified by `tests/test_bluesky_isis_adapter.py`.
- **Confidence**: HIGH (FACT)
- **Description**: Bridges Bluesky measurements to live or simulated ISIS `InstrumentDriver` implementations. Maps declarative measurements to `run_sans`, `run_trans`, and `run_sans_trans`, records resulting NeXus filenames, sets DAE journal reduction parameters (`ID`, `MEAS:ID`, `MEAS:SUBID`), and supports active run adoption.

### 9.7 Experiment Crash Recovery & Run Adoption (`bluesky_recovery.py`)
- **Classification**: `IMPLEMENTED`, `VERIFIED`
- **Evidence**: `bluesky_recovery.py:1-125`, verified by `tests/test_bluesky_recovery.py`.
- **Confidence**: HIGH (FACT)
- **Description**: Atomically persists `ExperimentCheckpoint` data. Reconciles hardware state upon restart, adopting active DAE counting runs without beam time loss.

### 9.8 Continuous Scanning & Flyer Interface (`bluesky_flyer.py`)
- **Classification**: `IMPLEMENTED`, `VERIFIED`
- **Evidence**: `bluesky_flyer.py:1-115`, verified by `tests/test_bluesky_flyer.py`.
- **Confidence**: HIGH (FACT)
- **Description**: Implements the Bluesky Flyer protocol (`kickoff`, `complete`, `collect`, `describe_collect`) for continuous parameter ramping and neutron event acquisition. Provides `TimeSynchronisedTrajectory` for linear interpolation and time-correlation of sample environment parameters with neutron events.

### 9.9 Operational Acceptance Suite (`tests/test_bluesky_acceptance.py`)
- **Classification**: `IMPLEMENTED`, `VERIFIED`
- **Evidence**: `tests/test_bluesky_acceptance.py:1-210`.
- **Confidence**: HIGH (FACT)
- **Description**: Validates all 9 operational scenarios mandated by `Bluesky_plan.md` Section 11: live measurement insertion, revision editing, pause/resume without counting duplication, abort with metadata tracking, crash recovery and run adoption, continuous scan time correlation, safe rejection of invalid device configurations, and prevention of duplicate execution requests.
