"""Main window: wires the setup form, sample pool, sequence editor and execution panel together."""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Callable, Optional

from PySide6.QtCore import QSettings, Qt, QTimer
from PySide6.QtGui import QAction, QKeySequence
from PySide6.QtWidgets import (
    QFileDialog,
    QGroupBox,
    QMainWindow,
    QMessageBox,
    QScrollArea,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

from .. import recovery, sequence_io
from ..examples import build_example_sequence
from ..executor import ProcessExecutionEngine
from ..worker.temporal.engine import TemporalExecutionEngine

# We keep ProcessExecutionEngine import so it doesn't break if anything else uses it

from ..blocktree import iter_blocks
from ..drivers import instrument_scripts
from ..drivers.genie_common import InstrumentConfig
from ..blocktree import iter_steps
from ..instruments.base import default_setup_block
from ..recovery import StartPoint
from ..models import InstrumentSetupBlock, LoopBlock, RunType, SampleBlock, SampleEnvironmentBlock, Sequence, WaitBlock, position_name, rack_names
from ..scriptgen import render_script
from ..worker.runner import SETUP_BLOCK_ID
from .execution_panel import ExecutionPanel
from .formatting import estimate_sequence, format_duration, format_number, format_setpoints
from .import_wizard import ImportWizard
from .instrument_dialog import InstrumentDialog
from .instrument_service import InstrumentService
from .status_banner import StatusBanner
from .samples_model import SamplesTableModel
from .recovery_dialogs import (
    AGAIN, CHOOSE, NEXT, RecoveryDialog, StartFromDialog, ask_after_failed_check, describe_loops,
)
from .samples_panel import SamplesPanel
from .script_dialog import ScriptDialog
from .sequence_editor import SequenceEditor
from .sequence_model import SequenceTreeModel
from .setup_panel import SetupPanel

APP_NAME = "SANS Sequencer"
AUTOSAVE_DELAY_MS = 2000
AUTO_RESUME_SECONDS = 30
RUN_CHECK_TIMEOUT_MS = 20000


def _boxed(title: str, widget: QWidget) -> QGroupBox:
    box = QGroupBox(title)
    layout = QVBoxLayout(box)
    layout.setContentsMargins(6, 6, 6, 6)
    layout.addWidget(widget)
    return box


class MainWindow(QMainWindow):
    def __init__(
        self,
        engine: Optional[TemporalExecutionEngine] = None,
        start_engine: bool = True,
        monitor_instrument: bool = True,
        recover: str = "ask",  # "ask" | "auto" (continue after a countdown) | "off"
    ) -> None:
        super().__init__()
        self.sequence = Sequence()
        self.path: Optional[Path] = None
        self._dirty = False
        self._settings = QSettings("ISIS", "sans_sequencer")
        # latest read of each instrument's configuration (key: instrument name)
        self._instrument_configs: dict = {}
        # crash recovery
        self._autosave_timer = QTimer(self)
        self._autosave_timer.setSingleShot(True)
        self._autosave_timer.setInterval(AUTOSAVE_DELAY_MS)
        self._autosave_timer.timeout.connect(self._write_autosave)
        self._pending_check = None  # (instrument, callback) waiting for a fresh instrument status
        self._check_timer = QTimer(self)
        self._check_timer.setSingleShot(True)
        self._check_timer.timeout.connect(self._run_check_timed_out)
        self._recover_mode = recover

        # read-only genie_python connection for the status banner / config checks
        self.instrument_service = InstrumentService(self)
        self.status_banner = StatusBanner()

        self.tree_model = SequenceTreeModel(self.sequence, self)
        self.samples_model = SamplesTableModel(self.sequence, self)
        self.samples_model.set_usage_provider(self.tree_model.usage_counts)

        self.setup_panel = SetupPanel()
        self.samples_panel = SamplesPanel(self.samples_model, racks=self._racks)
        self.editor = SequenceEditor(
            self.tree_model, temperature_range=self._temperature_range, racks=self._racks,
            setup_dialog_options=self._setup_dialog_options,
            new_setup_block=lambda: self._default_setup_block(self.sequence.setup.instrument_name),
        )

        self.engine = engine or TemporalExecutionEngine()
        self.execution_panel = ExecutionPanel(
            self.engine,
            sequence_provider=lambda: self.sequence,
            describe_block=self._describe_block,
            validate=self.validate_for_run,
            document_path=lambda: str(self.path) if self.path else None,
            scripts_path=self._scripts_path,
        )

        setup_scroll = QScrollArea()
        setup_scroll.setWidgetResizable(True)
        setup_scroll.setWidget(self.setup_panel)
        left = QSplitter(Qt.Vertical)
        left.addWidget(_boxed("1. Instrument setup", setup_scroll))
        left.addWidget(_boxed("2. Sample pool", self.samples_panel))
        left.setSizes([380, 480])

        right = QSplitter(Qt.Vertical)
        right.addWidget(_boxed("3. Run sequence", self.editor))
        right.addWidget(_boxed("4. Execution", self.execution_panel))
        right.setSizes([500, 360])

        main = QSplitter(Qt.Horizontal)
        main.addWidget(left)
        main.addWidget(right)
        main.setSizes([560, 840])
        central = QWidget()
        central_layout = QVBoxLayout(central)
        central_layout.setContentsMargins(6, 6, 6, 0)
        central_layout.setSpacing(6)
        central_layout.addWidget(self.status_banner)
        central_layout.addWidget(main, 1)
        self.setCentralWidget(central)

        self._build_menus()
        self._connect()
        self.set_sequence(self._new_document(), path=None, clear_autosave=False)  # keep it for check_for_recovery
        self.resize(1400, 860)

        if start_engine and engine is None:
            self.engine.start()
        if monitor_instrument:
            self.instrument_service.start()
            self._on_instrument_changed(self.sequence.setup.instrument_name)
        if recover != "off":
            QTimer.singleShot(0, self.check_for_recovery)

    # ------------------------------------------------------------------ menus

    def _build_menus(self) -> None:
        def act(menu, text, slot, shortcut=None) -> QAction:
            action = QAction(text, self)
            action.triggered.connect(slot)
            if shortcut is not None:
                action.setShortcut(QKeySequence(shortcut))
            menu.addAction(action)
            return action

        file_menu = self.menuBar().addMenu("&File")
        self.new_action = act(file_menu, "&New sequence", self.new_sequence, QKeySequence.New)
        self.open_action = act(file_menu, "&Open\u2026", self.open_sequence, QKeySequence.Open)
        self.save_action = act(file_menu, "&Save", self.save_sequence, QKeySequence.Save)
        self.save_as_action = act(file_menu, "Save &as\u2026", self.save_sequence_as, QKeySequence.SaveAs)
        file_menu.addSeparator()
        self.import_action = act(file_menu, "&Import samples\u2026", self.import_samples, "Ctrl+I")
        self.script_action = act(file_menu, "&Generate genie_python script\u2026", self.generate_script, "Ctrl+G")
        file_menu.addSeparator()
        self.example_action = act(file_menu, "Load &example sequence", self.load_example)
        file_menu.addSeparator()
        self.recover_action = act(file_menu, "&Recover interrupted run\u2026", self.recover_from_checkpoint)
        file_menu.addSeparator()
        act(file_menu, "E&xit", self.close, QKeySequence.Quit)

        run_menu = self.menuBar().addMenu("&Run")
        self.dry_run_action = act(run_menu, "&Dry run", lambda: self.execution_panel.start_run("mock"), "F5")
        act(run_menu, "&Live run\u2026", lambda: self.execution_panel.start_run("genie"), "Shift+F5")
        run_menu.addAction(self.editor.start_from_action)
        run_menu.addSeparator()
        act(run_menu, "Instrument &scripts folder\u2026", self.choose_scripts_folder)
        self.auto_recover_action = act(run_menu, "Continue &automatically after a crash", self._toggle_auto_recover)
        self.auto_recover_action.setCheckable(True)
        self.auto_recover_action.setChecked(self._settings.value("auto_recover", False, type=bool))
        self.auto_recover_action.setToolTip(
            f"After a crash, continue the interrupted run without asking (after a {AUTO_RESUME_SECONDS} s countdown), "
            "provided the DAE run that was counting is still running."
        )

        view_menu = self.menuBar().addMenu("&View")
        self.banner_action = act(view_menu, "Instrument &status banner", self._toggle_banner)
        self.banner_action.setCheckable(True)
        self.banner_action.setChecked(self._settings.value("show_banner", True, type=bool))
        self.status_banner.setVisible(self.banner_action.isChecked())

        self.ids_action = act(view_menu, "Sample && measurement &IDs", self._toggle_ids)
        self.ids_action.setCheckable(True)
        self.ids_action.setToolTip("Show or hide the Sample ID (ID) and Measurement ID (MEAS:ID) columns")
        self.ids_action.setChecked(self._settings.value("show_ids", False, type=bool))
        self._apply_ids_visible(self.ids_action.isChecked())
        self.editor.toolbar.addSeparator()
        self.editor.toolbar.addAction(self.ids_action)

        help_menu = self.menuBar().addMenu("&Help")
        act(help_menu, "&About", self._about)

        self._replacing_actions = [
            self.new_action, self.open_action, self.import_action, self.example_action, self.recover_action,
        ]

    def _connect(self) -> None:
        self.tree_model.changed.connect(self._on_sequence_edited)
        self.tree_model.changed.connect(self.samples_model.refresh_usage)
        self.samples_model.changed.connect(self._on_sequence_edited)
        self.samples_model.dataChanged.connect(lambda *_: self.tree_model.refresh())
        self.tree_model.done_changed.connect(self._on_done_changed)
        self.setup_panel.instrument_changed.connect(lambda *_: self.tree_model.refresh())
        self.setup_panel.instrument_changed.connect(self._on_instrument_changed)
        self.setup_panel.instrument_changed.connect(self._adapt_setup_blocks)
        self.setup_panel.check_requested.connect(self.check_instrument)
        self.instrument_service.status_changed.connect(
            lambda status: self.status_banner.show_status(status, self.sequence.setup.instrument_name)
        )
        self.instrument_service.status_changed.connect(self._on_status_for_check)
        self.instrument_service.config_discovered.connect(self._on_config_discovered)
        self.setup_panel.changed.connect(self._on_sequence_edited)
        self.samples_panel.import_requested.connect(self.import_samples)
        self.samples_panel.add_to_sequence_requested.connect(self.tree_model.append_samples)
        self.samples_panel.remove_requested.connect(self.remove_samples)
        self.editor.message.connect(lambda text: self.statusBar().showMessage(text, 4000))
        self.editor.start_from_requested.connect(self.start_from)
        self.editor.setup_accepted.connect(self._remember_setup)
        self.execution_panel.worker_crashed.connect(self._on_worker_crashed)
        self.execution_panel.run_started.connect(self._on_run_started)
        self.execution_panel.run_stopped.connect(self._on_run_stopped)
        self.execution_panel.block_started.connect(self._on_block_started)
        self.execution_panel.block_finished.connect(self.tree_model.set_block_status)
        self.execution_panel.paused_changed.connect(self._on_paused_changed)
        if hasattr(self.engine, "reconnected"):
            self.engine.reconnected.connect(self._on_temporal_reconnected)

    # --------------------------------------------------------------- document

    def set_sequence(self, sequence: Sequence, path: Optional[Path], clear_autosave: bool = True) -> None:
        self.sequence = sequence
        self.path = path
        self.tree_model.set_sequence(sequence)
        self.samples_model.set_sequence(sequence)
        self.setup_panel.set_config(sequence.setup)
        self.editor.view.expandAll()
        self._set_dirty(False)
        if clear_autosave:
            self._clear_autosave()
        if self.instrument_service.isRunning():
            self._on_instrument_changed(sequence.setup.instrument_name)

    def _on_sequence_edited(self, *_args) -> None:
        self._set_dirty(True)
        self._autosave_timer.start()

    # -------------------------------------------------------------- autosave

    def _write_autosave(self) -> None:
        """Keep a copy of the sequence being edited, for recovery after a crash."""
        if not self._dirty and not self.execution_panel.is_running:
            return
        try:
            recovery.write_document_autosave({
                "saved_at": time.time(),
                "document_path": str(self.path) if self.path else None,
                "dirty": self._dirty,
                "run_id": self.execution_panel.current_run_id if self.execution_panel.is_running else None,
                "sequence": sequence_io.sequence_to_dict(self.sequence),
            })
        except Exception as exc:  # never get in the way of editing
            self.statusBar().showMessage(f"Autosave failed: {exc}", 6000)

    def _clear_autosave(self) -> None:
        self._autosave_timer.stop()
        try:
            recovery.clear_document_autosave()
        except OSError:
            pass

    def _set_dirty(self, dirty: bool) -> None:
        self._dirty = dirty
        name = self.path.name if self.path else "untitled"
        self.setWindowTitle(f"{name}{'*' if dirty else ''} \u2014 {APP_NAME}")
        self.setWindowModified(dirty)

    @property
    def is_dirty(self) -> bool:
        return self._dirty

    def _confirm_discard(self) -> bool:
        if not self._dirty:
            return True
        answer = QMessageBox.question(
            self,
            APP_NAME,
            "The current sequence has unsaved changes. Save them first?",
            QMessageBox.Save | QMessageBox.Discard | QMessageBox.Cancel,
            QMessageBox.Save,
        )
        if answer == QMessageBox.Save:
            return self.save_sequence()
        return answer == QMessageBox.Discard

    def _new_document(self) -> Sequence:
        """An empty sequence: just the Instrument setup step, for the current (or last
        used) instrument, with the setup remembered for it."""
        instrument = self.sequence.setup.instrument_name or str(self._settings.value("last_instrument", "") or "")
        if instrument and not self._profile_exists(instrument):
            instrument = ""
        sequence = Sequence()
        if instrument:
            from ..instruments.base import default_setup
            sequence.setup = default_setup(instrument)
        sequence.blocks = [self._default_setup_block(instrument)]
        return sequence

    @staticmethod
    def _profile_exists(name: str) -> bool:
        from ..instruments.base import load_profile
        return load_profile(name) is not None

    # ------------------------------------------- remembered instrument setup

    def _setup_key(self, instrument: str) -> str:
        return f"setup_defaults/{instrument.upper()}"

    def _remembered_setup(self, instrument: str) -> dict:
        if not instrument:
            return {}
        try:
            data = json.loads(str(self._settings.value(self._setup_key(instrument), "") or "{}"))
        except ValueError:
            return {}
        known = InstrumentSetupBlock().settings()
        return {k: v for k, v in data.items() if k in known} if isinstance(data, dict) else {}

    def _default_setup_block(self, instrument: str) -> InstrumentSetupBlock:
        """The instrument's profile defaults, overridden by the setup last accepted for it."""
        block = default_setup_block(instrument)
        for key, value in self._remembered_setup(instrument).items():
            setattr(block, key, list(value) if key == "commands" else value)
        return block

    def _remember_setup(self, values: dict) -> None:
        """An Instrument setup step was accepted: make it this instrument's default
        (new sequences and new setup steps start from it, also after a restart)."""
        instrument = self.sequence.setup.instrument_name
        if not instrument:
            return
        self._settings.setValue(self._setup_key(instrument), json.dumps(dict(values)))
        self._settings.setValue("last_instrument", instrument)
        self._settings.sync()

    def new_sequence(self) -> None:
        if self._confirm_discard():
            self.set_sequence(self._new_document(), None)

    def load_example(self) -> None:
        if self._confirm_discard():
            self.set_sequence(build_example_sequence(), None)
            self._on_sequence_edited()

    def _last_dir(self) -> str:
        return str(self._settings.value("last_dir", str(Path.cwd())))

    def open_sequence(self, path: Optional[str] = None) -> bool:
        if not self._confirm_discard():
            return False
        if not path:
            path, _ = QFileDialog.getOpenFileName(self, "Open sequence", self._last_dir(), sequence_io.FILE_FILTER)
            if not path:
                return False
        try:
            sequence = sequence_io.load_sequence(path)
        except Exception as exc:
            QMessageBox.critical(self, "Could not open sequence", f"{path}\n\n{exc}")
            return False
        self._settings.setValue("last_dir", str(Path(path).parent))
        self.set_sequence(sequence, Path(path))
        self.statusBar().showMessage(f"Opened {path}", 4000)
        return True

    def save_sequence(self) -> bool:
        if self.path is None:
            return self.save_sequence_as()
        return self._write(self.path)

    def save_sequence_as(self) -> bool:
        suggested = str(Path(self._last_dir()) / (self.path.name if self.path else "sequence.sansseq.json"))
        path, _ = QFileDialog.getSaveFileName(self, "Save sequence", suggested, sequence_io.FILE_FILTER)
        if not path:
            return False
        return self._write(Path(path))

    def _write(self, path: Path) -> bool:
        try:
            sequence_io.save_sequence(self.sequence, path)
        except OSError as exc:
            QMessageBox.critical(self, "Save failed", str(exc))
            return False
        self.path = path
        self._settings.setValue("last_dir", str(path.parent))
        self._set_dirty(False)
        if not self.execution_panel.is_running:
            self._clear_autosave()
        self.statusBar().showMessage(f"Saved {path}", 4000)
        return True

    # ---------------------------------------------------------------- samples

    def import_samples(self) -> None:
        profile = self.setup_panel.profile
        wizard = ImportWizard(
            self,
            has_existing_samples=bool(self.sequence.samples),
            racks=tuple(self._racks()),
            beamstop_transmission_monitor=profile.beamstop_transmission_monitor if profile else None,
            instrument_name=profile.name if profile else "",
        )
        if wizard.exec() != ImportWizard.Accepted or not wizard.samples:
            return
        if wizard.replace_existing:
            self.sequence.samples.clear()
            self.sequence.blocks[:] = [self._default_setup_block(self.sequence.setup.instrument_name)]
            self.tree_model.set_sequence(self.sequence)
            self.samples_model.set_sequence(self.sequence)
        self.samples_model.add_samples(wizard.samples)
        self.samples_model.refresh_usage()
        saved_note = f" (Sample IDs saved to {Path(wizard.saved_uuids_path).name})" if wizard.saved_uuids_path else ""
        self.statusBar().showMessage(
            f"Imported {len(wizard.samples)} runs from {Path(wizard.path).name}{saved_note}", 6000
        )

    def remove_samples(self, sample_ids: list) -> None:
        if not sample_ids:
            return
        usage = self.tree_model.usage_counts()
        used = sum(usage.get(s, 0) for s in sample_ids)
        if used:
            answer = QMessageBox.question(
                self,
                "Remove samples",
                f"The selected samples are used {used} time{'s' if used != 1 else ''} in the sequence. "
                "Remove them from the sequence too?",
                QMessageBox.Yes | QMessageBox.Cancel,
                QMessageBox.Cancel,
            )
            if answer != QMessageBox.Yes:
                return
            for sample_id in sample_ids:
                self.tree_model.remove_sample_references(sample_id)
        self.samples_model.remove_samples(sample_ids)

    # -------------------------------------------------------- script / running

    def validate_for_run(self, mode: str = "mock") -> Optional[str]:
        if not self.sequence.setup.instrument_name:
            return "Select an instrument in the setup panel first."
        runs, _seconds, _uamps = estimate_sequence(self.sequence)
        if runs == 0:
            if any(isinstance(b, SampleBlock) for b in iter_blocks(self.sequence.blocks)):
                return "Every sample step in the sequence is marked done, so there is nothing left to run."
            return "The sequence has no runs. Add samples to it first."
        missing = [
            b for b in self.tree_model.iter_blocks()
            if isinstance(b, SampleBlock) and b.sample_id not in self.sequence.samples
        ]
        if missing:
            return f"{len(missing)} step(s) refer to samples that are no longer in the pool."
        racks = self._racks()
        unknown = sorted(
            {s.rack for s in self.sequence.samples.values() if s.rack not in racks}
            | {
                r for b in iter_blocks(self.sequence.blocks) if isinstance(b, SampleEnvironmentBlock)
                for r in b.setpoints if r not in racks
            }
        )
        if unknown:
            return (
                f"Rack(s) {', '.join(unknown)} are used by samples or temperature steps but are not configured "
                f"for {self.sequence.setup.instrument_name} (racks: {', '.join(racks)}). "
                "Fix the samples' Rack column or the temperature steps."
            )
        profile = self.setup_panel.profile
        if profile is not None and not profile.beamstop_transmission_monitor:
            combined = sorted({
                self.sequence.samples[b.sample_id].name for b in iter_blocks(self.sequence.blocks)
                if isinstance(b, SampleBlock) and not b.done and b.sample_id in self.sequence.samples
                and self.sequence.samples[b.sample_id].run_type == RunType.SANS_TRANS
            })
            if combined:
                return (
                    f"{profile.name} has no transmission monitor on the beamstop, so SANS/TRANS runs are not "
                    f"possible: {', '.join(combined[:6])}{' \u2026' if len(combined) > 6 else ''}. "
                    "Give these samples a TRANS run (or change their type to SANS) in the sample pool."
                )
        temperature_range = self._temperature_range()
        if temperature_range:
            lo, hi = temperature_range
            bad = [
                t for b in iter_blocks(self.sequence.blocks) if isinstance(b, SampleEnvironmentBlock)
                for t in b.setpoints.values() if not lo <= t <= hi
            ]
            if bad:
                return (
                    f"Temperature setpoint(s) {', '.join(format_number(t) for t in bad)} \u00b0C are outside the "
                    f"{self.sequence.setup.instrument_name} range {lo:g} to {hi:g} \u00b0C."
                )
        problem = self._validate_setup_steps(mode)
        if problem:
            return problem
        if mode == "genie":
            return self._validate_against_instrument()
        return None

    def _validate_setup_steps(self, mode: str) -> Optional[str]:
        """An Instrument setup step must come before the first run; live runs need the
        instrument scripts and DAE modes they define."""
        for step in iter_steps(self.sequence.blocks):
            if isinstance(step.block, InstrumentSetupBlock):
                break
            if isinstance(step.block, SampleBlock) and not step.block.done:
                return ("The first run comes before any Instrument setup step. Add one at the start "
                        "(Instrument setup\u2026 in the sequence toolbar): it sets the DAE modes and sample "
                        "geometry that do_sans / do_trans use.")
        if mode != "genie":
            return None
        profile = self.setup_panel.profile
        module = profile.scripts_module if profile else ""
        problem = instrument_scripts.check(self._scripts_path(), module)
        if problem:
            return f"Live runs use the ISIS instrument scripts, but {problem}."
        modes = set(instrument_scripts.dae_modes(self._scripts_path(), module))
        if modes:
            bad = sorted({
                m for b in iter_blocks(self.sequence.blocks) if isinstance(b, InstrumentSetupBlock)
                for m in (b.sans_dae, b.trans_dae, b.sans_trans_dae) if m and m not in modes
            })
            if bad:
                return (f"DAE mode(s) {', '.join(bad)} are not defined in {module} "
                        f"(available: {', '.join(sorted(modes))}). Edit the Instrument setup step.")
        return None

    def _validate_against_instrument(self) -> Optional[str]:
        """Live runs: check blocks and positions against the last configuration read."""
        setup = self.sequence.setup
        config: Optional[InstrumentConfig] = self._instrument_configs.get(setup.instrument_name.upper())
        if config is None:
            self.instrument_service.request_discovery()
            return (
                f"The current {setup.instrument_name} configuration has not been read yet. "
                "Use \u201cCheck instrument\u2026\u201d in the setup panel (or wait a few seconds) and try again."
            )
        problems = []
        used_racks = {
            self.sequence.samples[b.sample_id].rack for b in iter_blocks(self.sequence.blocks)
            if isinstance(b, SampleBlock) and b.sample_id in self.sequence.samples
        } | {r for b in iter_blocks(self.sequence.blocks) if isinstance(b, SampleEnvironmentBlock) for r in b.setpoints}
        for rack in sorted(used_racks):
            block = setup.rack_temperature_blocks.get(rack)
            needs_temperature = any(
                isinstance(b, SampleEnvironmentBlock) and rack in b.setpoints for b in iter_blocks(self.sequence.blocks)
            )
            if needs_temperature and (not block or config.find_block(str(block)) is None):
                problems.append(f"rack {rack} temperature block {block!r} is not in configuration {config.config_name!r}")
        changer = setup.rack_init_options.get("sample_changer_block") or config.sample_changer_block
        if not changer or config.find_block(str(changer)) is None:
            problems.append(f"sample changer block {changer!r} is not in configuration {config.config_name!r}")
        if config.positions:
            bad = sorted({
                f"{position_name(setup, s.rack, s.rack_position)} ({s.name})"
                for b in iter_blocks(self.sequence.blocks) if isinstance(b, SampleBlock) and not b.done
                for s in [self.sequence.samples.get(b.sample_id)] if s is not None
                and position_name(setup, s.rack, s.rack_position) not in config.positions
            })
            if bad:
                problems.append("unknown sample-changer position(s): " + ", ".join(bad[:8]) + (" \u2026" if len(bad) > 8 else ""))
        if problems:
            return "Live run not possible:\n\u2022 " + "\n\u2022 ".join(problems) + \
                "\n\nUse \u201cCheck instrument\u2026\u201d to link the racks to the current configuration."
        return None

    # ------------------------------------------------------------ instrument

    def _on_instrument_changed(self, name: str) -> None:
        self.instrument_service.set_instrument(name)
        if name and name.upper() not in self._instrument_configs:
            self.instrument_service.request_discovery()  # read-only; caches blocks/positions for checks
        self.execution_panel.refresh_live_availability()

    def _on_config_discovered(self, config: InstrumentConfig) -> None:
        self._instrument_configs[config.instrument.upper()] = config

    def check_instrument(self) -> None:
        if not self.instrument_service.isRunning():
            self.instrument_service.start()
            self.instrument_service.set_instrument(self.sequence.setup.instrument_name)
        dialog = InstrumentDialog(self.instrument_service, self.sequence.setup, self)
        dialog.exec()
        if dialog.applied:
            self.setup_panel.refresh()
            self.tree_model.refresh()
            self._set_dirty(True)
            self.statusBar().showMessage("Rack links updated from the instrument configuration", 6000)

    def _scripts_path(self) -> Optional[str]:
        return instrument_scripts.find_scripts_path(str(self._settings.value("scripts_path", "") or "") or None)

    def choose_scripts_folder(self) -> None:
        start = self._scripts_path() or str(Path.home())
        path = QFileDialog.getExistingDirectory(self, "ISIS InstrumentScripts folder", start)
        if not path:
            return
        if not instrument_scripts.is_scripts_folder(path):
            QMessageBox.warning(self, "Not an InstrumentScripts folder",
                                f"{path} does not contain technique/sans/instrument.py.")
            return
        self._settings.setValue("scripts_path", path)
        self.execution_panel.refresh_live_availability()
        self.statusBar().showMessage(f"Instrument scripts: {path}", 6000)

    def _setup_dialog_options(self) -> dict:
        profile = self.setup_panel.profile
        if profile is None:
            return {}
        return {
            "instrument": profile.name,
            "dae_modes": instrument_scripts.dae_modes(self._scripts_path(), profile.scripts_module),
            "apertures": profile.apertures,
            "beamstop_transmission_monitor": profile.beamstop_transmission_monitor,
        }

    def _adapt_setup_blocks(self, name: str) -> None:
        """The user switched instrument: a sequence without runs yet takes the setup
        remembered for that instrument; otherwise drop settings it does not have."""
        if name:
            self._settings.setValue("last_instrument", name)
        if not any(isinstance(b, SampleBlock) for b in iter_blocks(self.sequence.blocks)):
            remembered = self._default_setup_block(name)
            for i, block in enumerate(self.sequence.blocks):
                if isinstance(block, InstrumentSetupBlock):
                    remembered.id = block.id
                    self.sequence.blocks[i] = remembered
                    break
            self.tree_model.set_sequence(self.sequence)
            self.editor.view.expandAll()
            return
        profile = self.setup_panel.profile
        defaults = default_setup_block(name)
        for block in iter_blocks(self.sequence.blocks):
            if not isinstance(block, InstrumentSetupBlock):
                continue
            if block.aperture and profile is not None and block.aperture not in profile.apertures:
                block.aperture = ""
            if profile is not None and not profile.beamstop_transmission_monitor:
                block.sans_trans_dae = ""
            elif not block.sans_trans_dae:
                block.sans_trans_dae = defaults.sans_trans_dae
        self.tree_model.refresh()

    def _toggle_banner(self, checked: bool) -> None:
        self.status_banner.setVisible(checked)
        self._settings.setValue("show_banner", checked)

    def _toggle_ids(self, checked: bool) -> None:
        self._apply_ids_visible(checked)
        self._settings.setValue("show_ids", checked)

    def _apply_ids_visible(self, visible: bool) -> None:
        self.samples_panel.set_ids_visible(visible)
        self.editor.set_ids_visible(visible)

    def _temperature_range(self):
        profile = self.setup_panel.profile
        return profile.temperature_range if profile else None

    def _racks(self):
        return rack_names(self.sequence.setup)

    def generate_script(self) -> None:
        problem = self.validate_for_run()
        if problem:
            QMessageBox.warning(self, "Cannot generate script", problem)
            return
        stem = self.path.name.split(".")[0] if self.path else "sans_sequence"
        ScriptDialog(render_script(self.sequence, stem), f"{stem}.py", self).exec()

    def _describe_block(self, block_id: str) -> Optional[str]:
        block = self.tree_model.find_block(block_id)
        if isinstance(block, SampleBlock):
            sample = self.sequence.samples.get(block.sample_id)
            return f"{sample.name} (rack {sample.rack}/{sample.rack_position})" if sample else None
        if isinstance(block, SampleEnvironmentBlock):
            eq = f", equilibrating {format_duration(block.equilibration)}" if block.equilibration else ""
            return f"temperature \u2192 {format_setpoints(block.setpoints)}{eq}"
        if isinstance(block, WaitBlock):
            return f"waiting {format_duration(block.duration)}"
        if isinstance(block, InstrumentSetupBlock):
            return f"instrument setup ({SequenceTreeModel.describe_setup(block)})"
        return None

    def _set_editing_locked(self, locked: bool, paused_run: bool = False) -> None:
        """locked: a run is active and not paused. paused_run: a run is paused,
        so the sequence and sample pool may be edited, but nothing that would
        replace the document, the instrument setup, or start another run."""
        self.editor.set_locked(locked)
        self.editor.set_paused_editing(paused_run)
        self.samples_panel.set_locked(locked, import_locked=locked or paused_run)
        self.setup_panel.set_locked(locked or paused_run)
        for action in self._replacing_actions:
            action.setEnabled(not (locked or paused_run))
        self.dry_run_action.setEnabled(not (locked or paused_run))
        self.editor.set_start_from_allowed(not locked)

    def _on_run_started(self, mode: str, continuing: bool = False) -> None:
        if not continuing:
            self.tree_model.clear_run_state()
        self.tree_model.set_run_active(True)
        self._set_editing_locked(True)
        self._autosave_timer.start()

    def _on_paused_changed(self, paused: bool) -> None:
        if not self.execution_panel.is_running:
            return
        self._set_editing_locked(not paused, paused_run=paused)
        if paused:
            self.statusBar().showMessage("Run paused: edit the sequence, then press Resume to continue", 8000)

    def _on_done_changed(self, block_id: str) -> None:
        self.editor._on_model_changed()  # estimate summary
        block = self.tree_model.find_block(block_id)
        sample = self.sequence.samples.get(block.sample_id) if isinstance(block, SampleBlock) else None
        if sample is not None:
            state = (
                "step marked done \u2014 its remaining repeats will be skipped"
                if block.done else "step no longer marked done"
            )
            self.statusBar().showMessage(f"{sample.name}: {state}", 6000)
        # takes effect immediately, even mid-run (a run already counting is not interrupted)
        self.execution_panel.push_sequence_update()

    def _on_run_stopped(self, status: str) -> None:
        self.tree_model.set_current_block(None)
        self.tree_model.set_run_active(False)
        if status == "completed":
            self.tree_model.clear_loop_position()
        self._set_editing_locked(False)
        if not self._dirty:
            self._clear_autosave()
        self.statusBar().showMessage(f"Run finished: {status}", 6000)

    def _on_block_started(self, block_id: str, loop_info: tuple) -> None:
        self.editor.set_current_block(None if block_id == SETUP_BLOCK_ID else block_id, loop_info)

    # ------------------------------------------------- start part-way / recovery

    def _when_worker_ready(self, callback: Callable[[], None]) -> None:
        if self.execution_panel.worker_ready:
            callback()
            return

        def once() -> None:
            self.engine.worker_ready.disconnect(once)
            QTimer.singleShot(0, callback)  # after the panel has handled worker_ready

        self.engine.worker_ready.connect(once)

    def _describe_start(self, start: StartPoint) -> str:
        block = self.tree_model.find_block(start.block_id)
        what = (f"loop \u201cRepeat \u00d7 {block.repeat_count}\u201d" if isinstance(block, LoopBlock)
                else self._describe_block(start.block_id) or "step")
        loops = describe_loops(self.sequence, start.loop_iterations, start.block_id)
        return what + (f" ({loops})" if loops else "")

    def start_from(self, block_id: str, initial_statuses: Optional[dict] = None,
                   iterations: Optional[dict] = None) -> None:
        """Run from a chosen step / loop iteration; while paused, continue from there."""
        panel = self.execution_panel
        if panel.is_running and not panel.is_paused:
            self.statusBar().showMessage("Pause the run first to continue from another step", 6000)
            return
        paused = panel.is_running and panel.is_paused
        dialog = StartFromDialog(
            self, self.sequence, block_id, self._describe_block,
            current_iterations=iterations if iterations is not None else self.tree_model.current_loop_iterations(),
            paused_run=paused,
            live_available=panel.live_status(),
        )
        if panel.mode == "genie":
            dialog.mode_live.setChecked(dialog.mode_live.isEnabled())
        if dialog.exec() != StartFromDialog.Accepted:
            return
        start = dialog.start_point()
        if paused:
            panel.jump_to(start, dialog.apply_setpoints())
            self.statusBar().showMessage(f"Press Resume to continue from {self._describe_start(start)}", 8000)
            return
        statuses = self.tree_model.statuses() if initial_statuses is None else initial_statuses
        panel.start_run(dialog.mode(), start=start, apply_setpoints=dialog.apply_setpoints(),
                        initial_statuses=statuses)

    def check_for_recovery(self) -> None:
        """At start-up: offer to continue a run interrupted by a crash, or restore unsaved edits."""
        if isinstance(self.engine, TemporalExecutionEngine):
            self.engine.check_for_active_workflow()

        checkpoint = recovery.read_checkpoint()
        if checkpoint is not None:
            old_worker = checkpoint.get("worker_pid")
            deadline = time.monotonic() + 6.0
            while recovery.worker_running(old_worker) and time.monotonic() < deadline:
                time.sleep(0.2)  # an orphaned worker stops within about a second
            if recovery.worker_running(old_worker) and old_worker not in self._own_worker_pids():
                QMessageBox.warning(
                    self, "Previous run still active",
                    f"The worker process of the previous session (pid {old_worker}) is still running and may "
                    "still be driving the instrument, so the interrupted run is not continued automatically.\n\n"
                    "Use File \u2192 Recover interrupted run\u2026 once it has stopped.",
                )
                return
            self.recover_from_checkpoint(auto=self._recover_mode == "auto" or self._auto_recover_enabled())
            return
        autosave = recovery.read_document_autosave()
        if autosave and autosave.get("dirty"):
            when = time.strftime("%d %b %H:%M", time.localtime(autosave.get("saved_at") or 0))
            name = autosave.get("document_path") or "an unsaved sequence"
            answer = QMessageBox.question(
                self, "Restore unsaved changes",
                f"The sequencer did not shut down cleanly. Restore the unsaved changes to {name} (autosaved {when})?",
                QMessageBox.Yes | QMessageBox.Discard, QMessageBox.Yes,
            )
            if answer == QMessageBox.Yes:
                try:
                    sequence = sequence_io.sequence_from_dict(autosave["sequence"])
                except Exception as exc:
                    QMessageBox.critical(self, "Could not restore", str(exc))
                    return
                path = autosave.get("document_path")
                self.set_sequence(sequence, Path(path) if path else None)
                self._on_sequence_edited()
            else:
                self._clear_autosave()

    def _on_temporal_reconnected(self, event: dict) -> None:
        """Handle recovery when an active or recoverable Temporal workflow is discovered."""
        status = event.get("status")
        if not status:
            return
        workflow_id = event.get("workflow_id", "experiment-workflow")
        session = recovery.TemporalRecoverySession.from_query_status(workflow_id, status)
        if session.sequence:
            checkpoint = session.to_checkpoint_dict()
            self.recover_from_checkpoint(
                auto=self._recover_mode == "auto" or self._auto_recover_enabled(),
                checkpoint=checkpoint,
            )

    def _own_worker_pids(self) -> set:
        process = getattr(self.engine, "_process", None)
        return {process.pid} if process is not None and process.pid else set()

    def _auto_recover_enabled(self) -> bool:
        return self.auto_recover_action.isChecked()

    def _toggle_auto_recover(self, checked: bool) -> None:
        self._settings.setValue("auto_recover", checked)

    def _checkpoint_sequence(self, checkpoint: dict) -> Sequence:
        """The sequence of an interrupted run -- with any edits made while it was
        paused (autosaved by the GUI but not yet sent to the worker)."""
        sequence = sequence_io.sequence_from_dict(checkpoint["sequence"])
        autosave = recovery.read_document_autosave()
        if (
            autosave and autosave.get("run_id") and autosave.get("run_id") == checkpoint.get("run_id")
            and (autosave.get("saved_at") or 0) > (checkpoint.get("updated_at") or 0)
        ):
            try:
                sequence = sequence_io.sequence_from_dict(autosave["sequence"])
            except Exception:
                pass
        return sequence

    def recover_from_checkpoint(self, auto: bool = False, checkpoint: Optional[dict] = None) -> None:
        if self.execution_panel.is_running:
            return
        if checkpoint is None:
            checkpoint = recovery.read_checkpoint()
        if checkpoint is None:
            QMessageBox.information(self, APP_NAME, "There is no interrupted run to recover.")
            return
        try:
            sequence = self._checkpoint_sequence(checkpoint)
        except Exception as exc:
            QMessageBox.critical(self, "Could not read the interrupted run", str(exc))
            return
        doc = checkpoint.get("document_path")
        self.set_sequence(sequence, Path(doc) if doc else None)
        self._on_sequence_edited()  # the recovered state may differ from the file on disk
        start, why = recovery.resume_point(checkpoint, sequence.blocks)
        position = checkpoint.get("position") or {}
        self.tree_model.restore_run_state(
            checkpoint.get("statuses") or {},
            dict(position.get("loop_iterations") or {}),
            None if position.get("finished") else position.get("block_id"),
        )
        if start is not None:
            self.editor._select_blocks([start.block_id])
        self.execution_panel.append_log(
            f"Recovered the interrupted run ({checkpoint.get('state')}); {why}", "warning"
        )
        dialog = RecoveryDialog(
            self, checkpoint, sequence, start, why, self._describe_block,
            auto_seconds=AUTO_RESUME_SECONDS if auto else None,
        )
        dialog.exec()
        if dialog.choice == RecoveryDialog.DISCARD:
            recovery.clear_checkpoint()
            self.tree_model.clear_run_state()
            self.statusBar().showMessage("Interrupted run discarded", 6000)
        elif dialog.choice == RecoveryDialog.CHOOSE:
            target = start.block_id if start else (sequence.blocks[0].id if sequence.blocks else None)
            if target:
                self._when_worker_ready(lambda: self.start_from(
                    target, checkpoint.get("statuses") or {}, start.loop_iterations if start else None))
        elif dialog.choice == RecoveryDialog.RESUME and start is not None:
            self._when_worker_ready(lambda: self._resume_checkpoint(checkpoint, start, auto))
        else:
            self.statusBar().showMessage(
                "Interrupted run kept: File \u2192 Recover interrupted run\u2026 to continue it later", 8000)

    def _resume_checkpoint(self, checkpoint: dict, start: StartPoint, auto: bool) -> None:
        mode = checkpoint.get("mode") or "mock"
        active = checkpoint.get("active_run")
        if active and active.get("block_id") not in (None, start.block_id):
            active = None  # belongs to a step that has finished
        statuses = checkpoint.get("statuses") or {}
        paused = checkpoint.get("state") == "paused"

        def go(adopt: Optional[dict], point: StartPoint, start_paused: bool, confirm: bool, note: str = "") -> None:
            self.execution_panel.start_run(
                mode, confirm=confirm, start=point,
                apply_setpoints=recovery.setpoints_before(self.sequence.blocks, point),
                adopt_run=adopt, start_paused=start_paused, initial_statuses=statuses, note=note,
            )

        if mode != "genie":
            go(active, start, paused, confirm=False, note="dry run: no instrument state to check")
            return

        def checked(status) -> None:
            if status is None or not status.reachable:
                result = recovery.RunCheck(False, f"the state of {checkpoint.get('instrument')} could not be read"
                                           + (f" ({status.error})" if status is not None and status.error else ""))
            else:
                result = recovery.check_active_run(active, status.runstate, status.run_number)
            self.execution_panel.append_log(
                f"Instrument check: {result.message}", "info" if result.ok else "error")
            if result.ok:
                dae_paused = status.runstate.upper() in ("PAUSED", "PAUSING")
                go(active, start, paused or dae_paused, confirm=not auto,
                   note="The DAE run is paused: press Resume to continue counting." if dae_paused else "")
                return
            nxt = recovery.next_start_point(self.sequence.blocks, start)
            choice = ask_after_failed_check(self, result.message, self._describe_start(start), nxt is not None)
            if choice == AGAIN:
                go(None, start, False, confirm=True, note="Measuring the interrupted step again")
            elif choice == NEXT and nxt is not None:
                statuses[start.block_id] = "interrupted"
                go(None, nxt, False, confirm=True, note="The interrupted step was not completed")
            elif choice == CHOOSE:
                self.start_from(start.block_id, statuses, start.loop_iterations)
            else:
                self.statusBar().showMessage(
                    "Interrupted run kept: File \u2192 Recover interrupted run\u2026 to continue it later", 8000)

        self.execution_panel.append_log(f"Checking the DAE on {checkpoint.get('instrument')}\u2026", "info")
        self._request_run_check(checkpoint.get("instrument") or self.sequence.setup.instrument_name, checked)

    def _request_run_check(self, instrument: str, callback) -> None:
        """Fresh (read-only) DAE state from the instrument service, then callback(status or None)."""
        if not self.instrument_service.isRunning():
            self.instrument_service.start()
        self._pending_check = (instrument.upper(), callback)
        self.instrument_service.set_instrument(instrument)
        self.instrument_service.request_poll()
        self._check_timer.start(RUN_CHECK_TIMEOUT_MS)

    def _on_status_for_check(self, status) -> None:
        if self._pending_check is None or status is None:
            return
        instrument, callback = self._pending_check
        if status.instrument.upper() != instrument:
            return
        self._pending_check = None
        self._check_timer.stop()
        callback(status)

    def _run_check_timed_out(self) -> None:
        if self._pending_check is not None:
            _instrument, callback = self._pending_check
            self._pending_check = None
            callback(None)

    def _on_worker_crashed(self) -> None:
        self.tree_model.set_run_active(False)
        self.engine.restart()
        checkpoint = recovery.read_checkpoint()
        if checkpoint is None:
            QMessageBox.critical(self, "Worker crashed", "The worker process stopped unexpectedly and no "
                                 "recovery checkpoint was found.")
            return
        self._when_worker_ready(lambda: self.recover_from_checkpoint(auto=self._auto_recover_enabled()))

    # ------------------------------------------------------------------ misc

    def _about(self) -> None:
        QMessageBox.about(
            self,
            f"About {APP_NAME}",
            f"<b>{APP_NAME}</b><br>Build SANS/TRANS run sequences for ISIS SANS instruments, "
            "dry-run them, and generate genie_python scripts.<br><br>"
            "Data are collected with the ISIS instrument scripts (do_sans / do_trans), set up by the "
            "Instrument setup step at the start of the sequence.<br><br>"
            "Samples sit in racks with independent temperature control; Temperature steps in the "
            "sequence set each rack's setpoint. Pause a run to edit the remaining steps, and tick a "
            "sample step once it has enough data to skip its remaining repeats.<br><br>"
            "Runs are checkpointed at every step: after a crash the sequencer continues where it stopped, "
            "taking over a DAE run that is still counting (start with --supervise to restart it automatically). "
            "\u201cStart from here\u2026\u201d runs from any step and loop iteration.<br><br>"
            "Execution runs in a separate worker process so the instrument run "
            "is isolated from the GUI.",
        )

    def closeEvent(self, event) -> None:
        if not self._confirm_discard():
            event.ignore()
            return
        if self.execution_panel.is_running:
            answer = QMessageBox.warning(
                self,
                "Run in progress",
                "A sequence is still running. Abort it and close?",
                QMessageBox.Abort | QMessageBox.Cancel,
                QMessageBox.Cancel,
            )
            if answer != QMessageBox.Abort:
                event.ignore()
                return
            self.execution_panel.abort_for_shutdown()
        self.engine.shutdown()
        if self.instrument_service.isRunning():
            self.instrument_service.stop()
        self._clear_autosave()  # a clean exit: nothing to recover (unsaved changes were declined)
        event.accept()