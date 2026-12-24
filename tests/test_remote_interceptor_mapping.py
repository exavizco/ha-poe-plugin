"""Remote port mapping on an Interceptor: poe0-poe15, fallback pseP-I names."""
from __future__ import annotations

import pytest

from custom_components.exaviz import remote
from tests.fake_board import interceptor_replies


def _map(ports=16, neutral=False, board_type="interceptor", poe=None):
    replies = interceptor_replies(ports, neutral)
    return remote.map_ports(
        poe if poe is not None else replies[("GET", "poe_ports")]["body"],
        replies[("GET", "switch_ports")]["body"],
        None,
        None,
        None,
        board_type,
    )


@pytest.mark.parametrize("ports", [8, 16])
@pytest.mark.parametrize("neutral", [False, True])
def test_every_interceptor_port_is_mapped(ports, neutral):
    mapped = _map(ports, neutral)
    assert [p["port"] for p in mapped] == list(range(ports))
    assert [p["interface"] for p in mapped] == [f"poe{n}" for n in range(ports)]
    assert [(p["pse"], p["index"]) for p in mapped] == [
        divmod(n, 8) for n in range(ports)
    ]


def test_cruiser_still_skips_ports_past_poe7():
    mapped = _map(16, board_type="cruiser")
    assert [p["port"] for p in mapped] == list(range(8))


def test_cruiser_neutral_names_keep_cruiser_wiring():
    body = {
        "ports": [
            {"name": "pse1-2", "pse": 1, "index": 2},
            {"name": "pse0-2", "pse": 0, "index": 2},
        ]
    }
    mapped = remote.map_ports(body, {}, None, None)
    assert [p["port"] for p in mapped] == [2, 6]


@pytest.mark.parametrize(
    "wire",
    [
        {"name": "pse2-0", "pse": 2, "index": 0},
        {"name": "pse0-8", "pse": 0, "index": 8},
        {"name": "0-3", "pse": 0, "index": 3},
        {"name": "poe16", "pse": 2, "index": 0},
        {"name": "poe99", "pse": 0, "index": 0},
    ],
)
def test_interceptor_skips_names_it_cannot_place(wire):
    assert _map(poe={"ports": [wire]}) == []


def test_interceptor_link_state_matches_by_interface_for_neutral_names():
    mapped = _map(16, neutral=True)
    assert {p["link_state"] for p in mapped} == {"up"}
    assert mapped[9]["rx_bytes"] == 1009


@pytest.mark.parametrize(
    "wire",
    [
        {"name": "poe8", "pse": 0, "index": 0},
        {"name": "poe3", "pse": 0, "index": 4},
        {"name": "pse1-3", "pse": 0, "index": 3},
        {"name": "poe9", "pse": 1, "index": 0},
    ],
)
def test_interceptor_skips_a_name_that_disagrees_with_pse_and_index(wire):
    assert _map(poe={"ports": [wire]}) == []


def test_interceptor_keeps_names_that_agree_with_pse_and_index():
    body = {
        "ports": [
            {"name": "poe8", "pse": 1, "index": 0},
            {"name": "pse1-7", "pse": 1, "index": 7},
        ]
    }
    assert [p["port"] for p in _map(poe=body)] == [8, 15]
