"""Verification tests for ISIS DAQ and hardware driver adapter."""
from __future__ import annotations

import pytest

from sans_sequencer.bluesky_devices import DeviceRegistry
from sans_sequencer.bluesky_isis_adapter import (
    IsisDaqAdapter,
    IsisHardwareParameter,
    create_isis_device_registry,
)
from sans_sequencer.bluesky_models import (
    AcquisitionSpec,
    Duration,
    DurationUnit,
    EnvironmentParameter,
    Measurement,
    MeasurementMode,
    MeasurementState,
)
from sans_sequencer.drivers.mock import MockDriver


def test_isis_hardware_parameter_bridge() -> None:
    driver = MockDriver()
    reg = create_isis_device_registry(driver, instrument="LARMOR")

    temp_t = reg.get("temp_T")
    assert temp_t is not None
    assert temp_t.read()["temp_T"]["value"] == 20.0

    status = temp_t.set(45.0)
    assert status.done and status.success
    assert temp_t.read()["temp_T"]["value"] == 45.0

    # Verify MockDriver received set_temperature call
    assert any(method == "set_temperature" and args == ("T", 45.0) for method, args in driver.call_trace)


def test_isis_daq_adapter_sans_and_trans_execution() -> None:
    driver = MockDriver()
    adapter = IsisDaqAdapter(driver=driver, instrument="LARMOR")

    # SANS Measurement
    meas_sans = Measurement(
        measurement_id="m-sans-1",
        mode=MeasurementMode.SANS,
        sample_name="Fe3O4",
        sample_uuid="uuid-fe-01",
        meas_id="cycle-uuid-01",
        background_uuid="bg-uuid-01",
        acquisition=AcquisitionSpec(duration=Duration(120.0, DurationUnit.SECONDS)),
        environment={"sample_position": EnvironmentParameter("sample_position", "A")},
        instrument_config={"sample_thickness": 1.5},
        metadata={"rack": "T"},
    )

    seg_sans = adapter.execute_acquisition(meas_sans)
    assert meas_sans.state == MeasurementState.COMPLETED
    assert len(seg_sans.run_numbers) == 1
    assert len(seg_sans.data_files) == 1
    assert seg_sans.data_files[0] == f"NDXLARMOR{seg_sans.run_numbers[0]:08d}.nxs"

    # Verify MockDriver call trace for run_sans with Mantid reduction tags
    sans_call = next((m, args) for m, args in driver.call_trace if m == "run_sans")
    assert sans_call[1][:5] == ("T", "A", Duration(120.0, DurationUnit.SECONDS), "Fe3O4_SANS", 1.5)
    assert sans_call[1][5] == "uuid-fe-01"
    assert sans_call[1][6] == "cycle-uuid-01"
    assert sans_call[1][7] == "bg-uuid-01"

    # TRANS Measurement
    meas_trans = Measurement(
        measurement_id="m-trans-1",
        mode=MeasurementMode.TRANS,
        sample_name="Fe3O4_Trans",
        sample_uuid="uuid-fe-01",
        meas_id="cycle-uuid-01",
        acquisition=AcquisitionSpec(duration=Duration(30.0, DurationUnit.SECONDS)),
        environment={"sample_position": EnvironmentParameter("sample_position", "A")},
        instrument_config={"sample_thickness": 1.5},
        metadata={"rack": "T"},
    )

    seg_trans = adapter.execute_acquisition(meas_trans)
    assert meas_trans.state == MeasurementState.COMPLETED

    trans_call = next((m, args) for m, args in driver.call_trace if m == "run_trans")
    assert trans_call[1][:5] == ("T", "A", Duration(30.0, DurationUnit.SECONDS), "Fe3O4_Trans_TRANS", 1.5)
    assert trans_call[1][5] == "uuid-fe-01"


def test_isis_daq_adapter_run_adoption() -> None:
    driver = MockDriver()
    adapter = IsisDaqAdapter(driver=driver, instrument="LARMOR")

    meas = Measurement(
        measurement_id="m-adopt",
        mode=MeasurementMode.SANS,
        sample_name="Adoption_Test",
        acquisition=AcquisitionSpec(duration=Duration(300.0, DurationUnit.SECONDS)),
    )

    run_info = {
        "run_number": 998877,
        "title": "Adoption_Test",
        "mode": "SANS",
        "duration": {"value": 300.0, "unit": "seconds"},
    }

    seg = adapter.adopt_running_acquisition(meas, run_info)
    assert meas.state == MeasurementState.COMPLETED
    assert seg.run_numbers == [998877]
    assert seg.data_files == ["NDXLARMOR00998877.nxs"]

    # Verify MockDriver call trace for adopt_run
    adopt_call = next((m, args) for m, args in driver.call_trace if m == "adopt_run")
    assert adopt_call[1][0]["run_number"] == 998877
