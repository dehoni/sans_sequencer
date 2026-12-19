"""Verification tests for Bluesky flyer interface and continuous scanning telemetry."""
from __future__ import annotations

import time

import pytest

from sans_sequencer.bluesky_devices import SimulatedMagnet
from sans_sequencer.bluesky_flyer import ContinuousScanFlyer, TimeSynchronisedTrajectory
from sans_sequencer.bluesky_models import ContinuousScanSpec


def test_time_synchronised_trajectory_interpolation() -> None:
    traj = TimeSynchronisedTrajectory("magnetic_field", "T")
    t0 = 1000.0
    traj.add_point(t0, 0.0)
    traj.add_point(t0 + 10.0, 1.0)
    traj.add_point(t0 + 20.0, 2.0)

    # In-between points linearly interpolate
    assert traj.interpolate_at(t0 + 5.0) == pytest.approx(0.5)
    assert traj.interpolate_at(t0 + 15.0) == pytest.approx(1.5)

    # Clamping at boundaries
    assert traj.interpolate_at(t0 - 5.0) == pytest.approx(0.0)
    assert traj.interpolate_at(t0 + 30.0) == pytest.approx(2.0)


def test_continuous_scan_flyer_lifecycle_and_collect() -> None:
    magnet = SimulatedMagnet(max_field=7.0)
    scan_spec = ContinuousScanSpec(
        parameter="magnetic_field",
        start=-0.5,
        stop=0.5,
        rate=0.02,
        unit="T",
    )

    flyer = ContinuousScanFlyer(device=magnet, scan_spec=scan_spec)

    # 1. Kickoff
    k_status = flyer.kickoff()
    assert k_status.done and k_status.success

    # 2. Complete
    c_status = flyer.complete()
    assert c_status.done and c_status.success

    # 3. Describe collect
    schema = flyer.describe_collect()
    assert "continuous_stream" in schema
    assert "magnetic_field" in schema["continuous_stream"]
    assert schema["continuous_stream"]["magnetic_field"]["units"] == "T"

    # 4. Collect
    events = list(flyer.collect())
    assert len(events) == 2
    assert events[0]["data"]["magnetic_field"] == -0.5
    assert events[1]["data"]["magnetic_field"] == 0.5
    assert events[0]["data"]["scan_rate"] == 0.02
