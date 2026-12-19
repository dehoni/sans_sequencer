from __future__ import annotations

import asyncio
from typing import Optional, Any, Dict
import threading

from PySide6.QtCore import QObject, Signal, QThread

from ..models import Sequence
from ..sequence_io import sequence_to_dict
from .workflow import ExperimentWorkflow

import temporalio.client


class TemporalWorkerThread(QThread):
    """Hosts an asyncio event loop to interact with Temporal."""
    
    event_received = Signal(object)

    def __init__(self):
        super().__init__()
        self.loop = asyncio.new_event_loop()
        self.client: Optional[temporalio.client.Client] = None
        self.workflow_handle = None
        self.queue = asyncio.Queue()

    def run(self):
        asyncio.set_event_loop(self.loop)
        self.loop.run_until_complete(self._run_loop())

    async def _run_loop(self):
        try:
            self.client = await temporalio.client.Client.connect("localhost:7233")
            self.event_received.emit({"type": "worker_ready"})
            
            while True:
                task = await self.queue.get()
                if task["cmd"] == "shutdown":
                    break
                await self._process_command(task)
        except Exception as e:
            self.event_received.emit({"type": "error", "message": str(e)})

    async def _process_command(self, task: dict):
        cmd = task["cmd"]
        try:
            if cmd == "start":
                # Start workflow
                sequence_dict = sequence_to_dict(task["sequence"])
                # Note: this requires Temporal worker running somewhere
                self.workflow_handle = await self.client.start_workflow(
                    ExperimentWorkflow.run,
                    args=[sequence_dict, task.get("adopt_info")],
                    id="experiment-workflow",
                    task_queue="experiment-task-queue"
                )
                self.event_received.emit({"type": "log_message", "text": "Workflow started in Temporal", "level": "info"})
                
                # Wait for completion in background to emit run_finished
                asyncio.create_task(self._wait_completion(self.workflow_handle))
                
            elif cmd == "pause":
                if self.workflow_handle:
                    await self.workflow_handle.signal(ExperimentWorkflow.pause)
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
                    await self.workflow_handle.signal(ExperimentWorkflow.skip_loop, task["loop_id"])
            elif cmd == "update":
                if self.workflow_handle:
                    seq_dict = sequence_to_dict(task["sequence"])
                    await self.workflow_handle.execute_update(ExperimentWorkflow.update_sequence, seq_dict)
                    
        except Exception as e:
            self.event_received.emit({"type": "error", "message": str(e)})

    async def _wait_completion(self, handle):
        try:
            result = await handle.result()
            self.event_received.emit({"type": "run_finished", "summary": {"status": result}})
        except Exception as e:
            self.event_received.emit({"type": "run_error", "block_id": None, "message": str(e)})

    def send_command(self, cmd: dict):
        self.loop.call_soon_threadsafe(self.queue.put_nowait, cmd)


class TemporalExecutionEngine(QObject):
    """Drop-in replacement for ProcessExecutionEngine using Temporal."""
    
    worker_ready = Signal()
    block_started = Signal(str, tuple)  # block_id, loop_info
    block_finished = Signal(str, str, str)  # block_id, status, kind
    paused = Signal()
    log_message = Signal(str, str)  # text, level
    run_finished = Signal(dict)
    run_error = Signal(object, str)  # block_id (str or None), message

    def __init__(self) -> None:
        super().__init__()
        self._thread = TemporalWorkerThread()
        self._thread.event_received.connect(self._dispatch_event)

    def start(self) -> None:
        self._thread.start()

    def restart(self) -> None:
        pass  # Temporal natively restarts, but we could reconnect client

    @property
    def exitcode(self) -> Optional[int]:
        return None

    def shutdown(self, timeout_seconds: float = 5.0) -> None:
        self._thread.send_command({"cmd": "shutdown"})
        self._thread.wait(int(timeout_seconds * 1000))

    def run_sequence(
        self, sequence: Sequence, driver_mode: str, driver_options: Optional[dict] = None, **options
    ) -> None:
        # temporal ignores driver mode for now, as it's configured in worker
        self._thread.send_command({
            "cmd": "start", 
            "sequence": sequence, 
            "adopt_info": options.get("adopt_run")
        })

    def jump_to(self, start, apply_setpoints: Optional[dict] = None) -> None:
        pass # To be implemented in workflow via signals if needed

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

    def skip_loop(self) -> None:
        # We need the loop id, for this simplified mock we pass None
        self._thread.send_command({"cmd": "skip_loop", "loop_id": None})

    def _dispatch_event(self, event: dict) -> None:
        t = event["type"]
        if t == "worker_ready":
            self.worker_ready.emit()
        elif t == "log_message":
            self.log_message.emit(event["text"], event["level"])
        elif t == "run_finished":
            self.run_finished.emit(event["summary"])
        elif t == "run_error":
            self.run_error.emit(event["block_id"], event["message"])
        elif t == "error":
            self.log_message.emit(event["message"], "error")
