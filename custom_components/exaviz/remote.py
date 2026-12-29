"""HTTPS client for an Exaviz board running Exaviz Management (HA contract v1).

Used when Home Assistant runs on a different host than the board. No Home
Assistant imports: the caller passes in the aiohttp session (HA's shared one).

Copyright (c) 2026 Axzez LLC.
Licensed under the MIT License. See LICENSE for details.
"""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import math
import os
import re
import ssl
import unicodedata
from collections.abc import Callable
from datetime import datetime
from email.utils import parsedate_to_datetime
from typing import Any

import aiohttp
from cryptography import x509
from cryptography.hazmat.primitives import serialization

from .const import PLUGIN_VERSION
from .poe_readers import get_allocated_power_watts

_LOGGER = logging.getLogger(__name__)

CONTRACT_VERSION = 1
DEFAULT_TIMEOUT = 10
PORT_ACTIONS = frozenset({"enable", "disable", "reset"})
# Contract rule: a port is unavailable when updated_at is more than 10 s older
# than the Date of the same response.
STALE_AFTER_SECONDS = 10
_PIN_RE = re.compile(r"^[0-9a-f]{64}$")
# Largest reply body read; the contract's biggest reply is a few KiB.
MAX_BODY_BYTES = 1024 * 1024
# Longest board-supplied text kept for a Board Status or port device attribute.
MAX_BOARD_STRING_CHARS = 256
# A Cruiser has 8 onboard ports; higher numbers are not this board's.
MAX_REMOTE_PORTS = 8
# An Interceptor has up to 2 add-on boards of 8 ports.
MAX_REMOTE_INTERCEPTOR_PORTS = 16
INTERCEPTOR_PORTS_PER_BOARD = 8
# Unknown board port names already warned about, so each is logged once,
# capped so a board sending new names cannot grow it without bound.
_WARNED_PORT_NAMES: set[str] = set()
_MAX_WARNED_PORT_NAMES = 32


def clear_warned_port_names() -> None:
    """Forget warned port names, so the next entry warns again on each one."""
    _WARNED_PORT_NAMES.clear()


# GET /zigbee states the sensor shows. "unknown" (the board could not read the
# unit) is a reading too; anything else means no radio state to show.
ZIGBEE_RADIO_STATES = ("on", "off", "starting", "failed")
_ZIGBEE_READINGS = frozenset({*ZIGBEE_RADIO_STATES, "unknown"})
_POE_NAME_RE = re.compile(r"^poe(\d{1,9})$")
_NEUTRAL_NAME_RE = re.compile(r"^pse(\d{1,9})-(\d{1,9})$")
# Cruiser wiring: PSE 1 feeds poe0-3, PSE 0 feeds poe4-7.
_CRUISER_PSE_OFFSET = {1: 0, 0: 4}

# /board key -> system_info key (the names the local path and Board Status use).
_BOARD_INFO_KEYS = {
    "compute_module": "compute_module",
    "os_version": "os_version",
    "kernel_version": "kernel_version",
    "dkms_version": "dkms_driver_version",
    "netplan_version": "netplan_version",
    "poe_controller": "poe_controller",
    "firmware_version": "esp32_firmware_version",
    "firmware_variant": "esp32_firmware_variant",
    "board_revision": "board_hw_version",
    "serial": "board_serial",
    "management_version": "management_version",
}


class RemoteError(Exception):
    """Base for every error the remote client raises."""


class CannotConnect(RemoteError):
    """Connection refused, timed out or dropped."""


class CertificateChanged(RemoteError):
    """The board's certificate does not match the stored pin or CA trust."""


class ProtocolError(RemoteError):
    """A reply the contract does not allow (redirect, bad JSON, odd status)."""


class BadRequest(RemoteError):
    """HTTP 400: the board rejected the request body (a plugin bug)."""


class AuthFailed(RemoteError):
    """HTTP 401: the token is revoked or the pairing code is wrong."""


class Forbidden(RemoteError):
    """HTTP 403: the token's scope does not allow this, or plain HTTP."""


class NotFound(RemoteError):
    """HTTP 404: unknown route or port (also the board's startup window)."""


class Conflict(RemoteError):
    """HTTP 409: the board holds the maximum number of HA tokens."""


class TooManyAttempts(RemoteError):
    """HTTP 429, with the Retry-After seconds when the board sent them."""

    def __init__(self, retry_after: int | None) -> None:
        super().__init__(f"retry after {retry_after}s")
        self.retry_after = retry_after


class BoardError(RemoteError):
    """HTTP 5xx: the board could not complete the request."""


class NoManagement(RemoteError):
    """GET /board answered 404: Exaviz Management is not installed."""


class ManagementTooOld(RemoteError):
    """GET /board has no ha_contract_version."""


class UnsupportedContract(RemoteError):
    """GET /board reports a contract version this plugin does not speak."""


_STATUS_ERRORS: dict[int, type[RemoteError]] = {
    400: BadRequest,
    401: AuthFailed,
    403: Forbidden,
    404: NotFound,
    409: Conflict,
}


def check_contract(board: dict[str, Any]) -> None:
    """Raise unless the board speaks this plugin's contract version."""
    version = board.get("ha_contract_version")
    if version is None:
        raise ManagementTooOld("board has no ha_contract_version")
    if version != CONTRACT_VERSION:
        raise UnsupportedContract(f"board speaks contract {version}")


def is_pin(value: object) -> bool:
    """True for a 64-character lower-case hex hash."""
    return isinstance(value, str) and bool(_PIN_RE.match(value))


def fingerprint_of(der: bytes) -> str:
    """SHA-256 of the certificate's DER bytes, lower-case hex."""
    return hashlib.sha256(der).hexdigest()


def spki_of(der: bytes) -> str:
    """SHA-256 of the certificate's SubjectPublicKeyInfo, lower-case hex."""
    spki = (
        x509.load_der_x509_certificate(der)
        .public_key()
        .public_bytes(
            serialization.Encoding.DER,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        )
    )
    return hashlib.sha256(spki).hexdigest()


def board_url(host: str, port: int) -> str:
    """https URL for host and port; an IPv6 literal goes in brackets."""
    return f"https://[{host}]:{port}" if ":" in host else f"https://{host}:{port}"


def ca_bundle_path() -> str:
    """The CA bundle Home Assistant itself trusts."""
    bundle = os.environ.get("REQUESTS_CA_BUNDLE")
    if bundle:
        return bundle
    import certifi  # pylint: disable=import-outside-toplevel

    return certifi.where()


def build_ca_context(cafile: str | None = None) -> ssl.SSLContext:
    """Verifying context for CA mode (HA's bundle by default).

    Blocking (it loads the bundle): run it in the executor.
    """
    return ssl.create_default_context(cafile=cafile or ca_bundle_path())


def _no_verify_context() -> ssl.SSLContext:
    # A bare context loads no certificates, so it is safe on the event loop.
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


async def _tls_connect(
    host: str, port: int, ctx: ssl.SSLContext, timeout: float
) -> bytes:
    """Complete a TLS handshake, return the leaf DER, send no HTTP bytes."""
    _reader, writer = await asyncio.wait_for(
        asyncio.open_connection(host, port, ssl=ctx, server_hostname=host),
        timeout,
    )
    try:
        return writer.get_extra_info("ssl_object").getpeercert(binary_form=True)
    finally:
        writer.close()
        with contextlib.suppress(OSError, ssl.SSLError):
            await writer.wait_closed()


async def fetch_leaf_certificate(
    host: str, port: int, timeout: float = DEFAULT_TIMEOUT
) -> bytes:
    """Read the board's leaf certificate without verifying it."""
    try:
        return await _tls_connect(host, port, _no_verify_context(), timeout)
    except (OSError, asyncio.TimeoutError, ssl.SSLError) as err:
        raise CannotConnect(f"cannot reach {host}:{port}") from err


async def ca_verified_leaf(
    host: str, port: int, ctx: ssl.SSLContext, timeout: float = DEFAULT_TIMEOUT
) -> bytes | None:
    """The leaf DER when it verifies for host under ctx, else None.

    Callers compare it with the leaf the user confirmed: a verifying
    certificate from some other server must not earn CA trust.
    """
    try:
        return await _tls_connect(host, port, ctx, timeout)
    except ssl.SSLCertVerificationError:
        return None
    except (OSError, asyncio.TimeoutError, ssl.SSLError) as err:
        raise CannotConnect(f"cannot reach {host}:{port}") from err


class _SpkiPin(aiohttp.Fingerprint):
    """Pin the leaf's public key, not the whole certificate (CA mode).

    aiohttp calls check() right after the handshake, before any HTTP byte,
    the same place it checks a certificate fingerprint. A renewed leaf with
    the same key passes; any other key closes the connection.
    """

    def check(self, transport: asyncio.Transport) -> None:
        sslobj = transport.get_extra_info("ssl_object")
        der = sslobj.getpeercert(binary_form=True) if sslobj else None
        try:
            got = bytes.fromhex(spki_of(der)) if der else b""
        except ValueError:  # a leaf cryptography cannot parse is a mismatch
            got = b""
        if got != self.fingerprint:
            host, port, *_ = transport.get_extra_info("peername")
            raise aiohttp.ServerFingerprintMismatch(self.fingerprint, got, host, port)


class _CertOrKeyPin(aiohttp.Fingerprint):
    """Pin mode: the confirmed leaf, or a re-issued leaf with the same key.

    A match on the whole certificate passes silently. A match on the public
    key alone (a SAN-only re-issue) passes too and records the new leaf
    fingerprint in `renewed`; the client stores it after the request returns,
    never here, because this runs inside the handshake. Anything else closes
    the connection before any HTTP byte.
    """

    def __init__(self, fingerprint: bytes, spki: bytes) -> None:
        super().__init__(fingerprint)
        self._spki = spki
        self.renewed: str | None = None

    def check(self, transport: asyncio.Transport) -> None:
        sslobj = transport.get_extra_info("ssl_object")
        der = sslobj.getpeercert(binary_form=True) if sslobj else None
        if der and hashlib.sha256(der).digest() == self.fingerprint:
            return
        try:
            same_key = bool(der) and bytes.fromhex(spki_of(der)) == self._spki
        except Exception:  # any leaf cryptography cannot read is a mismatch
            same_key = False
        if not same_key:
            host, port, *_ = transport.get_extra_info("peername")
            raise aiohttp.ServerFingerprintMismatch(
                self.fingerprint, hashlib.sha256(der or b"").digest(), host, port
            )
        self.renewed = fingerprint_of(der)


class RemoteClient:
    """Contract v1 client. Every request goes through `_request`."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        base_url: str,
        *,
        pin: str | None = None,
        spki_pin: str | None = None,
        key_pin: str | None = None,
        on_renewed: Callable[[str], None] | None = None,
        token: str | None = None,
        timeout: float = DEFAULT_TIMEOUT,
    ) -> None:
        if not base_url.startswith("https://"):
            raise ValueError("the board URL must use https")
        if (pin is None) == (spki_pin is None):
            raise ValueError("give exactly one of pin or spki_pin")
        if not _PIN_RE.match(pin or spki_pin or ""):
            raise ValueError("pin must be 64 lower-case hex characters")
        if key_pin is not None and (pin is None or on_renewed is None):
            raise ValueError("key_pin needs pin and on_renewed")
        if key_pin is not None and not _PIN_RE.match(key_pin):
            raise ValueError("pin must be 64 lower-case hex characters")
        self._on_renewed = on_renewed
        self._session = session
        self._base = base_url.rstrip("/") + "/api/v1"
        # Built once: a new object per request is a new pool key and a new
        # TCP connection every time.
        self._ssl: aiohttp.Fingerprint
        if key_pin and pin and on_renewed:
            self._ssl = _CertOrKeyPin(bytes.fromhex(pin), bytes.fromhex(key_pin))
        elif pin:
            self._ssl = aiohttp.Fingerprint(bytes.fromhex(pin))
        else:
            self._ssl = _SpkiPin(bytes.fromhex(spki_pin or ""))
        self._token = token
        self._timeout = aiohttp.ClientTimeout(total=timeout)

    async def _request(
        self, method: str, path: str, body: dict[str, Any] | None = None
    ) -> tuple[Any, datetime | None]:
        """Send one request; return the JSON body and the board's Date."""
        try:
            return await self._send(method, path, body)
        finally:
            # The handshake proved the confirmed key; the entry is only
            # written now that the request is over.
            ssl_pin = self._ssl
            if isinstance(ssl_pin, _CertOrKeyPin) and ssl_pin.renewed:
                renewed, ssl_pin.renewed = ssl_pin.renewed, None
                if self._on_renewed:
                    self._on_renewed(renewed)

    async def _send(
        self, method: str, path: str, body: dict[str, Any] | None
    ) -> tuple[Any, datetime | None]:
        headers = {"Authorization": f"Bearer {self._token}"} if self._token else {}
        try:
            async with self._session.request(
                method,
                self._base + path,
                json=body,
                headers=headers,
                ssl=self._ssl,
                allow_redirects=False,
                timeout=self._timeout,
            ) as resp:
                status = resp.status
                if 300 <= status < 400:
                    raise ProtocolError(f"{method} {path}: redirect {status}")
                if status == 429:
                    retry = resp.headers.get("Retry-After", "")
                    try:
                        wait = int(retry) if retry.isascii() and retry.isdigit() else None
                    except ValueError:  # more digits than int() will read
                        wait = None
                    raise TooManyAttempts(wait)
                if status in _STATUS_ERRORS:
                    raise _STATUS_ERRORS[status](f"{method} {path}: {status}")
                if status >= 500:
                    raise BoardError(f"{method} {path}: {status}")
                if not 200 <= status < 300:
                    raise ProtocolError(f"{method} {path}: status {status}")
                raw = bytearray()
                async for chunk in resp.content.iter_chunked(65536):
                    raw += chunk
                    if len(raw) > MAX_BODY_BYTES:
                        raise ProtocolError(f"{method} {path}: body too large")
                try:
                    data = json.loads(raw) if raw.strip() else None
                    date = resp.headers.get("Date")
                    return data, parsedate_to_datetime(date) if date else None
                except (RecursionError, TypeError, ValueError) as err:
                    raise ProtocolError(f"{method} {path}: unreadable reply") from err
        except (aiohttp.ServerFingerprintMismatch, aiohttp.ClientConnectorCertificateError) as err:
            raise CertificateChanged("the board's certificate changed") from err
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as err:
            raise CannotConnect(f"{method} {path}: {type(err).__name__}") from err

    async def get_board(self) -> dict[str, Any]:
        board = (await self._request("GET", "/board"))[0]
        serial = board.get("serial") if isinstance(board, dict) else None
        # The serial becomes the entry's unique id, so it is refused, not cut. Blank counts as missing.
        if (
            not isinstance(serial, str)
            or len(serial) > MAX_BOARD_STRING_CHARS
            or not serial.strip()
            or not _is_plain_ascii(serial)
        ):
            raise ProtocolError("GET /board: no usable serial")
        return board

    async def probe(self) -> dict[str, Any]:
        """GET /board and check the contract version."""
        try:
            board = await self.get_board()
        except NotFound as err:
            raise NoManagement("GET /board answered 404") from err
        check_contract(board)
        return board

    async def get_poe_ports(self) -> tuple[dict[str, Any], datetime | None]:
        """Port list plus the response Date, the clock for port staleness."""
        return await self._request("GET", "/poe/ports")

    async def get_switch_ports(self) -> dict[str, Any]:
        return (await self._request("GET", "/switch/ports"))[0]

    async def get_health(self) -> dict[str, Any]:
        return (await self._request("GET", "/system/health"))[0]

    async def get_zigbee(self) -> Any:
        """The radio status, or None when the board gives none.

        The radio is one optional reading, so a board without the route
        (404), a refusal (403), a board-side error (5xx) or an unreadable
        reply only leave its sensor unavailable. Auth, certificate and
        connection errors still fail the poll like every other read.
        """
        try:
            return (await self._request("GET", "/zigbee"))[0]
        except (NotFound, Forbidden, BoardError, ProtocolError) as err:
            _LOGGER.debug("No Zigbee radio state from the board: %s", err)
            return None

    async def pair(self, code: str, name: str = "Home Assistant") -> dict[str, Any]:
        reply = (
            await self._request("POST", "/ha/pair", {"code": code, "name": name})
        )[0]
        if not isinstance(reply, dict) or not all(
            isinstance(reply.get(key), str)
            for key in ("token", "token_id", "scope", "serial")
        ):
            raise ProtocolError("POST /ha/pair: incomplete reply")
        # Only an exact SCOPE_CONTROL is acted on, so a long scope is cut and still pairs.
        reply["scope"] = reply["scope"][:MAX_BOARD_STRING_CHARS]
        # The user revokes this id on the board by name, so it is refused, not cut.
        # A blank token or id counts as missing. Lengths are checked first, so a
        # huge value is never read on the event loop.
        if (
            len(reply["token"]) > MAX_BOARD_STRING_CHARS
            or len(reply["token_id"]) > MAX_BOARD_STRING_CHARS
            or not reply["token"].strip()
            or not reply["token_id"].strip()
            or not all(_is_plain_ascii(reply[key]) for key in ("token", "token_id", "scope"))
        ):
            raise ProtocolError("POST /ha/pair: incomplete reply")
        return reply

    async def port_action(self, pse: int, index: int, action: str) -> None:
        if action not in PORT_ACTIONS:
            raise ValueError(f"unknown port action {action!r}")
        await self._request("POST", f"/poe/ports/{pse}/{index}/{action}")


def _is_plain_ascii(value: str) -> bool:
    """True for printable ASCII, the only form an identifier or token may take."""
    return value.isascii() and value.isprintable()


def _is_unprintable(char: str) -> bool:
    """True for Unicode category C, and for line and paragraph separators."""
    category = unicodedata.category(char)
    return category.startswith("C") or category in ("Zl", "Zp")


def board_text(value: Any) -> str | None:
    """Board-supplied text: unprintable characters dropped, trimmed, capped.

    None for a value that is not text or has nothing left. Only the first
    2 * MAX_BOARD_STRING_CHARS characters are read: the check runs per
    character on the event loop, and a value can be nearly MAX_BODY_BYTES.
    """
    if isinstance(value, str):
        value = value[: 2 * MAX_BOARD_STRING_CHARS]
        value = "".join(c for c in value if not _is_unprintable(c)).strip()
        if value:
            return value[:MAX_BOARD_STRING_CHARS]
    return None


def map_board(board: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """GET /board -> (board_type, system_info).

    Empty values and values that are not text are left out; text is cleaned
    by board_text.
    """
    info: dict[str, Any] = {}
    for theirs, ours in _BOARD_INFO_KEYS.items():
        if (value := board_text(board.get(theirs))) is not None:
            info[ours] = value
    info["plugin_version"] = PLUGIN_VERSION
    return board.get("board_type", "unknown"), info


def map_total_ports(board: dict[str, Any]) -> int | None:
    """GET /board -> the PoE port count, or None unless a positive int."""
    total = board.get("total_poe_ports")
    return total if type(total) is int and total > 0 else None


class UnusableReadings:
    """One board's reading fields already logged as unusable.

    The coordinator makes one per config entry at setup, so each board is
    logged on its own and a reload starts again. The field names are fixed,
    so the set stays small.
    """

    def __init__(self, board: str) -> None:
        self.board = board
        self._logged: set[str] = set()

    def note(self, field: str, value: Any) -> None:
        """Log a present but unusable value once per field, by type only."""
        if field in self._logged:
            return
        self._logged.add(field)
        _LOGGER.warning(
            "Board %s sent %s as %s, not a finite number; ignoring that reading",
            self.board,
            field,
            type(value).__name__,
        )


def _measurement(
    value: Any, default: Any, field: str, readings: UnusableReadings | None
) -> Any:
    """value if it is a finite number, else default.

    A bool is not a number, and an integer too large for a float is not finite.
    A missing value is silent; a present but unusable one is noted in
    `readings` (if given).
    """
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            if math.isfinite(value):
                return value
        except OverflowError:
            pass
    if value is not None and readings is not None:
        readings.note(field, value)
    return default


def map_health(
    health: Any, readings: UnusableReadings | None = None
) -> float | None:
    """GET /system/health -> board temperature in degrees C, or None.

    A reply that is not a dict, or a value that is not a finite number (a
    bool is not one; an integer too large for a float is not one either),
    counts as missing.
    """
    if not isinstance(health, dict):
        return None
    return _measurement(health.get("cpu_temp_c"), None, "cpu_temp_c", readings)


def map_zigbee(body: Any) -> str | None:
    """GET /zigbee -> a ZIGBEE_RADIO_STATES value, "unknown", or None.

    None when there is no radio state: the unit is not installed
    (not_available), the reply is the stub of a board older than the radio
    service, the route is missing, or the state is one this plugin does not
    know (the contract says to treat that as unavailable).
    """
    if not isinstance(body, dict) or body.get("stub") is not False:
        return None
    state = body.get("state")
    return state if isinstance(state, str) and state in _ZIGBEE_READINGS else None


def _port_number(name: str, board_type: str = "cruiser") -> int | None:
    if match := _POE_NAME_RE.match(name):
        return int(match.group(1))
    if match := _NEUTRAL_NAME_RE.match(name):
        pse, index = int(match.group(1)), int(match.group(2))
        if board_type == "interceptor":
            # An Interceptor numbers its ports poe{pse * 8 + index}.
            if pse in (0, 1) and index < INTERCEPTOR_PORTS_PER_BOARD:
                return pse * INTERCEPTOR_PORTS_PER_BOARD + index
            return None
        if pse in _CRUISER_PSE_OFFSET:
            return _CRUISER_PSE_OFFSET[pse] + index
    return None


def _max_ports(board_type: str) -> int:
    if board_type == "interceptor":
        return MAX_REMOTE_INTERCEPTOR_PORTS
    return MAX_REMOTE_PORTS


def _is_stale(updated_at: Any, server_date: datetime | None) -> bool:
    """True when the port's reading is older than the board's own clock allows.

    A missing, unreadable or timezone-less timestamp (or board Date) cannot be
    compared, so the port counts as fresh.
    """
    if server_date is None or not isinstance(updated_at, str) or not updated_at:
        return False
    try:
        updated = datetime.fromisoformat(updated_at.replace("Z", "+00:00"))
        return (server_date - updated).total_seconds() > STALE_AFTER_SECONDS
    except (TypeError, ValueError):
        return False


def _entries(body: Any) -> list[dict[str, Any]]:
    """The dict entries of a reply's "ports" list; anything else is no entries."""
    ports = body.get("ports") if isinstance(body, dict) else None
    return [p for p in ports if isinstance(p, dict)] if isinstance(ports, list) else []


def map_ports(
    poe_body: dict[str, Any],
    switch_body: dict[str, Any],
    server_date: datetime | None,
    previous: list[dict[str, Any]] | None,
    readings: UnusableReadings | None = None,
    board_type: str = "cruiser",
) -> list[dict[str, Any]]:
    """GET /poe/ports + GET /switch/ports -> port dicts, by port number.

    ``board_type`` picks the port naming and the highest port number: a
    Cruiser has poe0-poe7, an Interceptor poe0-poe15.

    A port seen before but missing now (startup window, or one controller not
    parsed yet) keeps its last values and is marked stale.

    A reply that is not a dict, a port list that is not a list, entries that
    are not dicts, a port name that is not text, link stats that are not a dict
    and an unreadable updated_at are treated as missing: only that port or
    value drops out, the rest of the poll is kept. A measurement (power, voltage,
    current, speed, byte count) that is not a finite number counts as 0.
    """
    links = {
        p["name"]: p for p in _entries(switch_body) if isinstance(p.get("name"), str)
    }
    devices = poe_body.get("connected_devices") if isinstance(poe_body, dict) else None
    if not isinstance(devices, dict):
        devices = {}
    ports: dict[int, dict[str, Any]] = {}
    # Last entry first: it wins, and each port is then built only once.
    for wire in reversed(_entries(poe_body)):
        name = wire.get("name")
        number = _port_number(name, board_type) if isinstance(name, str) else None
        pse, index = wire.get("pse"), wire.get("index")
        # pse and index go into the control URL, so they must be plain ints.
        # On an Interceptor the name must also agree with pse and index
        # (poe{pse * 8 + index}), or a switch could act on another port.
        if (
            number is None
            or number >= _max_ports(board_type)
            or type(pse) is not int
            or type(index) is not int
            or (
                board_type == "interceptor"
                and divmod(number, INTERCEPTOR_PORTS_PER_BOARD) != (pse, index)
            )
        ):
            # A name that is not text is logged by its type: it may be unhashable
            # or very large. Text is cut, as it may be very large too.
            shown = (
                name[:MAX_BOARD_STRING_CHARS]
                if isinstance(name, str)
                else f"<{type(name).__name__}>"
            )
            if shown not in _WARNED_PORT_NAMES and len(_WARNED_PORT_NAMES) < _MAX_WARNED_PORT_NAMES:
                _WARNED_PORT_NAMES.add(shown)
                _LOGGER.warning("Skipping board port %r: unknown name or address", shown)
            continue
        if number in ports:
            continue
        interface = f"poe{number}"
        link = links.get(name) or links.get(interface) or {}
        stats = link.get("stats")
        if not isinstance(stats, dict):
            stats = {}
        poe_class = wire.get("class")
        if type(poe_class) is int:  # the contract sends a number; not a bool
            poe_class = str(poe_class)
        poe_class = board_text(poe_class) or "?"
        state = board_text(wire.get("state")) or "unknown"
        port: dict[str, Any] = {
            "port": number,
            "interface": interface,
            "pse": pse,
            "index": index,
            "enabled": state != "disabled",
            "status": "power on" if state == "delivering" else state,
            "power_consumption_watts": _measurement(wire.get("power_w"), 0.0, "power_w", readings),
            "allocated_power_watts": get_allocated_power_watts(poe_class),
            "power_mocked": False,
            "poe_class": poe_class,
            "voltage_volts": _measurement(wire.get("voltage_v"), 0.0, "voltage_v", readings),
            "current_milliamps": _measurement(wire.get("current_ma"), 0, "current_ma", readings),
            "link_state": board_text(link.get("oper_state")) or "unknown",
            "speed_mbps": _measurement(link.get("speed_mbps"), 0, "speed_mbps", readings),
            "rx_bytes": _measurement(stats.get("rx_bytes"), 0, "rx_bytes", readings),
            "tx_bytes": _measurement(stats.get("tx_bytes"), 0, "tx_bytes", readings),
            "poe_system": "onboard",
            "stale": _is_stale(wire.get("updated_at"), server_date),
        }
        device = devices.get(interface)
        if isinstance(device, dict) and device:
            port["connected_device"] = {
                "ip_address": board_text(device.get("ip")),
                "mac_address": board_text(device.get("mac")),
                "manufacturer": board_text(device.get("manufacturer")) or "Unknown",
                "hostname": board_text(device.get("hostname")),
            }
        ports[number] = port
    for old in previous or []:
        if old["port"] not in ports:
            ports[old["port"]] = {**old, "stale": True}
    return [ports[n] for n in sorted(ports)]
