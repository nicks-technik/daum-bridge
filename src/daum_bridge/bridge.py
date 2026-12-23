"""The bridge between the Daum cockpit and a training app.

:class:`DaumBridge` owns one serial connection to the Daum 8008 TRS and exposes
what a training app needs: a state snapshot, a target power (ERG), a gear and a
resistance level. The heavy lifting is delegated to three collaborators so this
module stays about *coordinating* them:

* :mod:`daum_bridge.serial` — the RS232 protocol and the state object;
* :class:`~daum_bridge.ride_recorder.RideRecorder` — ride statistics and
  trackpoints, i.e. everything needed to export a finished ride;
* :mod:`daum_bridge.gears` — the pure gear / resistance / grade translation;
* :mod:`daum_bridge.backends` — BLE FTMS and ANT+ FE-C transports;
* :mod:`daum_bridge.inputs` — physical gear-shift buttons.

A background thread polls the cockpit, updates :attr:`state` and notifies the
registered callbacks. Backends (BLE/ANT+) run their own loops and call the
control methods below when the app requests a change.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from pathlib import Path
from typing import Callable, Optional

from . import gears, sim
from .numbers import as_float, maybe_float, maybe_int
from .ride_recorder import RideRecorder
from .serial.daum import DaumProtocol, DaumState
from .serial.port import auto_detect_daum_port, open_serial

log = logging.getLogger(__name__)

#: Smoothing factor for the cockpit's integer speed in simulation mode. Drag
#: grows with the cube of speed, so a single 1 km/h step can swing the target
#: by tens of watts; an exponential moving average keeps the brake calm.
SIM_SPEED_ALPHA = 0.35
#: Maximum change of the simulated target per update. One misread frame could
#: otherwise slam the brake from ~25 W to several hundred watts in one poll.
SIM_MAX_STEP_W = 50


class DaumBridge:
    #: Kept as aliases so code that referenced the class attributes directly
    #: still works; the recorder is the single source of truth for the values.
    SAMPLE_INTERVAL = RideRecorder.SAMPLE_INTERVAL
    MAX_SAMPLES = RideRecorder.MAX_SAMPLES

    def __init__(self, config):
        self.config = config

        # --- serial connection -------------------------------------------
        self.serial_port = None
        self.protocol: Optional[DaumProtocol] = None
        self.state = DaumState()
        self._running = False
        self._thread: Optional[threading.Thread] = None
        self._callbacks: list = []
        self._consecutive_errors = 0
        self._last_reconnect = 0.0
        self._serial_connected_time = None

        # --- training-app connection (FTMS over BLE / ANT+ FE-C) ---------
        self._ble_backend = None
        self._ble_loop = None
        self._ble_thread = None
        self._ant_backend = None
        #: BLE heart-rate belt read by the bridge (central role), so the value
        #: reaches the ride file even when the app uses the belt itself.
        self._hr_backend = None
        self._heart_rate_source = "serial"
        #: True while a training app (MyWhoosh/Zwift, i.e. an FTMS client) is
        #: attached. Written by the BLE backend when notifications start and
        #: cleared when the client disconnects. The private attribute is exposed
        #: through the ``_app_connected`` property below, which also records the
        #: connection time so read-only endpoints never have to mutate state.
        self.__app_connected = False
        self._app_connected_time = None

        # --- load control (ERG target, gear, resistance/grade) -----------
        self._target_watt = 0
        self._target_gear = 1
        self._target_resistance_pct = 0.0
        self._target_grade_pct: Optional[float] = None
        self._erg_control_granted = False
        self._last_target_set = 0.0
        self._erg_retry_count = 0
        self._last_erg_attempt = 0.0
        #: Simulation ("free ride") mode: the app sends a grade, the bridge
        #: turns it into a target power (see :mod:`daum_bridge.sim`).
        self._sim_active = False
        self._sim_watt = 0
        self._last_sim_apply = 0.0
        #: Environmental conditions sent by the app while free riding. Wind is
        #: part of the power model; ``crr``/``cw`` replace the configured
        #: defaults when the app supplies plausible values. Cleared when ERG or
        #: resistance takes over so stale conditions cannot linger.
        self._sim_wind_mps = 0.0
        self._sim_crr: Optional[float] = None
        self._sim_cw: Optional[float] = None
        self._sim_speed_smoothed = 0.0
        self._virtual_shifting_enabled = True
        #: True once the cockpit has been put back into manual program 0 with
        #: gear mode active (program 0 + ``set_Gear``). That is what makes the
        #: cockpit's buttons and jog wheel shift gears instead of changing the
        #: target power. Re-armed for every new serial connection.
        self._manual_mode_asserted = False
        #: When the bridge itself last sent a gear. Run data that still reports
        #: the previous gear for a moment must not look like a rider shift.
        self._last_gear_command = 0.0

        # --- ride recording ----------------------------------------------
        self._recorder = RideRecorder()

        # --- ride export (Strava / email) --------------------------------
        self._last_strava_result = None
        self._last_email_result = None
        self._strava_thread = None
        self._email_thread = None

        # --- handlebar shift buttons -------------------------------------
        self._inputs: list = []
        self._input_problems: list = []
        self._last_shift_source: Optional[str] = None
        self._last_shift_at = 0.0

        # --- diagnostics --------------------------------------------------
        self._start_time = time.time()
        self._logs: list = []

    # -- ride-recording compatibility views -------------------------------
    # Ride statistics live in :class:`RideRecorder`; these views keep the
    # attribute names that the web UI and the existing tests use.

    @property
    def _app_connected(self) -> bool:
        """Whether a training app is currently attached over BLE/ANT+."""
        return self.__app_connected

    @_app_connected.setter
    def _app_connected(self, value: bool) -> None:
        """Track when the app connected, not when somebody first asked."""
        connected = bool(value)
        if connected and not self.__app_connected:
            self._app_connected_time = time.time()
        elif not connected:
            self._app_connected_time = None
        self.__app_connected = connected

    @property
    def _ride_history(self) -> list:
        return self._recorder.history

    @property
    def _current_ride(self):
        return self._recorder.current_ride

    @property
    def _ride_paused(self) -> bool:
        return self._recorder.paused

    @_ride_paused.setter
    def _ride_paused(self, value: bool) -> None:
        self._recorder.paused = bool(value)

    def add_state_callback(self, cb: Callable[[DaumState], None]):
        self._callbacks.append(cb)

    def _notify(self):
        for cb in self._callbacks:
            try:
                cb(self.state)
            except Exception as e:
                log.debug("Callback error: %s", e)
        try:
            self._update_ride_stats()
        except Exception:
            pass

    def _update_ride_stats(self):
        """Feed the current state into the ride recorder.

        This is also where the recording lifecycle lives: recording starts when
        the cockpit connects, ends when it disconnects, and stays quiet while a
        ride was finished manually (see :meth:`finish_current_ride`).
        """
        try:
            connected = bool(getattr(self.state, "connected", False))
            if not connected:
                # Re-arm recording for the next session after a manual finish.
                self._ride_paused = False
            if self._ride_paused:
                return
            if self._recorder.current_ride is None:
                if not connected:
                    return
                self._start_ride()
            if not connected:
                self.finish_ride()
                return
            self._recorder.update(self.state, time.time())
        except Exception:
            pass

    def _start_ride(self):
        """Start a new ride recording (kept because resume/notify both use it)."""
        self._recorder.start(time.time())

    def finish_ride(self) -> Optional[dict]:
        """Finish and persist the current ride. Safe to call repeatedly."""
        ride = self._recorder.build_ride(time.time())
        if ride is None:
            return None

        # The web UI only needs aggregates; keep the samples out of memory.
        summary = {key: value for key, value in ride.items() if key != "samples"}
        summary["sample_count"] = len(ride["samples"])
        try:
            from . import history
            ride["id"] = history.save_ride(ride)
            summary["id"] = ride["id"]
            self._export_ride_tcx(ride)
        except Exception as e:
            log.warning("Could not save ride history: %s", e)
        ride["id"] = ride.get("id") or summary.get("id")
        self._recorder.remember(summary)
        log.info(
            "Ride finished: %.1f km, %.0f W avg, %.0f kJ, %d samples",
            summary["distance"], summary["avg_power"], summary["work_kj"], summary["sample_count"],
        )
        self._maybe_auto_upload_strava(ride)
        self._maybe_email_ride(ride)
        return ride

    def _export_ride_tcx(self, ride: dict) -> Optional[Path]:
        """Write ``rides/<id>.tcx`` next to the JSON (ready for manual upload)."""
        ride_id = ride.get("id")
        if not ride_id:
            return None
        try:
            from . import history
            from .integrations.tcx import build_tcx
            target = history.rides_dir() / f"{ride_id}.tcx"
            target.write_text(build_tcx(ride), encoding="utf-8")
            log.info("Exported TCX %s", target)
            return target
        except Exception as e:
            log.warning("Could not export TCX for %s: %s", ride_id, e)
            return None

    def finish_current_ride(self) -> Optional[dict]:
        """Finish the ride now and pause recording until resumed or reconnected.

        Used by the web UI: stopping a workout should not require stopping the
        bridge. Recording restarts automatically after a serial disconnect or
        when :meth:`resume_ride_recording` is called.
        """
        ride = self.finish_ride()
        if ride is not None:
            self._ride_paused = True
        return ride

    def resume_ride_recording(self) -> None:
        """Start a new ride immediately after a manual finish."""
        self._ride_paused = False
        if getattr(self.state, "connected", False) and self._current_ride is None:
            self._start_ride()

    def upload_ride_to_strava(
        self,
        ride: dict,
        name: Optional[str] = None,
        description: Optional[str] = None,
    ) -> dict:
        """Upload ``ride`` to Strava using the configured credentials."""
        from .integrations.strava import StravaClient
        strava_cfg = getattr(self.config, "strava", None)
        if strava_cfg is None:
            return {"ok": False, "error": "Strava is not configured"}
        try:
            client = StravaClient.from_config(strava_cfg)
            result = client.upload_ride(
                ride,
                name=name,
                description=description,
                private=bool(getattr(strava_cfg, "private", False)),
            )
        except Exception as e:
            log.exception("Strava upload failed")
            result = {"ok": False, "error": str(e)}
        self._last_strava_result = result
        return result

    def _maybe_auto_upload_strava(self, ride: dict):
        strava_cfg = getattr(self.config, "strava", None)
        if not strava_cfg or not getattr(strava_cfg, "auto_upload", False):
            return
        self._strava_thread = threading.Thread(
            target=self.upload_ride_to_strava,
            args=(ride,),
            daemon=True,
            name="strava-upload",
        )
        self._strava_thread.start()

    def email_ride(self, ride: dict, to: Optional[str] = None) -> dict:
        """Email ``ride`` as a TCX attachment using the configured SMTP server."""
        from .integrations.emailer import send_ride_email
        email_cfg = getattr(self.config, "email", None)
        try:
            result = send_ride_email(ride, email_cfg, to=to)
        except Exception as e:
            log.exception("Email send failed")
            result = {"ok": False, "error": str(e)}
        self._last_email_result = result
        return result

    def _maybe_email_ride(self, ride: dict):
        email_cfg = getattr(self.config, "email", None)
        if not email_cfg or not getattr(email_cfg, "auto_send", False):
            return
        self._email_thread = threading.Thread(
            target=self.email_ride,
            args=(ride,),
            daemon=True,
            name="ride-email",
        )
        self._email_thread.start()

    def connect(self):
        cfg = self.config.serial
        port = cfg.port or auto_detect_daum_port()
        if not port:
            raise RuntimeError("No serial port found")
        log.info("Opening serial port %s", port)
        try:
            self.serial_port = open_serial(port, cfg.baudrate, cfg.timeout, cfg.bytesize, cfg.parity, cfg.stopbits)
            self.protocol = DaumProtocol(self.serial_port, log_raw=getattr(self.config.logging, 'log_raw_frames', False))
            hr_cfg = getattr(self.config, "heart_rate", None)
            if hr_cfg is not None and getattr(hr_cfg, "enabled", False):
                # The frame has no documented HR offset; the parser's byte
                # guesses are noise and must not overwrite the BLE belt.
                self.protocol.ignore_heart_rate = True
                self._heart_rate_source = "ble"
        except Exception as e:
            log.error(f"Failed to open serial port {port}: {e}")
            raise
        # A freshly opened connection can be in any cockpit mode (the bike may
        # have been used in watt mode before); force manual gear mode once the
        # address is known, see ``_enter_manual_gear_mode``.
        self._manual_mode_asserted = False
        return self

    def start(self):
        if not self.protocol:
            self.connect()
        self._running = True
        self._thread = threading.Thread(target=self._run_loop, daemon=True)
        self._thread.start()
        log.info("Bridge started")
        # Start BLE backend if enabled
        try:
            if getattr(self.config, "ble", None) and getattr(self.config.ble, "enabled", False):
                from .backends.ble_ftms import BLEFTMSBackend
                self._ble_backend = BLEFTMSBackend(self, self.config)
                def _run_ble():
                    loop = asyncio.new_event_loop()
                    self._ble_loop = loop
                    asyncio.set_event_loop(loop)
                    try:
                        loop.run_until_complete(self._ble_backend.start())
                    except Exception as e:
                        log.error("BLE backend error: %s", e)
                    finally:
                        try:
                            loop.close()
                        except Exception:
                            pass
                self._ble_thread = threading.Thread(target=_run_ble, daemon=True)
                self._ble_thread.start()
        except Exception as e:
            log.warning("Failed to start BLE backend: %s", e)
        # Start the BLE heart-rate central (belt) if enabled
        try:
            hr_cfg = getattr(self.config, "heart_rate", None)
            if hr_cfg is not None and getattr(hr_cfg, "enabled", False):
                from .backends.hr_ble import HeartRateBackend
                self._hr_backend = HeartRateBackend(self, self.config)
                if not self._hr_backend.start():
                    log.warning(
                        "BLE heart rate requested but unavailable: %s",
                        self._hr_backend.last_error,
                    )
        except Exception as e:
            log.warning("Failed to start BLE heart rate: %s", e)
        # Start ANT+ backend if enabled
        try:
            if getattr(self.config, "ant", None) and getattr(self.config.ant, "enabled", False):
                from .backends.ant_fe import ANTFEBackend
                self._ant_backend = ANTFEBackend(self, self.config)
                try:
                    if not self._ant_backend.start():
                        log.warning(
                            "ANT+ FE-C requested but unavailable: %s",
                            self._ant_backend.last_error,
                        )
                except Exception as e:
                    log.warning("Failed to start ANT+ backend: %s", e)
        except Exception as e:
            log.debug("ANT+ backend not started: %s", e)
        # Start handlebar shift buttons (best effort; missing hardware is logged)
        self._start_inputs()

    def _start_inputs(self):
        """Start the configured handlebar shift buttons, if any."""
        try:
            from .inputs import build_inputs

            self._inputs, self._input_problems = build_inputs(self.config, self._on_input_shift)
        except Exception as e:
            self._inputs = []
            self._input_problems = [str(e)]
            log.warning("Shift inputs not started: %s", e)

    def _stop_inputs(self):
        """Stop all shift inputs (safe to call more than once)."""
        for item in self._inputs:
            try:
                item.stop()
            except Exception as e:
                log.debug("Could not stop shift input %s: %s", item, e)
        self._inputs = []

    def _on_input_shift(self, delta: int, source: str):
        """Callback used by the shift-button backends."""
        self.shift(delta, source)

    def input_status(self) -> dict:
        """Status of the physical shift buttons for the web UI/CLI."""
        cfg = getattr(self.config, "input", None)
        return {
            "enabled": bool(getattr(cfg, "enabled", False)),
            "backend": getattr(cfg, "backend", "none"),
            "shift_clears_erg": bool(getattr(cfg, "shift_clears_erg", True)),
            "active": [item.status() for item in self._inputs],
            "problems": list(self._input_problems),
            "last_source": self._last_shift_source,
            "last_shift_at": self._last_shift_at or None,
        }

    def stop(self):
        self._running = False
        self._stop_inputs()
        try:
            self.finish_ride()
        except Exception as e:
            log.debug("Could not finish ride on stop: %s", e)
        thread = getattr(self, "_strava_thread", None)
        if thread is not None and thread.is_alive():
            # Give an in-flight auto-upload a chance to finish on shutdown.
            thread.join(timeout=15)
        email_thread = getattr(self, "_email_thread", None)
        if email_thread is not None and email_thread.is_alive():
            # Give an in-flight auto-email a chance to finish on shutdown.
            email_thread.join(timeout=15)
        if self._thread:
            try:
                self._thread.join(timeout=2)
            except Exception:
                pass
        try:
            if self._hr_backend:
                self._hr_backend.stop()
        except Exception as e:
            log.debug("Heart-rate stop error: %s", e)
        try:
            if self._ble_backend:
                stop_coro = self._ble_backend.stop()
                if self._ble_loop and self._ble_loop.is_running():
                    try:
                        fut = asyncio.run_coroutine_threadsafe(stop_coro, self._ble_loop)
                        fut.result(timeout=5)
                    except Exception as e:
                        log.debug("BLE stop error: %s", e)
                else:
                    # The BLE thread is already gone; avoid an un-awaited coroutine.
                    stop_coro.close()
        except Exception as e:
            log.debug("BLE stop error: %s", e)
        try:
            if self._ant_backend:
                self._ant_backend.stop()
        except Exception as e:
            log.debug("ANT+ stop error: %s", e)
        try:
            if self.serial_port and hasattr(self.serial_port, 'is_open') and self.serial_port.is_open:
                self.serial_port.close()
        except Exception:
            pass
        log.info("Bridge stopped")

    def _run_loop(self):
        if not self.protocol:
            try:
                self.connect()
            except Exception as e:
                log.error(f"Initial connect failed: {e}")
        assert self.protocol is not None
        try:
            self.protocol.request_address()
        except Exception as e:
            log.debug(f"Initial address request error: {e}")
        last_run_data = 0.0
        last_addr_req = time.time()
        last_watt_apply = 0.0
        while self._running:
            try:
                # Read
                try:
                    data = self.protocol._read_available()
                    if data:
                        self.protocol.parse(data)
                        self.state = self.protocol.state
                        self._consecutive_errors = 0
                        self._notify()
                except Exception as e:
                    self._consecutive_errors += 1
                    log.debug(f"Serial read/parse error: {e}")
                # Discovery/reconnect
                if not getattr(self.protocol, '_address_found', False):
                    if time.time() - last_addr_req > 2.0:
                        try:
                            self.protocol.request_address()
                            last_addr_req = time.time()
                        except Exception as e:
                            log.debug(f"Address request error: {e}")
                            self._consecutive_errors += 1
                else:
                    if self._serial_connected_time is None:
                        self._serial_connected_time = time.time()
                    # Startup sequence from the reference implementation: program
                    # 0 followed by set_Gear turns the cockpit into gear mode, so
                    # its buttons / jog wheel shift gears instead of target power.
                    if not self._manual_mode_asserted:
                        self._manual_mode_asserted = True
                        self._enter_manual_gear_mode()
                    # Poll run data
                    if time.time() - last_run_data > getattr(self.config.bridge, 'poll_interval', 0.5):
                        try:
                            self.protocol.request_run_data()
                            self.protocol.request_person_data()
                            last_run_data = time.time()
                            self._consecutive_errors = 0
                        except Exception as e:
                            log.debug(f"Run data request error: {e}")
                            self._consecutive_errors += 1
                    # Simulation mode: speed + grade -> target power. The brake
                    # has no incline motor, so this is how terrain reaches it.
                    if self._sim_active:
                        self._sync_gear_from_cockpit()
                        self._apply_sim_power()
                    # Re-apply the target watt while ERG is active. Never at
                    # idle: sending ``set_Watt 0`` keeps the cockpit in watt
                    # mode, where it holds 25 W and ignores the gear buttons.
                    if self._target_watt > 0:
                        interval = 0.4 if self._erg_control_granted else 0.8
                        if time.time() - last_watt_apply > interval:
                            try:
                                if self._target_watt > 0 and not self._erg_control_granted and time.time() - self._last_erg_attempt > 3.0 and self._erg_retry_count < 5:
                                    try:
                                        if hasattr(self.protocol, 'set_program'):
                                            self.protocol.set_program(1)
                                    except Exception:
                                        pass
                                    self._last_erg_attempt = time.time()
                                    self._erg_retry_count += 1
                                self.protocol.set_watt(self._target_watt)
                                self._last_target_set = time.time()
                                last_watt_apply = time.time()
                            except Exception as e:
                                log.debug(f"Re-apply watt error: {e}")
                # Health check & auto-reconnect
                if self._consecutive_errors > 15 and time.time() - self._last_reconnect > 3.0:
                    log.warning("Too many serial errors, attempting reconnect...")
                    try:
                        if self.serial_port and hasattr(self.serial_port, 'close'):
                            try:
                                self.serial_port.close()
                            except Exception:
                                pass
                    except Exception:
                        pass
                    self.protocol = None
                    self.serial_port = None
                    try:
                        self.connect()
                        if self.protocol:
                            try:
                                self.protocol.request_address()
                            except Exception:
                                pass
                        self._consecutive_errors = 0
                        self._last_reconnect = time.time()
                        log.info("Reconnected successfully")
                    except Exception as e:
                        log.error(f"Reconnect failed: {e}")
                        self._last_reconnect = time.time()
                time.sleep(0.01)
            except Exception as e:
                log.error("Bridge loop error: %s", e)
                self._consecutive_errors += 1
                time.sleep(getattr(self.config.bridge, 'reconnect_delay', 2.0))

    def set_target_watt(self, watts: int):
        self._target_watt = max(0, min(800, int(watts)))
        if self._target_watt > 0:
            self._last_erg_attempt = time.time()
            # ERG takes over: a previously requested resistance/grade no longer
            # describes the load, so drop it from the reported state.
            self._target_resistance_pct = 0.0
            self._target_grade_pct = None
            self._sim_active = False
            self._clear_sim_conditions()
            # Requesting a target power means the app controls load in ERG mode.
            self._erg_control_granted = True
        if self.protocol and getattr(self.protocol, '_address_found', False):
            try:
                self.protocol.set_watt(self._target_watt)
                self._last_target_set = time.time()
                if self._target_watt == 0:
                    # Releasing ERG must also leave watt mode, otherwise the
                    # cockpit keeps holding the last target power and ignores
                    # the gear buttons (manual program 0).
                    set_program = getattr(self.protocol, "set_program", None)
                    if callable(set_program):
                        set_program(0)
            except Exception as e:
                log.debug("set_watt error: %s", e)

    def shift(self, delta: int, source: str = "manual"):
        """Shift gears by ``delta`` steps (+1 harder, -1 easier).

        Handlebar buttons, the web UI and the CLI all go through here so they
        behave identically. When ``input.shift_clears_erg`` is enabled (the
        default) an active ERG target is released first: otherwise the cockpit
        keeps holding the last target power and the gear change has no effect
        on the load.
        """
        step = maybe_int(delta)
        if not step:
            return
        input_cfg = getattr(self.config, "input", None)
        if getattr(input_cfg, "shift_clears_erg", True) and (
            self._target_watt != 0 or self._erg_control_granted
        ):
            self.set_target_watt(0)
            self._erg_control_granted = False
        self.set_gear(self._target_gear + step)
        self._last_shift_source = str(source or "manual")
        self._last_shift_at = time.time()

    def shift_up(self):
        self.shift(1, "api")

    def shift_down(self):
        self.shift(-1, "api")

    @property
    def max_gear(self) -> int:
        """Highest usable gear (the Daum protocol accepts 1..28)."""
        return gears.clamp_max_gear(getattr(self.config.bridge, "max_gear", gears.DEFAULT_MAX_GEAR))

    def gear_to_resistance_percent(self, gear: int) -> float:
        """Map a Daum gear (1..max_gear) to a 0-100 % resistance level."""
        return gears.gear_to_resistance_percent(gear, self.max_gear)

    def resistance_to_gear(self, percent: float) -> int:
        """Map a 0-100 % resistance level to the nearest Daum gear."""
        return gears.resistance_to_gear(percent, self.max_gear)

    def set_resistance_percent(self, percent: float):
        """Apply a 0-100 % resistance level (FTMS/FE-C resistance mode).

        Resistance is emulated with the Daum gear, so ERG mode is left first:
        otherwise the cockpit keeps holding the last target power and gear
        changes have no effect. This also leaves simulation mode: an explicit
        resistance level replaces the grade-derived power.
        """
        pct = maybe_float(percent)
        if pct is None:
            return
        pct = max(0.0, min(100.0, pct))
        self._target_resistance_pct = round(pct, 1)
        self._target_grade_pct = None
        self._sim_active = False
        self._clear_sim_conditions()
        if self._target_watt != 0 or self._erg_control_granted:
            self.set_target_watt(0)
            self._erg_control_granted = False
        self._apply_gear(self.resistance_to_gear(pct))

    def set_grade_percent(self, grade: float, wind_mps=None, crr=None, cw=None):
        """Apply a road grade in percent (FTMS/FE-C simulation mode).

        The Daum has no incline motor, so the bridge simulates the load: the
        cockpit's own speed, the requested grade and the environment are turned
        into the power a rider would need to hold that speed. That power is sent
        as an ERG target. See :mod:`daum_bridge.sim`.

        ``wind_mps`` is the app's wind speed (positive = headwind), ``crr`` the
        rolling-resistance coefficient and ``cw`` the drag area (Cd * A). Apps
        send all three with the grade (FTMS 0x11); ``None`` keeps the value
        previously received (FE-C sends wind and grade in separate pages).

        A grade never selects a gear: gearing stays with the rider (cockpit
        buttons, web UI, app). Entering simulation re-asserts the current gear
        so the cockpit switches back to gear mode.
        """
        value = maybe_float(grade)
        if value is None:
            return
        self._update_sim_conditions(wind_mps=wind_mps, crr=crr, cw=cw)
        sim_cfg = getattr(self.config, "sim", None)
        value = max(-25.0, min(25.0, value))
        self._target_grade_pct = round(value, 2)
        if sim_cfg is not None and not getattr(sim_cfg, "enabled", True):
            # Simulation disabled: fall back to the historical gear mapping.
            self.set_resistance_percent(50.0 + value * 5.0)
            self._target_grade_pct = round(value, 2)
            return
        # Leaving ERG for simulation: the app now owns the load, but through
        # the grade instead of a fixed target.
        if self._target_watt != 0 or self._erg_control_granted:
            self.set_target_watt(0)
            self._erg_control_granted = False
        self._target_resistance_pct = 0.0
        entering_sim = not self._sim_active
        self._sim_active = True
        if entering_sim:
            # ``set_Watt`` leaves the cockpit in watt mode. Re-assert manual
            # gear mode so the rider can shift on the bike while the grade is
            # translated into brake power here.
            log.info("Free ride: simulation active (grade %.1f %%)", value)
            self._enter_manual_gear_mode()
        self._apply_sim_power()

    def set_sim_conditions(self, *, wind_mps=None, crr=None, cw=None):
        """Update wind / surface conditions without changing the grade.

        Needed for ANT+ FE-C, where wind (page 50) and grade (page 51) arrive in
        separate pages, and for any app that updates only the environment.
        Applies immediately when simulation is already running.
        """
        self._update_sim_conditions(wind_mps=wind_mps, crr=crr, cw=cw)
        if self._sim_active and self._target_grade_pct is not None:
            self._apply_sim_power()

    def _update_sim_conditions(self, *, wind_mps=None, crr=None, cw=None):
        """Store app-provided environment values, ignoring implausible ones.

        A missing field (``None``) keeps the previous value. Values outside a
        physically plausible window are dropped: some apps fill unused fields
        with 0, and adopting ``cw = 0`` would remove air drag from the model.
        """
        if wind_mps is not None:
            wind = as_float(wind_mps, 0.0)
            self._sim_wind_mps = max(-30.0, min(30.0, wind))
        if crr is not None:
            value = as_float(crr, -1.0)
            if 0.001 <= value <= 0.02:
                self._sim_crr = value
        if cw is not None:
            value = as_float(cw, -1.0)
            if 0.1 <= value <= 1.5:
                self._sim_cw = value

    def _clear_sim_conditions(self):
        """Forget app-provided wind/CRR/Cw when simulation is left."""
        self._sim_wind_mps = 0.0
        self._sim_crr = None
        self._sim_cw = None

    def _enter_manual_gear_mode(self):
        """Put the cockpit back into manual program 0 with gear mode active.

        Sending ``set_Prog 0`` and then ``set_Gear`` is the startup sequence of
        the reference implementation: it "forces the daum cockpit to change
        gears instead of power when using the buttons or the jog wheel". Until
        that happens the cockpit stays in watt mode, where the jog wheel only
        changes the target power and the gear is ignored.

        The gear reported by the cockpit is kept when available, so entering
        simulation does not jump to the bridge's default gear.
        """
        protocol = self.protocol
        if not (protocol and getattr(protocol, "_address_found", False)):
            return
        gear = maybe_int(getattr(self.state, "gear", 0))
        if not gear or gear < 1:
            gear = self._target_gear
        gear = max(1, min(self.max_gear, int(gear)))
        self._target_gear = gear
        try:
            set_program = getattr(protocol, "set_program", None)
            if callable(set_program):
                set_program(0)
            protocol.set_gear(gear)
            self._last_gear_command = time.time()
            log.debug("Cockpit switched to manual gear mode (gear %s)", gear)
        except Exception as e:
            log.debug("Could not enter manual gear mode: %s", e)

    def _sync_gear_from_cockpit(self):
        """Adopt a gear the rider shifted on the cockpit itself.

        In gear mode the cockpit reports its current gear in every run-data
        frame. During simulation that is the authoritative gear: it is the one
        the rider sees and the one that changes the reported speed (and thus
        the simulated power). Frames that still carry the gear the bridge sent
        are ignored for a moment, otherwise every bridge-side shift would be
        answered with the stale value.
        """
        if not self._sim_active:
            return
        if time.time() - self._last_gear_command < 1.5:
            return
        gear = maybe_int(getattr(self.state, "gear", 0))
        if not gear or gear < 1:
            return
        target = max(1, min(self.max_gear, gear))
        if target == self._target_gear:
            return
        log.info("Cockpit gear change: %s", target)
        self._target_gear = target
        self._last_shift_source = "cockpit"
        self._last_shift_at = time.time()
        if gear > target:
            # Shifted beyond bridge.max_gear: pull the cockpit back into range.
            self._apply_gear(target)

    def _apply_sim_power(self):
        """Recalculate and send the simulated target power.

        Called on every poll while simulation mode is active. The cockpit is
        only told about a change of at least 5 W (the protocol's resolution),
        so a steady ride does not flood the 9600 baud link.
        """
        sim_cfg = getattr(self.config, "sim", None)
        if sim_cfg is None or not getattr(sim_cfg, "enabled", True):
            return
        # At standstill there is nothing to simulate and sending set_Watt would
        # leave the cockpit in watt mode while the rider is not pedalling.
        if self.state.cadence <= 0:
            self._sim_speed_smoothed = 0.0
            return
        # Drag grows with the cube of speed, so smooth the cockpit's integer
        # speed before it feeds the model.
        speed = max(0.0, as_float(self.state.speed))
        if self._sim_speed_smoothed <= 0.0:
            self._sim_speed_smoothed = speed
        else:
            self._sim_speed_smoothed += SIM_SPEED_ALPHA * (speed - self._sim_speed_smoothed)
        watts = sim.simulated_power(
            self._sim_speed_smoothed,
            self._target_grade_pct or 0.0,
            rider_mass_kg=getattr(sim_cfg, "rider_mass_kg", 80.0),
            bike_mass_kg=getattr(sim_cfg, "bike_mass_kg", 9.0),
            crr=self._sim_crr if self._sim_crr is not None else getattr(sim_cfg, "crr", 0.004),
            cw=self._sim_cw if self._sim_cw is not None else getattr(sim_cfg, "cw", 0.51),
            max_grade_percent=getattr(sim_cfg, "max_grade_percent", 16.0),
            wind_mps=self._sim_wind_mps,
        )
        watts *= max(0.0, as_float(getattr(sim_cfg, "power_scale", 1.0), 1.0))
        target = sim.clamp_power(watts)
        # Slew-limit the brake so a single odd frame cannot slam it from ~25 W
        # to several hundred watts and back within one poll.
        if self._sim_watt > 0:
            target = max(
                self._sim_watt - SIM_MAX_STEP_W,
                min(self._sim_watt + SIM_MAX_STEP_W, target),
            )
        if abs(target - self._sim_watt) < 5 and time.time() - self._last_sim_apply < 2.0:
            return
        if not (self.protocol and getattr(self.protocol, "_address_found", False)):
            return
        try:
            self.protocol.set_watt(target)
            self._sim_watt = target
            self._last_sim_apply = time.time()
            self._last_target_set = time.time()
            log.debug(
                "SIM power: %.0f km/h, %.1f %%, wind %+.1f m/s -> %s W",
                self.state.speed,
                self._target_grade_pct or 0.0,
                self._sim_wind_mps,
                target,
            )
        except Exception as e:
            log.debug("SIM set_watt error: %s", e)

    def _apply_gear(self, gear: int):
        self._target_gear = max(1, min(self.max_gear, int(gear)))
        if self.protocol and getattr(self.protocol, '_address_found', False):
            try:
                self.protocol.set_gear(self._target_gear)
                self._last_gear_command = time.time()
                self._last_target_set = time.time()
            except Exception as e:
                log.debug("set_gear error: %s", e)

    def set_gear(self, gear: int):
        self._apply_gear(gear)
        if self._sim_active:
            # In simulation mode the gear is the terrain-neutral variable: it
            # changes the speed the cockpit reports, and the load follows from
            # the still-active grade. Keep the grade and recompute the power.
            self._apply_sim_power()
            return
        self._target_resistance_pct = self.gear_to_resistance_percent(self._target_gear)
        self._target_grade_pct = None
