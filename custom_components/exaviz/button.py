"""PoE Button Platform for Exaviz Integration."""
from __future__ import annotations

import asyncio
import logging
from typing import Any

from homeassistant.components.button import ButtonEntity, ButtonDeviceClass
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import Event, HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .entity import ExavizPoEBaseEntity, async_setup_port_entities
from .coordinator import ExavizDataUpdateCoordinator
from .switch import (
    ExavizPoEPortSwitch,
    _ip_link_blocked,
    _ip_link_lock,
    _port_action_lock,
)
from .poe_readers import esp32_port_confirms
from .utils import translated_error

_LOGGER = logging.getLogger(__name__)

# One press at a time (Home Assistant's per-platform limit). A reset and a
# switch action on the same port also take turns, through _port_action_lock.
PARALLEL_UPDATES = 1

# How long a reset keeps the port's power off.
RESET_POWER_OFF_SECONDS = 3
# How long a cancelled reset waits before it sends the turn-on once more.
RESET_RETRY_SECONDS = 1

# How long Home Assistant's stop, or an unload of the entry, waits for a
# running reset, and then for a stuck one to turn the port back on once
# cancelled. A healthy reset takes the power-off wait plus a few serial
# writes (each capped at 7 s), reading the port's state back (normally one
# or two seconds, capped at 15 s) and `ip link` runs, which normally return
# at once. A reset whose `ip link` steps hang (each capped at 14 s, plus a
# wait for the port's turn) can outlast the first wait; it is then
# cancelled, and its cancel path turns the power on before any `ip link`
# and once more next to it. Both turn-ons fit in the second wait also when
# every write has to be killed (7 s each); reading back only adds to the log.
# A reset can first wait for a switch action or an earlier reset on the
# same port; one still waiting when the first wait ends is cancelled before
# it has cut the power, and sends nothing.
# The stop is held for at most twice this, inside Home Assistant's 100 s.
RESET_STOP_WAIT_SECONDS = 30


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up PoE button entities from a config entry."""
    coordinator: ExavizDataUpdateCoordinator = config_entry.runtime_data
    async_setup_port_entities(
        coordinator,
        config_entry,
        async_add_entities,
        lambda poe_set, port: [
            ExavizPoEPortResetButton(coordinator, poe_set, port, config_entry.entry_id)
        ],
    )


class ExavizPoEPortResetButton(ExavizPoEBaseEntity, ButtonEntity):
    """Button for resetting a PoE port."""

    def __init__(
        self,
        coordinator: ExavizDataUpdateCoordinator,
        poe_set: str,
        port_number: int,
        entry_id: str,
    ) -> None:
        """Initialize the PoE port reset button."""
        super().__init__(
            coordinator=coordinator,
            poe_set=poe_set,
            port_number=port_number,
            entry_id=entry_id,
            entity_type="button",
            entity_suffix="reset",
            entity_name_suffix="Reset",
        )
        self._cycles: set[asyncio.Task] = set()
        # Whether a cancel of the running cycle has to check the power: from
        # the disable-port on, until checked. Not after a write that will not
        # stop, which nothing may follow.
        self._check_power = False
        # The stop and an unload can both wait; only one cancels.
        self._finishing = asyncio.Lock()

    async def async_added_to_hass(self) -> None:
        """Hold Home Assistant's stop until a running reset is finished."""
        await super().async_added_to_hass()
        # Removed at the end of async_will_remove_from_hass, not with
        # async_on_remove: a stop during an unload must still wait.
        self._unsub_stop = self.hass.bus.async_listen(
            EVENT_HOMEASSISTANT_STOP, self._async_finish_cycle
        )

    async def _async_finish_cycle(self, _event: Event) -> None:
        """Hold the stop for running power cycles.

        Home Assistant waits for this listener while it stops, but not for
        a task that was already running when the stop began.
        """
        await self._async_finish_cycles()

    async def async_will_remove_from_hass(self) -> None:
        """Hold the entry's unload for running power cycles.

        Unload waits 10 s for the entry's tasks and then leaves them
        running, so a cycle stuck in `ip link` would keep the port off.
        """
        try:
            await self._async_finish_cycles()
        finally:
            self._unsub_stop()
        await super().async_will_remove_from_hass()

    async def _async_finish_cycles(self) -> None:
        """Wait for running power cycles, so the port is not left off.

        There can be more than one: a cancelled press frees the button for
        another. A cycle still running after the wait is cancelled here,
        while the caller still waits, so its cancel path has time to turn
        the port back on.
        """
        async with self._finishing:
            if not self._cycles:
                return
            _, stuck = await asyncio.wait(self._cycles, timeout=RESET_STOP_WAIT_SECONDS)
            if stuck:
                _LOGGER.warning(
                    "Reset of PoE port %s:%d is stuck; cancelling it to turn the port back on",
                    self._poe_set, self._port_number,
                )
                for cycle in stuck:
                    cycle.cancel()
                # Had its waits: the other caller (stop or unload) skips it.
                # Not `cycle.cancelling()`, which a timed-out serial write
                # inside the cycle also sets for a moment.
                self._cycles -= stuck
                await asyncio.wait(stuck, timeout=RESET_STOP_WAIT_SECONDS)

    @property
    def available(self) -> bool:
        """Unavailable on a read-only remote pairing and on add-on boards.

        Add-on boards are unavailable for the same reasons as their switches,
        except a remote Interceptor's add-on ports, which follow the pairing's
        scope.
        """
        if self._is_addon_board or not self.coordinator.can_control:
            return False
        return super().available

    @property
    def device_class(self) -> ButtonDeviceClass:
        """Return the device class."""
        return ButtonDeviceClass.RESTART

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return additional state attributes."""
        port_data = self._get_port_data()
        if not port_data:
            return None

        connected_device = port_data.get("connected_device")
        attrs: dict[str, Any] = {
            "port_number": self._port_number,
            "poe_set": self._poe_set,
            "status": port_data.get("status", "unknown"),
        }
        if connected_device:
            attrs["device_name"] = connected_device.get("name")
            attrs["device_type"] = connected_device.get("device_type")
        if self._is_addon_board:
            attrs["control_note"] = (
                "Reset not supported on the Cruiser's add-on board yet"
                if self._is_cruiser_addon_port
                else "Reset not supported "
                "(kernel driver lacks /proc/pse write interface)"
            )
            attrs["control_available"] = False
        return attrs

    async def async_press(self) -> None:
        """Press the button to reset the PoE port (power cycle).

        Onboard ports: power-cycles the TPS23861 port through the ESP32
        on /dev/pse, plus ip link down/up for the network. Add-on board ports
        are unavailable (see `available`), except a remote Interceptor's
        add-on ports, which follow the pairing's scope.
        """
        self._refuse_cruiser_addon_port()
        _LOGGER.info(
            "Resetting (power cycling) PoE port %s:%d",
            self._poe_set, self._port_number,
        )
        if self.coordinator.remote is not None:
            # The board runs the whole power cycle itself.
            await self.coordinator.async_port_action(
                self._port_number, "reset", self._poe_set
            )
            return
        if self._is_addon_board:
            raise translated_error(
                HomeAssistantError, "reset_not_supported",
                port=f"{self._poe_set}:{self._port_number}",
            )
        try:
            await self._reset_onboard_port()
        except HomeAssistantError:
            raise
        except Exception as ex:
            # Raise so the UI and automations see the failure.
            raise translated_error(
                HomeAssistantError, "reset_failed",
                port=f"{self._poe_set}:{self._port_number}", error=str(ex),
            ) from ex
        finally:
            await self.coordinator.async_request_refresh()

    async def _reset_onboard_port(self) -> None:
        """Power-cycle an onboard PoE port without rebooting the ESP32.

        Shielded, so a cancelled press (a restarted script, shutdown) still
        finishes the cycle, including the step that turns power back on. Nobody
        awaits a cancelled press, so the cycle then logs its own failure and
        refreshes the state once it is done.
        """
        # A config entry task: unloading the entry waits for it.
        cycle = self.coordinator.config_entry.async_create_task(
            self.hass,
            self._power_cycle_onboard_port(),
            f"reset PoE port {self._poe_set}:{self._port_number}",
        )
        self._cycles.add(cycle)
        cycle.add_done_callback(self._cycles.discard)
        try:
            await asyncio.shield(cycle)
        except asyncio.CancelledError:
            cycle.add_done_callback(self._after_cancelled_cycle)
            raise

    def _after_cancelled_cycle(self, cycle: asyncio.Future) -> None:
        """Report the outcome of a power cycle whose press was cancelled."""
        if not cycle.cancelled() and (err := cycle.exception()) is not None:
            _LOGGER.error(
                "Reset of PoE port %s:%d (press cancelled) failed: %s",
                self._poe_set, self._port_number, err,
            )
        self.hass.async_create_task(self.coordinator.async_request_refresh())

    async def _send_enable_port(self, pse_num: int, pse_port: int) -> bool:
        """Send enable-port twice, in case one is lost; True if one was written.

        On a port that is on, the command changes nothing. It is sent twice
        at once, not after a read-back or an `ip link` step, so nothing that
        hangs or is cancelled later can keep the port off. A cancelled write
        is killed; the runner cancels only once, so both commands still go
        out before the cancel is raised. A write that will not stop ends it:
        nothing may follow that one. After a cancel it is logged, and the
        cancel stays the outcome.
        """
        command = f"enable-port {pse_num} {pse_port}"
        cancel: asyncio.CancelledError | None = None
        sent = False
        writes_left = 2
        while writes_left:
            try:
                sent = await ExavizPoEPortSwitch._send_esp32_command(command) or sent
            except asyncio.CancelledError as err:
                if cancel is not None:
                    raise
                cancel = err
                writes_left = 2
                continue
            except HomeAssistantError as err:
                if cancel is None:
                    raise
                _LOGGER.error(
                    "Could not turn port poe%d back on: %s", self._port_number, err
                )
                self._check_power = False
                raise cancel
            writes_left -= 1
        if not sent:
            _LOGGER.error(
                "The write to turn port poe%d back on failed",
                self._port_number,
            )
        if cancel is not None:
            raise cancel
        return sent

    async def _restore_power(self, pse_num: int, pse_port: int) -> None:
        """Turn the port back on; raise if the ESP32 did not do it."""
        sent = await self._send_enable_port(pse_num, pse_port)
        if not await esp32_port_confirms(pse_num, pse_port, True, sent):
            raise translated_error(
                HomeAssistantError,
                "reset_port_not_enabled",
                port=f"poe{self._port_number}",
            )

    async def _check_power_after_cancel(self) -> None:
        """Send enable-port once more after a cancelled cycle, then read it back.

        Sent without a look first: on a port that is on it changes nothing,
        and a read can take longer than the stop waits. Nobody awaits a
        cancelled cycle, so a port that does not read as on is logged.
        """
        pse_num, pse_port = ExavizPoEPortSwitch._linux_port_to_esp32(
            self._port_number
        )
        # Not right behind the first two: what lost those may be over.
        await asyncio.sleep(RESET_RETRY_SECONDS)
        try:
            await self._send_enable_port(pse_num, pse_port)
        except HomeAssistantError as err:
            _LOGGER.error("Could not turn port poe%d back on: %s", self._port_number, err)
        else:
            if not await esp32_port_confirms(pse_num, pse_port, True, False):
                _LOGGER.error(
                    "Port poe%d may still be off after a cancelled reset",
                    self._port_number,
                )
        self._check_power = False

    async def _link_up_after_cancel(self, interface: str) -> None:
        """Leave the link up too: the switch reads a downed link as "off"."""
        try:
            for _ in range(2):  # a failed run is logged there
                if await ExavizPoEPortSwitch._run_ip_link(interface, "up"):
                    break
        except HomeAssistantError as err:
            # The cancel stays the outcome.
            _LOGGER.error("Reset of port %s was cancelled: %s", interface, err)

    async def _power_cycle_onboard_port(self) -> None:
        """Power-cycle the port, holding it against switch actions.

        A switch action on the port waits until the whole cycle is done,
        and the cycle waits for one already running, so a turn-off during
        the settle is not undone when the cycle turns the port back on.
        """
        async with _port_action_lock(f"poe{self._port_number}"):
            self._check_power = False
            try:
                await self._power_cycle_onboard_port_alone()
            except asyncio.CancelledError:
                if self._check_power:
                    await self._check_power_after_cancel()
                raise

    async def _power_cycle_onboard_port_alone(self) -> None:
        """disable-port → link down → settle → link up → enable-port.

        Both commands are read back, and enable-port is always sent twice.

        Bare chip 'reset' is forbidden (mass re-power of siblings). Once
        disable-port has returned, enable-port is always sent. A disable-port
        write that cannot be stopped raises at once and nothing follows it,
        since it may still land. An `ip link` that cannot be stopped raises
        the same way: enable-port still follows (the serial port is not
        involved), but no other `ip link`, so a stuck `down` cannot land
        after the `up`. Raises HomeAssistantError when the ESP32 did not act
        on a command, or the port does not end up powered with its link up.
        """
        interface = f"poe{self._port_number}"
        pse_num, pse_port = ExavizPoEPortSwitch._linux_port_to_esp32(
            self._port_number
        )
        # With the port's `ip link` turn held, so an `ip link` still being
        # stopped is recorded before the check.
        async with _ip_link_lock(interface):
            if await _ip_link_blocked(interface):
                # Its `ip link` steps would be refused: do not blip the power.
                raise translated_error(
                    HomeAssistantError, "reset_ip_link_not_ended", port=interface
                )
            self._check_power = True
            try:
                disabled = await ExavizPoEPortSwitch._send_esp32_command(
                    f"disable-port {pse_num} {pse_port}"
                )
            except asyncio.CancelledError:
                # Shutdown cancelled the cycle itself with the write in flight.
                # The write is stopped by now but may have landed, so turn the
                # port back on before stopping. (A write that will not stop
                # raises HomeAssistantError instead, and nothing follows it.)
                await self._send_enable_port(pse_num, pse_port)
                raise
        if not disabled:
            # A timed-out write may still have landed, so turn the port back
            # on to be sure; on a port that stayed on this changes nothing.
            # The port's state, not the writes, decides which error is true.
            sent = await self._send_enable_port(pse_num, pse_port)
            if not await esp32_port_confirms(pse_num, pse_port, True, sent):
                raise translated_error(
                    HomeAssistantError, "reset_port_not_enabled", port=interface
                )
            raise translated_error(
                HomeAssistantError, "port_not_disabled", port=interface
            )

        try:
            went_off = await esp32_port_confirms(pse_num, pse_port, False)
        except BaseException:  # a cancel included: the port is off by now
            await self._send_enable_port(pse_num, pse_port)
            raise
        if not went_off:
            # Sent in case it acts late; on a port that is on it changes nothing.
            await self._send_enable_port(pse_num, pse_port)
            raise translated_error(
                HomeAssistantError, "port_not_disabled", port=interface
            )

        try:
            await ExavizPoEPortSwitch._run_ip_link(interface, "down")
            _LOGGER.info(
                "Port %s power cut for reset, waiting %d seconds...",
                interface, RESET_POWER_OFF_SECONDS,
            )
            await asyncio.sleep(RESET_POWER_OFF_SECONDS)
            link_up = await ExavizPoEPortSwitch._run_ip_link(interface, "up")
        except asyncio.CancelledError:
            # Shutdown cancelled the wait. Power first; a write that will not
            # stop raises, and nothing follows it. Then check the power and
            # bring the link up at the same time, so that neither waits for
            # the other when one hangs: little time may be left.
            await self._send_enable_port(pse_num, pse_port)
            await asyncio.gather(
                self._check_power_after_cancel(), self._link_up_after_cancel(interface)
            )
            raise
        except Exception:
            # An `ip link` that would not stop. If the port stays off as
            # well, that error is raised instead, with this one as its context.
            await self._restore_power(pse_num, pse_port)
            raise
        await self._restore_power(pse_num, pse_port)
        if not link_up:
            raise translated_error(
                HomeAssistantError, "reset_link_not_up", port=interface
            )

        _LOGGER.info("Successfully reset PoE port %s", interface)
