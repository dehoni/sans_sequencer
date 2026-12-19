"""Modular device parameter abstractions and simulated backends for ISIS SANS instruments.

Conforms to Section 3.3, 3.5, and 11 of Bluesky_plan.md:
  1. Capability-based interfaces for experimental parameters (magnets, furnaces, changers).
  2. Protocol methods: set(), read(), wait_for_stability(), stop().
  3. Trajectory capabilities for scanning devices: prepare_trajectory(), start_trajectory(), stop_trajectory().
  4. High-fidelity simulated devices for headless testing and dry-run execution.
  5. Simulated DAE managing neutron run numbers, uamps, seconds, and NeXus file references.
"""
from __future__ import annotations

import time
import uuid
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

from .bluesky_models import ContinuousScanSpec, Duration, DurationUnit


class DeviceStatus:
    """Status object matching Bluesky device set/motion protocol."""

    def __init__(self, done: bool = False, success: bool = True) -> None:
        self._done = done
        self._success = success
        self._callbacks: List[Callable[[DeviceStatus], None]] = []

    @property
    def done(self) -> bool:
        return self._done

    @property
    def success(self) -> bool:
        return self._success

    def add_callback(self, cb: Callable[[DeviceStatus], None]) -> None:
        if self._done:
            cb(self)
        else:
            self._callbacks.append(cb)

    def set_finished(self, success: bool = True) -> None:
        self._done = True
        self._success = success
        for cb in self._callbacks:
            cb(self)


class DeviceParameter(ABC):
    """Abstract base class for all modular experimental parameters."""

    def __init__(self, name: str, unit: str = "") -> None:
        self.name = name
        self.unit = unit

    @abstractmethod
    def set(self, value: Any) -> DeviceStatus:
        """Move parameter to value. Returns a DeviceStatus."""
        ...

    @abstractmethod
    def read(self) -> Dict[str, Dict[str, Any]]:
        """Return Bluesky-compliant read document: {name: {'value': ..., 'timestamp': ...}}."""
        ...

    @abstractmethod
    def describe(self) -> Dict[str, Dict[str, Any]]:
        """Return Bluesky-compliant schema descriptor."""
        ...

    @abstractmethod
    def wait_for_stability(self, timeout: Optional[float] = None) -> bool:
        """Wait until parameter reaches stability within tolerance."""
        ...

    @abstractmethod
    def stop(self) -> None:
        """Immediately halt parameter movement."""
        ...


class ScannableParameter(DeviceParameter, ABC):
    """Capability interface for devices supporting continuous parameter ramping."""

    @abstractmethod
    def prepare_trajectory(self, scan_spec: ContinuousScanSpec) -> None:
        """Validate and prepare ramp trajectory."""
        ...

    @abstractmethod
    def start_trajectory(self) -> DeviceStatus:
        """Start hardware trajectory ramp."""
        ...

    @abstractmethod
    def stop_trajectory(self) -> None:
        """Stop trajectory ramp."""
        ...

    @abstractmethod
    def read_trajectory(self) -> List[Dict[str, Any]]:
        """Return time-correlated trajectory samples."""
        ...


class SimulatedSampleChanger(DeviceParameter):
    """Simulated sample changer moving between slots/racks."""

    def __init__(self, name: str = "sample_changer", allowed_positions: Optional[List[str]] = None) -> None:
        super().__init__(name=name, unit="slot")
        self.allowed_positions = set(allowed_positions or [f"{s}{r}" for r in ("T", "B") for s in "ABCDEFGHIJKLMNOPQRST"])
        self.current_position: str = "AT"
        self.target_position: str = "AT"
        self.is_moving: bool = False

    def set(self, value: Any) -> DeviceStatus:
        pos = str(value).strip().upper()
        if self.allowed_positions and pos not in self.allowed_positions:
            raise ValueError(f"Invalid sample changer position '{pos}'. Allowed: {sorted(self.allowed_positions)[:5]}...")
        self.target_position = pos
        self.current_position = pos
        status = DeviceStatus(done=True, success=True)
        return status

    def read(self) -> Dict[str, Dict[str, Any]]:
        return {
            self.name: {
                "value": self.current_position,
                "timestamp": time.time(),
            }
        }

    def describe(self) -> Dict[str, Dict[str, Any]]:
        return {
            self.name: {
                "source": f"SIM:{self.name}",
                "dtype": "string",
                "shape": [],
                "units": self.unit,
            }
        }

    def wait_for_stability(self, timeout: Optional[float] = None) -> bool:
        return True

    def stop(self) -> None:
        self.is_moving = False


class SimulatedFurnace(DeviceParameter):
    """Simulated temperature controller (e.g. Julabo bath or cryostat)."""

    def __init__(self, name: str = "temperature", unit: str = "C", min_temp: float = -20.0, max_temp: float = 120.0) -> None:
        super().__init__(name=name, unit=unit)
        self.min_temp = min_temp
        self.max_temp = max_temp
        self.setpoint: float = 20.0
        self.readback: float = 20.0
        self.tolerance: float = 0.5
        self.is_stable: bool = True

    def set(self, value: Any) -> DeviceStatus:
        temp = float(value)
        if not (self.min_temp <= temp <= self.max_temp):
            raise ValueError(f"Temperature {temp} {self.unit} outside safe bounds [{self.min_temp}, {self.max_temp}]")
        self.setpoint = temp
        self.readback = temp  # Instantaneous in fast simulation mode
        self.is_stable = True
        return DeviceStatus(done=True, success=True)

    def read(self) -> Dict[str, Dict[str, Any]]:
        return {
            self.name: {
                "value": self.readback,
                "setpoint": self.setpoint,
                "timestamp": time.time(),
            }
        }

    def describe(self) -> Dict[str, Dict[str, Any]]:
        return {
            self.name: {
                "source": f"SIM:{self.name}",
                "dtype": "number",
                "shape": [],
                "units": self.unit,
            }
        }

    def wait_for_stability(self, timeout: Optional[float] = None) -> bool:
        return abs(self.readback - self.setpoint) <= self.tolerance

    def stop(self) -> None:
        pass


class SimulatedMagnet(ScannableParameter):
    """Simulated superconducting or electromagnet with step and continuous ramp modes."""

    def __init__(self, name: str = "magnetic_field", unit: str = "T", max_field: float = 7.0) -> None:
        super().__init__(name=name, unit=unit)
        self.max_field = max_field
        self.setpoint: float = 0.0
        self.readback: float = 0.0
        self.ramp_rate: float = 0.01  # T / s
        self.is_ramping: bool = False
        self._trajectory_samples: List[Dict[str, Any]] = []
        self._active_scan: Optional[ContinuousScanSpec] = None

    def set(self, value: Any) -> DeviceStatus:
        field_val = float(value)
        if abs(field_val) > self.max_field:
            raise ValueError(f"Magnetic field {field_val} {self.unit} exceeds maximum {self.max_field} {self.unit}")
        self.setpoint = field_val
        self.readback = field_val
        return DeviceStatus(done=True, success=True)

    def read(self) -> Dict[str, Dict[str, Any]]:
        return {
            self.name: {
                "value": self.readback,
                "setpoint": self.setpoint,
                "timestamp": time.time(),
            }
        }

    def describe(self) -> Dict[str, Dict[str, Any]]:
        return {
            self.name: {
                "source": f"SIM:{self.name}",
                "dtype": "number",
                "shape": [],
                "units": self.unit,
            }
        }

    def wait_for_stability(self, timeout: Optional[float] = None) -> bool:
        return abs(self.readback - self.setpoint) < 1e-4

    def stop(self) -> None:
        self.is_ramping = False

    # Scannable capability
    def prepare_trajectory(self, scan_spec: ContinuousScanSpec) -> None:
        if abs(scan_spec.start) > self.max_field or abs(scan_spec.stop) > self.max_field:
            raise ValueError(f"Trajectory bounds [{scan_spec.start}, {scan_spec.stop}] exceed max field {self.max_field}")
        self._active_scan = scan_spec
        self._trajectory_samples.clear()

    def start_trajectory(self) -> DeviceStatus:
        if self._active_scan is None:
            raise RuntimeError("No trajectory prepared")
        self.is_ramping = True
        self.readback = self._active_scan.start
        # Record boundary samples
        t0 = time.time()
        self._trajectory_samples.append({"time": t0, "field": self._active_scan.start})
        self.readback = self._active_scan.stop
        self._trajectory_samples.append({"time": t0 + self._active_scan.estimated_duration_seconds, "field": self._active_scan.stop})
        self.is_ramping = False
        return DeviceStatus(done=True, success=True)

    def stop_trajectory(self) -> None:
        self.is_ramping = False

    def read_trajectory(self) -> List[Dict[str, Any]]:
        return list(self._trajectory_samples)


@dataclass
class SimulatedRunInfo:
    run_number: int
    title: str
    mode: str
    duration: Duration
    start_time: float
    end_time: Optional[float] = None
    data_file: str = ""
    uamps: float = 0.0
    seconds: float = 0.0
    status: str = "COUNTING"  # COUNTING, COMPLETED, STOPPED, ABORTED


class SimulatedDAE:
    """Simulates the ISIS Data Acquisition Electronics (DAE).

    Maintains run numbering, generates NeXus file paths, tracks proton charge,
    and supports pause, resume, stop, and abort operations.
    """

    def __init__(self, instrument: str = "LARMOR", initial_run_number: int = 10001) -> None:
        self.instrument = instrument.upper()
        self.current_run_number = initial_run_number
        self.active_run: Optional[SimulatedRunInfo] = None
        self.history: List[SimulatedRunInfo] = []

    def begin_run(self, title: str, mode: str, duration: Duration) -> SimulatedRunInfo:
        if self.active_run is not None:
            raise RuntimeError(f"DAE already counting run {self.active_run.run_number}")
        self.current_run_number += 1
        data_file = f"NDX{self.instrument}{self.current_run_number:08d}.nxs"
        run = SimulatedRunInfo(
            run_number=self.current_run_number,
            title=title,
            mode=mode,
            duration=duration,
            start_time=time.time(),
            data_file=data_file,
        )
        self.active_run = run
        return run

    def end_run(self) -> SimulatedRunInfo:
        if self.active_run is None:
            raise RuntimeError("No active DAE run to end")
        run = self.active_run
        run.end_time = time.time()
        run.status = "COMPLETED"
        if run.duration.unit == DurationUnit.UAMPS:
            run.uamps = run.duration.value
            run.seconds = run.duration.value * 90.0  # Approx 40 uA current
        elif run.duration.unit == DurationUnit.MINUTES:
            run.seconds = run.duration.value * 60.0
            run.uamps = run.seconds / 90.0
        else:
            run.seconds = run.duration.value
            run.uamps = run.seconds / 90.0
        self.history.append(run)
        self.active_run = None
        return run

    def stop_run(self) -> SimulatedRunInfo:
        """End run early, keeping data valid."""
        if self.active_run is None:
            raise RuntimeError("No active DAE run to stop")
        run = self.active_run
        run.end_time = time.time()
        run.status = "STOPPED"
        run.seconds = run.end_time - run.start_time
        run.uamps = run.seconds / 90.0
        self.history.append(run)
        self.active_run = None
        return run

    def abort_run(self) -> SimulatedRunInfo:
        """Abort run, invalidating data."""
        if self.active_run is None:
            raise RuntimeError("No active DAE run to abort")
        run = self.active_run
        run.end_time = time.time()
        run.status = "ABORTED"
        run.data_file = ""  # Data discarded
        self.history.append(run)
        self.active_run = None
        return run


class SimulatedRotationStage(DeviceParameter):
    """Simulated rotation stage / sample orientation angle (degrees)."""

    def __init__(self, name: str = "rotation_angle", unit: str = "deg", min_angle: float = -180.0, max_angle: float = 180.0) -> None:
        super().__init__(name=name, unit=unit)
        self.min_angle = min_angle
        self.max_angle = max_angle
        self.angle: float = 0.0

    def set(self, value: Any) -> DeviceStatus:
        ang = float(value)
        if not (self.min_angle <= ang <= self.max_angle):
            raise ValueError(f"Rotation angle {ang} {self.unit} outside safe bounds [{self.min_angle}, {self.max_angle}]")
        self.angle = ang
        return DeviceStatus(done=True, success=True)

    def read(self) -> Dict[str, Dict[str, Any]]:
        return {
            self.name: {
                "value": self.angle,
                "timestamp": time.time(),
            }
        }

    def describe(self) -> Dict[str, Dict[str, Any]]:
        return {
            self.name: {
                "source": f"SIM:{self.name}",
                "dtype": "number",
                "shape": [],
                "units": self.unit,
            }
        }

    def wait_for_stability(self, timeout: Optional[float] = None) -> bool:
        return True

    def stop(self) -> None:
        pass


class SimulatedPressureCell(DeviceParameter):
    """Simulated hydrostatic or gas pressure cell (bar)."""

    def __init__(self, name: str = "pressure", unit: str = "bar", max_pressure: float = 5000.0) -> None:
        super().__init__(name=name, unit=unit)
        self.max_pressure = max_pressure
        self.pressure: float = 1.0  # Atmospheric pressure
        self.tolerance: float = 0.5

    def set(self, value: Any) -> DeviceStatus:
        p = float(value)
        if not (0.0 <= p <= self.max_pressure):
            raise ValueError(f"Pressure {p} {self.unit} outside safe bounds [0.0, {self.max_pressure}]")
        self.pressure = p
        return DeviceStatus(done=True, success=True)

    def read(self) -> Dict[str, Dict[str, Any]]:
        return {
            self.name: {
                "value": self.pressure,
                "timestamp": time.time(),
            }
        }

    def describe(self) -> Dict[str, Dict[str, Any]]:
        return {
            self.name: {
                "source": f"SIM:{self.name}",
                "dtype": "number",
                "shape": [],
                "units": self.unit,
            }
        }

    def wait_for_stability(self, timeout: Optional[float] = None) -> bool:
        return True

    def stop(self) -> None:
        pass


class DeviceRegistry:
    """Holds available devices and parameter interfaces for an experiment session."""

    def __init__(self) -> None:
        self._devices: Dict[str, DeviceParameter] = {}
        self.dae: SimulatedDAE = SimulatedDAE()

    def register(self, device: DeviceParameter) -> None:
        self._devices[device.name] = device

    def get(self, name: str) -> Optional[DeviceParameter]:
        return self._devices.get(name)

    def all_devices(self) -> Dict[str, DeviceParameter]:
        return dict(self._devices)

    @classmethod
    def create_simulated_larmor(cls) -> DeviceRegistry:
        reg = cls()
        reg.dae = SimulatedDAE(instrument="LARMOR")
        reg.register(SimulatedSampleChanger("sample_position"))
        reg.register(SimulatedFurnace("temp_T", unit="C"))
        reg.register(SimulatedFurnace("temp_B", unit="C"))
        reg.register(SimulatedMagnet("magnetic_field", unit="T"))
        reg.register(SimulatedRotationStage("rotation_angle", unit="deg"))
        reg.register(SimulatedPressureCell("pressure", unit="bar"))
        return reg

    @classmethod
    def create_from_profile(cls, profile_dict: Dict[str, Any]) -> DeviceRegistry:
        inst_name = str(profile_dict.get("instrument_name", "LARMOR")).upper()
        reg = cls()
        reg.dae = SimulatedDAE(instrument=inst_name)
        reg.register(SimulatedSampleChanger("sample_position"))

        for rack in profile_dict.get("sample_racks", ("T", "B")):
            reg.register(SimulatedFurnace(f"temp_{rack}", unit="C"))

        if profile_dict.get("supports_magnet", True):
            reg.register(SimulatedMagnet("magnetic_field", unit="T"))

        if profile_dict.get("supports_rotation", True):
            reg.register(SimulatedRotationStage("rotation_angle", unit="deg"))

        if profile_dict.get("supports_pressure", True):
            reg.register(SimulatedPressureCell("pressure", unit="bar"))

        return reg
