"""Utility functions for Exaviz integration."""
from __future__ import annotations

import os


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


# Onboard ports, poe0-poe7, whose place on the PoE controllers is known.
# poe8-poe15 are the ports of a Cruiser's add-on board.
ONBOARD_PORT_COUNT = 8


def esp32_port(linux_port: int) -> tuple[int, int] | None:
    """The ESP32's (pse, port) for poeN on a Cruiser, or None if not known.

    poe0-3 are PSE 1 ports 0-3 (left side of the board) and poe4-7 are PSE 0
    ports 0-3 (right side). The numbering of an add-on board's ports has not
    been verified, and a guess would read or switch another port.
    """
    if not 0 <= linux_port < ONBOARD_PORT_COUNT:
        return None
    return (1 if linux_port < 4 else 0), linux_port % 4
