"""Utility functions for Exaviz integration."""
from __future__ import annotations

import os
import re
from collections.abc import Sequence
from typing import TypeVar

from .const import DOMAIN

_E = TypeVar("_E", bound=Exception)


def translated_error(cls: type[_E], key: str, **placeholders: str) -> _E:
    """A Home Assistant exception whose text is `exceptions.<key>` in strings.json."""
    return cls(
        translation_domain=DOMAIN,
        translation_key=key,
        translation_placeholders=placeholders,
    )


def sudo_argv(*args: str) -> tuple[str, ...]:
    """Prefix a command with sudo only when not already running as root.

    Home Assistant Container/OS images run the integration as root (uid 0) and
    often ship without a `sudo` binary, so an unconditional `sudo` prefix fails
    with "No such file or directory: 'sudo'". When euid is 0 we already hold the
    privileges these commands need, so we exec them directly and skip sudo.
    """
    if os.geteuid() == 0:
        return args
    return ("sudo", *args)


def first_addon_port(cruiser_ports: Sequence[str]) -> int:
    """The number of the first poeN port on a Cruiser's add-on board.

    The add-on board's 8 ports come after the built-in ones: poe8-poe15, or
    poe4-poe11 on a 4-port model, which then has 12 ports in all. A 4-port
    model with some interfaces missing has 9 to 11 ports; treat those as 12,
    so one to three missing interfaces do not make an add-on port
    controllable again.
    """
    return 4 if 8 < len(cruiser_ports) <= 12 else 8


def poe_port_number(interface: str) -> int | None:
    """N for an interface named poeN, or None for any other name."""
    match = re.fullmatch(r"poe([0-9]+)", interface)
    return int(match[1]) if match else None


def esp32_port(linux_port: int) -> tuple[int, int] | None:
    """The ESP32's (pse, port) for built-in port poeN, or None past poe7.

    poe0-3 are PSE 1 ports 0-3 (left side of the board) and poe4-7 are PSE 0
    ports 0-3 (right side). The numbering of an add-on board's ports has not
    been verified, and a guess would read or switch another port.
    """
    if not 0 <= linux_port < 8:
        return None
    return (1 if linux_port < 4 else 0), linux_port % 4
