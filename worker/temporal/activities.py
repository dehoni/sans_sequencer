from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any, Dict, Optional

from temporalio import activity

from ...models import Duration, DurationUnit, SetupConfig
from ...drivers.base import InstrumentDriver
from ...drivers.factory import get_driver


def _parse_duration(d: Dict[str, Any]) -> Duration:
    unit = d["unit"]
    if isinstance(unit, str):
        unit = DurationUnit(unit)
    return Duration(float(d["value"]), unit)


@dataclass
class SetupConfigInput:
    mode: str
    instrument: str
    larmor_mode: str
    seam: bool
    target_dir: str


class InstrumentActivities:
    """Activities wrapping the InstrumentDriver for Temporal execution."""
    
    def __init__(self, mode: str = "mock", instrument: str = "LARMOR"):
        self.mode = mode
        self.instrument = instrument
        # State kept in memory for the worker
        self.driver: Optional[InstrumentDriver] = None

    def _get_driver(self) -> InstrumentDriver:
        if self.driver is None:
            if self.mode == "mock":
                self.driver = get_driver(self.mode)
            else:
                self.driver = get_driver(self.mode, instrument=self.instrument)
        return self.driver

    def _should_abort(self) -> bool:
        """Polls Temporal heartbeat to check for cancellation."""
        activity.heartbeat()
        return False  # If cancelled, heartbeat raises CancelledError, handled by Temporal

    @activity.defn
    async def do_setup(self, config_dict: Dict[str, Any]) -> None:
        """Initialize instrument (loading driver and calling do_setup)."""
        # For simplicity, convert dict back to SetupConfig (Temporal payloads are JSON)
        config = SetupConfig(**config_dict)
        driver = self._get_driver()
        
        # In a real async environment, driver calls should be run in a thread pool 
        # if they block, but for the mock it's fast. GenieDriver uses time.sleep, 
        # so asyncio.to_thread is ideal.
        await asyncio.to_thread(driver.do_setup, config, self._should_abort)

    @activity.defn
    async def instrument_setup(self, settings: Dict[str, Any]) -> None:
        driver = self._get_driver()
        await asyncio.to_thread(driver.instrument_setup, settings, self._should_abort, True)

    @activity.defn
    async def set_temperature(self, args: Dict[str, Any]) -> None:
        driver = self._get_driver()
        await asyncio.to_thread(
            driver.set_temperature,
            args["rack"],
            args["value"],
            self._should_abort
        )

    @activity.defn
    async def run_sans(self, args: Dict[str, Any]) -> None:
        driver = self._get_driver()
        duration = _parse_duration(args["duration"])
        await asyncio.to_thread(
            driver.run_sans,
            args["rack"],
            args["position"],
            duration,
            args["title"],
            args.get("thickness"),
            args.get("sample_uuid", ""),
            args.get("meas_id", ""),
            args.get("background_uuid", ""),
            self._should_abort
        )

    @activity.defn
    async def run_trans(self, args: Dict[str, Any]) -> None:
        driver = self._get_driver()
        duration = _parse_duration(args["duration"])
        await asyncio.to_thread(
            driver.run_trans,
            args["rack"],
            args["position"],
            duration,
            args["title"],
            args.get("thickness"),
            args.get("sample_uuid", ""),
            args.get("meas_id", ""),
            args.get("background_uuid", ""),
            self._should_abort
        )

    @activity.defn
    async def run_sans_trans(self, args: Dict[str, Any]) -> None:
        driver = self._get_driver()
        duration = _parse_duration(args["duration"])
        await asyncio.to_thread(
            driver.run_sans_trans,
            args["rack"],
            args["position"],
            duration,
            args["title"],
            args.get("thickness"),
            args.get("sample_uuid", ""),
            args.get("meas_id", ""),
            args.get("background_uuid", ""),
            self._should_abort
        )

    @activity.defn
    async def wait_for(self, args: Dict[str, Any]) -> None:
        driver = self._get_driver()
        duration = _parse_duration(args["duration"])
        await asyncio.to_thread(driver.wait_for, duration, self._should_abort)

    @activity.defn
    async def adopt_run(self, info: Dict[str, Any]) -> None:
        driver = self._get_driver()
        await asyncio.to_thread(driver.adopt_run, info, self._should_abort)

    @activity.defn
    async def on_pause(self) -> None:
        driver = self._get_driver()
        await asyncio.to_thread(driver.on_pause)

    @activity.defn
    async def on_resume(self) -> None:
        driver = self._get_driver()
        await asyncio.to_thread(driver.on_resume)

    @activity.defn
    async def on_run_finished(self, status: str) -> None:
        driver = self._get_driver()
        await asyncio.to_thread(driver.on_run_finished, status)
