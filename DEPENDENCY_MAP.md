# Dependency Map: sans_sequencer

## 1. Internal Dependency Structure

The project follows a layered dependency graph where higher-level UI and execution components depend on lower-level models and drivers.

### 1.1 Dependency Graph

```
                                  +---------------------+
                                  |     __main__.py     |
                                  +---------------------+
                                             |
                                             v
                                  +---------------------+
                                  |  ui/main_window.py  |
                                  +---------------------+
                                     /       |       \
                                    /        |        \
                                   v         v         v
                      +--------------+ +-----------+ +------------------+
                      | ui/panels... | | executor  | | ui/instrument... |
                      +--------------+ +-----------+ +------------------+
                             \               |                 |
                              \              v                 |
                               \     +---------------+         |
                                \--->| worker/runner |         |
                                     +---------------+         |
                                      /      |       \         |
                                     /       |        \        |
                                    v        v         v       v
                     +----------------+ +----------+ +------------------+
                     |  scriptgen.py  | | recovery | | drivers/factory  |
                     +----------------+ +----------+ +------------------+
                            \                /        /        \
                             \              /        v          v
                              v            v    +----------+ +-----------+
                             +---------------+  |   mock   | |   genie   |
                             |  blocktree.py |  +----------+ +-----------+
                             +---------------+         \        /
                                     |                  v      v
                                     v                +---------------+
                             +---------------+        |  instruments/ |
                             |   models.py   |<-------|   profiles    |
                             +---------------+        +---------------+
```

### 1.2 Module Dependency Matrix

| Module | Internal Dependencies | Purpose / Role |
| :--- | :--- | :--- |
| `models.py` | *(None - leaf domain)* | Core domain entities (`Sample`, `Block`, `Sequence`, `SetupConfig`, enums) |
| `blocktree.py` | `models.py` | Tree iterators (`iter_steps`, `iter_blocks`), MEAS:ID assignment |
| `sequence_io.py` | `models.py`, `blocktree.py`, `instruments.base` | JSON serialization, schema migrations v1..v7 |
| `scriptgen.py` | `models.py`, `blocktree.py`, `instruments.base` | Translates sequence tree to `genie_python` scripts and driver calls |
| `recovery.py` | `models.py`, `blocktree.py` | Checkpoint and autosave file I/O, process liveness, start points |
| `importer.py` | `models.py` | Parses `.xlsx`/`.csv` spreadsheets into `Sample` instances |
| `examples.py` | `models.py`, `blocktree.py`, `instruments.base` | Hard-coded demonstration sequences |
| `executor.py` | `models.py`, `worker.protocol`, `worker.runner` | PySide6 bridge managing the child worker process and IPC queue |
| `worker/protocol.py` | `models.py`, `recovery.py` | IPC message dataclasses for queue serialization |
| `worker/runner.py` | `models.py`, `blocktree.py`, `drivers.factory`, `recovery.py`, `scriptgen.py`, `sequence_io.py`, `worker.protocol` | Independent OS subprocess executing sequence steps |
| `drivers/base.py` | `models.py` | Abstract base class `InstrumentDriver` |
| `drivers/mock.py` | `drivers.base`, `models.py`, `scriptgen.py`, `instruments.base` | Dry-run in-memory hardware simulation |
| `drivers/genie.py` | `drivers.base`, `drivers.genie_common`, `drivers.instrument_scripts`, `models.py`, `recovery.py`, `scriptgen.py`, `instruments.base` | Live IBEX/SECoP hardware driver |
| `drivers/genie_common.py`| `instruments.base` | Read-only EPICS/genie_python helpers (config discovery, PV reading) |
| `drivers/instrument_scripts.py` | *(None)* | Dynamic file importer for ISIS `InstrumentScripts` repository |
| `drivers/factory.py` | `drivers.base`, `drivers.mock` (lazy `drivers.genie`) | Factory method constructing `MockDriver` or `GenieDriver` |
| `instruments/base.py`| `models.py` | Loads YAML instrument profiles (`larmor.yaml`, etc.) |
| `bluesky_models.py` | `models.py`, `blocktree.py` | First-class `Measurement`, `Experiment`, lifecycle states, legacy adapter |
| `bluesky_devices.py` | `bluesky_models.py` | Capability-based device parameter protocols and simulated hardware backends |
| `bluesky_executor.py`| `bluesky_models.py`, `bluesky_devices.py` | Measurement executor, document streamer, and dynamic two-level queue scheduler |
| `bluesky_isis_adapter.py` | `bluesky_models.py`, `bluesky_devices.py`, `drivers.base` | Connects Bluesky measurements to ISIS DAE run counting and hardware parameters |
| `bluesky_recovery.py` | `bluesky_models.py`, `bluesky_isis_adapter.py`, `drivers.base` | Atomic experiment checkpointing and active DAE run adoption after crash |
| `bluesky_flyer.py`   | `bluesky_models.py`, `bluesky_devices.py` | Bluesky Flyer protocol and continuous parameter scan trajectory synchronization |
| `ui/*` | `models.py`, `blocktree.py`, `executor.py`, `recovery.py`, `sequence_io.py`, `scriptgen.py`, `drivers.*`, `instruments.base` | Qt6 GUI widgets, tree models, dialogs, status banner |

---

## 2. External Dependencies

### 2.1 Runtime Dependencies

| Package | Minimum / Active Version | Required / Optional | Usage & Evidence |
| :--- | :--- | :--- | :--- |
| `python` | 3.10+ (Tested on 3.14.6) | **Required** | Uses modern typing (`type1 \| type2`, `from __future__ import annotations`, dataclasses) |
| `PySide6` | 6.x | **Required** (GUI) | Primary UI framework: QtWidgets, QtCore, QtGui (`ui/*`, `executor.py`) |
| `pyyaml` (`yaml`) | 6.x | **Required** | Reads instrument profile definitions (`instruments/base.py:12`) |
| `openpyxl` | 3.x | **Required** (Import) | Excel `.xlsx` ingestion (`importer.py:34`) |
| `pandas` | 1.x / 2.x | Optional / Fallback | Alternative Excel loading backend (`importer.py:35`) |
| `genie_python` | Beamline environment | **Optional** (Live only)| ISIS instrument control library (`drivers/genie_common.py:32`, `drivers/genie.py:65`). Lazy loaded; not needed for dry runs or dev. |
| `InstrumentScripts`| Beamline environment | **Optional** (Live only)| External repository (`C:\Instrument\scripts`). Loaded dynamically by `drivers/instrument_scripts.py`. |

### 2.2 Standard Library Dependencies
- `multiprocessing`: Process isolation (`multiprocessing.get_context("spawn")`)
- `dataclasses`: Domain modeling (`@dataclass(frozen=True)`)
- `typing`: Type hints (`Optional`, `Dict`, `List`, `Tuple`, `Callable`)
- `uuid`: Sample and measurement identifier generation (`uuid.uuid4()`)
- `json`: Checkpoint and sequence serialization
- `pathlib`: Filesystem path manipulation (`Path`)
- `subprocess`, `os`, `sys`, `time`: Execution monitoring, supervisor, PID checks

---

## 3. Tooling and Packaging Deficiencies

### 3.1 Missing Packaging Metadata
- **Evidence**: Repository root contains no `pyproject.toml`, `setup.py`, `setup.cfg`, `requirements.txt`, or `environment.yml`.
- **Impact**:
  - Running `python -c "import sans_sequencer"` fails when executed from root without `PYTHONPATH=..`.
  - No deterministic environment specification for CI or developer setup.
  - No pinned dependency versions.

### 3.2 Missing Test Harness Configuration
- **Evidence**:
  - `pytest` is present in the Python environment but has no configuration file (`pytest.ini`, `pyproject.toml`).
  - `tests/` contains only `AGENTS.md` and zero test modules.
- **Impact**:
  - Complete absence of test automation.
  - Inability to run test suites in CI.

### 3.3 Static Analysis and Linters
- **Evidence**: No linter or formatter configuration files (`.flake8`, `ruff.toml`, `.pylintrc`, `.black`).
- **Status**: `pylint` is installed in the local environment; `ruff` and `mypy` are not currently installed.
