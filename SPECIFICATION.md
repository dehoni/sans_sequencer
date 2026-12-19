# Functional and Scientific Specification: sans_sequencer

## 1. Scope and System Boundary

`sans_sequencer` is a desktop application and headless execution engine for planning, simulating, and autonomously executing Small-Angle Neutron Scattering (SANS) experiment sequences on ISIS instruments (LARMOR, SANS2D, ZOOM, LOQ).

### Explicit System Boundaries
1. **Instrument Orchestration**:
   - `sans_sequencer` controls sample positioning, thermal setpoints, DAE run modes, and run counting.
   - It emits standalone executable `genie_python` scripts conforming to the ISIS `InstrumentScripts` library (`do_sans`, `do_trans`).
2. **Data Reduction Boundary**:
   - **Data reduction and analysis are strictly separate from `sans_sequencer`**.
   - Raw neutron event data reduction ($I(Q)$ extraction, 2D-to-1D azimuthal integration, absolute scale normalisation, background subtraction) is delegated to external software such as **Mantid** (`SANSReductionGUI` / automated autoreduction).
   - `sans_sequencer` interacts with downstream reduction solely by tagging raw runs with consistent, standardized metadata via EPICS DAE sample parameters (`ID`, `MEAS:ID`, `MEAS:SUBID`).

---

## 2. Functional Requirements

### FR-01: Sample Pool and Ingestion
- **FR-01.1**: The system shall maintain an in-memory pool of physical samples (`Sample`), each defined by `name`, `rack` (`T` or `B`), `rack_position` (slot within rack, e.g. `A`..`T`), `duration` (`Duration(value, unit)`), `run_type` (`SANS`, `TRANS`, or `SANS_TRANS`), optional `thickness` ($mm$), `sample_uuid` ($UUIDv4$), optional `background` sample title, and optional `background_uuid` ($UUIDv4$).
- **FR-01.2**: Ingestion from `.xlsx` and `.csv` spreadsheets shall normalize headers against known synonyms, expand each row into corresponding `TRANS` and `SANS` runs (or combined `SANS/TRANS` run if supported), validate unique slot occupancy per rack, and resolve background references to target UUIDs.
- **FR-01.3**: The system shall generate stable $UUIDv4$ identifiers for physical samples when not supplied in the source spreadsheet.

### FR-02: Sequence Block Tree Modeling
- **FR-02.1**: A sequence shall be modeled as a composite tree of `Block` nodes:
  - `SampleBlock`: Leaf node referencing a sample pool ID. Contains mutable execution state (`done: bool`, `meas_id: Optional[str]`).
  - `SampleEnvironmentBlock`: Leaf node setting independent target temperatures per rack (e.g. `{"T": float, "B": float}`) and optional equilibration wait duration.
  - `WaitBlock`: Leaf node specifying a passive wall-clock wait duration (`Duration(value, unit)`).
  - `InstrumentSetupBlock`: Leaf node specifying DAE modes (`sans_dae`, `trans_dae`, `sans_trans_dae`), aperture name, sample geometry (`Flat Plate`, `Cylinder`, `Disc`), sample dimensions (`width`, `height`, `thickness`), and whitelisted custom instrument commands.
  - `LoopBlock`: Composite node containing an ordered list of child blocks and an integer repetition count $N \ge 1$.
- **FR-02.2**: Traversal algorithms shall provide:
  - `iter_steps(blocks)`: Depth-first generator expanding loops into individual steps with complete loop iteration coordinates `(LoopBlock, iteration_index)`.
  - `iter_blocks(blocks)`: Non-expanding pre-order iterator across all tree nodes.

### FR-03: Measurement ID (`MEAS:ID`) Lifecycle and Loop Cycles
- **FR-03.1**: Every `SampleBlock` execution shall receive a valid $UUIDv4$ string written to the DAE journal parameter `MEAS:ID`.
- **FR-03.2**: Paired `TRANS` and `SANS` runs measuring the same physical sample under identical conditions (same rack temperature, active optical setup, and thermal epoch) shall share the same `MEAS:ID`.
- **FR-03.3**: **Loop Cycle Requirement**: When a sequence loops over a measurement condition, **each cycle/iteration through the condition must receive a unique `MEAS:ID`**. Subsequent passes through repeated loop bodies must not share the previous cycle's `MEAS:ID`, ensuring downstream Mantid reduction does not conflate distinct thermal or kinetic cycles.

### FR-04: Script Generation
- **FR-04.1**: The system shall compile a sequence into valid, idiomatic `genie_python` scripts targeting the ISIS `InstrumentScripts` library:
  ```python
  from instrument.<name> import *
  ```
- **FR-04.2**: Sample runs shall generate `do_sans(...)` or `do_trans(...)` calls with explicit arguments: `title`, `pos`, duration keyword (`seconds`, `minutes`, `uamps`), `thickness`, and `dae`.
- **FR-04.3**: Wait durations shall format only as `g.waitfor_time(seconds=...)` or `g.waitfor_time(minutes=...)`. Unit `uamps` is disallowed for wait steps.
- **FR-04.4**: Prior to each run, script generation shall emit journal parameter assignments:
  - `g.change_sample_par('ID', '<sample_uuid>')`
  - `g.change_sample_par('MEAS:ID', '<meas_id>')`
  - `g.change_sample_par('MEAS:SUBID', '<background_uuid>')`

### FR-05: Process Isolation and Execution Control
- **FR-05.1**: Execution shall run in an isolated operating system subprocess spawned via `multiprocessing.get_context("spawn")`.
- **FR-05.2**: The GUI and worker process shall communicate asynchronously over `multiprocessing.Queue` using discrete protocol dataclasses.
- **FR-05.3**: The worker shall support cooperative interactive controls:
  - `Pause`: Pauses execution between steps, or pauses the counting DAE run (`g.pause()`).
  - `Resume`: Resumes a paused execution and DAE run (`g.resume()`).
  - `Abort`: Safely ends the active run (`obj._end()`) and terminates sequence execution.
  - `SkipStep`: Cuts the active run short (saving counts to disk) and advances to the next step.
  - `SkipLoop`: Skips remaining iterations of the active loop container.
  - `JumpTo`: Moves execution to a designated target step and loop iteration.
  - `UpdateSequence`: Ingests modified sequence structures while paused, seamlessly continuing from the updated tree.

### FR-06: Cross-Platform Crash Recovery and Run Adoption
- **FR-06.1**: The system shall support both **Windows** (primary beamline deployment) and **Linux** (scientific desktop/remote development).
- **FR-06.2**: Worker liveness checking (`worker_running`) must function reliably on both platforms:
  - On Linux: Inspect `/proc/{pid}/cmdline` or verify process state.
  - On Windows: Use Windows API / kernel queries without raising `KeyboardInterrupt` or failing due to missing `/proc`.
- **FR-06.3**: Two-tier persistence:
  - `run_checkpoint.json`: Atomically written by worker at each step boundary and DAE run transition.
  - `document_autosave.json`: Written by GUI on a 2000 ms debounce after user edits.
- **FR-06.4**: **Run Adoption**: When the GUI terminates unexpectedly while a DAE run is counting:
  - The worker leaves the DAE counting (`on_abandon()`).
  - Upon restart, the sequencer checks the DAE run number. If it matches `run_checkpoint.json`, it adopts the counting run and completes remaining counts without losing collected data.

### FR-07: Custom Commands Security Whitelist
- **FR-07.1**: Arbitrary `exec()` of unverified code strings in `InstrumentSetupBlock.commands` is strictly prohibited.
- **FR-07.2**: Permitted commands shall be restricted to a strict whitelist of known ISIS instrument methods:
  - `set_lrange(...)`
  - `set_aperture(...)`
  - `change_sample_par(...)`
  - `set_dae(...)`
- **FR-07.3**: Any command outside the whitelist or containing forbidden constructs (`import`, `open`, `eval`, `exec`, `os`, `sys`, dunder attributes) shall be rejected before execution with a descriptive error.

### FR-08: Bluesky Experiment Orchestration
- **FR-08.1: First-Class Measurement Entity**:
  - The system shall model measurements as first-class domain entities (`Measurement`) with stable identifiers (`measurement_id`), explicit revision numbers ($revision \ge 1$), declarative acquisition requirements (`AcquisitionSpec`), and decoupled sample environment parameters (`EnvironmentParameter`).
  - Modifications to pending measurements shall create a new revision without silently altering previous execution records.
- **FR-08.2: Lifecycle State Machine**:
  - Measurements shall enforce strictly validated state transitions:
    $$\text{PENDING} \rightarrow \text{PREPARING} \rightarrow \text{READY} \rightarrow \text{ACQUIRING} \rightarrow \text{COMPLETED}$$
  - The system shall explicitly distinguish between:
    - **STOPPED**: Measurement terminated early while retaining valid partial data and NeXus run references.
    - **ABORTED**: Measurement terminated early with invalid/discarded data.
    - **FAILED**: Measurement terminated due to hardware/configuration error.
    - **PAUSED** / **RESUMED**: Counting suspended and continued, spawning distinct `AcquisitionSegment` records.
- **FR-08.3: Two-Level Dynamic Queue Scheduling**:
  - Level 1 (`ExperimentQueue`): Authoritative scientific experiment definition supporting live insertion, modification, reordering, and skipping of pending measurements.
  - Level 2 (`ExecutionQueue`): Physical execution runner with minimal lookahead (window size 1), preventing running plans from locking or blocking user edits to pending measurements.
- **FR-08.4: Capability-Based Device Abstraction**:
  - Beamline hardware parameters shall expose standardized capability protocols (`set`, `read`, `describe`, `wait_for_stability`, `stop`).
  - Scannable parameters shall implement trajectory protocols (`prepare_trajectory`, `start_trajectory`, `read_trajectory`).
- **FR-08.5: Downstream NeXus & Mantid Metadata Linkage**:
  - Bluesky Event Model documents (`start`, `descriptor`, `event`, `stop`) shall preserve and emit all DAE sample journal parameters (`ID`, `MEAS:ID`, `MEAS:SUBID`, sample thickness, aperture) and reference the generated NeXus files (`NDX{INSTRUMENT}{RUN:08d}.nxs`).
- **FR-08.6: Legacy Interoperability Adapter**:
  - The system shall provide bidirectional conversion between legacy `Sequence` block trees and Bluesky `Experiment` collections via `sequence_to_experiment()`.

---

## 3. Scientific Domain Models and Mathematical Relations

### 3.1 Beam Charge Integration vs Wall-Clock Duration
- **Governing Units**:
  - $t_{\text{sec}}$: Duration in seconds ($s$).
  - $t_{\text{min}}$: Duration in minutes ($min = 60 \times t_{\text{sec}}$).
  - $Q_{\text{beam}}$: Integrated proton beam current on the spallation target in microamp-hours ($\mu\text{A}\cdot\text{h}$, denoted `uamps`).
- **Physical Invariant**:
  The total number of neutron pulses delivered to the sample is proportional to $Q_{\text{beam}}$:
  $$N_{\text{pulses}} \propto \int I_{\text{proton}}(t) \, dt$$
  Because spallation proton current varies dynamically (beam trips, accelerator tuning), $Q_{\text{beam}}$ represents a conserved neutron fluence measure, whereas wall-clock duration does not.

### 3.2 Sample Geometry & Transmission Constraints
- **Sample Geometries**:
  - `Flat Plate`: Rectangular cuvette defined by `width` ($mm$), `height` ($mm$), `thickness` ($mm$).
  - `Cylinder`: Capillary defined by `width` (diameter in $mm$), `height` ($mm$), `thickness` ($mm$).
  - `Disc`: Circular aperture where diameter $D = \text{width} = \text{height}$.
- **Thickness Invariant**:
  Sample thickness $t > 0$ along the beam axis. The beam transmission ratio is given by:
  $$T = \frac{I}{I_0} = \exp(-\mu \cdot t)$$
  where $\mu$ is linear attenuation coefficient and $t$ is thickness.

### 3.3 Sample Changer Position Mapping
- Racks: `T` (Top Changer Row), `B` (Bottom Changer Row).
- Slot: Alphanumeric slot identifier within the rack (e.g. `A`..`T`, `1W`..`14W`).
- Physical Changer Position: Template string resolved via `rack_position_formats`:
  $$\text{Position} = \text{format}(\text{slot})$$
  Default mapping: Slot `C` in Rack `T` $\rightarrow$ Position `CT`; Slot `A` in Rack `B` $\rightarrow$ Position `AB`.

---

## 4. Invariants, Boundary Conditions, and Error Handling

| Invariant / Constraint | Boundary / Rule | Violation Consequence / Error Handling |
| :--- | :--- | :--- |
| **Duration Positivity** | $D.value > 0$ for all durations | Raises `ValueError` at `Duration.__post_init__` |
| **Wait Duration Unit** | `unit \in {SECONDS, MINUTES}` | Reject `UAMPS`; raise `ValueError` |
| **Unique Slot Occupancy** | At most one physical sample per `(rack, position)` | Importer raises validation `ERROR`; prevents import |
| **DAE State Precondition** | DAE must be in `SETUP` state to begin sequence | Driver aborts with `GenieDriverError`; prevents overwriting active manual run |
| **Loop Repetition Count** | $repeat\_count \ge 1$ integer | Tree model constrains spinbox minimum to 1 |
| **Temperature Bounds** | $T_{\text{min}} \le T \le T_{\text{max}}$ per instrument profile | GUI dialog clamps within range; warning logged |
| **Command Safety** | AST matches whitelist pattern only | Rejection with `SecurityError`; execution blocked |
| **Crash Liveness Check** | Cross-platform check handles `/proc` (Linux) and Windows API | Graceful fallback; no `KeyboardInterrupt` |

---

## 5. Downstream Reduction Metadata Interface (Mantid)

To enable automatic data reduction in Mantid (`SANSReductionGUI`), the sequencer produces the following standardized EPICS sample parameters for every run:

```
+---------------------------------------------------------------------------------+
|                                 DAE Run Journal                                 |
+---------------------------------------------------------------------------------+
|  Parameter  | Type    | Example Value                          | Semantic Meaning |
|-------------+---------+----------------------------------------+------------------|
|  ID         | UUIDv4  | "a1b2c3d4-e5f6-7890-abcd-ef1234567890" | Physical Sample  |
|  MEAS:ID    | UUIDv4  | "f0e1d2c3-b4a5-6789-0123-456789abcdef" | Condition/Cycle  |
|  MEAS:SUBID | UUIDv4  | "98765432-10fe-dcba-9876-543210fedcba" | Background Ref   |
|  Geometry   | String  | "Flat Plate"                           | Sample shape     |
|  Width      | Float   | "6.0"                                  | Width / Dia (mm) |
|  Height     | Float   | "8.0"                                  | Height (mm)      |
|  Thickness  | Float   | "1.0"                                  | Thickness (mm)   |
+---------------------------------------------------------------------------------+
```
