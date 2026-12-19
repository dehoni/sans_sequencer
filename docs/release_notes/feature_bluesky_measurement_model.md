# Release Note: Bluesky Experiment Orchestration

- Experiment Orchestration: Introduced modular Bluesky-based experiment execution, enabling measurements to be treated as first-class entities with independent lifecycles, revisions, and dynamic runtime modification.
- Acquisition Queue: Users can now insert, reorder, and modify pending measurements during active counting without interrupting the running acquisition.
- Device Parameters: Added modular capability interfaces and simulated backends for sample changers, Julabo temperature baths, furnaces, and superconducting magnets.
- Data Provenance: Added Event Model document generation linking measurement metadata directly with ISIS NeXus run numbers and automated Mantid reduction parameters.
