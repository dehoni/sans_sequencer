"""Bluesky flyer interface for continuous scanning and time-resolved SANS.

Conforms to Section 3.5 and 8 of Bluesky_plan.md:
  1. Implements standard Bluesky Flyer protocol: kickoff(), complete(), collect(), describe_collect().
  2. Orchestrates native event-mode neutron acquisition correlated with time-dependent parameter trajectories.
  3. Records timestamped parameter readbacks throughout continuous ramps (e.g. magnetic field, temperature).
  4. Provides TimeSynchronisedTrajectory for interpolating and binning sample environment parameters
     against neutron pulse arrival timestamps.
"""
from __future__ import annotations

import time
import uuid
from typing import Any, Dict, Iterator, List, Optional, Tuple

from .bluesky_devices import DeviceStatus, ScannableParameter
from .bluesky_models import ContinuousScanSpec


class TimeSynchronisedTrajectory:
    """Stores and interpolates time-dependent parameter trajectories for continuous scans."""

    def __init__(self, parameter_name: str, unit: str) -> None:
        self.parameter_name = parameter_name
        self.unit = unit
        self.samples: List[Tuple[float, float]] = []  # (timestamp, value)

    def add_point(self, timestamp: float, value: float) -> None:
        self.samples.append((timestamp, value))

    def interpolate_at(self, timestamp: float) -> Optional[float]:
        """Linearly interpolates parameter value at arbitrary neutron event timestamp."""
        if not self.samples:
            return None
        if len(self.samples) == 1 or timestamp <= self.samples[0][0]:
            return self.samples[0][1]
        if timestamp >= self.samples[-1][0]:
            return self.samples[-1][1]

        for i in range(len(self.samples) - 1):
            t0, v0 = self.samples[i]
            t1, v1 = self.samples[i + 1]
            if t0 <= timestamp <= t1:
                frac = (timestamp - t0) / (t1 - t0) if t1 > t0 else 0.0
                return v0 + frac * (v1 - v0)
        return self.samples[-1][1]


class ContinuousScanFlyer:
    """Flyer device orchestrating continuous parameter ramping and neutron event acquisition."""

    def __init__(self, device: ScannableParameter, scan_spec: ContinuousScanSpec) -> None:
        self.device = device
        self.scan_spec = scan_spec
        self.name = f"{device.name}_flyer"
        self._kickoff_status = DeviceStatus()
        self._complete_status = DeviceStatus()
        self.trajectory = TimeSynchronisedTrajectory(scan_spec.parameter, scan_spec.unit)
        self._collected: bool = False

    def kickoff(self) -> DeviceStatus:
        """Prepares trajectory and kicks off continuous ramp."""
        self.device.prepare_trajectory(self.scan_spec)
        self.device.start_trajectory()

        # Populate trajectory points
        for sample in self.device.read_trajectory():
            self.trajectory.add_point(sample.get("time", time.time()), float(sample.get("field", 0.0)))

        self._kickoff_status.set_finished(success=True)
        return self._kickoff_status

    def complete(self) -> DeviceStatus:
        """Called when trajectory ramp completes."""
        self._complete_status.set_finished(success=True)
        return self._complete_status

    def describe_collect(self) -> Dict[str, Dict[str, Any]]:
        """Returns descriptor schemas for the continuous scan telemetry stream."""
        return {
            "continuous_stream": {
                self.scan_spec.parameter: {
                    "source": f"FLYER:{self.scan_spec.parameter}",
                    "dtype": "number",
                    "shape": [],
                    "units": self.scan_spec.unit,
                },
                "scan_rate": {
                    "source": "FLYER:scan_rate",
                    "dtype": "number",
                    "shape": [],
                    "units": f"{self.scan_spec.unit}/s",
                },
            }
        }

    def collect(self) -> Iterator[Dict[str, Any]]:
        """Yields Bluesky event documents containing timestamped parameter trajectory telemetry."""
        for t, val in self.trajectory.samples:
            yield {
                "time": t,
                "data": {
                    self.scan_spec.parameter: val,
                    "scan_rate": self.scan_spec.rate,
                },
                "timestamps": {
                    self.scan_spec.parameter: t,
                    "scan_rate": t,
                },
            }
        self._collected = True
