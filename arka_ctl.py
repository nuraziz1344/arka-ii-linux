#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Linux CLI tool to manage Rexus Arka II (RX-107) over /dev/hidraw*."""

import argparse
import glob
import json
import os
import select
import sys
import time

SUPPORTED_DEVICES = (
    ("0000248A", "0000FA02", "Telink Wireless Receiver (248a:fa02)"),
    ("0000248A", "0000FB01", "Rexus Arka II Wired (248a:fb01)"),
    ("0000248A", "00005B49", "Rexus Arka II Wired Legacy (248a:5b49)"),
)

DEFAULT_DPI_STAGES = (400, 800, 1200, 1600, 2400, 3600)
DEFAULT_ACTIVE_DPI_STAGE = 1  # 800 DPI (Green indicator)
DEFAULT_LED_MODE = "breathing"
DEFAULT_LED_RGB = (255, 0, 0)
DEFAULT_LED_BRIGHTNESS = 3
DEFAULT_LED_SPEED = 4
DEFAULT_POLL_RATE = 1000

DPI_INDICATOR_COLORS = (
    ("Red", (255, 0, 0)),
    ("Green", (0, 200, 83)),
    ("Blue", (41, 121, 255)),
    ("Lemon", (238, 255, 65)),
    ("Cyan", (0, 229, 255)),
    ("Magenta", (255, 0, 255)),
)

COMMIT_MASKS = (0x04, 0x01, 0x02, 0x08, 0x10)

# Default V1 button + scroll matrix:
# 8 physical buttons (slots 0..7) + Scroll Up (slot 0x16 = 0x8B) + Scroll Down (slot 0x17 = 0x8C).
DEFAULT_BUTTON_MATRIX = {
    0: (0x81, 0x00, 0x00, 0x00),   # Left Click (Fun 1)
    1: (0x82, 0x00, 0x00, 0x00),   # Right Click (Fun 2)
    2: (0x83, 0x00, 0x00, 0x00),   # Middle Click (Fun 3)
    3: (0x85, 0x00, 0x00, 0x00),   # Back (Fun 4)
    4: (0x84, 0x00, 0x00, 0x00),   # Forward (Fun 5)
    5: (0x85, 0x00, 0x00, 0x00),   # Side Back (Fun 4)
    6: (0x84, 0x00, 0x00, 0x00),   # Side Forward (Fun 5)
    7: (0x9F, 0x00, 0x00, 0x00),   # DPI Loop (Fun 60)
    0x16: (0x8B, 0x00, 0x00, 0x00),  # Scroll Up (BUTTON_INFO_40, Fun 52)
    0x17: (0x8C, 0x00, 0x00, 0x00),  # Scroll Down (BUTTON_INFO_41, Fun 53)
}

LED_MODES = {
    "off": 0x00,
    "steady": 0x01,
    "breathing": 0x02,
    "neon": 0x03,
    "wave": 0x04,
    "reactive": 0x05,
    "marquee": 0x06,
    "rainbow": 0x07,
}

LED_MODE_SLOTS = {
    "off": 1,
    "steady": 2,
    "breathing": 3,
    "neon": 4,
    "wave": 5,
    "reactive": 6,
    "marquee": 7,
    "rainbow": 8,
}

POLL_RATES = {
    125: 0x00,
    250: 0x01,
    500: 0x02,
    1000: 0x03,
}
POLL_RATE_BY_CODE = {code: hz for hz, code in POLL_RATES.items()}
LED_MODE_BY_SLOT = {slot: name for name, slot in LED_MODE_SLOTS.items()}

# Sensor 33252 (0x81E4, PMW3325 variant) DPI lookup tables:
# Steps 1..50 (100..5000 DPI, 100-DPI step): hi=0x00, lo=table_lo_100[step - 1]
SENSOR_33252_LO_100_5000 = (
    2, 4, 6, 8, 11, 13, 15, 18, 20, 22,
    25, 27, 29, 32, 34, 36, 39, 41, 43, 46,
    48, 50, 52, 55, 57, 59, 62, 64, 66, 69,
    71, 73, 76, 78, 80, 83, 85, 87, 90, 92,
    94, 97, 99, 101, 104, 106, 108, 111, 113, 115,
)
# Steps 51..75 (5200..10000 DPI, 200-DPI step): hi=0x01, lo=table_lo_200[step - 51]
SENSOR_33252_LO_5200_10000 = (
    59, 62, 64, 66, 69, 71, 73, 76, 78, 80,
    83, 85, 87, 90, 92, 94, 97, 99, 101, 104,
    106, 108, 111, 113, 115,
)
DPI_MIN = 100
DPI_MAX = 10000

BATTERY_THRESHOLDS = (
    (4200, 100),
    (4100, 90),
    (4000, 80),
    (3900, 70),
    (3800, 60),
    (3700, 50),
    (3500, 40),
    (3400, 30),
    (3200, 20),
)


def find_hidraw_device():
    """Return (dev_path, info_dict) for the first matching Rexus Arka II interface."""
    for uevent_path in sorted(glob.glob("/sys/class/hidraw/hidraw*/device/uevent")):
        try:
            with open(uevent_path, "r", encoding="utf-8", errors="replace") as f:
                lines = dict(
                    line.strip().split("=", 1)
                    for line in f
                    if "=" in line
                )
        except OSError:
            continue

        hid_id = lines.get("HID_ID", "").upper()
        hid_phys = lines.get("HID_PHYS", "")
        for vid, pid, desc in SUPPORTED_DEVICES:
            if f":{vid}:{pid}" in hid_id and (
                "input0" in hid_phys or hid_phys == ""
            ):
                name = uevent_path.split("/")[4]
                return f"/dev/{name}", {
                    "path": f"/dev/{name}",
                    "description": desc,
                    "driver": lines.get("DRIVER", "unknown"),
                    "hid_name": lines.get("HID_NAME", "unknown"),
                    "hid_phys": hid_phys,
                }
    return None, None


def build_packet(cmd, addr_lo=0, addr_hi=0, length=0, payload=b"", tag=0):
    """Build a 33-byte Report ID 0x05 packet."""
    pkt = bytearray(33)
    pkt[0] = 0x05
    pkt[2] = 0xFA
    pkt[3] = cmd & 0xFF
    pkt[4] = addr_lo & 0xFF
    pkt[5] = addr_hi & 0xFF
    pkt[6] = length & 0xFF
    pkt[7] = tag & 0xFF
    if payload:
        end = min(8 + len(payload), 33)
        pkt[8:end] = payload[: end - 8]
    pkt[1] = (sum(pkt[2:8]) & 0xFF) ^ 0x66
    return bytes(pkt)


def build_session_begin_packet():
    """Build wireless config session begin packet (0x46 00)."""
    return build_packet(0x46, addr_lo=0x00)


def build_session_end_packet():
    """Build wireless config session end/commit packet (0x46 01)."""
    return build_packet(0x46, addr_lo=0x01)


def build_commit_packet(mask):
    """Build a 33-byte commit/apply packet (0x40 F3 <mask>)."""
    return build_packet(0x40, addr_lo=0xF3, addr_hi=mask)


def build_commit_packets():
    """Build the 5 mandatory wireless commit packets."""
    return [build_commit_packet(mask) for mask in COMMIT_MASKS]


def snap_dpi(dpi_value):
    """Clamp and snap a DPI value to valid V1 33252 steps (100..5000 by 100, 5200..10000 by 200)."""
    val = max(DPI_MIN, min(DPI_MAX, int(round(dpi_value))))
    if val <= 5000:
        return max(100, int(round(val / 100.0)) * 100)
    return max(5200, min(10000, 5000 + int(round((val - 5000) / 200.0)) * 200))


def encode_dpi_33252(dpi_value):
    """Return (lo, hi) sensor register bytes for V1 sensor 33252 (0x81E4)."""
    snapped = snap_dpi(dpi_value)
    if snapped <= 5000:
        idx = (snapped // 100) - 1
        return SENSOR_33252_LO_100_5000[idx], 0x00
    idx = ((snapped - 5200) // 200)
    return SENSOR_33252_LO_5200_10000[idx], 0x01


def decode_status_event(resp):
    """Decode spontaneous passive Report ID 0x05 / cmd 0x49 notification from mouse."""
    if not resp or len(resp) < 8 or resp[0] != 0x05 or resp[2] != 0xFA or resp[3] != 0x49:
        return None
    poll_code = resp[6]
    led_code = resp[7]
    return {
        "profile": resp[4],
        "dpi_stage": resp[5],
        "poll_rate_code": poll_code,
        "poll_rate_hz": POLL_RATE_BY_CODE.get(poll_code),
        "led_mode_code": led_code,
        "led_mode": LED_MODE_BY_SLOT.get(led_code),
        "raw": resp[4:8].hex(" "),
    }


def build_battery_packet():
    """Build the 33-byte battery query packet (05 24 FA 48 ...)."""
    return build_packet(0x48)


def decode_battery(resp):
    """Decode 33-byte battery response."""
    if len(resp) < 8:
        raise ValueError("Battery response must be at least 8 bytes")
    b4, b5, b6 = resp[4], resp[5], resp[6]
    if b4 == 0 and b5 == 0 and b6 == 0:
        return {"sleeping": True, "charging": False, "voltage_mv": 0, "percentage": 0}
    adc = (b5 << 8) | b4
    mv = (adc * 990) // 240
    charging = bool(b6)
    pct = 10
    for threshold, val in BATTERY_THRESHOLDS:
        if mv >= threshold:
            pct = val
            break
    return {
        "sleeping": False,
        "charging": charging,
        "voltage_mv": mv,
        "percentage": pct,
    }


def build_general_packets(
    poll_rate_hz=DEFAULT_POLL_RATE,
    active_profile=0,
    active_dpi_stage=DEFAULT_ACTIVE_DPI_STAGE,
    led_mode=DEFAULT_LED_MODE,
):
    """Build wireless general config packets (cmd=0x01: polling rate, active profile/DPI/LED slot)."""
    rate_code = POLL_RATES[poll_rate_hz]
    led_slot = LED_MODE_SLOTS[led_mode]
    stage = active_dpi_stage & 0xFF
    payload = bytes(
        [stage] * 5
        + [0x00, active_profile & 0xFF, 0x01, 0x01, 0x01, 0x01]
        + [rate_code] * 5
        + [0x1F, stage, led_slot]
    )
    return [
        build_packet(0x01, addr_lo=0x00, length=0x13, tag=0xD1, payload=payload),
        build_packet(0x01, addr_lo=0x7F, length=0x01, tag=0xD3, payload=bytes([0x1A])),
    ]


def build_button_map_packets(button_matrix=None):
    """Build wireless button & scroll wheel matrix packets.

    Always preserves slots 0..7 and scroll encoder slots 0x16 (0x8B Up) / 0x17 (0x8C Down).
    """
    matrix = DEFAULT_BUTTON_MATRIX if button_matrix is None else button_matrix
    buf = bytearray(98)
    buf[0] = 0x0A
    buf[1] = 0x00
    for slot, entry in matrix.items():
        if 0 <= slot < 24:
            pos = 2 + slot * 4
            buf[pos : pos + 4] = bytes(entry[:4])

    return [
        build_packet(0x03, addr_lo=0x00, length=0x02, tag=0xD1, payload=bytes(buf[0:2])),
        build_packet(0x03, addr_lo=0x02, length=0x18, tag=0xD2, payload=bytes(buf[2:26])),
        build_packet(0x03, addr_lo=0x1A, length=0x18, tag=0xD2, payload=bytes(buf[26:50])),
        build_packet(0x03, addr_lo=0x32, length=0x18, tag=0xD2, payload=bytes(buf[50:74])),
        build_packet(0x03, addr_lo=0x4A, length=0x18, tag=0xD2, payload=bytes(buf[74:98])),
        build_packet(0x03, addr_lo=0x62, length=0x04, tag=0xD2, payload=bytes([0xFF, 0xFF, 0xFF, 0xFF])),
        build_packet(0x03, addr_lo=0x7F, length=0x01, tag=0xD3, payload=bytes([0x1A])),
    ]


def build_dpi_table_packets(dpi_values=DEFAULT_DPI_STAGES):
    """Build wireless DPI stage table packets (cmd=0x02) using V1 sensor 33252 (0x81E4)."""
    stages = [snap_dpi(v) for v in list(dpi_values)[:6]]
    while len(stages) < 6:
        stages.append(DEFAULT_DPI_STAGES[len(stages)])

    packets = [
        build_packet(0x02, addr_lo=0x00, length=0x01, tag=0xD1, payload=bytes([len(stages)])),
    ]
    for stage, dpi_value in enumerate(stages):
        lo, hi = encode_dpi_33252(dpi_value)
        offset = (0x01 + stage * 5) & 0xFF
        payload = bytes([0x01, lo, hi, lo, hi])
        packets.append(build_packet(0x02, addr_lo=offset, length=0x05, tag=0xD2, payload=payload))

    packets.append(build_packet(0x02, addr_lo=0x7F, length=0x01, tag=0xD3, payload=bytes([0x1A])))
    return packets


def build_led_table_packets(rgb=DEFAULT_LED_RGB, brightness=DEFAULT_LED_BRIGHTNESS, speed=DEFAULT_LED_SPEED):
    """Build wireless 80-byte LED table packets."""
    r, g, b = (max(0, min(255, int(c))) for c in rgb)
    br = max(0, min(4, int(brightness)))
    sp = max(1, min(8, int(speed)))

    table = bytearray(80)
    entries = [
        bytes([0x80, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00]),  # 1: off
        bytes([0x80, r, g, b, 0x01, 0x00, 0x02, br]),             # 2: steady
        bytes([0x80, r, g, b, 0x01, sp, 0x04, 0x03]),             # 3: breathing
        bytes([0x80, 0x00, 0x00, 0x00, 0x01, sp, 0x01, 0x03]),    # 4: neon
        bytes([0x80, 0x00, 0x00, 0x00, 0x01, sp, 0x08, br]),      # 5: wave
        bytes([0x80, 0x00, 0x00, 0x00, 0x05, sp, 0x01, br]),      # 6: reactive
        bytes([0x80, 0x00, 0x00, 0x00, 0x07, 0x00, 0x00, br]),    # 7: marquee
        bytes([0x80, 0x00, 0x00, 0x00, 0x06, sp, 0x00, br]),      # 8: rainbow/streaming
        bytes([0x80, 0x00, 0x00, 0x00, 0x08, sp, 0x00, br]),      # 9: trailing
        bytes([0x80, 0x00, 0x00, 0x00, 0x09, sp, 0x00, br]),      # 10: extra
    ]
    for idx, entry in enumerate(entries):
        table[idx * 8 : (idx + 1) * 8] = entry

    return [
        build_packet(0x04, addr_lo=0x00, length=0x18, tag=0xD1, payload=bytes(table[0:24])),
        build_packet(0x04, addr_lo=0x18, length=0x18, tag=0xD2, payload=bytes(table[24:48])),
        build_packet(0x04, addr_lo=0x30, length=0x18, tag=0xD2, payload=bytes(table[48:72])),
        build_packet(0x04, addr_lo=0x48, length=0x08, tag=0xD2, payload=bytes(table[72:80])),
        build_packet(0x04, addr_lo=0x7F, length=0x01, tag=0xD3, payload=bytes([0x1A])),
    ]


def build_full_sync_packets(
    dpi_values=DEFAULT_DPI_STAGES,
    active_dpi_stage=DEFAULT_ACTIVE_DPI_STAGE,
    poll_rate_hz=DEFAULT_POLL_RATE,
    led_mode=DEFAULT_LED_MODE,
    led_rgb=DEFAULT_LED_RGB,
    led_brightness=DEFAULT_LED_BRIGHTNESS,
    led_speed=DEFAULT_LED_SPEED,
    active_profile=0,
    button_matrix=None,
):
    """Build the complete V1 master wireless sync session:

    0x46 00 -> cmd=0x01 -> cmd=0x03 (buttons + scroll) -> cmd=0x02 (DPI)
    -> cmd=0x04 (LED) -> 5x commit (0x40 F3 04/01/02/08/10) -> 0x46 01.
    """
    return [
        build_session_begin_packet(),
        *build_general_packets(
            poll_rate_hz=poll_rate_hz,
            active_profile=active_profile,
            active_dpi_stage=active_dpi_stage,
            led_mode=led_mode,
        ),
        *build_button_map_packets(button_matrix=button_matrix),
        *build_dpi_table_packets(dpi_values=dpi_values),
        *build_led_table_packets(rgb=led_rgb, brightness=led_brightness, speed=led_speed),
        *build_commit_packets(),
        build_session_end_packet(),
    ]


def build_led_packets(
    mode_name,
    rgb,
    brightness=DEFAULT_LED_BRIGHTNESS,
    speed=DEFAULT_LED_SPEED,
    profile=0,
    poll_rate_hz=DEFAULT_POLL_RATE,
    active_dpi_stage=DEFAULT_ACTIVE_DPI_STAGE,
    dpi_values=DEFAULT_DPI_STAGES,
):
    """Build a complete wireless sync session updating LED settings."""
    return build_full_sync_packets(
        dpi_values=dpi_values,
        active_dpi_stage=active_dpi_stage,
        poll_rate_hz=poll_rate_hz,
        led_mode=mode_name,
        led_rgb=rgb,
        led_brightness=brightness,
        led_speed=speed,
        active_profile=profile,
    )


def build_all_dpi_packets(
    dpi_values,
    profile=0,
    active_dpi_stage=DEFAULT_ACTIVE_DPI_STAGE,
    poll_rate_hz=DEFAULT_POLL_RATE,
    led_mode=DEFAULT_LED_MODE,
    led_rgb=DEFAULT_LED_RGB,
    led_brightness=DEFAULT_LED_BRIGHTNESS,
    led_speed=DEFAULT_LED_SPEED,
):
    """Build a complete wireless sync session updating all 6 DPI stages."""
    return build_full_sync_packets(
        dpi_values=dpi_values,
        active_dpi_stage=active_dpi_stage,
        poll_rate_hz=poll_rate_hz,
        led_mode=led_mode,
        led_rgb=led_rgb,
        led_brightness=led_brightness,
        led_speed=led_speed,
        active_profile=profile,
    )


def build_dpi_packets(
    dpi_value,
    stage=DEFAULT_ACTIVE_DPI_STAGE,
    profile=0,
    poll_rate_hz=DEFAULT_POLL_RATE,
    led_mode=DEFAULT_LED_MODE,
):
    """Build a complete wireless sync session updating a single DPI stage."""
    stages = list(DEFAULT_DPI_STAGES)
    if 0 <= stage < 6:
        stages[stage] = dpi_value
    return build_full_sync_packets(
        dpi_values=stages,
        active_dpi_stage=stage if 0 <= stage < 6 else DEFAULT_ACTIVE_DPI_STAGE,
        poll_rate_hz=poll_rate_hz,
        led_mode=led_mode,
        active_profile=profile,
    )


def build_pollrate_packets(
    rate_hz,
    active_profile=0,
    active_dpi_stage=DEFAULT_ACTIVE_DPI_STAGE,
    led_mode=DEFAULT_LED_MODE,
    dpi_values=DEFAULT_DPI_STAGES,
    led_rgb=DEFAULT_LED_RGB,
    led_brightness=DEFAULT_LED_BRIGHTNESS,
    led_speed=DEFAULT_LED_SPEED,
):
    """Build a complete wireless sync session updating polling rate."""
    return build_full_sync_packets(
        dpi_values=dpi_values,
        active_dpi_stage=active_dpi_stage,
        poll_rate_hz=rate_hz,
        led_mode=led_mode,
        led_rgb=led_rgb,
        led_brightness=led_brightness,
        led_speed=led_speed,
        active_profile=active_profile,
    )


def send_packet(fd, pkt, expect_cmd=None, timeout_ms=250):
    """Write a 33-byte packet and wait for a Report ID 0x05 response."""
    os.write(fd, pkt)
    deadline = time.monotonic() + (timeout_ms / 1000.0)
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        rlist, _, _ = select.select([fd], [], [], remaining)
        if not rlist:
            return None
        data = os.read(fd, 64)
        if not data or data[0] != 0x05:
            continue
        if expect_cmd is not None and len(data) > 3 and data[3] != expect_cmd:
            continue
        return data


def open_device(device_path):
    """Open hidraw device for read/write with actionable permission error."""
    try:
        return os.open(device_path, os.O_RDWR | os.O_NONBLOCK)
    except PermissionError as exc:
        print(
            f"Error: Permission denied opening {device_path}.\n"
            "Install the udev rule first:\n"
            "  sudo cp 70-rexus-arka-ii.rules /etc/udev/rules.d/\n"
            "  sudo udevadm control --reload-rules && sudo udevadm trigger",
            file=sys.stderr,
        )
        raise SystemExit(1) from exc


def query_battery(dev_path, timeout_ms=250):
    """Query battery status over hidraw; raises OSError/PermissionError on open/IO failure."""
    fd = os.open(dev_path, os.O_RDWR | os.O_NONBLOCK)
    try:
        resp = send_packet(fd, build_battery_packet(), expect_cmd=0x48, timeout_ms=timeout_ms)
    finally:
        os.close(fd)
    if not resp:
        return None
    info = decode_battery(resp)
    info["raw"] = resp[4:8].hex(" ")
    return info


def listen_status_events(dev_path, callback, stop_event=None, poll_interval_s=0.1):
    """Passively listen (O_RDONLY, zero writes) for spontaneous 0x49 status reports."""
    fd = os.open(dev_path, os.O_RDONLY | os.O_NONBLOCK)
    try:
        while stop_event is None or not stop_event.is_set():
            rlist, _, _ = select.select([fd], [], [], poll_interval_s)
            if not rlist:
                continue
            try:
                data = os.read(fd, 64)
            except BlockingIOError:
                continue
            event = decode_status_event(data)
            if event is not None:
                callback(event)
    finally:
        os.close(fd)


def send_packets(dev_path, packets, delay_s=0.01, timeout_ms=150, retries=5):
    """Send a sequence of 33-byte packets over hidraw with ACK verification and retries."""
    fd = os.open(dev_path, os.O_RDWR | os.O_NONBLOCK)
    try:
        while True:
            try:
                os.read(fd, 64)
            except BlockingIOError:
                break

        for pkt in packets:
            expects_ack = pkt[3] <= 0x0A or pkt[3] in (0x40, 0x46)
            if not expects_ack:
                os.write(fd, pkt)
                if delay_s > 0:
                    time.sleep(delay_s)
                continue

            acked = False
            for _ in range(retries):
                os.write(fd, pkt)
                if delay_s > 0:
                    time.sleep(delay_s)

                deadline = time.monotonic() + (timeout_ms / 1000.0)
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    rlist, _, _ = select.select([fd], [], [], remaining)
                    if not rlist:
                        break
                    data = os.read(fd, 64)
                    if not data or len(data) < 9 or data[0] != 0x05 or data[2] != 0xFA:
                        continue
                    if data[3] != pkt[3] or data[4] != pkt[4] or data[6] != pkt[6]:
                        continue
                    if pkt[3] <= 0x0A:
                        if data[7] == 0xEE:
                            continue
                        if pkt[6] > 0 and data[8 : 8 + pkt[6]] != pkt[8 : 8 + pkt[6]]:
                            continue
                    acked = True
                    break

                if acked:
                    break
                time.sleep(0.05)

            if not acked:
                raise TimeoutError(f"No ACK for cmd 0x{pkt[3]:02x} offset 0x{pkt[4]:02x}")
    finally:
        os.close(fd)


def parse_rgb(hex_str):
    s = hex_str.lstrip("#")
    if len(s) != 6:
        raise argparse.ArgumentTypeError("Color must be 6 hex digits (e.g. ff0000)")
    return tuple(int(s[i : i + 2], 16) for i in (0, 2, 4))


def main():
    parser = argparse.ArgumentParser(description="Rexus Arka II (RX-107) Linux HID CLI")
    parser.add_argument("--device", help="Explicit hidraw device path (e.g. /dev/hidraw0)")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("info", help="Show detected mouse hidraw device and permissions")

    p_bat = sub.add_parser("battery", help="Query mouse battery status")
    p_bat.add_argument("--json", action="store_true", help="Output JSON (e.g. for Waybar/Polybar)")
    p_bat.add_argument(
        "--watch",
        nargs="?",
        const=5.0,
        type=float,
        metavar="SEC",
        help="Poll battery continuously every SEC seconds (default: 5)",
    )
    p_bat.add_argument("--dry-run", action="store_true", help="Print packet without sending")

    p_led = sub.add_parser("led", help="Configure mouse LED")
    p_led.add_argument("--mode", choices=sorted(LED_MODES), default=DEFAULT_LED_MODE)
    p_led.add_argument("--color", type=parse_rgb, default=DEFAULT_LED_RGB, help="Hex RGB, e.g. ff0000")
    p_led.add_argument("--brightness", type=int, default=DEFAULT_LED_BRIGHTNESS, help="Brightness (0..4)")
    p_led.add_argument("--speed", type=int, default=DEFAULT_LED_SPEED, help="Effect speed (1..8)")
    p_led.add_argument("--profile", type=int, default=0, help="Profile index (0..4)")
    p_led.add_argument("--dry-run", action="store_true", help="Print packets without sending")

    p_dpi = sub.add_parser("dpi", help="Configure mouse DPI stage (100..10000)")
    p_dpi.add_argument("value", type=int, help="DPI value (100..5000 step 100; 5200..10000 step 200)")
    p_dpi.add_argument("--stage", type=int, default=DEFAULT_ACTIVE_DPI_STAGE, help="DPI stage (0..5)")
    p_dpi.add_argument("--profile", type=int, default=0, help="Profile index (0..4)")
    p_dpi.add_argument("--dry-run", action="store_true", help="Print packets without sending")

    p_poll = sub.add_parser("pollrate", help="Configure polling rate (Hz)")
    p_poll.add_argument("rate", type=int, choices=sorted(POLL_RATES), help="125, 250, 500, or 1000")
    p_poll.add_argument("--dry-run", action="store_true", help="Print packets without sending")

    p_listen = sub.add_parser(
        "listen",
        help="Read-only passive listener for spontaneous 0x49 DPI/LED/Profile button events",
    )
    p_listen.add_argument("--json", action="store_true", help="Output events as JSON lines")

    args = parser.parse_args()

    dev_path = args.device
    info = None
    if not dev_path:
        dev_path, info = find_hidraw_device()

    if args.command == "info":
        if not dev_path:
            print("No Rexus Arka II (248a:fa02 / 248a:fb01 / 248a:5b49) hidraw device found.")
            return 1
        rw_ok = os.access(dev_path, os.R_OK | os.W_OK)
        print(f"Device:      {dev_path}")
        if info:
            print(f"Description: {info['description']}")
            print(f"Driver:      {info['driver']}")
            print(f"HID Name:    {info['hid_name']}")
        print(f"R/W Access:  {'yes' if rw_ok else 'no (install 70-rexus-arka-ii.rules)'}")
        return 0

    if args.command == "battery":
        pkt = build_battery_packet()
        if args.dry_run:
            print("TX:", pkt.hex(" "))
            return 0
        if not dev_path:
            print("Error: No Rexus Arka II device found.", file=sys.stderr)
            return 1

        def query_once():
            fd = open_device(dev_path)
            try:
                resp = send_packet(fd, pkt, expect_cmd=0x48, timeout_ms=250)
            finally:
                os.close(fd)
            if not resp:
                if args.json:
                    print(json.dumps({"sleeping": True, "error": "no_response"}))
                else:
                    print("No response (mouse may be sleeping or disconnected).")
                return 1
            info_bat = decode_battery(resp)
            if args.json:
                print(json.dumps(info_bat))
            elif info_bat["sleeping"]:
                print("Battery: sleeping / disconnected (00 00 00)")
            else:
                chg = " (charging)" if info_bat["charging"] else ""
                print(
                    f"Battery: {info_bat['percentage']}%{chg} "
                    f"({info_bat['voltage_mv'] / 1000:.2f}V, raw: {resp[4]:02x} {resp[5]:02x} {resp[6]:02x} {resp[7]:02x})"
                )
            return 0

        if args.watch is not None:
            try:
                while True:
                    query_once()
                    sys.stdout.flush()
                    time.sleep(max(0.5, args.watch))
            except KeyboardInterrupt:
                return 0
        return query_once()

    if args.command == "listen":
        if not dev_path:
            print("Error: No Rexus Arka II device found.", file=sys.stderr)
            return 1

        def on_event(ev):
            if args.json:
                print(json.dumps(ev), flush=True)
            else:
                stage = ev["dpi_stage"]
                color_name = (
                    DPI_INDICATOR_COLORS[stage][0]
                    if 0 <= stage < len(DPI_INDICATOR_COLORS)
                    else "?"
                )
                print(
                    f"Event 0x49: profile={ev['profile'] + 1} "
                    f"dpi_stage={stage + 1} ({color_name}) "
                    f"poll={ev['poll_rate_hz'] or ev['poll_rate_code']}Hz "
                    f"led={ev['led_mode'] or ev['led_mode_code']} "
                    f"[raw: {ev['raw']}]",
                    flush=True,
                )

        if not args.json:
            print(f"Listening (read-only) on {dev_path} for 0x49 status events... Press Ctrl+C to stop.")
        try:
            listen_status_events(dev_path, on_event)
        except PermissionError as exc:
            print(f"Error: Permission denied opening {dev_path}.", file=sys.stderr)
            raise SystemExit(1) from exc
        except KeyboardInterrupt:
            return 0
        return 0

    if args.command == "led":
        pkts = build_led_packets(args.mode, args.color, args.brightness, args.speed, args.profile)
    elif args.command == "dpi":
        pkts = build_dpi_packets(args.value, args.stage, args.profile)
    elif args.command == "pollrate":
        pkts = build_pollrate_packets(args.rate)
    else:
        return 1

    if args.dry_run:
        for p in pkts:
            print("TX:", p.hex(" "))
        return 0

    if not dev_path:
        print("Error: No Rexus Arka II device found.", file=sys.stderr)
        return 1
    try:
        send_packets(dev_path, pkts)
    except PermissionError as exc:
        print(
            f"Error: Permission denied opening {dev_path}.\n"
            "Install the udev rule first:\n"
            "  sudo cp 70-rexus-arka-ii.rules /etc/udev/rules.d/\n"
            "  sudo udevadm control --reload-rules && sudo udevadm trigger",
            file=sys.stderr,
        )
        raise SystemExit(1) from exc
    except TimeoutError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    print("OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
