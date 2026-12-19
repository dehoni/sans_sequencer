# sans_sequencer

A Python/Qt desktop application and headless experiment orchestration engine for Small-Angle Neutron Scattering (SANS) beamlines at the ISIS Neutron and Muon Source (STFC Rutherford Appleton Laboratory).

The application provides experiment planning, spreadsheet ingestion, automated script generation, fault-tolerant live hardware execution, and modular Bluesky-based experiment orchestration across ISIS instruments:
- **LARMOR** (NDXLARMOR)
- **SANS2D** (NDXSANS2D)
- **ZOOM** (NDXZOOM)
- **LOQ** (placeholder profile)

---

## Key Features

- **Spreadsheet Sample Ingestion**: Parse `.xlsx` and `.csv` sample sheets, automatically expanding samples into paired transmission (`TRANS`) and scattering (`SANS`) runs with unique slot validation and background subtraction references.
- **Dynamic Sequence Execution**: Edit sequence steps, reorder measurements, or mark samples as done while an experiment is running without losing beam time.
- **Fault Tolerance & Active Run Adoption**: Recovers seamlessly after UI crashes or network interruptions; adopts running DAE acquisitions without beam time loss.
- **Security Command Whitelist**: Prevents arbitrary code execution by strictly whitelisting instrument setup commands against known ISIS beamline APIs.
- **Scientific Metadata Preservation**: Generates and preserves EPICS sample journal parameters (`ID`, `MEAS:ID`, `MEAS:SUBID`) required by automated Mantid autoreduction (`SANSReductionGUI`), allocating unique `MEAS:ID`s across thermal and kinetic loop cycles.
- **Bluesky Experiment Orchestration**:
  - **First-Class Measurement Entity**: Stable measurement identity, explicit revisioning, and independent lifecycle state machine (`PENDING`, `PREPARING`, `READY`, `ACQUIRING`, `PAUSED`, `STOPPED`, `ABORTED`, `FAILED`, `COMPLETED`, `SKIPPED`).
  - **Modular Experimental Parameters**: Capability-based device interfaces for sample changers, Julabo temperature baths, furnaces, and superconducting magnets.
  - **Dynamic Two-Level Scheduler**: Separates scientific experiment definitions from physical execution queues with lookahead isolation, enabling live insertions and updates during active counting.
  - **Event Model Document Streaming**: Emits standardized `start`, `descriptor`, `event`, and `stop` documents linking scientific metadata directly with DAE run numbers and NeXus files.
  - **Step & Continuous Scans**: Native support for parameter step scans and continuous event-mode parameter ramping.
  - **Legacy Adapter**: Full bidirectional compatibility with existing `Sequence` and `Block` tree configurations.

---

## Installation & Testing

Requires Python 3.10 or higher.

```bash
# Clone the repository
git clone https://github.com/mantidproject/sans_sequencer.git
cd sans_sequencer

# Run automated verification test suite
python -m pytest
```

---

## Architecture Overview

```
+-------------------------------------------------------------------------+
|                         Presentation Layer (ui/)                        |
|   MainWindow, SequenceEditor, SamplesPanel, SetupPanel, ExecutionPanel  |
+-------------------------------------------------------------------------+
                                    |
                                    v
+-------------------------------------------------------------------------+
|                  Bluesky Orchestration & Execution Layer                |
|   - Experiment Service (bluesky_models.py): Measurement & Experiment    |
|   - Dynamic Queue Scheduler (bluesky_executor.py): Two-level Queue     |
|   - Hardware Abstraction (bluesky_devices.py): Capability protocols     |
+-------------------------------------------------------------------------+
                                    |
                                    v
+-------------------------------------------------------------------------+
|                   Subprocess Worker (worker/runner.py)                  |
|          Live Block Tree Walker, Checkpointing, Driver Execution        |
+-------------------------------------------------------------------------+
                                    |
                                    v
+-------------------------------------------------------------------------+
|                        Hardware Driver Subsystem                        |
|   - GenieDriver: Live ISIS IBEX SECoP & DAE control via genie_python    |
|   - MockDriver / SimulatedDAE: In-memory simulation for dry-runs & CI   |
+-------------------------------------------------------------------------+
```

For detailed architectural and scientific documentation, consult:
- `ARCHITECTURE.md`: Subsystem boundaries, process bridge, and Bluesky orchestration design.
- `SPECIFICATION.md`: Functional requirements and scientific invariants.
- `Bluesky_plan.md`: Strategy for Bluesky-based data acquisition on ISIS SANS beamlines.
