"""PoE port status readers for add-on and onboard systems.

CRITICAL ARCHITECTURE NOTES:
==========================
Cruiser (Carrier Board):
  - Architecture: TPS23861 → ESP32-C6 (I2C) → CM5 (UART3) → /dev/ttyAMA3
  - Interface: /dev/pse → /dev/ttyAMA3 (udev symlink from 60-pse.rules)
  - Format: Text lines with port status from ESP32 firmware
  - Protocol: "{pse}-{port}: {state} {class} {power} {voltage} {current}/{limit} {temp}"
  
Interceptor (Add-on Board):
  - Architecture: IP808AR → Kernel driver (I2C) → /proc/pse
  - Interface: /proc/pse (procfs streaming file from ip808ar kernel module)
  - Format: Space-delimited lines

ESP32 Serial Reader:
  - Implemented: read_cruiser_pse_data() parses ESP32 UART stream
  - Fallback chain: /dev/pse → /dev/ttyAMA3 → network-only
  - Works when ESP32 firmware is running and outputting data
"""
from __future__ import annotations

import asyncio
import logging
import re
import subprocess
import time
import weakref
from pathlib import Path
from typing import Any

from .const import (
    MIN_TRAFFIC_BYTES,
    TCPDUMP_TIMEOUT,
    BOSCH_PACKET_COUNT,
    POE_CLASS_POWER_ALLOCATION,
    ARP_SCAN_BIN,
    ARP_SCAN_TIMEOUT,
    ARP_SCAN_CACHE_TTL,
    ARP_SCAN_OUI_FILE,
)
from .device_identifier import enrich_device_info
from .utils import esp32_port, first_addon_port, poe_port_number, sudo_argv

_LOGGER = logging.getLogger(__name__)

# A failed port's `error` text; the exception itself goes to the log.
_READ_FAILED = "The port could not be read; see the Home Assistant log"

# The ESP32's serial device: udev symlink, or the UART itself.
ESP32_DEVICE_PATHS = (Path("/dev/pse"), Path("/dev/ttyAMA3"))

# Seconds to watch the ESP32's port lines after a command. It prints every
# port about once a second.
ESP32_READBACK_SECONDS = 4
# Lines this soon after the command may have been printed before it: ignored.
ESP32_READBACK_STALE_SECONDS = 1
# Seconds a read-back may wait for a running poll before it starts.
ESP32_READBACK_LIMIT = 15
# Seconds to wait for the read-back's killed `cat` to end.
ESP32_READER_KILL_WAIT = 2

# Per event loop: one reader of the serial device at a time. Two would each
# get only part of the text.
_esp32_read_locks: weakref.WeakKeyDictionary[
    asyncio.AbstractEventLoop, asyncio.Lock
] = weakref.WeakKeyDictionary()


def _esp32_read_lock() -> asyncio.Lock:
    """The running loop's turn to read the ESP32's serial device."""
    return _esp32_read_locks.setdefault(asyncio.get_running_loop(), asyncio.Lock())


def _unavailable_port(**overrides: Any) -> dict[str, Any]:
    """Return a default unavailable port status dict."""
    result: dict[str, Any] = {
        "available": False,
        "state": "unavailable",
        "class": "?",
        "power_watts": 0.0,
        "allocated_power_watts": 15.4,
        "voltage_volts": 0.0,
        "current_milliamps": 0,
        "temperature_celsius": 0.0,
    }
    result.update(overrides)
    return result


# Readings that are unavailable now. HA's log-when-unavailable rule: warn
# once when a reading is lost and log once when it is back, not every poll.
_unavailable: set[str] = set()


def _log_unavailable(key: str, msg: str, *args: Any) -> None:
    """Warn the first time `key` fails; later failures log at debug."""
    if key in _unavailable:
        _LOGGER.debug(msg, *args)
        return
    _unavailable.add(key)
    _LOGGER.warning(msg, *args)


def clear_unavailable_log() -> None:
    """Forget lost readings, so the next entry warns again on its first failure."""
    _unavailable.clear()


def _log_available(key: str) -> None:
    """Log once that `key` is readable again after a failure."""
    if key in _unavailable:
        _unavailable.discard(key)
        _LOGGER.info("%s is readable again", key)


def get_allocated_power_watts(poe_class: str) -> float:
    """Get allocated power in watts based on PoE class.
    
    Args:
        poe_class: PoE class string ("0", "1", "2", "3", "4", or "?")
    
    Returns:
        Allocated power in watts
    """
    return POE_CLASS_POWER_ALLOCATION.get(str(poe_class), 15.4)


async def read_pse_port_status(pse_id: str, port_num: int) -> dict[str, Any]:
    """Read add-on board PoE port status from /proc/pse.
    
    CRITICAL: /proc/pse is a STREAMING format (not /proc/pse0/port0/status subdirectories)!
    
    Format: Space-delimited fields per line:
        PSE-PORT: STATE CLASS POWER VOLTAGE CURRENT/LIMIT TEMP/MAX
    
    Example /proc/pse content:
        Axzez Interceptor PoE driver version 2.0
        0-0: power-on 0 15.50 47.9375 0.05950/0.80000 33.1250/150.0000
        0-1: backoff ? 0.00 47.9375 0.00000/0.80000 34.6250/150.0000
        0: 47.9375/40.0000-60.0000 0.05950/2.50000 15.50/120
    
    Args:
        pse_id: PSE controller ID (e.g., "pse0" -> extract "0")
        port_num: Port number (0-7)
    
    Returns:
        Dictionary with port status information
    """
    pse_file = Path("/proc/pse")
    
    try:
        if not await asyncio.to_thread(pse_file.exists):
            _LOGGER.debug("/proc/pse not found")
            return _unavailable_port()
        
        pse_num_match = re.search(r'\d+', pse_id)
        pse_num = int(pse_num_match.group()) if pse_num_match else 0
        
        # /proc/pse is a streaming file — read limited lines to avoid hang
        try:
            result = await asyncio.to_thread(
                subprocess.run,
                ['head', '-30', str(pse_file)],
                capture_output=True,
                text=True,
                timeout=5
            )
            pse_text = result.stdout
            _log_available("/proc/pse")
        except (subprocess.TimeoutExpired, subprocess.CalledProcessError) as e:
            _log_unavailable("/proc/pse", "Failed to read /proc/pse: %s", e)
            return {
                "available": False,
                "state": "error",
                "error": _READ_FAILED,
            }
        
        # Format: "0-0: power-on 0 15.50 47.9375 0.05950/0.80000 33.1250/150.0000"
        port_pattern = rf'^{pse_num}-{port_num}:\s+(\S+)\s+(\S+)\s+(\S+)\s+(\S+)\s+(\S+)\s+(\S+)'
        
        for line in pse_text.split('\n'):
            match = re.match(port_pattern, line.strip())
            if match:
                state, poe_class, power_budget_str, voltage_str, current_str, temp_str = match.groups()
                # The driver writes "power-on"; the coordinator, entities and
                # card all expect "power on".
                if state == "power-on":
                    state = "power on"

                voltage_volts = float(voltage_str) if voltage_str != '?' else 0.0
                
                # Parse "current/limit" format
                current_parts = current_str.split('/')
                current_amps = float(current_parts[0]) if current_parts else 0.0
                current_milliamps = int(current_amps * 1000)
                
                # CRITICAL: The "power" field from /proc/pse is the PSE power
                # BUDGET (classification result), NOT actual measured consumption.
                # The IP808AR chip does not have a power measurement register.
                # Actual power must be computed from V × I.
                #   Example: power_budget=15.50 (Class 0 allocation), but
                #            V×I = 48.25 × 0.097 = 4.69W (actual draw).
                power_watts = round(voltage_volts * current_amps, 2)
                
                # Parse "temp/max" format
                temp_parts = temp_str.split('/')
                temperature_celsius = float(temp_parts[0]) if temp_parts else 0.0
                
                allocated_power = get_allocated_power_watts(poe_class)
                _log_available(f"{pse_id} port {port_num}")
                
                return {
                    "available": True,
                    "poe_system": "addon",
                    "state": state,
                    "class": poe_class,
                    "power_watts": power_watts,
                    "allocated_power_watts": allocated_power,
                    "voltage_volts": round(voltage_volts, 2),
                    "current_milliamps": current_milliamps,
                    "temperature_celsius": round(temperature_celsius, 1),
                    "enabled": state not in ("disabled",),  # backoff/detecting are ENABLED states
                }
        
        # Port not found in output
        _log_unavailable(
            f"{pse_id} port {port_num}",
            "Port %d-%d not found in /proc/pse", pse_num, port_num,
        )
        return _unavailable_port()
        
    except Exception as ex:
        _log_unavailable(
            f"{pse_id} port {port_num}",
            "Failed to read PSE port status %s/port%d: %s", pse_id, port_num, ex,
        )
        return {
            "available": False,
            "state": "error",
            "error": _READ_FAILED,
        }


def _parse_esp32_line(line: str) -> dict[str, Any] | None:
    """Parse a single line from ESP32 PoE monitor output.
    
    ESP32 Protocol Format:
      Per-port: "{pse}-{port}: {state} {class} {power} {voltage} {current}/{limit} {temp} {error}"
      Per-PSE:  "{pse}: {voltage} {current}"
    
    Examples:
      "0-0: power-on 3 15 48.500 325/800 35.2 "
      "0: 48.250 1250"
    
    Args:
        line: Single line from ESP32 output
        
    Returns:
        Dictionary with parsed data or None if not a port line
    """
    # Match port line: "0-0: power-on 3 15 48.500 325/800 35.2 error_msg"
    port_pattern = r'^(\d+)-(\d+):\s+(\S+)\s+(\S+)\s+(\S+)\s+(\S+)\s+(\S+)/(\S+)\s+(\S+)\s*(.*)$'
    match = re.match(port_pattern, line.strip())
    
    if not match:
        return None
    
    pse_num, port_num, state, poe_class, power_str, voltage_str, current_str, limit_str, temp_str, error = match.groups()
    # The ESP32 writes "power-on"; the coordinator, entities and card all
    # expect "power on" (as read_pse_port_status does for add-on boards).
    if state == "power-on":
        state = "power on"
    
    try:
        voltage_volts = float(voltage_str) if voltage_str != '?' else 0.0
        current_amps = float(current_str) if current_str != '?' else 0.0
        current_milliamps = int(current_amps * 1000)
        temperature_celsius = float(temp_str) if temp_str != '?' else 0.0
        
        # CRITICAL: The ESP32 sends voltage and current; calculate actual consumption.
        # Do NOT use the power field — that's just the PoE class allocation.
        # Real power = V × I (same logic as Interceptor with IP808AR).
        power_watts = round(voltage_volts * current_amps, 2)
        allocated_power = get_allocated_power_watts(poe_class)

        # Return RAW ESP32 coordinates — conversion to Linux port numbers happens at lookup time
        pse_num_int = int(pse_num)
        port_num_int = int(port_num)
        
        return {
            "pse_num": pse_num_int,  # ESP32 PSE number (0 or 1)
            "port_num": port_num_int,  # ESP32 port number (0-3)
            "available": True,
            "poe_system": "onboard",
            "state": state,
            "class": poe_class,
            "power_watts": power_watts,
            "allocated_power_watts": allocated_power,
            "voltage_volts": round(voltage_volts, 2),
            "current_milliamps": current_milliamps,
            "temperature_celsius": round(temperature_celsius, 1),
            "enabled": state not in ("disabled",),
            "error": error.strip() if error else "",
        }
    except (ValueError, IndexError) as ex:
        _LOGGER.debug("Failed to parse ESP32 line '%s': %s", line, ex)
        return None


async def _read_esp32_serial_stream(pse_num: int, port_num: int) -> dict[str, Any] | None:
    """Read ESP32 PoE monitor serial stream from /dev/pse or /dev/ttyAMA3.
    
    Reads the serial stream for ~3 seconds to capture multiple update cycles.
    The ESP32 outputs port data approximately once per second, so we need
    to read long enough to catch at least one full cycle.
    
    Args:
        pse_num: PSE controller number (0 or 1)
        port_num: Port number (0-7)
        
    Returns:
        Dictionary with PoE metrics or None if not found
    """
    # Try both /dev/pse (udev symlink) and /dev/ttyAMA3 (direct UART)
    for device_path in [Path("/dev/pse"), Path("/dev/ttyAMA3")]:
        if not await asyncio.to_thread(device_path.exists):
            continue
        
        try:
            _LOGGER.debug("Reading ESP32 stream from %s for PSE %d port %d", device_path, pse_num, port_num)
            
            # CRITICAL: ESP32 outputs at 115200 baud, must set before reading
            # Note: udev rule 60-pse.rules also sets this, but be explicit
            stty_proc = await asyncio.create_subprocess_exec(
                "stty", "-F", str(device_path), "115200", "raw", "-echo",
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            await stty_proc.communicate()
            
            # Read serial stream for 3 seconds to capture multiple update cycles
            # ESP32 outputs all ports once per second, so 3 seconds ensures we catch data
            proc = await asyncio.create_subprocess_exec(
                "timeout", "3", "cat", str(device_path),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL
            )
            
            stdout, _ = await proc.communicate()
            
            # Take the most recent occurrence (last in the stream)
            target_port_id = f"{pse_num}-{port_num}:"
            last_match = None
            for line in stdout.decode('utf-8', errors='ignore').split('\n'):
                if target_port_id in line:
                    parsed = _parse_esp32_line(line)
                    if parsed and parsed["pse_num"] == pse_num and parsed["port_num"] == port_num:
                        last_match = parsed  # Keep the most recent match
            
            if last_match:
                _LOGGER.debug("Found ESP32 data for port %s: %s", target_port_id, last_match)
                return last_match
            
            _LOGGER.debug("No ESP32 data found for %s in stream from %s", target_port_id, device_path)
            
        except Exception as ex:
            _LOGGER.debug("Failed to read ESP32 stream from %s: %s", device_path, ex)
            continue
    
    return None


async def _try_read_cruiser_pse_data(port_num: int) -> dict[str, Any] | None:
    """Try to read power data from Cruiser's ESP32 serial stream.
    
    CRITICAL ARCHITECTURE:
    - Cruiser: TPS23861 → ESP32-C6 (I2C) → CM5 (UART3) → /dev/ttyAMA3
    - Data format: Text lines from ESP32 firmware
    - ESP32 firmware reads TPS23861 and streams formatted data over UART
    
    ESP32 Protocol Format:
      "{pse}-{port}: {state} {class} {power} {voltage} {current}/{limit} {temp} {error}"
      Example: "0-0: power-on 3 15 48.500 325/800 35.2 "
    
    Args:
        port_num: Port number (0-7)
    
    Returns:
        Dictionary with power data if available, None if ESP32 not running
        or the port is on an add-on board
    """
    # CRITICAL: Hardware PSE-to-Port Mapping
    # Physical layout (looking at back of board):
    #   P1  P3  P5  P7
    #   P2  P4  P6  P8
    #
    # PSE Mapping:
    #   PSE 1 (left side)  → P1-P4 → Linux poe0-3
    #   PSE 0 (right side) → P5-P8 → Linux poe4-7
    #
    # Conversion: Linux port 0-7 → ESP32 PSE-port
    target = esp32_port(port_num)
    if target is None:
        return None
    pse_num, pse_port_num = target

    esp32_data = await _read_esp32_serial_stream(pse_num, pse_port_num)
    if esp32_data:
        return esp32_data
    
    # ESP32 not running or no data - return None
    # The caller will fall back to network-only data
    _LOGGER.debug("ESP32 data not available for port %d (PSE %d, local port %d)", 
                  port_num, pse_num, pse_port_num)
    return None


async def _read_link_state(sys_net_path: Path) -> tuple[str, bool, int]:
    """Read link state, admin state, and speed from sysfs.

    Returns:
        (link_state, admin_up, speed_mbps)
    """
    # Operational state
    link_state = "unknown"
    operstate_file = sys_net_path / "operstate"
    try:
        link_state = (await asyncio.to_thread(operstate_file.read_text)).strip()
    except FileNotFoundError:
        pass

    # Administrative state (IFF_UP flag)
    admin_up = False
    flags_file = sys_net_path / "flags"
    try:
        flags_hex = (await asyncio.to_thread(flags_file.read_text)).strip()
        admin_up = bool(int(flags_hex, 16) & 0x1)
    except FileNotFoundError:
        pass
    except (ValueError, OSError):
        admin_up = link_state in ("up", "lowerlayerdown")

    # Speed (only meaningful when link is up)
    speed_mbps = 0
    if link_state == "up":
        speed_file = sys_net_path / "speed"
        try:
            speed_mbps = int((await asyncio.to_thread(speed_file.read_text)).strip())
        except (ValueError, OSError):  # including a missing file
            pass

    return link_state, admin_up, speed_mbps


async def _read_traffic_stats(sys_net_path: Path) -> tuple[int, int]:
    """Read rx_bytes and tx_bytes from sysfs statistics.

    Returns:
        (rx_bytes, tx_bytes)
    """
    stats_path = sys_net_path / "statistics"
    rx_bytes = tx_bytes = 0
    for name, attr in [("rx_bytes", "rx_bytes"), ("tx_bytes", "tx_bytes")]:
        f = stats_path / name
        try:
            val = int((await asyncio.to_thread(f.read_text)).strip())
            if attr == "rx_bytes":
                rx_bytes = val
            else:
                tx_bytes = val
        except (ValueError, OSError):  # including a missing file
            pass
    return rx_bytes, tx_bytes


async def _try_bosch_detection(
    interface: str,
    link_state: str,
    rx_bytes: int,
    tx_bytes: int,
    connected_device: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """Detect Bosch camera via tcpdump if ARP is missing or manufacturer unknown."""
    should_try = False
    if not connected_device and link_state == "up" and (rx_bytes > MIN_TRAFFIC_BYTES or tx_bytes > MIN_TRAFFIC_BYTES):
        _LOGGER.debug("No ARP for %s, traffic detected (%d RX, %d TX) — trying Bosch detection",
                       interface, rx_bytes, tx_bytes)
        should_try = True
    elif connected_device and connected_device.get("manufacturer") == "Unknown" and link_state == "up":
        _LOGGER.debug("Unknown manufacturer for %s — trying Bosch detection", interface)
        should_try = True

    if not should_try:
        return connected_device

    bosch_info = await _detect_bosch_camera(interface)
    if not bosch_info:
        return connected_device

    bosch_fields = {
        "name": f"{bosch_info['model']} on {interface}",
        "device_type": bosch_info["device_type"],
        "manufacturer": bosch_info["manufacturer"],
        "model": bosch_info["model"],
        "detection_method": bosch_info["detection_method"],
    }
    if connected_device:
        connected_device.update(bosch_fields)
    else:
        # Bosch cameras broadcast via ethertype 0x2070, no IP/MAC from L2
        connected_device = {
            **bosch_fields,
            "ip_address": "N/A (Proprietary Protocol)",
            "mac_address": "N/A (Proprietary Protocol)",
        }
    return connected_device


async def _get_bridge_master(interface: str) -> str | None:
    """Return the bridge this interface is enslaved to, or None.

    A bridge member has a ``/sys/class/net/<iface>/master`` symlink pointing at
    the bridge netdev. Its basename is the bridge name (e.g. "br0"). Absence of
    the symlink means the port is not in switch/bridge mode.
    """
    master = Path(f"/sys/class/net/{interface}/master")

    def bridge_name() -> str | None:
        return master.resolve().name if master.exists() else None

    try:
        return await asyncio.to_thread(bridge_name)
    except OSError:
        return None


async def _collect_local_macs() -> set[str]:
    """Collect this host's own interface MACs (to exclude from FDB matches)."""
    macs: set[str] = set()
    net = Path("/sys/class/net")
    try:  # a missing directory is an OSError too
        entries = await asyncio.to_thread(lambda: list(net.iterdir()))
    except OSError:
        return macs
    for iface in entries:
        addr = iface / "address"
        try:
            mac = (await asyncio.to_thread(addr.read_text)).strip().lower()
            if mac:
                macs.add(mac)
        except OSError:
            pass
    return macs


def _is_multicast_mac(mac: str) -> bool:
    """True for multicast/broadcast MACs (least-significant bit of first octet)."""
    try:
        return bool(int(mac.split(":")[0], 16) & 0x01)
    except (ValueError, IndexError):
        return False


def _parse_bridge_fdb(output: str, own_macs: set[str]) -> list[str]:
    """Parse ``bridge fdb show dev poeN`` into external unicast MACs.

    A learned entry for a connected device looks like::

        24:52:6a:08:71:80 master br0

    We drop ``self`` and ``permanent`` entries (the port's own addresses,
    or an entry added by hand as ``local`` or with no state keyword),
    entries without ``master``, multicast/broadcast MACs, and any of this
    host's own interface MACs. A unicast entry pinned with ``static`` is
    kept.
    What remains is the MAC(s) of the device(s) behind the port.
    """
    macs: list[str] = []
    mac_re = re.compile(r"^[0-9a-f]{2}(?::[0-9a-f]{2}){5}$", re.IGNORECASE)
    for line in output.splitlines():
        parts = line.split()
        if not parts:
            continue
        mac = parts[0].lower()
        if not mac_re.match(mac):
            continue
        if "self" in parts or "permanent" in parts:
            continue
        if "master" not in parts:
            continue
        if _is_multicast_mac(mac) or mac in own_macs:
            continue
        if mac not in macs:
            macs.append(mac)
    return macs


async def _read_bridge_fdb(interface: str) -> str:
    """Run ``bridge fdb show dev <interface>`` and return stdout (empty on error)."""
    try:
        proc = await asyncio.create_subprocess_exec(
            "bridge", "fdb", "show", "dev", interface,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, _ = await proc.communicate()
        if proc.returncode != 0:
            return ""
        return stdout.decode(errors="ignore")
    except (OSError, FileNotFoundError) as ex:
        _LOGGER.debug("bridge fdb show failed for %s: %s", interface, ex)
        return ""


def _parse_arp_scan(output: str) -> dict[str, dict[str, str]]:
    """Parse ``arp-scan --plain`` output into {mac: {ip, vendor}}.

    Each result line is tab/space separated: ``<ip>\\t<mac>\\t<vendor>``.
    """
    result: dict[str, dict[str, str]] = {}
    line_re = re.compile(
        r"^(\d+\.\d+\.\d+\.\d+)\s+([0-9a-f]{2}(?::[0-9a-f]{2}){5})\s*(.*)$",
        re.IGNORECASE,
    )
    for line in output.splitlines():
        m = line_re.match(line.strip())
        if m:
            vendor = m.group(3).strip()
            # arp-scan appends "(DUP: N)" to duplicate responses; drop it.
            vendor = re.sub(r"\s*\(DUP:\s*\d+\)\s*$", "", vendor).strip()
            # arp-scan prints "(Unknown)" / "(Unknown: locally administered)"
            # when it cannot name the OUI; treat that as no vendor so it never
            # clobbers our built-in lookup.
            if vendor.startswith("(") and "Unknown" in vendor:
                vendor = ""
            result[m.group(2).lower()] = {
                "ip_address": m.group(1),
                "vendor": vendor,
            }
    return result


async def _bridge_has_ipv4(bridge: str) -> bool:
    """True if the bridge has an IPv4 address (required for --localnet).

    A pure L2 bridge (or one whose DHCP lease has not landed yet) has no IPv4,
    so ``arp-scan --localnet`` has no subnet to derive and would just error. In
    that case we skip the sweep and resolve MAC-only via the FDB.
    """
    try:
        proc = await asyncio.create_subprocess_exec(
            "ip", "-4", "-o", "addr", "show", "dev", bridge, "scope", "global",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, _ = await proc.communicate()
        return proc.returncode == 0 and bool(stdout.strip())
    except (OSError, FileNotFoundError):
        return False


# One arp-scan sweep is shared across all ports on the same bridge: every poeN
# port polls concurrently (read_all_onboard_ports gathers them), so without this
# a single cycle would fire N identical --localnet sweeps at the same subnet.
# {bridge: (monotonic_ts, result)} plus a per-bridge lock to collapse the herd.
_arp_scan_cache: dict[str, tuple[float, dict[str, dict[str, str]]]] = {}
_arp_scan_locks: dict[str, asyncio.Lock] = {}


async def _run_arp_scan(bridge: str) -> dict[str, dict[str, str]]:
    """Active-scan the bridge subnet once per cache window, {mac: {ip, vendor}}.

    Result is cached for ARP_SCAN_CACHE_TTL and shared across every port on the
    bridge, so a poll cycle sweeps the subnet at most once. arp-scan needs
    raw-socket privileges, so we run it via sudo (or directly when already
    root, e.g. in an HA container). EVERY outcome (success, no
    IPv4, failure, timeout) is cached, so a failing sweep does not make all 8
    concurrently-polling ports re-spawn arp-scan every cycle. Returns an empty
    map if the bridge has no IPv4, or arp-scan is missing/unprivileged/slow.
    """
    lock = _arp_scan_locks.setdefault(bridge, asyncio.Lock())
    async with lock:
        cached = _arp_scan_cache.get(bridge)
        if cached and (time.monotonic() - cached[0]) < ARP_SCAN_CACHE_TTL:
            return cached[1]

        result = await _do_arp_scan(bridge)
        _arp_scan_cache[bridge] = (time.monotonic(), result)
        return result


async def _do_arp_scan(bridge: str) -> dict[str, dict[str, str]]:
    """One uncached arp-scan sweep; returns {} on any non-success path."""
    if not await _bridge_has_ipv4(bridge):
        _LOGGER.debug("%s has no IPv4; skipping arp-scan sweep", bridge)
        return {}

    # Run arp-scan directly under sudo (no `timeout` wrapper): the NOPASSWD rule
    # can then whitelist just /usr/sbin/arp-scan, which cannot exec other
    # commands. asyncio.wait_for bounds the run instead.
    cmd = [
        *sudo_argv(ARP_SCAN_BIN),
        # --plain keeps the machine-parsable "ip\tmac\tvendor" format; do NOT
        # add --quiet, which drops the vendor column we enrich from.
        "--interface", bridge, "--localnet", "--plain",
    ]
    # Ubuntu 26.04's arp-scan can't find its default OUI db; point it at the
    # packaged file so the vendor column resolves. Skip if absent.
    if await asyncio.to_thread(Path(ARP_SCAN_OUI_FILE).exists):
        cmd.append(f"--ouifile={ARP_SCAN_OUI_FILE}")

    proc = None
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, _ = await asyncio.wait_for(
            proc.communicate(), timeout=ARP_SCAN_TIMEOUT
        )
        if proc.returncode != 0:
            return {}
        return _parse_arp_scan(stdout.decode(errors="ignore"))
    except asyncio.TimeoutError:
        _LOGGER.debug("arp-scan on %s exceeded %ss; giving up", bridge, ARP_SCAN_TIMEOUT)
        if proc is not None:
            # Best-effort; the sudo child runs as root so we likely cannot signal
            # it, but arp-scan self-terminates once its (subnet-bounded) sweep ends.
            try:
                proc.kill()
            except (ProcessLookupError, PermissionError):
                pass
        return {}
    except (OSError, FileNotFoundError) as ex:
        _LOGGER.debug("arp-scan failed on %s: %s", bridge, ex)
        return {}


async def _resolve_bridged_device(
    interface: str,
    link_state: str,
    connected_device: dict[str, Any] | None,
    enabled: bool = False,
) -> dict[str, Any] | None:
    """Resolve a device on a switch/bridge-mode port via bridge FDB + arp-scan.

    No-op unless the feature is enabled (operator opt-in), the port is up,
    per-port ARP came back empty, and the port is actually a bridge member. This
    means non-switch-mode boards see zero behaviour change.
    """
    if not enabled or connected_device or link_state != "up":
        return connected_device

    bridge = await _get_bridge_master(interface)
    if not bridge:
        return connected_device

    own_macs = await _collect_local_macs()
    fdb_macs = _parse_bridge_fdb(await _read_bridge_fdb(interface), own_macs)
    if not fdb_macs:
        return connected_device

    mac = fdb_macs[0]
    if len(fdb_macs) > 1:
        _LOGGER.debug("%s has %d learned MACs, using first: %s",
                      interface, len(fdb_macs), mac)

    arp = await _run_arp_scan(bridge)
    hit = arp.get(mac)

    device: dict[str, Any] = {"mac_address": mac, "arp_state": "BRIDGE_FDB"}
    if hit:
        device["ip_address"] = hit["ip_address"]
        device["detection_method"] = f"bridge FDB ({bridge}) + arp-scan"
    else:
        device["detection_method"] = f"bridge FDB ({bridge})"

    enriched = await enrich_device_info(device)
    # arp-scan ships a full IEEE OUI database; prefer it when our built-in
    # lookup could not name the vendor.
    if enriched.get("manufacturer") in (None, "Unknown") and hit and hit["vendor"]:
        enriched["manufacturer"] = hit["vendor"]
    return enriched


def _build_onboard_result(
    *,
    link_state: str,
    admin_up: bool,
    speed_mbps: int,
    rx_bytes: int,
    tx_bytes: int,
    connected_device: dict[str, Any] | None,
    real_power_data: dict[str, Any] | None,
) -> dict[str, Any]:
    """Assemble the return dict for a single onboard port."""
    if real_power_data:
        poe_class = real_power_data.get("class", "?")
        # Admin state overrides hardware state — TPS23861 keeps delivering
        # power after `ip link set down`, but UI should show "disabled".
        hw_state = real_power_data["state"]
        state = "disabled" if not admin_up else hw_state
        return {
            "available": True,
            "poe_system": "onboard",
            "state": state,
            "link_state": link_state,
            "speed_mbps": speed_mbps,
            "rx_bytes": rx_bytes,
            "tx_bytes": tx_bytes,
            "connected_device": connected_device,
            "power_watts": real_power_data["power_watts"],
            "allocated_power_watts": get_allocated_power_watts(poe_class),
            "voltage_volts": real_power_data["voltage_volts"],
            "current_milliamps": real_power_data["current_milliamps"],
            "temperature_celsius": real_power_data.get("temperature_celsius", 0.0),
            "class": poe_class,
            "enabled": admin_up,
        }

    # Fallback: mock power metrics (ESP32 data not available)
    power_watts = 0.0
    poe_class = "?"
    if link_state == "up":
        if speed_mbps >= 1000:
            power_watts, poe_class = 12.5, "3"
        elif speed_mbps > 0:
            power_watts, poe_class = 8.0, "2"

    if not admin_up:
        state = "disabled"
    elif link_state == "up":
        state = "power on"
    else:
        state = "searching"

    return {
        "available": True,
        "poe_system": "onboard",
        "state": state,
        "link_state": link_state,
        "speed_mbps": speed_mbps,
        "rx_bytes": rx_bytes,
        "tx_bytes": tx_bytes,
        "connected_device": connected_device,
        "power_watts": round(power_watts, 2),
        "allocated_power_watts": get_allocated_power_watts(poe_class),
        "power_mocked": True,
        "voltage_volts": 48.0 if link_state == "up" else 0.0,
        "current_milliamps": int((power_watts / 48.0) * 1000) if link_state == "up" else 0,
        "class": poe_class,
        "enabled": admin_up,
    }


async def read_network_port_status(interface: str, esp32_data_map: dict[tuple[int, int], dict[str, Any]] | None = None, switch_mode_discovery: bool = False) -> dict[str, Any]:
    """Read onboard PoE network interface status (Cruiser Carrier Board).

    Reads real power data from /dev/pse* (ESP32/TPS23861) when available,
    falls back to network-only data with mocked power metrics.

    Args:
        interface: Network interface name (e.g., "poe0")
        esp32_data_map: Pre-read ESP32 data keyed by (pse_num, port_num)

    Returns:
        Dictionary with port status information
    """
    port_num = poe_port_number(interface)
    if port_num is None:
        _log_unavailable(
            f"interface {interface}", "%s is not a PoE port (poe0, poe1, ...)", interface
        )
        return {
            "available": False,
            "state": "error",
            "error": f"{interface} is not a PoE port",
        }

    try:
        sys_net_path = Path(f"/sys/class/net/{interface}")
        if not await asyncio.to_thread(sys_net_path.exists):
            return {"available": False, "state": "unavailable", "link_state": "down"}

        # Resolve ESP32 power data
        real_power_data = None
        if esp32_data_map is not None:
            # None for a Cruiser's add-on board port: its reading is not
            # known, so it gets the network estimate, not another port's power.
            target = esp32_port(port_num)
            real_power_data = esp32_data_map.get(target) if target else None
        else:
            real_power_data = await _try_read_cruiser_pse_data(port_num)

        link_state, admin_up, speed_mbps = await _read_link_state(sys_net_path)
        rx_bytes, tx_bytes = await _read_traffic_stats(sys_net_path)

        connected_device = await _get_connected_device_from_arp(interface)
        # Switch/bridge mode: per-port ARP is empty, resolve via bridge FDB +
        # arp-scan before the (slower) proprietary-protocol tcpdump fallback.
        connected_device = await _resolve_bridged_device(
            interface, link_state, connected_device, switch_mode_discovery,
        )
        connected_device = await _try_bosch_detection(
            interface, link_state, rx_bytes, tx_bytes, connected_device,
        )

        _log_available(f"interface {interface}")
        return _build_onboard_result(
            link_state=link_state,
            admin_up=admin_up,
            speed_mbps=speed_mbps,
            rx_bytes=rx_bytes,
            tx_bytes=tx_bytes,
            connected_device=connected_device,
            real_power_data=real_power_data,
        )

    except Exception as ex:
        _log_unavailable(
            f"interface {interface}",
            "Failed to read network port status %s: %s", interface, ex,
        )
        return {"available": False, "state": "error", "error": _READ_FAILED}


async def _get_connected_device_from_arp(interface: str) -> dict[str, str] | None:
    """Get connected device information from ARP table with enrichment.
    
    Args:
        interface: Network interface name
    
    Returns:
        Dictionary with device IP, MAC, manufacturer, and hostname (if available)
    """
    try:
        # Run: ip neigh show dev poe0
        proc = await asyncio.create_subprocess_exec(
            "ip", "neigh", "show", "dev", interface,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE
        )
        stdout, _ = await proc.communicate()
        
        if proc.returncode != 0:
            return None
        
        output = stdout.decode().strip()
        if not output:
            return None
        
        # Parse ARP/NDP entry - supports both IPv4 and IPv6
        # iproute2 format:  10.200.0.197 lladdr 00:13:e2:1f:bc:b9 REACHABLE
        # BusyBox format:   192.168.86.93 lladdr 24:52:6a:08:71:80 used 0/0/0 probes 4 STALE
        # IPv6 example:     fe80::2652:6aff:fe08:7180 lladdr 24:52:6a:08:71:80 STALE
        #
        # NOTE: BusyBox ip (used inside HA Docker containers) inserts extra fields
        # ("used X/X/X probes N") between the MAC address and the NUD state.
        # We use .*? to skip any intermediate fields.
        
        # Try IPv4 first
        ipv4_match = re.search(r"(\d+\.\d+\.\d+\.\d+)\s+lladdr\s+([\da-f:]+).*?\b(REACHABLE|STALE|DELAY|PROBE)\b", output, re.IGNORECASE)
        if ipv4_match:
            device_info = {
                "ip_address": ipv4_match.group(1),
                "mac_address": ipv4_match.group(2),
                "arp_state": ipv4_match.group(3).upper(),
            }
            
            # Enrich with manufacturer and hostname
            enriched_info = await enrich_device_info(device_info)
            
            await _confirm_vcs_as_bosch(interface, enriched_info)
            
            return enriched_info
        
        # Try IPv6 (neighbor discovery) — also handles BusyBox extra fields
        ipv6_match = re.search(r"([\da-f:]+)\s+lladdr\s+([\da-f:]+).*?\b(REACHABLE|STALE|DELAY|PROBE)\b", output, re.IGNORECASE)
        if ipv6_match:
            ipv6_addr = ipv6_match.group(1)
            mac_addr = ipv6_match.group(2)
            
            # Validate it's actually IPv6 (contains multiple colons, not a MAC)
            if ipv6_addr.count(':') >= 2:
                device_info = {
                    "ip_address": ipv6_addr,
                    "mac_address": mac_addr,
                    "arp_state": ipv6_match.group(3).upper(),
                }
                
                # Enrich with manufacturer and hostname
                enriched_info = await enrich_device_info(device_info)
                
                await _confirm_vcs_as_bosch(interface, enriched_info)
                
                return enriched_info
        
        return None
        
    except Exception as ex:
        _LOGGER.debug("Failed to get ARP info for %s: %s", interface, ex)
        return None


# A 0x2070 capture is Bosch when any of these appears in the ASCII column.
BOSCH_SIGNATURES: tuple[str, ...] = ("Bosch", "FLEXIDOME", "DINION", "AUTODOME")

# Model families, in the order we prefer them when several appear, matched
# only to the end of that line. The long names match in any case and may
# follow a printable length byte. The short names are capitals only, with no
# letter on either side: a case-blind "MIC" matched "dynamic".
BOSCH_MODEL_FAMILIES: tuple[str, ...] = ("FLEXIDOME", "DINION", "AUTODOME", "MIC", "NBN")
_BOSCH_SHORT_FAMILIES: frozenset[str] = frozenset({"MIC", "NBN"})
_BOSCH_MODEL_PATTERNS: tuple[re.Pattern[str], ...] = tuple(
    re.compile(rf"(?<![A-Za-z])({family}(?![a-z])[^\n]*)")
    if family in _BOSCH_SHORT_FAMILIES
    else re.compile(rf"({family}[^\n]*)", re.IGNORECASE)
    for family in BOSCH_MODEL_FAMILIES
)


def _bosch_model_from_capture(output: str) -> str:
    """Return the Bosch model name in a tcpdump -XX capture, or "Unknown Model"."""
    for pattern in _BOSCH_MODEL_PATTERNS:
        match = pattern.search(output)
        if match:
            model = re.sub(r"[^\x20-\x7E]+", " ", match.group(1)).strip()
            if model:
                return model
    return "Unknown Model"


async def _confirm_vcs_as_bosch(interface: str, enriched_info: dict[str, Any] | None) -> None:
    """VCS Video Communication Systems is the OUI Bosch cameras use. Confirm by capture."""
    manufacturer = enriched_info.get("manufacturer", "") if enriched_info else ""
    if not manufacturer.startswith("VCS Video Communication Systems"):
        return
    _LOGGER.debug("VCS device detected on %s, checking if it's a Bosch camera", interface)
    bosch_info = await _detect_bosch_camera(interface)
    if bosch_info:
        _LOGGER.info("Confirmed VCS device on %s is a Bosch camera: %s", interface, bosch_info.get("model", "Unknown"))
        enriched_info["manufacturer"] = "Bosch"
        enriched_info["model"] = bosch_info.get("model", "Camera")


async def _detect_bosch_camera(interface: str) -> dict[str, str] | None:
    """Detect Bosch camera via proprietary protocol packet capture.
    
    Bosch cameras use ethertype 0x2070 and broadcast discovery packets
    containing manufacturer and model information in plaintext.
    
    Args:
        interface: Network interface name
    
    Returns:
        Dictionary with manufacturer and model info, or None if not Bosch
    """
    try:
        # Capture a few packets to look for Bosch protocol
        # tcpdump requires root privileges, so we use sudo (or run directly
        # when already root, e.g. in an HA container)
        proc = await asyncio.create_subprocess_exec(
            *sudo_argv("timeout", str(TCPDUMP_TIMEOUT), "tcpdump"),
            "-i", interface,
            "-c", str(BOSCH_PACKET_COUNT),  # Capture packets for detection
            "-XX",  # Hex dump with ASCII
            "-n",  # Don't resolve names
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE
        )
        stdout, _ = await proc.communicate()
        
        # timeout returns 124 if it timed out, 0 if tcpdump finished naturally
        if proc.returncode not in (0, 124):
            return None
        
        output = stdout.decode(errors='ignore')
        
        # Look for Bosch signatures in the capture
        if any(sig in output for sig in BOSCH_SIGNATURES):
            model = _bosch_model_from_capture(output)
            manufacturer = "Bosch Security Systems"
            device_type = "Camera"
            
            _LOGGER.info("Detected Bosch camera on %s: %s", interface, model)
            
            return {
                "manufacturer": manufacturer,
                "model": model,
                "device_type": device_type,
                "detection_method": "Bosch proprietary protocol",
            }
        
        return None
        
    except Exception as ex:
        _LOGGER.debug("Failed to detect Bosch camera on %s: %s", interface, ex)
        return None


async def read_all_addon_ports(pse_id: str, port_count: int = 8) -> dict[int, dict[str, Any]]:
    """Read all ports for an add-on PoE board.
    
    On the Interceptor, the IP179H DSA switch creates network interfaces
    named poe0-poe7 (for pse0) or poe8-poe15 (for pse1).  The mapping
    is: poe{pse_num * 8 + port_num}.
    
    Args:
        pse_id: PSE controller ID (e.g., "pse0")
        port_count: Number of ports to read (default 8)
    
    Returns:
        Dictionary mapping port number to port status
    """
    tasks = [
        read_pse_port_status(pse_id, port_num)
        for port_num in range(port_count)
    ]
    
    results = await asyncio.gather(*tasks, return_exceptions=True)
    
    pse_num = int(pse_id.replace("pse", ""))
    
    port_data = {}
    for port_num, result in enumerate(results):
        if isinstance(result, Exception):
            _log_unavailable(
                f"{pse_id} port {port_num}",
                "Failed to read port %s/%d: %s", pse_id, port_num, result,
            )
            port_data[port_num] = {
                "available": False,
                "state": "error",
                "error": _READ_FAILED,
            }
        else:
            # Interceptor interface naming: poe{pse_num * 8 + port_num}
            # pse0 → poe0-poe7, pse1 → poe8-poe15
            interface = f"poe{pse_num * 8 + port_num}"
            
            port_status = result.copy()
            if port_status.get("available", False):
                device_info = await _get_connected_device_from_arp(interface)
                if device_info:
                    port_status["connected_device"] = device_info
            
            port_data[port_num] = port_status
    
    return port_data


async def _read_all_esp32_data() -> dict[tuple[int, int], dict[str, Any]]:
    """Read all ESP32 data in one pass to avoid serial port conflicts.
    
    Returns:
        Dictionary mapping (pse_num, port_num) to port data
    """
    esp32_data = {}
    
    # Try both /dev/pse (udev symlink) and /dev/ttyAMA3 (direct UART)
    for device_path in [Path("/dev/pse"), Path("/dev/ttyAMA3")]:
        if not await asyncio.to_thread(device_path.exists):
            continue
        
        try:
            _LOGGER.debug("Reading ESP32 stream from %s for all ports", device_path)
            
            # Configure serial port for ESP32 (115200 baud, raw mode, no echo)
            stty_proc = await asyncio.create_subprocess_exec(
                "stty", "-F", str(device_path), "115200", "raw", "-echo",
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            await stty_proc.communicate()
            
            # Read serial stream for 3 seconds to capture multiple update cycles
            proc = await asyncio.create_subprocess_exec(
                "timeout", "3", "cat", str(device_path),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL
            )
            
            stdout, _ = await proc.communicate()
            
            # Keep the most recent data for each port
            for line in stdout.decode('utf-8', errors='ignore').split('\n'):
                parsed = _parse_esp32_line(line)
                if parsed:
                    key = (parsed["pse_num"], parsed["port_num"])
                    esp32_data[key] = parsed  # Keep most recent
            
            if esp32_data:
                _LOGGER.debug("Found ESP32 data for %d ports", len(esp32_data))
                break  # Successfully read data, no need to try other device
            
        except Exception as ex:
            _LOGGER.debug("Failed to read ESP32 stream from %s: %s", device_path, ex)
            continue
    
    return esp32_data


async def esp32_port_confirms(
    pse_num: int, port_num: int, enabled: bool, written: bool = True
) -> bool:
    """Read a port's state back after enable-port or disable-port was written.

    The ESP32 does not acknowledge a command, but it prints every port's state
    about once a second. False when it still prints the old state, or prints
    nothing at all (it is not running). When its text cannot be read, or has
    no line for the port (another program reads the device too), nothing is
    known: that is logged, and `written` (did the write succeed) is the
    answer. A write that timed out may still have reached the ESP32.
    """
    try:
        lock = _esp32_read_lock()
        # Only the wait: a watch that has begun ends by itself, with a result.
        async with asyncio.timeout(ESP32_READBACK_LIMIT):
            await lock.acquire()
        try:
            confirmed = await _watch_esp32_port(pse_num, port_num, enabled)
        finally:
            lock.release()
    except (OSError, ValueError, TimeoutError) as err:
        # (ValueError: a line without an end.)
        _LOGGER.debug("Reading back ESP32 port %d-%d failed: %r", pse_num, port_num, err)
        confirmed = None
    if confirmed is None:
        _LOGGER.warning(
            "Could not read back whether the PoE controller %s port %d-%d",
            "enabled" if enabled else "disabled", pse_num, port_num,
        )
    return written if confirmed is None else confirmed


async def _watch_esp32_port(pse_num: int, port_num: int, enabled: bool) -> bool | None:
    """Watch the ESP32's text for the port's state; None if it does not tell."""
    for device_path in ESP32_DEVICE_PATHS:
        if await asyncio.to_thread(device_path.exists):
            break
    else:
        return None

    # The first poll has set the line up (stty) before any port entity exists.
    proc = await asyncio.create_subprocess_exec(
        "cat", str(device_path),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    loop = asyncio.get_running_loop()
    started = loop.time()
    heard = unchanged = False
    try:
        async with asyncio.timeout(ESP32_READBACK_SECONDS):
            async for line in proc.stdout:
                if loop.time() - started < ESP32_READBACK_STALE_SECONDS:
                    continue
                heard = True  # old text does not show that it still runs
                port = _parse_esp32_line(line.decode(errors="ignore"))
                if not port or (port["pse_num"], port["port_num"]) != (pse_num, port_num):
                    continue
                if port["enabled"] is enabled:
                    return True
                unchanged = True
        return False if unchanged else None  # `cat` ended by itself
    except TimeoutError:
        return False if unchanged or not heard else None
    finally:
        try:
            proc.kill()
        except ProcessLookupError:
            pass  # it ended already
        # Bounded: the caller holds the lock the poll needs.
        try:
            await asyncio.wait_for(proc.wait(), ESP32_READER_KILL_WAIT)
        except TimeoutError:
            _LOGGER.warning("The ESP32 reader (pid %s) did not stop", proc.pid)


async def read_all_onboard_ports(interfaces: list[str], switch_mode_discovery: bool = False) -> dict[str, dict[str, Any]]:
    """Read all onboard PoE network interfaces.

    Reads ESP32 data once for all ports to avoid serial port conflicts,
    then reads network status for each interface.

    Args:
        interfaces: list of interface names (e.g., ["poe0", "poe1", ...])
        switch_mode_discovery: resolve bridge-member ports via FDB + arp-scan

    Returns:
        Dictionary mapping interface name to port status
    """
    # Read all ESP32 data in one pass
    async with _esp32_read_lock():
        esp32_data_map = await _read_all_esp32_data()

    # Now read network status for each interface (can be parallel)
    # An add-on board port gets no ESP32 data: it would be another port's.
    first_addon = first_addon_port(interfaces)
    tasks = [
        read_network_port_status(
            interface,
            esp32_data_map
            if (number := poe_port_number(interface)) is not None and number < first_addon
            else {},
            switch_mode_discovery,
        )
        for interface in interfaces
    ]
    
    results = await asyncio.gather(*tasks, return_exceptions=True)
    
    port_data = {}
    for interface, result in zip(interfaces, results):
        if isinstance(result, Exception):
            _log_unavailable(
                f"interface {interface}",
                "Failed to read interface %s: %s", interface, result,
            )
            port_data[interface] = {
                "available": False,
                "state": "error",
                "error": _READ_FAILED,
            }
        else:
            port_data[interface] = result
    
    return port_data

