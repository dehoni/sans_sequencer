from __future__ import annotations

import asyncio
import datetime
from typing import Any, Dict, List, Optional, Tuple

from temporalio import workflow

with workflow.unsafe.imports_passed_through():
    from ...models import (
        Block,
        InstrumentSetupBlock,
        LoopBlock,
        RunType,
        SampleBlock,
        SampleEnvironmentBlock,
        Sequence,
        WaitBlock,
    )
    from ...sequence_io import sequence_from_dict, sequence_to_dict
    from .activities import InstrumentActivities


@workflow.defn
class ExperimentWorkflow:
    def __init__(self) -> None:
        self._sequence: Optional[Sequence] = None
        self._current_block_id: Optional[str] = None
        self._statuses: Dict[str, str] = {}
        self._state: Dict[str, Any] = {
            "paused": False,
            "aborted": False,
            "skip_step": False,
            "skip_loop_target": None,
            "blocks_by_id": {},
            "loop_stack": [],
        }

    def _reindex(self) -> None:
        """Flatten the tree into a map by id for quick lookup during execution."""
        by_id: Dict[str, Block] = {}

        def walk(blocks: List[Block]) -> None:
            for b in blocks:
                by_id[b.id] = b
                if isinstance(b, LoopBlock):
                    walk(b.children)

        if self._sequence is not None:
            walk(self._sequence.blocks)
        self._state["blocks_by_id"] = by_id

    def _children_of(self, container_id: Optional[str]) -> List[Block]:
        if container_id is None:
            return self._sequence.blocks if self._sequence else []
        container = self._state["blocks_by_id"].get(container_id)
        if isinstance(container, LoopBlock):
            return container.children
        return []

    def _next_child(self, children: List[Block], executed: List[str]) -> Optional[Block]:
        for child in children:
            if child.id not in executed:
                return child
        return None

    # --- Signals ---

    @workflow.signal
    def pause(self) -> None:
        self._state["paused"] = True

    @workflow.signal
    def resume(self) -> None:
        self._state["paused"] = False

    @workflow.signal
    def abort(self) -> None:
        self._state["aborted"] = True

    @workflow.signal
    def skip_step(self) -> None:
        self._state["skip_step"] = True

    @workflow.signal
    def skip_loop(self, loop_id: str) -> None:
        self._state["skip_loop_target"] = loop_id

    # --- Updates ---

    @workflow.update
    def update_sequence(self, sequence_dict: Dict[str, Any]) -> Dict[str, Any]:
        """Replace the current sequence. Next block evaluated will use this tree."""
        self._sequence = sequence_from_dict(sequence_dict)
        self._reindex()
        return {"status": "updated", "block_count": len(self._state["blocks_by_id"])}

    # --- Queries (replacing legacy file checkpoints) ---

    @workflow.query
    def get_status(self) -> Dict[str, Any]:
        """Query workflow state: replaces legacy read_checkpoint()."""
        return {
            "state": "paused" if self._state["paused"] else ("aborted" if self._state["aborted"] else "running"),
            "current_block_id": self._current_block_id,
            "loop_stack": list(self._state["loop_stack"]),
            "statuses": dict(self._statuses),
            "sequence": sequence_to_dict(self._sequence) if self._sequence else None,
        }

    @workflow.query
    def get_current_block_id(self) -> Optional[str]:
        return self._current_block_id

    @workflow.query
    def get_statuses(self) -> Dict[str, str]:
        return dict(self._statuses)

    async def _wait_if_paused(self) -> None:
        await workflow.wait_condition(lambda: not self._state["paused"] or self._state["aborted"])

    # --- Main Workflow Execution ---

    @workflow.run
    async def run(
        self,
        sequence_dict: Dict[str, Any],
        adopt_info: Optional[Dict[str, Any]] = None,
        start_point: Optional[Dict[str, Any]] = None,
    ) -> str:
        self._sequence = sequence_from_dict(sequence_dict)
        self._reindex()

        timeout = datetime.timedelta(hours=24)
        hb_timeout = datetime.timedelta(seconds=2)

        try:
            if adopt_info:
                await workflow.execute_activity(
                    InstrumentActivities.adopt_run,
                    adopt_info,
                    start_to_close_timeout=timeout,
                    heartbeat_timeout=hb_timeout,
                )

            await self._run_container(None)
            await workflow.execute_activity(
                InstrumentActivities.on_run_finished,
                "completed",
                start_to_close_timeout=datetime.timedelta(seconds=30),
            )
            return "completed"
        except asyncio.CancelledError:
            await workflow.execute_activity(
                InstrumentActivities.on_run_finished,
                "aborted",
                start_to_close_timeout=datetime.timedelta(seconds=30),
            )
            return "aborted"
        except Exception as exc:
            await workflow.execute_activity(
                InstrumentActivities.on_run_finished,
                "error",
                start_to_close_timeout=datetime.timedelta(seconds=30),
            )
            raise exc

    async def _run_container(self, container_id: Optional[str]) -> None:
        executed: List[str] = []
        while True:
            await self._wait_if_paused()
            if self._state["aborted"]:
                return
            if self._state["skip_loop_target"] is not None:
                return

            block = self._next_child(self._children_of(container_id), executed)
            if block is None:
                return

            executed.append(block.id)

            if isinstance(block, LoopBlock):
                await self._run_loop(block.id)
            else:
                await self._run_leaf(block)

    async def _run_loop(self, loop_id: str) -> None:
        iteration = 0
        while True:
            loop = self._state["blocks_by_id"].get(loop_id)
            if not isinstance(loop, LoopBlock) or iteration >= loop.repeat_count:
                return

            self._state["loop_stack"].append((loop_id, iteration))
            try:
                await self._run_container(loop_id)
            finally:
                self._state["loop_stack"].pop()

            if self._state["skip_loop_target"] == loop_id:
                self._state["skip_loop_target"] = None
                return
            if self._state["skip_loop_target"] is not None:
                return

            iteration += 1

    async def _run_leaf(self, block: Block) -> None:
        self._state["skip_step"] = False

        if isinstance(block, SampleBlock) and block.done:
            self._statuses[block.id] = "done"
            return

        self._current_block_id = block.id
        self._statuses[block.id] = "running"

        timeout = datetime.timedelta(hours=24)
        hb_timeout = datetime.timedelta(seconds=2)

        try:
            if isinstance(block, InstrumentSetupBlock):
                await workflow.execute_activity(
                    InstrumentActivities.instrument_setup,
                    block.settings(),
                    start_to_close_timeout=timeout,
                    heartbeat_timeout=hb_timeout,
                )
            elif isinstance(block, SampleEnvironmentBlock):
                for rack, value in block.setpoints.items():
                    await workflow.execute_activity(
                        InstrumentActivities.set_temperature,
                        {"rack": rack, "value": value},
                        start_to_close_timeout=timeout,
                        heartbeat_timeout=hb_timeout,
                    )
                if block.wait is not None:
                    await workflow.execute_activity(
                        InstrumentActivities.wait_for,
                        {"duration": {"value": block.wait.value, "unit": block.wait.unit.value}},
                        start_to_close_timeout=timeout,
                        heartbeat_timeout=hb_timeout,
                    )
            elif isinstance(block, WaitBlock):
                await workflow.execute_activity(
                    InstrumentActivities.wait_for,
                    {"duration": {"value": block.duration.value, "unit": block.duration.unit.value}},
                    start_to_close_timeout=timeout,
                    heartbeat_timeout=hb_timeout,
                )
            elif isinstance(block, SampleBlock):
                sample = next((s for s in self._sequence.samples if s.id == block.sample_id), None)
                if not sample:
                    self._statuses[block.id] = "skipped"
                    return

                args = {
                    "rack": sample.rack,
                    "position": sample.rack_position,
                    "duration": {"value": sample.duration.value, "unit": sample.duration.unit.value},
                    "title": sample.name,
                    "thickness": sample.thickness,
                    "sample_uuid": sample.sample_uuid,
                    "meas_id": block.meas_id,
                    "background_uuid": sample.background_uuid,
                }

                if sample.run_type == RunType.SANS:
                    await workflow.execute_activity(
                        InstrumentActivities.run_sans, args, start_to_close_timeout=timeout, heartbeat_timeout=hb_timeout
                    )
                elif sample.run_type == RunType.TRANS:
                    await workflow.execute_activity(
                        InstrumentActivities.run_trans, args, start_to_close_timeout=timeout, heartbeat_timeout=hb_timeout
                    )
                elif sample.run_type == RunType.SANS_TRANS:
                    await workflow.execute_activity(
                        InstrumentActivities.run_sans_trans,
                        args,
                        start_to_close_timeout=timeout,
                        heartbeat_timeout=hb_timeout,
                    )

            self._statuses[block.id] = "completed"
        except Exception:
            self._statuses[block.id] = "error"
            raise
        finally:
            self._current_block_id = None
