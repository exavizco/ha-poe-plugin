"""exaviz.* actions and local port control on a real Home Assistant.

A patched local Cruiser (local_board.py) is set up; the ESP32 serial
command and `ip link` helpers are replaced by recorders, so each test
checks which hardware commands an action produced.
"""
from __future__ import annotations

from collections.abc import AsyncIterator
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.components.button import ButtonEntity
from homeassistant.components.switch import SwitchEntity
from homeassistant.core import Context
from homeassistant.exceptions import (
    HomeAssistantError,
    ServiceValidationError,
    Unauthorized,
)
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    setup_test_component_platform,
)

from custom_components.exaviz.const import DOMAIN
from custom_components.exaviz.switch import ExavizPoEPortSwitch

from .local_board import PORT_STATUS, patch_local_board


class Hardware:
    """Records ESP32 commands and ip link calls in order."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.esp32_error: Exception | None = None

    async def send(self, command: str) -> bool:
        if self.esp32_error:
            raise self.esp32_error
        self.calls.append(command)
        return True

    async def link(self, interface: str, action: str) -> bool:
        self.calls.append(f"{interface} {action}")
        return True


@pytest.fixture
async def local(hass) -> AsyncIterator[tuple[MockConfigEntry, AsyncMock, Hardware]]:
    """A loaded local Cruiser entry with recorded port hardware."""
    hardware = Hardware()
    stack, reader = patch_local_board()
    with stack, \
         patch.object(ExavizPoEPortSwitch, "_send_esp32_command", side_effect=hardware.send), \
         patch.object(ExavizPoEPortSwitch, "_run_ip_link", side_effect=hardware.link), \
         patch("custom_components.exaviz.button.RESET_POWER_OFF_SECONDS", 0):
        entry = MockConfigEntry(
            domain=DOMAIN, data={}, unique_id="exaviz_cruiser", entry_id="local_entry"
        )
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        yield entry, reader, hardware
        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()


async def action(hass, service: str, **data) -> None:
    await hass.services.async_call(DOMAIN, service, data, blocking=True)
    await hass.async_block_till_done()


# Port mapping on a Cruiser: poe0-3 are ESP32 PSE 1, poe4-7 are PSE 0.


async def test_turn_on_and_off_port_actions(hass, local):
    _entry, _reader, hw = local
    await action(hass, "turn_off_port", entity_id="switch.onboard_port1")
    await action(hass, "turn_on_port", entity_id="switch.onboard_port1")
    assert hw.calls == [
        "disable-port 1 1", "poe1 down",
        "poe1 up", "enable-port 1 1",
    ]


async def test_toggle_port_flips_the_current_state(hass, local):
    _entry, _reader, hw = local
    # In the fixture poe7 is disabled and poe0 is enabled.
    await action(hass, "toggle_port", entity_id="switch.onboard_port7")
    await action(hass, "toggle_port", entity_id="switch.onboard_port0")
    assert hw.calls == [
        "poe7 up", "enable-port 0 3",
        "disable-port 1 0", "poe0 down",
    ]


async def test_control_port_with_an_action_and_with_the_default(hass, local):
    _entry, _reader, hw = local
    await action(hass, "control_port", entity_id="switch.onboard_port4", action="turn_off")
    assert hw.calls == ["disable-port 0 0", "poe4 down"]
    hw.calls.clear()
    # No action given: toggle. poe7 starts disabled, so it is turned on.
    await action(hass, "control_port", entity_id="switch.onboard_port7")
    assert hw.calls == ["poe7 up", "enable-port 0 3"]
    hw.calls.clear()
    # And poe5 starts enabled, so it is turned off, not on.
    await action(hass, "control_port", entity_id="switch.onboard_port5")
    assert hw.calls == ["disable-port 0 1", "poe5 down"]


async def test_port_action_accepts_the_current_sensor_entity(hass, local):
    _entry, _reader, hw = local
    await action(hass, "turn_off_port", entity_id="sensor.onboard_port3_current")
    assert hw.calls == ["disable-port 1 3", "poe3 down"]


@pytest.mark.parametrize("sensor", ["onboard_port3_powered", "onboard_port3_plug"])
async def test_port_action_accepts_a_port_binary_sensor(hass, local, sensor):
    _entry, _reader, hw = local
    await action(hass, "turn_off_port", entity_id=f"binary_sensor.{sensor}")
    assert hw.calls == ["disable-port 1 3", "poe3 down"]


async def test_refresh_data_polls_loaded_entries_only(hass, local):
    _entry, reader, _hw = local
    # A second entry that never loaded has no coordinator to refresh.
    idle = MockConfigEntry(domain=DOMAIN, data={}, unique_id="idle", entry_id="idle")
    idle.add_to_hass(hass)
    polls = reader.await_count
    await action(hass, "refresh_data")
    assert reader.await_count == polls + 1


async def test_unexpected_switch_error_reaches_the_caller(hass, local):
    _entry, _reader, hw = local
    hw.esp32_error = RuntimeError("serial port vanished")
    with pytest.raises(
        HomeAssistantError,
        match="Could not enable PoE port onboard:7: serial port vanished",
    ):
        await hass.services.async_call(
            "switch", "turn_on", {"entity_id": "switch.onboard_port7"}, blocking=True
        )
    with pytest.raises(
        HomeAssistantError,
        match="Could not disable PoE port onboard:0: serial port vanished",
    ):
        await hass.services.async_call(
            "switch", "turn_off", {"entity_id": "switch.onboard_port0"}, blocking=True
        )


async def test_unexpected_reset_error_reaches_the_caller(hass, local):
    _entry, reader, hw = local
    hw.esp32_error = RuntimeError("serial port vanished")
    polls = reader.await_count
    with pytest.raises(
        HomeAssistantError,
        match="Could not reset PoE port onboard:2: serial port vanished",
    ):
        await hass.services.async_call(
            "button", "press", {"entity_id": "button.onboard_port2_reset"}, blocking=True
        )
    await hass.async_block_till_done()
    # The state is refreshed even though the reset failed.
    assert reader.await_count == polls + 1


@pytest.mark.parametrize(
    "entity_id",
    [
        "switch.onboard_port5",
        "sensor.onboard_port5_current",
        "binary_sensor.onboard_port5_powered",
        "binary_sensor.onboard_port5_plug",
    ],
)
async def test_reset_port_action_power_cycles_through_the_button(hass, local, entity_id):
    _entry, _reader, hw = local
    await action(hass, "reset_port", entity_id=entity_id)
    assert hw.calls == ["disable-port 0 1", "poe5 down", "poe5 up", "enable-port 0 1", "enable-port 0 1"]


@pytest.mark.parametrize("service", ["turn_off_port", "reset_port"])
async def test_port_action_on_a_missing_entity_is_a_validation_error(hass, local, service):
    """A target that does not exist is bad input (HA action-exceptions rule)."""
    _entry, _reader, hw = local
    with pytest.raises(ServiceValidationError, match="does not exist"):
        await action(hass, service, entity_id="switch.onboard_port99")
    assert hw.calls == []


@pytest.mark.parametrize(
    ("service", "target"),
    [("turn_off_port", "switch.onboard_port3"), ("reset_port", "button.onboard_port3_reset")],
)
async def test_port_action_on_an_unavailable_entity_is_an_error(hass, local, service, target):
    """HA would skip it quietly; the action says why nothing happened."""
    _entry, _reader, hw = local
    hass.states.async_set(target, "unavailable")
    with pytest.raises(HomeAssistantError, match="is unavailable") as err:
        await action(hass, service, entity_id="switch.onboard_port3")
    # Not the caller's mistake: the port exists but cannot act right now.
    assert not isinstance(err.value, ServiceValidationError)
    assert hw.calls == []


# --- Only Exaviz entities, with the caller's permissions --------------------


class KitchenSwitch(SwitchEntity):
    """A switch from another integration."""

    _attr_unique_id = "kitchen"
    _attr_name = "Kitchen"
    _attr_is_on = True

    def __init__(self) -> None:
        self.calls: list[str] = []

    async def async_turn_on(self, **kwargs) -> None:
        self.calls.append("on")

    async def async_turn_off(self, **kwargs) -> None:
        self.calls.append("off")


class KitchenResetButton(ButtonEntity):
    """A button from another integration named like a port's reset button."""

    _attr_unique_id = "kitchen_reset"
    _attr_name = "Kitchen reset"

    def __init__(self, calls: list[str]) -> None:
        self.calls = calls

    async def async_press(self) -> None:
        self.calls.append("press")


@pytest.fixture
async def kitchen(hass) -> KitchenSwitch:
    """switch.kitchen and button.kitchen_reset from the test platform.

    Set up before the Exaviz entry, which then joins the loaded components.
    """
    switch = KitchenSwitch()
    setup_test_component_platform(hass, "switch", [switch])
    setup_test_component_platform(hass, "button", [KitchenResetButton(switch.calls)])
    assert await async_setup_component(hass, "switch", {"switch": {"platform": "test"}})
    assert await async_setup_component(hass, "button", {"button": {"platform": "test"}})
    await hass.async_block_till_done()
    registry = er.async_get(hass)
    assert registry.async_get("switch.kitchen").platform == "test"
    assert registry.async_get("button.kitchen_reset").platform == "test"
    return switch


@pytest.mark.parametrize(
    ("service", "entity_id"),
    [
        ("turn_off_port", "switch.kitchen"),
        ("toggle_port", "switch.kitchen"),
        ("control_port", "switch.kitchen"),
        # A sensor id maps to the switch of the same name.
        ("turn_off_port", "sensor.kitchen_current"),
        ("reset_port", "switch.kitchen"),
    ],
)
async def test_port_action_refuses_a_switch_of_another_integration(
    hass, kitchen, local, service, entity_id
):
    _entry, _reader, hw = local
    with pytest.raises(ServiceValidationError, match="is not an Exaviz"):
        await action(hass, service, entity_id=entity_id)
    assert kitchen.calls == []
    assert hw.calls == []


class HallSwitch(SwitchEntity):
    """A switch from another integration with no unique id, so no registry entry."""

    _attr_name = "Hall"
    _attr_is_on = True

    def __init__(self) -> None:
        self.calls: list[str] = []

    async def async_turn_off(self, **kwargs) -> None:
        self.calls.append("off")


@pytest.fixture
async def hall(hass) -> HallSwitch:
    """switch.hall, set up before the Exaviz entry like `kitchen`."""
    switch = HallSwitch()
    setup_test_component_platform(hass, "switch", [switch])
    assert await async_setup_component(hass, "switch", {"switch": {"platform": "test"}})
    await hass.async_block_till_done()
    assert hass.states.get("switch.hall") is not None
    assert er.async_get(hass).async_get("switch.hall") is None
    return switch


async def test_port_action_refuses_a_switch_with_no_registry_entry(hass, hall, local):
    _entry, _reader, hw = local
    with pytest.raises(ServiceValidationError, match="is not an Exaviz"):
        await action(hass, "turn_off_port", entity_id="switch.hall")
    assert hall.calls == []
    assert hw.calls == []


async def test_port_action_runs_with_the_callers_permissions(
    hass, local, hass_admin_user, hass_read_only_user
):
    _entry, _reader, hw = local
    with pytest.raises(Unauthorized):
        await hass.services.async_call(
            DOMAIN, "turn_off_port", {"entity_id": "switch.onboard_port1"},
            blocking=True, context=Context(user_id=hass_read_only_user.id),
        )
    with pytest.raises(Unauthorized):
        await hass.services.async_call(
            DOMAIN, "reset_port", {"entity_id": "switch.onboard_port1"},
            blocking=True, context=Context(user_id=hass_read_only_user.id),
        )
    assert hw.calls == []
    # Positive control: an admin may.
    await hass.services.async_call(
        DOMAIN, "turn_off_port", {"entity_id": "switch.onboard_port1"},
        blocking=True, context=Context(user_id=hass_admin_user.id),
    )
    assert hw.calls == ["disable-port 1 1", "poe1 down"]


@pytest.mark.parametrize("service", ["turn_on_port", "turn_off_port", "reset_port"])
async def test_action_on_a_port_missing_from_the_poll_is_refused(hass, local, service):
    entry, reader, hw = local
    reader.return_value = {
        **PORT_STATUS, "poe2": {**PORT_STATUS["poe2"], "available": False}
    }
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    with pytest.raises(HomeAssistantError, match="is unavailable"):
        await action(hass, service, entity_id="switch.onboard_port2")
    assert hw.calls == []
    # Positive control: a port that still reads is switched.
    await action(hass, service, entity_id="switch.onboard_port3")
    assert hw.calls


@pytest.mark.parametrize(("total", "first_addon"), [(16, 8), (12, 4)])
@pytest.mark.parametrize(
    "service",
    ["turn_on_port", "turn_off_port", "toggle_port", "control_port", "reset_port"],
)
async def test_action_on_a_cruisers_addon_port_is_refused(hass, service, total, first_addon):
    """An add-on port's action must not reach a built-in port."""
    hw = Hardware()
    ports = [f"poe{i}" for i in range(total)]
    stack, reader = patch_local_board(onboard_ports=ports)
    reader.return_value = {
        name: {**PORT_STATUS["poe2"], "connected_device": None} for name in ports
    }
    with stack, \
         patch.object(ExavizPoEPortSwitch, "_send_esp32_command", side_effect=hw.send), \
         patch.object(ExavizPoEPortSwitch, "_run_ip_link", side_effect=hw.link), \
         patch("custom_components.exaviz.button.RESET_POWER_OFF_SECONDS", 0):
        entry = MockConfigEntry(
            domain=DOMAIN, data={}, unique_id="exaviz_cruiser", entry_id="with_addon"
        )
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        for port in range(first_addon, total):
            assert hass.states.get(f"switch.onboard_port{port}").state == "unavailable"
            assert hass.states.get(f"button.onboard_port{port}_reset").state == "unavailable"
            # Its readings stay.
            assert hass.states.get(f"sensor.onboard_port{port}_current").state == "4.5"
        with pytest.raises(HomeAssistantError, match="is unavailable"):
            await action(hass, service, entity_id=f"switch.onboard_port{first_addon}")
        assert hw.calls == []
        # Positive control: the last built-in port is still switched.
        await action(hass, service, entity_id=f"switch.onboard_port{first_addon - 1}")
        assert hw.calls
        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
