from __future__ import annotations

import asyncio
from typing import Any, Dict, Optional

from PySide6.QtCore import QObject, QThread, Signal

from ...models import Sequence
from ...sequence_io import sequence_to_dict
from .workflow import ExperimentWorkflow

import temporalio.client


class TemporalWorkerThread(QThread):
    """Hosts an asyncio event loop to interact with Temporal server."""

    event_received = Signal(object)

    def __init__(self, target_host: str = "localhost:7233") -> None:
        super().__init__()
        self.target_host = target_host
        self.loop: Optional[asyncio.AbstractEventLoop] = None
        self.client: Optional[temporalio.client.Client] = None
        self.workflow_handle = None
        self.queue: Optional[asyncio.Queue] = None
        self._stop_requested = False

    def run(self) -> None:
        self.loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self.loop)
        self.queue = asyncio.Queue()
        self.loop.run_until_complete(self._run_loop())

    async def _run_loop(self) -> None:
        try:
            # Connect to Temporal server with timeout
            self.client = await asyncio.wait_for(
                temporalio.client.Client.connect(self.target_host),
                timeout=2.0,
            )
            self.event_received.emit({"type": "worker_ready"})
            self.event_received.emit(
                {"type": "log_message", "text": f"Connected to Temporal server at {self.target_host}", "level": "info"}
            )
        except (asyncio.TimeoutError, Exception) as exc:
            self.event_received.emit(
                {
                    "type": "log_message",
                    "text": f"Temporal server not reached ({exc}); ready for offline/mock orchestration.",
                    "level": "warning",
                }
            )
            self.event_received.emit({"type": "worker_ready"})

        while not self._stop_requested:
            try:
                task = await asyncio.wait_for(self.queue.get(), timeout=0.5)
            except asyncio.TimeoutError:
                continue

            if task["cmd"] == "shutdown":
                break
            await self._process_command(task)

    async def _process_command(self, task: Dict[str, Any]) -> None:
        cmd = task["cmd"]
        try:
            if cmd == "start":
                if self.client is None:
                    self.event_received.emit(
                        {"type": "log_message", "text": "Temporal client not connected to server.", "level": "error"}
                    )
                    return

                sequence_dict = sequence_to_dict(task["sequence"])
                workflow_id = task.get("workflow_id", "experiment-workflow")
                self.workflow_handle = await self.client.start_workflow(
                    ExperimentWorkflow.run,
                    args=[sequence_dict, task.get("adopt_info"), task.get("start_point")],
                    id=workflow_id,
                    task_queue="experiment-task-queue",
                )
                self.event_received.emit(
                    {"type": "log_message", "text": f"Workflow {workflow_id} started in Temporal.", "level": "info"}
                )
                asyncio.create_task(self._monitor_workflow(self.workflow_handle))

            elif cmd == "reconnect":
                if self.client is None:
                    return
                workflow_id = task.get("workflow_id", "experiment-workflow")
                try:
                    self.workflow_handle = self.client.get_workflow_handle(workflow_id)
                    status = await self.workflow_handle.query(ExperimentWorkflow.get_status)
                    self.event_received.emit(
                        {
                            "type": "reconnected",
                            "workflow_id": workflow_id,
                            "status": status,
                        }
                    )
                    asyncio.create_task(self._monitor_workflow(self.workflow_handle))
                except Exception as exc:
                    self.event_received.emit(
                        {"type": "log_message", "text": f"No active workflow to reconnect: {exc}", "level": "info"}
                    )

            elif cmd == "pause":
                if self.workflow_handle:
                    await self.workflow_handle.signal(ExperimentWorkflow.pause)
                    self.event_received.emit({"type": "paused"})
            elif cmd == "resume":
                if self.workflow_handle:
                    await self.workflow_handle.signal(ExperimentWorkflow.resume)
            elif cmd == "abort":
                if self.workflow_handle:
                    await self.workflow_handle.signal(ExperimentWorkflow.abort)
            elif cmd == "skip_step":
                if self.workflow_handle:
                    await self.workflow_handle.signal(ExperimentWorkflow.skip_step)
            elif cmd == "skip_loop":
                if self.workflow_handle:
                    await self.workflow_handle.signal(ExperimentWorkflow.skip_loop, task.get("loop_id", ""))
            elif cmd == "update":
                if self.workflow_handle:
                    seq_dict = sequence_to_dict(task["sequence"])
                    await self.workflow_handle.execute_update(ExperimentWorkflow.update_sequence, seq_dict)
                    self.event_received.emit(
                        {"type": "log_message", "text": "Sequence updated in active workflow.", "level": "info"}
                    )

        except Exception as exc:
            self.event_received.emit({"type": "error", "message": str(exc)})

    async def _monitor_workflow(self, handle: Any) -> None:
        """Poll active workflow query until completion and emit signals."""
        last_block = None
        while True:
            try:
                status = await handle.query(ExperimentWorkflow.get_status)
                curr_block = status.get("current_block_id")
                if curr_block and curr_block != last_block:
                    if last_block is not None:
                        self.event_received.emit(
                            {"type": "block_finished", "block_id": last_block, "status": "completed", "kind": "step"}
                        )
                    self.event_received.emit(
                        {"type": "block_started", "block_id": curr_block, "loop_info": tuple(status.get("loop_stack", []))}
                    )
                    last_block = curr_block

                # Check if workflow finished
                desc = await handle.describe()
                if desc.status != temporalio.client.WorkflowExecutionStatus.RUNNING:
                    if last_block is not None:
                        self.event_received.emit(
                            {"type": "block_finished", "block_id": last_block, "status": "completed", "kind": "step"}
                        )
                    result = await handle.result()
                    self.event_received.emit({"type": "run_finished", "summary": {"status": str(result)}})
                    break
            except Exception:
                # Handle termination or error
                break
            await asyncio.sleep(0.5)

    def send_command(self, cmd: Dict[str, Any]) -> None:
        if self.loop is not None and self.queue is not None:
            self.loop.call_soon_threadsafe(self.queue.put_nowait, cmd)

    def request_stop(self) -> None:
        self._stop_requested = True
        self.send_command({"cmd": "shutdown"})


class TemporalExecutionEngine(QObject):
    """Temporal orchestration engine providing the execution interface for the UI."""

    worker_ready = Signal()
    block_started = Signal(str, tuple)  # block_id, loop_info
    block_finished = Signal(str, str, str)  # block_id, status, kind
    paused = Signal()
    log_message = Signal(str, str)  # text, level
    run_finished = Signal(dict)
    run_error = Signal(object, str)  # block_id (str or None), message
    reconnected = Signal(dict)  # reconnected to active workflow

    def __init__(self, target_host: str = "localhost:7233") -> None:
        super().__init__()
        self._thread = TemporalWorkerThread(target_host=target_host)
        self._thread.event_received.connect(self._dispatch_event)

    def start(self) -> None:
        if not self._thread.isRunning():
            self._thread.start()

    def restart(self) -> None:
        """Reconnect to Temporal server / running workflow."""
        self._thread.send_command({"cmd": "reconnect"})

    @property
    def exitcode(self) -> Optional[int]:
        return None

    def shutdown(self, timeout_seconds: float = 5.0) -> None:
        self._thread.request_stop()
        self._thread.wait(int(timeout_seconds * 1000))

    def run_sequence(
        self, sequence: Sequence, driver_mode: str, driver_options: Optional[dict] = None, **options
    ) -> None:
        self._thread.send_command(
            {
                "cmd": "start",
                "sequence": sequence,
                "driver_mode": driver_mode,
                "driver_options": dict(driver_options or {}),
                "adopt_info": options.get("adopt_run"),
                "start_point": options.get("start"),
            }
        )

    def jump_to(self, start: Any, apply_setpoints: Optional[dict] = None) -> None:
        pass

    def update_sequence(self, sequence: Sequence) -> None:
        self._thread.send_command({"cmd": "update", "sequence": sequence})

    @property
    def is_alive(self) -> bool:
        return self._thread.isRunning()

    def pause(self) -> None:
        self._thread.send_command({"cmd": "pause"})

    def resume(self) -> None:
        self._thread.send_command({"cmd": "resume"})

    def abort(self) -> None:
        self._thread.send_command({"cmd": "abort"})

    def skip_step(self) -> None:
        self._thread.send_command({"cmd": "skip_step"})

    def skip_loop(self, loop_id: Optional[str] = None) -> None:
        self._thread.send_command({"cmd": "skip_loop", "loop_id": loop_id})

    def check_for_active_workflow(self, workflow_id: str = "experiment-workflow") -> None:
        self._thread.send_command({"cmd": "reconnect", "workflow_id": workflow_id})

    def _dispatch_event(self, event: Dict[str, Any]) -> None:
        event_type = event.get("type")
        if event_type == "worker_ready":
            self.worker_ready.emit()
        elif event_type == "block_started":
            self.block_started.emit(event["block_id"], event["loop_info"])
        elif event_type == "block_finished":
            self.block_finished.emit(event["block_id"], event["status"], event["kind"])
        elif event_type == "paused":
            self.paused.emit()
        elif event_type == "log_message":
            self.log_message.emit(event["text"], event["level"])
        elif event_type == "run_finished":
            self.run_finished.emit(event["summary"])
        elif event_type == "run_error":
            self.run_error.emit(event["block_id"], event["message"])
        elif event_type == "reconnected":
            self.reconnected.emit(event)
        elif event_type == "error":
            self.log_message.emit(event["message"], "error")
