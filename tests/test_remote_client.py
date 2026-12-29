"""T-01..T-10: the remote-host HTTPS client against a fake TLS board."""
from __future__ import annotations

import asyncio
import datetime as dt
import socket
from contextlib import contextmanager
from unittest.mock import patch

import aiohttp
import pytest
import pytest_asyncio
from aiohttp import web

from custom_components.exaviz import remote
from custom_components.exaviz.remote import (
    AuthFailed,
    BadRequest,
    BoardError,
    CannotConnect,
    CertificateChanged,
    Conflict,
    Forbidden,
    ManagementTooOld,
    NoManagement,
    NotFound,
    ProtocolError,
    RemoteClient,
    TooManyAttempts,
    UnsupportedContract,
    board_text,
)

from .fake_board import FakeBoard, case, make_cert

TOKEN = "exha_4c74bb9a093ab30e_" + "ab" * 32


@pytest_asyncio.fixture
async def board():
    fake = await FakeBoard().start()
    yield fake
    await fake.stop()


@pytest_asyncio.fixture
async def session():
    async with aiohttp.ClientSession() as s:
        yield s


@contextmanager
def refusing_port():
    """A local port bound but not listening, held so no other process can
    take it meanwhile. Linux refuses a connection to it at once; macOS
    drops it, so callers pass a short timeout. Either way the client
    cannot connect, which is what the tests check."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        yield sock.getsockname()[1]


def client(session, board, **kwargs) -> RemoteClient:
    kwargs.setdefault("pin", board.cert.sha256)
    return RemoteClient(session, board.url, **kwargs)


@pytest.mark.asyncio
async def test_t01_https_with_right_pin_parses_and_reuses_connection(board, session):
    c = client(session, board)
    assert (await c.get_board())["serial"] == "CRU-TEST-0001"
    await c.get_health()
    assert board.connections == 1


@pytest.mark.asyncio
async def test_t02_http_base_refused_before_any_socket(board, session):
    with pytest.raises(ValueError):
        RemoteClient(session, f"http://127.0.0.1:{board.port}", pin=board.cert.sha256)
    assert board.connections == 0


@pytest.mark.asyncio
async def test_t03_pin_mismatch_sends_nothing(board, session):
    c = client(session, board, pin="0" * 64, token=TOKEN)
    with pytest.raises(CertificateChanged):
        await c.get_poe_ports()
    assert board.requests == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kwargs",
    [{}, {"pin": "abc"}, {"pin": "Z" * 64}, {"pin": "a" * 64, "spki_pin": "a" * 64}],
)
async def test_t04_bad_trust_policy_raises_before_socket(board, session, kwargs):
    with pytest.raises(ValueError):
        RemoteClient(session, board.url, **kwargs)
    assert board.connections == 0


@pytest.mark.asyncio
async def test_t05_redirect_is_protocol_error_and_not_followed(board, session):
    second = await FakeBoard().start()
    try:
        board.reply(
            "GET",
            "/poe/ports",
            {"status": 308, "headers": {"Location": f"{second.url}/api/v1/poe/ports"}},
        )
        with pytest.raises(ProtocolError):
            await client(session, board, token=TOKEN).get_poe_ports()
        assert second.requests == []
        assert second.connections == 0
    finally:
        await second.stop()


@pytest.mark.asyncio
async def test_t06_bearer_header_only(board, session):
    c = client(session, board, token=TOKEN)
    await c.get_board()
    await c.get_poe_ports()
    await c.get_switch_ports()
    await c.get_health()
    await c.port_action(1, 0, "disable")
    assert len(board.requests) == 5
    for seen in board.requests:
        assert seen.headers["Authorization"] == f"Bearer {TOKEN}"
        assert "token=" not in seen.path
        assert "Cookie" not in seen.headers


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reply", "error"),
    [
        ("unauth_401", AuthFailed),
        ("control_403", Forbidden),
        ("control_404", NotFound),
        ("pair_409", Conflict),
        ("pair_429", TooManyAttempts),
        ("control_500", BoardError),
        ("control_400", BadRequest),
    ],
)
async def test_t07_status_mapping(board, session, reply, error):
    board.reply("POST", "/poe/ports/1/0/disable", case(reply))
    with pytest.raises(error):
        await client(session, board, token=TOKEN).port_action(1, 0, "disable")


@pytest.mark.asyncio
async def test_t07_retry_after(board, session):
    board.reply("POST", "/ha/pair", case("pair_429"))
    with pytest.raises(TooManyAttempts) as err:
        await client(session, board).pair("ABCD-EFGH")
    assert err.value.retry_after == 60

    no_header = case("pair_429")
    del no_header["headers"]
    board.reply("POST", "/ha/pair", no_header)
    with pytest.raises(TooManyAttempts) as err:
        await client(session, board).pair("ABCD-EFGH")
    assert err.value.retry_after is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "value",
    [
        pytest.param("\u00b2", id="superscript-two"),
        pytest.param("\u0661\u0665", id="arabic-indic-15"),
        pytest.param("9" * 5000, id="past-int-digit-limit"),
    ],
)
async def test_t07_retry_after_isdigit_but_not_seconds_is_no_wait(board, session, value):
    """str.isdigit() is true for each of these, but none is a Retry-After
    a board means: int() raises on the first and last, and the middle is
    not HTTP's ASCII DIGIT. Each must read as no wait, not escape pairing."""
    reply = case("pair_429")
    reply["headers"] = {"Retry-After": value}
    board.reply("POST", "/ha/pair", reply)
    with pytest.raises(TooManyAttempts) as err:
        await client(session, board).pair("ABCD-EFGH")
    assert err.value.retry_after is None


@pytest.mark.asyncio
async def test_t07_refused_and_timeout(board, session):
    with refusing_port() as port:
        c = RemoteClient(
            session, f"https://127.0.0.1:{port}", pin=board.cert.sha256, timeout=1
        )
        with pytest.raises(CannotConnect):
            await c.get_board()

    async def hang(request):
        await asyncio.sleep(1)

    # The route binds the handler at start, so patch before starting.
    slow = FakeBoard()
    with patch.object(slow, "_handle", hang):
        await slow.start()
        try:
            with pytest.raises(CannotConnect):
                await client(session, slow, timeout=0.2).get_board()
        finally:
            await slow.stop()


@pytest.mark.asyncio
async def test_a_reply_cut_off_mid_body_is_cannot_connect(session):
    """The board promises 1000 bytes, sends the start of a reply and drops
    the connection (a board restarting mid-reply). That is a lost
    connection, not a reply the contract refuses."""

    async def cut(request):
        resp = web.StreamResponse(
            headers={"Content-Type": "application/json", "Content-Length": "1000"}
        )
        await resp.prepare(request)
        await resp.write(b'{"serial": "CRU-TEST-0001", "pad": "')
        request.transport.close()
        return resp

    fake = FakeBoard()
    # The route binds the handler at start, so patch before starting.
    with patch.object(fake, "_handle", cut):
        await fake.start()
        try:
            # A short timeout, so a stalled reply cannot pass as a cut one.
            with pytest.raises(CannotConnect, match="ClientPayloadError"):
                await client(session, fake, timeout=2).get_board()
        finally:
            await fake.stop()


@pytest.mark.asyncio
async def test_t08_leaf_fingerprint_without_http(board):
    der = await remote.fetch_leaf_certificate("127.0.0.1", board.port)
    assert der == board.cert.der
    assert remote.fingerprint_of(der) == board.cert.sha256
    assert remote.spki_of(der) == board.cert.spki_sha256
    assert board.connections == 1
    assert board.requests == []


@pytest.mark.asyncio
async def test_t09_probe_outcomes(board, session):
    c = client(session, board)
    assert (await c.probe())["serial"] == "CRU-TEST-0001"

    old = case("board")
    del old["body"]["ha_contract_version"]
    board.reply("GET", "/board", old)
    with pytest.raises(ManagementTooOld):
        await c.probe()

    newer = case("board")
    newer["body"]["ha_contract_version"] = 2
    board.reply("GET", "/board", newer)
    with pytest.raises(UnsupportedContract):
        await c.probe()

    board.reply("GET", "/board", case("control_404"))
    with pytest.raises(NoManagement):
        await c.probe()


@pytest.mark.asyncio
async def test_t10_one_door(board, session):
    c = client(session, board, token=TOKEN)

    class Sentinel(Exception):
        pass

    with patch.object(c, "_request", side_effect=Sentinel):
        for call in (
            c.get_board(),
            c.get_poe_ports(),
            c.get_switch_ports(),
            c.get_health(),
            c.get_zigbee(),
            c.pair("ABCD-EFGH"),
            c.port_action(1, 0, "reset"),
            c.probe(),
        ):
            with pytest.raises(Sentinel):
                await call
    assert board.requests == []


@pytest.mark.asyncio
async def test_poe_ports_returns_board_date(board, session):
    body, date = await client(session, board, token=TOKEN).get_poe_ports()
    assert len(body["ports"]) == 8
    assert date == dt.datetime(2026, 11, 10, 19, 30, 1, tzinfo=dt.timezone.utc)


@pytest.mark.asyncio
async def test_get_zigbee_reads_the_radio_state(board, session):
    c = client(session, board, token=TOKEN)
    assert await c.get_zigbee() == case("zigbee")["body"]
    (seen,) = board.requests
    assert (seen.method, seen.path) == ("GET", "/api/v1/zigbee")
    assert seen.headers["Authorization"] == f"Bearer {TOKEN}"


@pytest.mark.asyncio
async def test_get_zigbee_404_is_no_reading_not_an_error(board, session):
    # A board without the route (or in its startup window) answers 404.
    del board.replies[("GET", "/api/v1/zigbee")]
    assert await client(session, board, token=TOKEN).get_zigbee() is None


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", ["control_403", "control_500"])
async def test_get_zigbee_board_refusal_or_error_is_no_reading(board, session, reply):
    # An optional reading: it must not fail the whole poll.
    board.reply("GET", "/zigbee", case(reply))
    assert await client(session, board, token=TOKEN).get_zigbee() is None


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [CertificateChanged, CannotConnect])
async def test_get_zigbee_certificate_or_connection_error_still_raises(board, session, error):
    # These must fail the poll (and start reauth for a certificate change).
    c = client(session, board, token=TOKEN)
    with patch.object(c, "_request", side_effect=error("x")), pytest.raises(error):
        await c.get_zigbee()


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [302, 418])
async def test_get_zigbee_protocol_error_is_no_reading(board, session, status):
    board.reply("GET", "/zigbee", {"status": status, "body": {}})
    assert await client(session, board, token=TOKEN).get_zigbee() is None


@pytest.mark.asyncio
async def test_get_zigbee_revoked_token_still_raises(board, session):
    board.reply("GET", "/zigbee", case("unauth_401"))
    with pytest.raises(AuthFailed):
        await client(session, board, token=TOKEN).get_zigbee()


@pytest.mark.asyncio
async def test_port_action_paths(board, session):
    c = client(session, board, token=TOKEN)
    await c.port_action(1, 0, "disable")
    await c.port_action(0, 1, "enable")
    await c.port_action(0, 3, "reset")
    assert [(r.method, r.path) for r in board.requests] == [
        ("POST", "/api/v1/poe/ports/1/0/disable"),
        ("POST", "/api/v1/poe/ports/0/1/enable"),
        ("POST", "/api/v1/poe/ports/0/3/reset"),
    ]
    with pytest.raises(ValueError):
        await c.port_action(0, 0, "explode")


@pytest.mark.asyncio
async def test_pair_body(board, session):
    reply = await client(session, board).pair("ABCD-EFGH")
    assert reply["token_id"] == "4c74bb9a093ab30e"
    (seen,) = board.requests
    assert seen.body == {"code": "ABCD-EFGH", "name": "Home Assistant"}
    assert "Authorization" not in seen.headers


@pytest.mark.asyncio
async def test_ca_verified_leaf_returns_the_leaf_only_when_it_verifies(tmp_path):
    ca = make_cert(("Test CA",), is_ca=True)
    fake = await FakeBoard(cert=make_cert(("127.0.0.1",), issuer=ca)).start()
    try:
        bundle = tmp_path / "ca.pem"
        bundle.write_bytes(ca.pem)
        ctx = remote.build_ca_context(str(bundle))
        assert await remote.ca_verified_leaf("127.0.0.1", fake.port, ctx) == fake.cert.der
        await fake.restart(make_cert(("127.0.0.1",)))
        assert await remote.ca_verified_leaf("127.0.0.1", fake.port, ctx) is None
    finally:
        await fake.stop()


@pytest.mark.asyncio
async def test_spki_pin_accepts_same_key_and_sends_nothing_to_another(board, session):
    """CA mode: a renewed leaf with the confirmed key works; any other key
    gets no HTTP byte, so no token."""
    first = board.cert
    c = RemoteClient(session, board.url, spki_pin=first.spki_sha256, token=TOKEN)
    assert (await c.get_board())["serial"] == "CRU-TEST-0001"

    await board.restart(make_cert(key=first.key))
    c = RemoteClient(session, board.url, spki_pin=first.spki_sha256, token=TOKEN)
    assert (await c.get_board())["serial"] == "CRU-TEST-0001"

    await board.restart(make_cert())
    board.requests.clear()
    c = RemoteClient(session, board.url, spki_pin=first.spki_sha256, token=TOKEN)
    with pytest.raises(CertificateChanged):
        await c.get_board()
    assert board.requests == []


def pin_mode(session, board, first, renewed):
    return RemoteClient(
        session,
        board.url,
        pin=first.sha256,
        key_pin=first.spki_sha256,
        on_renewed=renewed.append,
        token=TOKEN,
    )


@pytest.mark.asyncio
async def test_pin_mode_same_leaf_does_not_report_a_renewal(board, session):
    renewed: list[str] = []
    c = pin_mode(session, board, board.cert, renewed)
    assert (await c.get_board())["serial"] == "CRU-TEST-0001"
    assert renewed == []


@pytest.mark.asyncio
async def test_pin_mode_same_key_new_leaf_connects_and_reports_new_fingerprint(
    board, session
):
    """A SAN-only re-issue (new leaf, same key) keeps a pin-mode pairing."""
    first = board.cert
    await board.restart(make_cert(key=first.key))
    assert board.cert.sha256 != first.sha256
    renewed: list[str] = []
    c = pin_mode(session, board, first, renewed)
    assert (await c.get_board())["serial"] == "CRU-TEST-0001"
    assert renewed == [board.cert.sha256]


@pytest.mark.asyncio
async def test_pin_mode_new_key_sends_nothing_and_reports_nothing(board, session):
    """Regenerate on the board makes a new key: still a mismatch."""
    first = board.cert
    await board.restart(make_cert())
    board.requests.clear()
    renewed: list[str] = []
    c = pin_mode(session, board, first, renewed)
    with pytest.raises(CertificateChanged):
        await c.get_board()
    assert board.requests == []
    assert renewed == []


def test_key_pin_needs_pin_and_callback(board, session):
    with pytest.raises(ValueError):
        RemoteClient(session, board.url, spki_pin="a" * 64, key_pin="a" * 64)
    with pytest.raises(ValueError):
        RemoteClient(session, board.url, pin="a" * 64, key_pin="a" * 64)
    with pytest.raises(ValueError):
        RemoteClient(
            session, board.url, pin="a" * 64, key_pin="Z" * 64, on_renewed=print
        )


def test_unparseable_leaf_is_a_mismatch_in_pin_mode():
    class Transport:
        def get_extra_info(self, name):
            return {
                "ssl_object": type("S", (), {"getpeercert": lambda self, binary_form: b"junk"})(),
                "peername": ("127.0.0.1", 443),
            }[name]

    pin = remote._CertOrKeyPin(b"\x00" * 32, b"\x01" * 32)
    with pytest.raises(aiohttp.ServerFingerprintMismatch):
        pin.check(Transport())
    assert pin.renewed is None


def test_leaf_that_raises_anything_while_parsing_is_a_mismatch(monkeypatch):
    def boom(der):
        raise RuntimeError("unsupported key type")

    monkeypatch.setattr(remote, "spki_of", boom)

    class Transport:
        def get_extra_info(self, name):
            return {
                "ssl_object": type("S", (), {"getpeercert": lambda self, binary_form: b"x"})(),
                "peername": ("127.0.0.1", 443),
            }[name]

    with pytest.raises(aiohttp.ServerFingerprintMismatch):
        remote._CertOrKeyPin(b"\x00" * 32, b"\x01" * 32).check(Transport())


@pytest.mark.asyncio
async def test_renewed_fingerprint_is_stored_after_the_request_returns(board, session):
    """R7: the callback never runs inside the handshake."""
    first = board.cert
    await board.restart(make_cert(key=first.key))
    seen: list[tuple[str, int]] = []
    c = RemoteClient(
        session,
        board.url,
        pin=first.sha256,
        key_pin=first.spki_sha256,
        on_renewed=lambda fp: seen.append((fp, len(board.requests))),
        token=TOKEN,
    )
    await c.get_board()
    assert seen == [(board.cert.sha256, 1)]
    await c.get_board()
    assert len(seen) == 1


# --- Release review findings (1.4.0) ---------------------------------------------


def test_board_url_brackets_ipv6():
    assert remote.board_url("fe80::1", 443) == "https://[fe80::1]:443"
    assert remote.board_url("192.168.1.20", 8443) == "https://192.168.1.20:8443"
    assert remote.board_url("board.local", 443) == "https://board.local:443"


@pytest.mark.asyncio
async def test_ipv6_literal_reaches_the_board(session):
    try:
        fake = await FakeBoard(host="::1").start()
    except OSError:
        pytest.skip("no IPv6 loopback")
    try:
        c = RemoteClient(
            session, remote.board_url("::1", fake.port), pin=fake.cert.sha256
        )
        assert (await c.get_board())["serial"] == "CRU-TEST-0001"
    finally:
        await fake.stop()


@pytest.mark.asyncio
async def test_bad_date_header_is_a_protocol_error(board, session):
    reply = case("health")
    reply["headers"] = {"Date": "not a date"}
    board.reply("GET", "/system/health", reply)
    with pytest.raises(ProtocolError):
        await client(session, board, pin=board.cert.sha256, token=TOKEN).get_health()


@pytest.mark.asyncio
async def test_oversized_body_is_a_protocol_error(board, session):
    board.reply(
        "GET", "/system/health", {"status": 200, "body": {"pad": "x" * (1024 * 1024)}}
    )
    with pytest.raises(ProtocolError):
        await client(session, board, pin=board.cert.sha256, token=TOKEN).get_health()


@pytest.mark.asyncio
async def test_board_without_serial_is_a_protocol_error(board, session):
    body = case("board")["body"]
    del body["serial"]
    board.reply("GET", "/board", {"status": 200, "body": body})
    with pytest.raises(ProtocolError):
        await client(session, board, pin=board.cert.sha256).get_board()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "serial", ["", "   ", "\n", " " * 256, "S" * 257, "S" * 500_000, 12345, ["S"]]
)
async def test_43_board_serial_blank_or_too_long_is_a_protocol_error(board, session, serial):
    body = case("board")["body"]
    body["serial"] = serial
    board.reply("GET", "/board", {"status": 200, "body": body})
    with pytest.raises(ProtocolError):
        await client(session, board, pin=board.cert.sha256).get_board()


@pytest.mark.asyncio
@pytest.mark.parametrize("serial", ["CRU-1\n", "A\x00B", "\u202eCRU-1", "CRU\u2028-1", "CRU\u2029-1", "CRU-1\ufe0f", "CRU\u00a0-1"])
async def test_43_board_serial_with_unprintable_characters_is_a_protocol_error(
    board, session, serial
):
    body = case("board")["body"]
    body["serial"] = serial
    board.reply("GET", "/board", {"status": 200, "body": body})
    with pytest.raises(ProtocolError):
        await client(session, board, pin=board.cert.sha256).get_board()


@pytest.mark.asyncio
@pytest.mark.parametrize("key", ["token", "token_id", "scope"])
@pytest.mark.parametrize("char", ["\n", "\u202e", "\ud800", "\u2028", "\u0301"])
async def test_43_pair_reply_with_unprintable_characters_is_a_protocol_error(
    board, session, key, char
):
    reply = case("pair_201")
    reply["body"][key] = f"poe{char}control"
    board.reply("POST", "/ha/pair", reply)
    with pytest.raises(ProtocolError, match="incomplete reply"):
        await client(session, board, pin=board.cert.sha256).pair("ABCD-EFGH")


@pytest.mark.asyncio
async def test_43_pair_reply_with_a_long_token_is_a_protocol_error(board, session):
    reply = case("pair_201")
    reply["body"]["token"] = "a" * 257
    board.reply("POST", "/ha/pair", reply)
    with pytest.raises(ProtocolError, match="incomplete reply"):
        await client(session, board, pin=board.cert.sha256).pair("ABCD-EFGH")


def test_43_board_text_reads_a_bounded_part_of_a_long_value():
    assert board_text("\x00" * 512 + "x") is None


def test_43_board_text_drops_unprintable_characters():
    assert board_text(" \x00Living\nRoom\u202e ") == "LivingRoom"
    assert board_text("\u202e \x00") is None
    assert board_text("Living\u2028Room\u2029") == "LivingRoom"
    assert board_text("\x00" * 10 + "n" * 300) == "n" * 256


@pytest.mark.asyncio
async def test_43_board_serial_at_the_cap_is_accepted(board, session):
    body = case("board")["body"]
    body["serial"] = "S" * 256
    board.reply("GET", "/board", {"status": 200, "body": body})
    got = await client(session, board, pin=board.cert.sha256).get_board()
    assert got["serial"] == "S" * 256


@pytest.mark.asyncio
async def test_incomplete_pair_reply_is_a_protocol_error(board, session):
    reply = case("pair_201")
    del reply["body"]["token"]
    board.reply("POST", "/ha/pair", reply)
    with pytest.raises(ProtocolError):
        await client(session, board, pin=board.cert.sha256).pair("ABCD-EFGH")


@pytest.mark.asyncio
@pytest.mark.parametrize("token_id", ["t" * 257, "t" * 500_000])
async def test_43_pair_reply_with_a_too_long_token_id_is_a_protocol_error(
    board, session, token_id
):
    reply = case("pair_201")
    reply["body"]["token_id"] = token_id
    board.reply("POST", "/ha/pair", reply)
    with pytest.raises(ProtocolError):
        await client(session, board, pin=board.cert.sha256).pair("ABCD-EFGH")


@pytest.mark.asyncio
async def test_43_pair_reply_token_id_at_the_cap_is_kept_whole(board, session):
    reply = case("pair_201")
    reply["body"]["token_id"] = "t" * 256
    board.reply("POST", "/ha/pair", reply)
    got = await client(session, board, pin=board.cert.sha256).pair("ABCD-EFGH")
    assert got["token_id"] == "t" * 256


@pytest.mark.asyncio
@pytest.mark.parametrize("token_id", ["", " ", " \t\n"])
async def test_43_pair_reply_with_a_blank_token_id_is_a_protocol_error(
    board, session, token_id
):
    reply = case("pair_201")
    reply["body"]["token_id"] = token_id
    board.reply("POST", "/ha/pair", reply)
    with pytest.raises(ProtocolError):
        await client(session, board, pin=board.cert.sha256).pair("ABCD-EFGH")


@pytest.mark.asyncio
@pytest.mark.parametrize("token", ["", " ", " \t\n"])
async def test_43_pair_reply_with_a_blank_token_is_a_protocol_error(
    board, session, token
):
    reply = case("pair_201")
    reply["body"]["token"] = token
    board.reply("POST", "/ha/pair", reply)
    with pytest.raises(ProtocolError, match="incomplete reply"):
        await client(session, board, pin=board.cert.sha256).pair("ABCD-EFGH")


@pytest.mark.asyncio
@pytest.mark.parametrize("length", [257, 500_000])
async def test_43_pair_reply_scope_is_cut_to_the_cap(board, session, length):
    reply = case("pair_201")
    reply["body"]["scope"] = "s" * length
    board.reply("POST", "/ha/pair", reply)
    got = await client(session, board, pin=board.cert.sha256).pair("ABCD-EFGH")
    assert got["scope"] == "s" * 256


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["poe_control", "poe_read", "s" * 256])
async def test_43_pair_reply_scope_within_the_cap_is_kept_whole(board, session, scope):
    reply = case("pair_201")
    reply["body"]["scope"] = scope
    board.reply("POST", "/ha/pair", reply)
    got = await client(session, board, pin=board.cert.sha256).pair("ABCD-EFGH")
    assert got["scope"] == scope


def _wire(name, pse, index):
    return {"name": name, "pse": pse, "index": index, "state": "disabled"}


def test_ports_with_odd_addresses_or_numbers_are_skipped():
    body = {
        "ports": [
            _wire("poe0", 1, 0),
            _wire("poe1", "1/../../ha/pair", 1),
            _wire("poe2", 1, True),
            _wire("poe9", 0, 5),
        ]
    }
    ports = remote.map_ports(body, {"ports": []}, None, None)
    assert [p["port"] for p in ports] == [0]


def test_unknown_port_names_warn_a_bounded_number_of_times(caplog, monkeypatch):
    monkeypatch.setattr(remote, "_WARNED_PORT_NAMES", set())
    body = {"ports": [_wire(f"eth{n}", 0, 0) for n in range(100)]}
    remote.map_ports(body, {"ports": []}, None, None)
    assert len(remote._WARNED_PORT_NAMES) == remote._MAX_WARNED_PORT_NAMES
    assert caplog.text.count("Skipping board port") == remote._MAX_WARNED_PORT_NAMES


@pytest.mark.asyncio
async def test_too_deeply_nested_reply_is_a_protocol_error(board, session, monkeypatch):
    """Where the parser hits the recursion limit (how deep depends on the
    Python build), the reply is a protocol error, not an unknown error."""

    def too_deep(raw):
        raise RecursionError("maximum recursion depth exceeded")

    monkeypatch.setattr(remote.json, "loads", too_deep)
    with pytest.raises(ProtocolError):
        await client(session, board, pin=board.cert.sha256, token=TOKEN).get_health()


def test_unparseable_leaf_is_a_key_mismatch():
    class Transport:
        def get_extra_info(self, name):
            return {
                "ssl_object": type("S", (), {"getpeercert": lambda self, binary_form: b"junk"})(),
                "peername": ("127.0.0.1", 443),
            }[name]

    with pytest.raises(aiohttp.ServerFingerprintMismatch):
        remote._SpkiPin(b"\x00" * 32).check(Transport())


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [402, 418, 451])
async def test_unmapped_4xx_is_a_protocol_error_and_body_is_ignored(
    board, session, status
):
    """A 4xx with no meaning in the contract is never read as data."""
    board.reply("GET", "/system/health", {"status": status, "body": case("health")["body"]})
    with pytest.raises(ProtocolError, match=f"status {status}"):
        await client(session, board, token=TOKEN).get_health()


@pytest.mark.asyncio
async def test_ca_verified_leaf_unreachable_is_cannot_connect_not_unverified(tmp_path):
    """None means "does not verify"; a failed connection must say so instead."""
    ca = make_cert(("Test CA",), is_ca=True)
    bundle = tmp_path / "ca.pem"
    bundle.write_bytes(ca.pem)
    ctx = remote.build_ca_context(str(bundle))

    with refusing_port() as port, pytest.raises(CannotConnect):
        await remote.ca_verified_leaf("127.0.0.1", port, ctx, timeout=1)

    # Not TLS at all: an SSL error that is not a verification failure.
    async def plain_http(reader, writer):
        writer.write(b"HTTP/1.1 400 Bad Request\r\n\r\n")
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(plain_http, "127.0.0.1", 0)
    try:
        plain_port = server.sockets[0].getsockname()[1]
        with pytest.raises(CannotConnect):
            await remote.ca_verified_leaf("127.0.0.1", plain_port, ctx, timeout=2)
    finally:
        server.close()
        await server.wait_closed()
