import asyncio
import logging
import time
from collections.abc import Coroutine
from typing import Any

from pyobs.events import RoofClosingEvent, RoofOpenedEvent
from pyobs.interfaces import AltAzState, FitsHeaderEntry, IPointingAltAz, IReady, ReadyState
from pyobs.mixins import FollowMixin
from pyobs.modules import timeout
from pyobs.modules.roof import BaseDome
from pyobs.utils import exceptions as exc
from pyobs.utils.enums import MotionStatus
from pyobs.utils.parallel import event_wait, run_abortable
from pyobs.utils.threads import LockWithAbort

from .device import DEVICE_INIT_KWARGS, OBJECT_SHARED_KWARGS, AlpacaDevice

log = logging.getLogger("pyobs")

# ASCOM Alpaca ShutterState values (ICameraV3/IDomeV2 spec).
_SHUTTER_STATUS = {0: "OPEN", 1: "CLOSED", 2: "OPENING", 3: "CLOSING", 4: "ERROR"}

# seconds after which opening, closing or moving the dome is given up
MOTION_TIMEOUT = 300.0


class AlpacaDome(BaseDome, FollowMixin):
    __module__ = "pyobs_alpaca"

    def __init__(
        self,
        tolerance: float = 3,
        park_az: float = 180,
        az_offset: float = 180.0,
        follow: str | None = None,
        **kwargs: Any,
    ):
        """Initializes a new ASCOM Alpaca dome.

        Args:
            tolerance: Tolerance for azimuth.
            park_az: Azimuth for park position.
            az_offset: Azimuth offset in degrees added when converting from device azimuth to North-zero azimuth.
                Default 180 (South-zero, ASA Autoslew/Baader), use 0 for ASCOM North-zero drivers.
            follow: Name of other device (e.g. telescope) to follow.
        """
        super().__init__(
            motion_status_interfaces=["IDome"],
            device=follow,
            interval=10,
            tolerance=tolerance,
            mode=IPointingAltAz,
            only_follow_when_ready=False,
            **{k: v for k, v in kwargs.items() if k not in DEVICE_INIT_KWARGS},
        )

        # device
        self._device = self.add_child_object(
            AlpacaDevice, **{k: v for k, v in kwargs.items() if k in DEVICE_INIT_KWARGS | OBJECT_SHARED_KWARGS}
        )

        # store
        self._tolerance = tolerance
        self._park_az = park_az
        self._az_offset = az_offset

        # move locks
        self._lock_shutter = asyncio.Lock()
        self._abort_shutter = asyncio.Event()
        self._lock_move = asyncio.Lock()
        self._abort_move = asyncio.Event()

        # status
        self._shutter: int | None = None
        self._altitude = 0.0
        self._azimuth = 0.0
        self._set_az: float | None = None

        # start thread
        self.add_background_task(self._update_status)

    async def open(self) -> None:
        """Open module."""
        await BaseDome.open(self)
        await self._change_motion_status(MotionStatus.IDLE)
        await self.comm.set_state(IReady, ReadyState(ready=self._device.connected))

    async def _send_open_dome(self) -> None:
        """Send command to open dome."""
        try:
            await self._device.put("OpenShutter")
        except ConnectionError:
            await self._change_motion_status(MotionStatus.UNKNOWN)
            raise exc.InitError("Could not open dome.")

    async def _run_shutter_action(
        self, action: Coroutine[Any, Any, None], aborted: exc.PyobsError, timed_out: exc.PyobsError
    ) -> None:
        """Run a shutter action until it is done, gets aborted or times out."""
        try:
            await run_abortable(action, self._abort_shutter, MOTION_TIMEOUT, aborted=aborted, timed_out=timed_out)
        except (exc.InitAbortedError, exc.AbortedError):
            # the command that took over sets the status
            raise
        except Exception:
            # must not stay at INITIALIZING/PARKING, or the next call would return without doing anything
            await self._change_motion_status(MotionStatus.UNKNOWN)
            raise

    @timeout(300)
    async def init(self, **kwargs: Any) -> None:
        """Open dome."""

        if not self.is_weather_good():
            raise exc.InitError("Weather seems to be bad.")

        if self.motion_status() == MotionStatus.INITIALIZING:
            return

        async with LockWithAbort(self._lock_shutter, self._abort_shutter):
            await self._run_shutter_action(
                self._open_dome(),
                aborted=exc.InitAbortedError("Opening the dome was aborted by another command."),
                timed_out=exc.InitError(f"Dome did not open within {MOTION_TIMEOUT:.0f}s."),
            )

    async def _open_dome(self) -> None:
        """Open the shutter and wait until it is open."""
        log.info("Opening dome...")
        await self._change_motion_status(MotionStatus.INITIALIZING)

        await self._send_open_dome()
        time_attempt = time.time()

        status = None
        while status != 0:
            if status == 4:
                raise exc.InitError("Could not open dome.")

            await asyncio.sleep(1)
            try:
                status = await self._device.get("ShutterStatus")
                self._shutter = status
            except ConnectionError:
                raise exc.InitError("Could not open dome.")

            if time.time() - time_attempt > 10:
                await self._send_open_dome()
                time_attempt = time.time()

        log.info("Dome opened.")
        await self._change_motion_status(MotionStatus.POSITIONED)
        await self.comm.send_event(RoofOpenedEvent())

    async def _send_close_dome(self) -> None:
        """Send command to close dome."""
        try:
            await self._device.put("CloseShutter")
            await self._device.put("SlewToAzimuth", Azimuth=self._to_device_azimuth(self._park_az))
        except ConnectionError:
            await self._change_motion_status(MotionStatus.UNKNOWN)
            raise exc.ParkError("Could not close dome.")

    @timeout(300)
    async def park(self, **kwargs: Any) -> None:
        """Close dome."""

        if self.motion_status() == MotionStatus.PARKING:
            return

        async with LockWithAbort(self._lock_shutter, self._abort_shutter):
            # end a running azimuth move, without waiting for its lock, so it can never delay closing
            self._abort_move.set()
            self._set_az = None

            await self._run_shutter_action(
                self._close_dome(),
                aborted=exc.AbortedError("Closing the dome was aborted by another command."),
                timed_out=exc.ParkError(f"Dome did not close within {MOTION_TIMEOUT:.0f}s."),
            )

    async def _close_dome(self) -> None:
        """Close the shutter and wait until it is closed."""
        log.info("Closing dome...")
        await self._change_motion_status(MotionStatus.PARKING)
        await self.comm.send_event(RoofClosingEvent())

        await self._send_close_dome()
        time_attempt = time.time()

        status = None
        while status != 1:
            if status == 4:
                raise exc.ParkError("Could not close dome.")

            await asyncio.sleep(1)
            try:
                status = await self._device.get("ShutterStatus")
                self._shutter = status
            except ConnectionError:
                raise exc.ParkError("Could not close dome.")

            if time.time() - time_attempt > 10:
                await self._send_close_dome()
                time_attempt = time.time()

        log.info("Dome closed.")
        await self._change_motion_status(MotionStatus.PARKED)

    async def _move(self, az: float, abort: asyncio.Event) -> None:
        """Move the dome to the given azimuth."""
        target_az = float(az) % 360.0

        try:
            await self._device.put("SlewToAzimuth", Azimuth=self._to_device_azimuth(target_az))
        except ConnectionError:
            await self._change_motion_status(MotionStatus.UNKNOWN)
            raise exc.MoveError("Could not move dome.")

        log_timer = 0
        deadline = time.time() + MOTION_TIMEOUT
        while self._angular_distance(target_az, self._azimuth) > self._tolerance:
            if abort.is_set():
                raise InterruptedError("Moving dome aborted.")
            if time.time() > deadline:
                await self._change_motion_status(MotionStatus.UNKNOWN)
                raise exc.MoveError(f"Dome did not reach az={target_az:.2f} within {MOTION_TIMEOUT:.0f}s.")

            if log_timer == 0:
                log.info(
                    "Moving dome from current az=%.2f° to %.2f° (%.2f° left)...",
                    self._azimuth,
                    target_az,
                    self._angular_distance(target_az, self._azimuth),
                )
            log_timer = (log_timer + 1) % 10

            await event_wait(abort, 1)

        # aborted while arriving: the status now belongs to whoever aborted
        if abort.is_set():
            raise InterruptedError("Moving dome aborted.")

        log.info("Moved to az=%.2f.", target_az)

    @timeout(300)
    async def move_altaz(self, alt: float, az: float, **kwargs: Any) -> None:
        """Moves to given coordinates."""

        # do nothing if not ready
        bad_states = [
            MotionStatus.PARKED,
            MotionStatus.INITIALIZING,
            MotionStatus.PARKING,
            MotionStatus.ERROR,
            MotionStatus.UNKNOWN,
        ]
        if not self._device.connected or self.motion_status() in bad_states:
            return

        target_az = float(az) % 360.0
        if target_az == self._set_az:
            return
        self._set_az = target_az

        large_move = self._angular_distance(target_az, self._azimuth) > 2.0 * self._tolerance
        tracking = self.is_following and not large_move

        try:
            async with LockWithAbort(self._lock_move, self._abort_move):
                self._altitude = alt
                await self._change_motion_status(MotionStatus.TRACKING if tracking else MotionStatus.SLEWING)
                await self._move(target_az, self._abort_move)
                await self._change_motion_status(
                    MotionStatus.TRACKING if self.is_following else MotionStatus.POSITIONED
                )
        except BaseException:
            # not there, so the same target must not be ignored next time
            if self._set_az == target_az:
                self._set_az = None
            raise

    async def stop_motion(self, device: str | None = None, **kwargs: Any) -> None:
        """Stop the motion."""
        pass

    async def _update_status(self) -> None:
        """Update status from dome."""
        while True:
            try:
                self._azimuth = self._from_device_azimuth(await self._device.get("Azimuth"))
                await self.comm.set_state(IPointingAltAz, AltAzState(alt=self._altitude, az=self._azimuth))
            except ConnectionError:
                pass

            bad_states = [
                MotionStatus.PARKED,
                MotionStatus.INITIALIZING,
                MotionStatus.PARKING,
                MotionStatus.ERROR,
                MotionStatus.UNKNOWN,
            ]
            ready = self._device.connected and self.motion_status() not in bad_states
            await self.comm.set_state(IReady, ReadyState(ready=ready))

            await asyncio.sleep(2)

    def _from_device_azimuth(self, az: float) -> float:
        """Convert device azimuth to North-zero azimuth in [0, 360)."""
        return float(az + self._az_offset) % 360.0

    def _to_device_azimuth(self, az: float) -> float:
        """Convert North-zero azimuth to device azimuth in [0, 360)."""
        return float(az - self._az_offset) % 360.0

    @staticmethod
    def _angular_distance(az1: float, az2: float) -> float:
        """Shortest angular distance in degrees between two azimuths in [0, 180]."""
        return abs((az1 - az2 + 180.0) % 360.0 - 180.0)

    async def get_fits_header_before(
        self, namespaces: list[str] | None = None, **kwargs: Any
    ) -> dict[str, FitsHeaderEntry]:
        """Returns FITS header for the current status of this module.

        Args:
            namespaces: If given, only return FITS headers for the given namespaces.

        Returns:
            Dictionary containing FITS headers.
        """

        hdr = await BaseDome.get_fits_header_before(self, namespaces, **kwargs)

        shutter = _SHUTTER_STATUS.get(self._shutter, "UNKNOWN") if self._shutter is not None else "UNKNOWN"
        hdr["DOMESHUT"] = FitsHeaderEntry(shutter, "Dome shutter status")
        return hdr


__all__ = ["AlpacaDome"]
