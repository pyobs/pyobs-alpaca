import asyncio
from collections.abc import Callable
from typing import Any
from unittest.mock import AsyncMock

import pytest
from pyobs.utils import exceptions as exc
from pyobs.utils.enums import MotionStatus

import pyobs_alpaca.dome
from pyobs_alpaca import AlpacaDome

OPEN, CLOSED, OPENING, ERROR = 0, 1, 2, 4


class FakeDevice:
    """Alpaca dome whose shutter and azimuth only do what a test tells them to."""

    connected = True

    def __init__(self) -> None:
        self.shutter = CLOSED
        self.closes = True
        self.puts: list[str] = []

    async def get(self, name: str) -> Any:
        await asyncio.sleep(0)  # like the real request, let other tasks run
        return self.shutter

    async def put(self, name: str, **kwargs: Any) -> None:
        self.puts.append(name)
        if name == "OpenShutter":
            self.shutter = OPENING
        elif name == "CloseShutter" and self.closes:
            self.shutter = CLOSED


async def make_dome(status: MotionStatus) -> tuple[AlpacaDome, FakeDevice]:
    dome = AlpacaDome(server="localhost", port=11111, device_type="dome", device=0, az_offset=0.0)
    dome.comm.set_state = AsyncMock()  # type: ignore[method-assign]
    dome.comm.send_event = AsyncMock()  # type: ignore[method-assign]
    dome.is_weather_good = lambda: True  # type: ignore[method-assign]
    device = FakeDevice()
    dome._device = device  # type: ignore[assignment]
    await dome._change_motion_status(status)
    return dome, device


async def wait_for(condition: Callable[[], bool]) -> None:
    async with asyncio.timeout(5):
        while not condition():
            await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_park_aborts_hanging_init_and_closes_dome() -> None:
    dome, device = await make_dome(MotionStatus.PARKED)
    init = asyncio.create_task(dome.init())
    await wait_for(lambda: "OpenShutter" in device.puts)

    await asyncio.wait_for(dome.park(), 5)

    with pytest.raises(exc.InitAbortedError):
        await asyncio.wait_for(init, 1)
    assert "CloseShutter" in device.puts
    assert dome.motion_status() == MotionStatus.PARKED


@pytest.mark.asyncio
async def test_init_times_out(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pyobs_alpaca.dome, "MOTION_TIMEOUT", 0.1, raising=False)
    dome, _ = await make_dome(MotionStatus.PARKED)

    with pytest.raises(exc.InitError):
        await asyncio.wait_for(dome.init(), 5)
    assert dome.motion_status() == MotionStatus.UNKNOWN


@pytest.mark.asyncio
async def test_park_times_out_and_can_be_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pyobs_alpaca.dome, "MOTION_TIMEOUT", 0.1, raising=False)
    dome, device = await make_dome(MotionStatus.POSITIONED)
    device.shutter, device.closes = OPEN, False

    with pytest.raises(exc.ParkError):
        await asyncio.wait_for(dome.park(), 5)
    assert dome.motion_status() == MotionStatus.UNKNOWN

    device.closes = True
    monkeypatch.setattr(pyobs_alpaca.dome, "MOTION_TIMEOUT", 5.0, raising=False)
    await asyncio.wait_for(dome.park(), 5)
    assert dome.motion_status() == MotionStatus.PARKED


@pytest.mark.asyncio
async def test_park_can_be_retried_after_unexpected_error() -> None:
    dome, device = await make_dome(MotionStatus.POSITIONED)
    device.put = AsyncMock(side_effect=OSError("network down"))  # type: ignore[method-assign]

    with pytest.raises(OSError):
        await dome.park()
    assert dome.motion_status() == MotionStatus.UNKNOWN


@pytest.mark.asyncio
async def test_init_raises_on_shutter_error() -> None:
    dome, device = await make_dome(MotionStatus.PARKED)
    init = asyncio.create_task(dome.init())
    await wait_for(lambda: "OpenShutter" in device.puts)
    device.shutter = ERROR

    with pytest.raises(exc.InitError):
        await asyncio.wait_for(init, 5)
    assert dome.motion_status() == MotionStatus.UNKNOWN


@pytest.mark.asyncio
async def test_move_times_out_and_same_target_can_be_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pyobs_alpaca.dome, "MOTION_TIMEOUT", 0.1, raising=False)
    dome, device = await make_dome(MotionStatus.POSITIONED)

    with pytest.raises(exc.MoveError):
        await asyncio.wait_for(dome.move_altaz(45.0, 90.0), 5)
    assert dome.motion_status() == MotionStatus.UNKNOWN

    await dome._change_motion_status(MotionStatus.POSITIONED)
    monkeypatch.setattr(pyobs_alpaca.dome, "MOTION_TIMEOUT", 5.0, raising=False)
    dome._azimuth = 90.0
    await asyncio.wait_for(dome.move_altaz(45.0, 90.0), 5)
    assert device.puts.count("SlewToAzimuth") == 2


@pytest.mark.asyncio
async def test_park_ends_running_move_and_target_is_forgotten() -> None:
    dome, device = await make_dome(MotionStatus.POSITIONED)
    move = asyncio.create_task(dome.move_altaz(45.0, 90.0))
    await wait_for(lambda: "SlewToAzimuth" in device.puts)

    await asyncio.wait_for(dome.park(), 5)

    with pytest.raises(InterruptedError):
        await asyncio.wait_for(move, 2)
    assert dome.motion_status() == MotionStatus.PARKED
    assert dome._set_az is None
