# Release Note: Bluesky Experiment Orchestration

- Experiment Orchestration: Introduced modular Bluesky-based experiment execution, enabling measurements to be treated as first-class entities with independent lifecycles, revisions, and dynamic runtime modification.
- Acquisition Queue: Users can now insert, reorder, and modify pending measurements during active counting without interrupting the running acquisition.
- Device Parameters: Added modular capability interfaces and simulated backends for sample changers, Julabo temperature baths, furnaces, rotation stages, pressure cells, and superconducting magnets.
- ISIS DAQ Integration: Integrated Bluesky measurements directly with ISIS DAE instrument drivers, automating SANS, TRANS, and SANS/TRANS acquisition runs while tracking NeXus data files.
- Fault-Tolerant Run Adoption: Added atomic experiment checkpointing and automatic recovery to adopt counting DAE runs after unexpected process terminations without losing beam time.
- Continuous Parameter Scans: Implemented the Bluesky Flyer protocol for continuous sample environment ramping and time-synchronised neutron event correlation.
- Data Provenance: Added Event Model document generation linking measurement metadata directly with ISIS NeXus run numbers and automated Mantid reduction parameters.
