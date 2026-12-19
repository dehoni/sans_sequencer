# sans_sequencer

A Python/Qt application to control ISIS SANS instruments (LARMOR, SANS2D, ZOOM, LOQ) and dynamically orchestrate neutron scattering experiments.

## Key Features

- **Hierarchical Experiment Planning**: Construct multi-sample, multi-temperature, looped run sequences with automated measurement condition tracking (`MEAS:ID`).
- **Temporal Durable Workflow Orchestration**: Powered by `temporalio` for long-running, fault-tolerant execution that survives process failures and network interruptions.
- **Dynamic Sequence Editing**: Modify upcoming steps, pause, resume, and skip steps or loops in real-time during live execution.
- **Hardware Abstraction & ISIS Integration**: Interfaces with ISIS IBEX and `genie_python` via structured Temporal Activities with native heartbeats and cancellation.
- **Durable State Recovery**: Replaces fragile local file checkpoints with server-side workflow queries and seamless run adoption.
- **Automated Data Reduction**: Integrated Mantid reduction workflow hooks.

## Architecture

1. **Presentation Layer**: PySide6 desktop GUI and headless CLI entry points.
2. **Orchestration Layer**: Temporal Workflows (`ExperimentWorkflow`) and client engine (`TemporalExecutionEngine`).
3. **Instrument Activities**: Bounded, retryable hardware tasks (`InstrumentActivities`) driving `GenieDriver` / `MockDriver`.
4. **Reduction Pipeline**: Decoupled Mantid data reduction triggered upon measurement completion.

## Testing

Run the full automated verification suite:
```bash
pytest
```
