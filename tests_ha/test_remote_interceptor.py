"""Remote Home Assistant support for Interceptor boards."""
from __future__ import annotations

import pytest
from homeassistant import config_entries
from homeassistant.exceptions import HomeAssistantError
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from custom_components.exaviz.const import DOMAIN
from tests.fake_board import case, make_interceptor

from .remote_helpers import remote_entry, start_remote
from .test_remote_runtime import poll, setup_remote

INT_SERIAL = "INT-TEST-0001"
CODE = "ABCD-EFGH"


def as_interceptor(board, ports=16, neutral_names=False, named=True):
    """Make the running fake board answer like an Interceptor."""
    fake = make_interceptor(ports, neutral_names, named)
    board.replies.update(fake.replies)
    board._public_board = fake._public_board
    board._authed_board = fake._authed_board
    return board


def interceptor_entry(board, **overrides):
    data = {"serial": INT_SERIAL, "board_type": "interceptor"}
    data.update(overrides)
    entry = remote_entry(board, **data)
    return entry


async def setup_interceptor(hass, board, ports=16, neutral_names=False, **overrides):
    as_interceptor(board, ports, neutral_names)
    entry = interceptor_entry(board, **overrides)
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


def posts(board):
    return [r.path for r in board.seen("POST") if "/poe/ports/" in r.path]


def expected_ids(ports):
    ids = set()
    for n in range(ports):
        b, i = divmod(n, 8)
        base = f"addon_{b}_port{i}"
        ids |= {
            f"switch.{base}",
            f"button.{base}_reset",
            f"sensor.{base}_current",
            f"binary_sensor.{base}_powered",
            f"binary_sensor.{base}_plug",
        }
    return ids


# --- pairing ---------------------------------------------------------------


@pytest.mark.parametrize("ports", [8, 16])
async def test_interceptor_pairs_over_the_network(hass, board, ports):
    as_interceptor(board, ports)
    result = await start_remote(hass, board.host, board.port)
    assert result["step_id"] == "fingerprint", result
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"confirm": True}
    )
    assert result["step_id"] == "pair"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"code": CODE}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Garage"
    assert result["result"].unique_id == INT_SERIAL
    assert result["data"]["board_type"] == "interceptor"
    assert result["data"]["serial"] == INT_SERIAL


async def test_interceptor_title_falls_back_to_board_type_and_serial(hass, board):
    as_interceptor(board, 8, named=False)
    result = await start_remote(hass, board.host, board.port)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"confirm": True}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"code": CODE}
    )
    assert result["title"] == f"Exaviz Interceptor {INT_SERIAL}"


@pytest.mark.parametrize("board_type", [None, "unknown", "other"])
async def test_other_board_types_are_still_refused(hass, board, board_type):
    reply = board.replies[("GET", "/api/v1/board")]
    reply = {"status": 200, "body": dict(reply["body"])}
    if board_type is None:
        del reply["body"]["board_type"]
    else:
        reply["body"]["board_type"] = board_type
    board.reply("GET", "/board", reply)
    result = await start_remote(hass, board.host, board.port)
    assert result["errors"] == {"base": "unsupported_board"}
    assert board.seen("POST", "/ha/pair") == []


# --- entities and devices --------------------------------------------------


@pytest.mark.parametrize("ports", [8, 16])
@pytest.mark.parametrize("neutral_names", [False, True])
async def test_interceptor_entities_match_local_interceptor_ids(
    hass, board, ports, neutral_names
):
    entry = await setup_interceptor(hass, board, ports, neutral_names)
    assert entry.state.value == "loaded"
    registry = er.async_get(hass)
    ids = {
        e.entity_id
        for e in er.async_entries_for_config_entry(registry, entry.entry_id)
        if e.entity_id.split(".")[0] in ("switch", "button") or "_port" in e.entity_id
    }
    port_ids = {i for i in ids if "_port" in i}
    assert port_ids == expected_ids(ports)
    assert not any(".onboard_" in i for i in port_ids)
    # Readings arrive for both add-on boards.
    assert hass.states.get("sensor.addon_0_port0_current").state == "4.897"
    if ports == 16:
        assert hass.states.get("sensor.addon_1_port7_current").state == "4.897"
        assert (
            hass.states.get("binary_sensor.addon_1_port1_powered").attributes["status"]
            == "searching"
        )


async def test_interceptor_devices(hass, board):
    entry = await setup_interceptor(hass, board, 16)
    devices = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
    names = sorted(d.name for d in devices)
    assert "Exaviz Interceptor" in names
    assert "Exaviz ADDON_0 Switch" in names
    assert "Exaviz ADDON_1 Switch" in names
    board_device = next(d for d in devices if d.name == "Exaviz Interceptor")
    assert board_device.model == "Interceptor Carrier Board"
    assert hass.states.get("sensor.board_status").attributes["board_type"] == (
        "interceptor"
    )


async def test_interceptor_has_no_zigbee_entities(hass, board):
    entry = await setup_interceptor(hass, board, 16)
    registry = er.async_get(hass)
    ids = [
        e.entity_id for e in er.async_entries_for_config_entry(registry, entry.entry_id)
    ]
    assert "sensor.zigbee_radio" not in ids
    assert "binary_sensor.zigbee_coordinator" not in ids
    assert hass.states.get("sensor.zigbee_radio") is None


async def test_remote_cruiser_still_has_zigbee_radio(hass, board):
    await setup_remote(hass, board)
    assert hass.states.get("sensor.zigbee_radio") is not None


# --- control ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("entity", "service", "path"),
    [
        ("switch.addon_0_port0", "turn_off", "/api/v1/poe/ports/0/0/disable"),
        ("switch.addon_0_port7", "turn_off", "/api/v1/poe/ports/0/7/disable"),
        ("switch.addon_0_port3", "turn_on", "/api/v1/poe/ports/0/3/enable"),
        ("switch.addon_1_port0", "turn_off", "/api/v1/poe/ports/1/0/disable"),
        ("switch.addon_1_port2", "turn_on", "/api/v1/poe/ports/1/2/enable"),
        ("switch.addon_1_port7", "turn_off", "/api/v1/poe/ports/1/7/disable"),
        ("button.addon_0_port5_reset", "press", "/api/v1/poe/ports/0/5/reset"),
        ("button.addon_1_port4_reset", "press", "/api/v1/poe/ports/1/4/reset"),
    ],
)
async def test_control_addresses_pse_and_index(hass, board, entity, service, path):
    await setup_interceptor(hass, board, 16)
    domain = entity.split(".")[0]
    await hass.services.async_call(
        domain, service, {"entity_id": entity}, blocking=True
    )
    await hass.async_block_till_done()
    assert posts(board) == [path]


async def test_control_with_fallback_names_uses_pse_and_index(hass, board):
    await setup_interceptor(hass, board, 16, neutral_names=True)
    await hass.services.async_call(
        "switch", "turn_on", {"entity_id": "switch.addon_1_port3"}, blocking=True
    )
    assert posts(board) == ["/api/v1/poe/ports/1/3/enable"]


async def test_services_reach_interceptor_ports(hass, board):
    await setup_interceptor(hass, board, 16)
    await hass.services.async_call(
        DOMAIN, "turn_off_port", {"entity_id": "switch.addon_1_port1"}, blocking=True
    )
    await hass.services.async_call(
        DOMAIN,
        "reset_port",
        {"entity_id": "sensor.addon_0_port6_current"},
        blocking=True,
    )
    await hass.async_block_till_done()
    assert posts(board) == [
        "/api/v1/poe/ports/1/1/disable",
        "/api/v1/poe/ports/0/6/reset",
    ]


async def test_eight_port_interceptor_control(hass, board):
    await setup_interceptor(hass, board, 8)
    assert hass.states.get("switch.addon_1_port0") is None
    state = hass.states.get("switch.addon_0_port6")
    assert state.state != "unavailable"
    assert "control_available" not in state.attributes
    await hass.services.async_call(
        "switch", "turn_off", {"entity_id": "switch.addon_0_port6"}, blocking=True
    )
    assert posts(board) == ["/api/v1/poe/ports/0/6/disable"]


async def test_control_scope_switches_are_available(hass, board):
    await setup_interceptor(hass, board, 16)
    for entity in ("switch.addon_0_port1", "switch.addon_1_port1"):
        assert hass.states.get(entity).state != "unavailable"
    for entity in ("button.addon_0_port1_reset", "button.addon_1_port1_reset"):
        assert hass.states.get(entity).state != "unavailable"


async def test_read_scope_is_read_only(hass, board):
    entry = await setup_interceptor(hass, board, 16, scope="read")
    for n in range(8):
        for b in (0, 1):
            assert hass.states.get(f"switch.addon_{b}_port{n}").state == "unavailable"
            assert (
                hass.states.get(f"button.addon_{b}_port{n}_reset").state
                == "unavailable"
            )
            assert (
                hass.states.get(f"sensor.addon_{b}_port{n}_current").state
                != "unavailable"
            )
    with pytest.raises(HomeAssistantError, match="read-only"):
        await entry.runtime_data.async_port_action(1, "disable", "addon_1")
    assert posts(board) == []


# --- reauth and reconfigure ------------------------------------------------


async def test_reconfigure_interceptor_moves_address(hass, board):
    old = await make_interceptor(16).start()
    try:
        entry = interceptor_entry(old)
        entry.add_to_hass(hass)
        as_interceptor(board, 16)
        board.cert = old.cert
        # Same certificate on the new address: move without pairing again.
        await board.restart(old.cert)
        result = await hass.config_entries.flow.async_init(
            DOMAIN,
            context={
                "source": config_entries.SOURCE_RECONFIGURE,
                "entry_id": entry.entry_id,
            },
        )
        assert result["step_id"] == "reconfigure"
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"host": board.host, "port": board.port}
        )
        assert result["type"] is FlowResultType.ABORT
        assert result["reason"] == "reconfigure_successful"
        assert entry.data["port"] == board.port
        assert entry.data["board_type"] == "interceptor"
    finally:
        await old.stop()


async def test_reauth_interceptor_pairs_again(hass, board):
    entry = await setup_interceptor(hass, board, 16)
    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={
            "source": config_entries.SOURCE_REAUTH,
            "entry_id": entry.entry_id,
        },
        data=entry.data,
    )
    assert result["step_id"] == "reauth_confirm"
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["step_id"] == "repair", result
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"code": CODE}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert entry.data["board_type"] == "interceptor"


async def test_interceptor_port_missing_from_a_poll_goes_unavailable(hass, board):
    entry = await setup_interceptor(hass, board, 16)
    reply = board.replies[("GET", "/api/v1/poe/ports")]
    kept = dict(reply)
    kept["body"] = dict(reply["body"])
    kept["body"]["ports"] = [p for p in reply["body"]["ports"] if p["name"] != "poe10"]
    board.reply("GET", "/poe/ports", kept)
    await poll(hass, entry)
    assert hass.states.get("sensor.addon_1_port2_current").state == "unavailable"
    assert hass.states.get("sensor.addon_0_port2_current").state != "unavailable"


async def test_second_controller_appearing_later_adds_its_entities(hass, board):
    entry = await setup_interceptor(hass, board, 16)
    full = board.replies[("GET", "/api/v1/poe/ports")]
    first = {**full, "body": dict(full["body"])}
    first["body"]["ports"] = [p for p in full["body"]["ports"] if p["pse"] == 0]
    # Start again with only controller 0 reported.
    await hass.config_entries.async_unload(entry.entry_id)
    board.reply("GET", "/poe/ports", first)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get("switch.addon_0_port0") is not None
    gone = hass.states.get("switch.addon_1_port0")
    assert gone is None or gone.state == "unavailable"
    board.reply("GET", "/poe/ports", full)
    await poll(hass, entry)
    for n in range(8):
        assert hass.states.get(f"switch.addon_1_port{n}") is not None
        assert hass.states.get(f"sensor.addon_1_port{n}_current") is not None
    devices = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
    assert "Exaviz ADDON_1 Switch" in [d.name for d in devices]
    await hass.services.async_call(
        "switch", "turn_on", {"entity_id": "switch.addon_1_port5"}, blocking=True
    )
    assert posts(board) == ["/api/v1/poe/ports/1/5/enable"]


async def test_empty_port_list_at_setup_retries(hass, board):
    as_interceptor(board, 16)
    empty = case("poe_ports_empty")
    board.reply("GET", "/poe/ports", empty)
    entry = interceptor_entry(board)
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state.value == "setup_retry"


async def test_only_controller_1_is_addon_1(hass, board):
    as_interceptor(board, 16)
    reply = board.replies[("GET", "/api/v1/poe/ports")]
    only = {**reply, "body": dict(reply["body"])}
    only["body"]["ports"] = [p for p in reply["body"]["ports"] if p["pse"] == 1]
    board.reply("GET", "/poe/ports", only)
    entry = interceptor_entry(board)
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get("switch.addon_1_port0") is not None
    assert hass.states.get("switch.addon_0_port0") is None
    await hass.services.async_call(
        "switch", "turn_off", {"entity_id": "switch.addon_1_port2"}, blocking=True
    )
    assert posts(board) == ["/api/v1/poe/ports/1/2/disable"]


async def test_interceptor_is_not_asked_for_zigbee(hass, board):
    await setup_interceptor(hass, board, 16)
    assert board.seen("GET", "/zigbee") == []


async def test_remote_cruiser_is_asked_for_zigbee(hass, board):
    await setup_remote(hass, board)
    assert board.seen("GET", "/zigbee") != []


async def test_missing_interceptor_port_error_names_the_add_on_board(hass, board):
    entry = await setup_interceptor(hass, board, 8)
    with pytest.raises(HomeAssistantError, match="addon_1 port 0"):
        await entry.runtime_data.async_port_action(0, "disable", "addon_1")
