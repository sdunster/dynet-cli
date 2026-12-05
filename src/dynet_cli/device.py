"""Talk to one device: interrogate it, read its memory, flash it, set a channel.

These use DyNet 2 device requests, which carry a source address that replies
are addressed back to. By default that is System Builder's (0xDA box 1),
which devices are known to answer.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

from aiodynet import (
    MAIN_EEPROM,
    MAX_MEMORY_CHUNK,
    DeviceIdentify,
    DeviceStatusReport,
    DeviceStatusType,
    Dynet2BuildNumberReply,
    Dynet2Command,
    Dynet2DeviceRequest,
    Dynet2PcbVersionReply,
    Dynet2ReadMemory,
    Dynet2RequestSerialNumber,
    Dynet2SerialNumberReply,
    Dynet2SignonReply,
    Dynet2StatusReply,
    Dynet2StatusRequest,
    DynetError,
    MemoryReadError,
    PhysicalStateType,
    RequestDeviceStatus,
    RequestMotionLevel,
    RequestPhysicalState,
    StatusQuery,
)

from .render import motion_timer_s, motion_timer_text

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping

    from aiodynet import DynetClient, Received

type Address = tuple[int, int]
"""A device code and box number."""

SYSTEM_BUILDER: Final[Address] = (0xDA, 1)
"""The address System Builder sends device requests from."""

HEX_DUMP_WIDTH = 16


@dataclass(frozen=True, slots=True)
class DeviceType:
    """What is known about one device code."""

    products: str
    """The products that use this code, as System Builder names them."""
    eeprom_size: int
    """Bytes of main EEPROM."""


DEVICE_TYPES: Final[Mapping[int, DeviceType]] = {
    0x4C: DeviceType("DDRC1220FR relay controller", 0x8000),
    0x64: DeviceType("DDBC320-DALI ballast controller", 0x10000),
    0xB3: DeviceType("DUS360CR or DUS90CS sensor", 0x8000),
    0xDC: DeviceType("PDEG Ethernet gateway", 0x10000),
    0xFD: DeviceType("PA6BPA Antumbra panel", 0x10000),
}
"""The device codes seen at one site in November 2026. Others exist.

Product names are System Builder's for the devices at that site; a device
code can cover more than one product (0xB3 is both sensors). EEPROM sizes were
measured: each device refused a read starting at its size ("Failure to read -
Memory does not exist") and answered one below it. The 64 KiB devices
answered at 0xFFFF, the highest address a read can ask for, and their upper
halves held different data from their lower halves, so the address doesn't
wrap. Every device of a type measured the same, across firmware versions."""

DEFAULT_EEPROM_SIZE: Final = 0x8000
"""How much `dump` reads from a device type not in `DEVICE_TYPES`."""


def eeprom_size(device_code: int, selector: bytes = MAIN_EEPROM) -> int | None:
    """Return the size of a device type's memory, or None if it isn't known.

    Only the main EEPROM's size is known, so other selectors give None.
    """
    device_type = DEVICE_TYPES.get(device_code)
    if selector != MAIN_EEPROM or device_type is None:
        return None
    return device_type.eeprom_size


def device_name(device: Address) -> str:
    """Name a device by address, with its product where the code is known."""
    name = f"device 0x{device[0]:02x} box {device[1]}"
    device_type = DEVICE_TYPES.get(device[0])
    return f"{name} ({device_type.products})" if device_type else name


FLASH_INTERVAL: Final = 2.0
"""Seconds between "silence" commands while flashing, as System Builder does."""


class NoReplyError(DynetError):
    """A device didn't answer in time."""


def device_request(
    device: Address, source: Address, command: int
) -> Dynet2DeviceRequest:
    """Build a DyNet 2 device request from `source` to `device`."""
    return Dynet2DeviceRequest(
        device_code=device[0],
        box=device[1],
        source_device_code=source[0],
        source_box=source[1],
        command=command,
    )


async def _ask[T](query: Awaitable[T]) -> T | None:
    """Return the answer, or None if the device doesn't answer in time."""
    try:
        return await query
    except TimeoutError:
        return None


def _record(info: dict[str, object], reply: object) -> None:
    """Put what a reply says into `info`."""
    match reply:
        case Dynet2SignonReply(bootloader=True):
            info["bootloader"] = reply.firmware_version
        case Dynet2SignonReply():
            info["firmware"] = reply.firmware_version
            info["max_rx_size"] = reply.max_rx_size
            info["max_tx_size"] = reply.max_tx_size
        case Dynet2BuildNumberReply(bootloader=True):
            info["bootloader_build"] = reply.build
        case Dynet2BuildNumberReply():
            info["firmware_build"] = reply.build
        case Dynet2PcbVersionReply(version=version, revision=revision):
            info["pcb_version"] = f"{version}.{revision}"
        case Dynet2SerialNumberReply(serial_number=serial):
            info["serial_number"] = serial
        case DeviceStatusReport():
            info["application_running"] = reply.application_running


INFO_COMMANDS: Final = (
    Dynet2Command.SIGNON,
    Dynet2Command.BOOTLOADER_SIGNON,
    Dynet2Command.FIRMWARE_BUILD,
    Dynet2Command.BOOTLOADER_BUILD,
    Dynet2Command.PCB_VERSION,
)


async def device_info(
    client: DynetClient, device: Address, source: Address, timeout: float
) -> dict[str, object]:
    """Ask a device everything it is known to answer. Missing answers are None."""
    info: dict[str, object] = dict.fromkeys(INFO_LABELS)
    for command in INFO_COMMANDS:
        request = device_request(device, source, command)
        _record(info, await _ask(client.query(request, timeout=timeout)))
    serial = Dynet2RequestSerialNumber(
        device_code=device[0],
        box=device[1],
        source_device_code=source[0],
        source_box=source[1],
    )
    _record(info, await _ask(client.query(serial, timeout=timeout)))
    status = RequestDeviceStatus(
        device_code=device[0],
        box=device[1],
        status_type=DeviceStatusType.BOOTLOADER_RUNNING_REASON,
    )
    _record(info, await _ask(client.query(status, timeout=timeout)))
    return info


INFO_LABELS: Final = {
    "firmware": "firmware",
    "firmware_build": "firmware build",
    "bootloader": "bootloader",
    "bootloader_build": "bootloader build",
    "pcb_version": "PCB version",
    "serial_number": "serial number",
    "application_running": "running",
    "max_rx_size": "max rx packet",
    "max_tx_size": "max tx packet",
}


def render_info(device: Address, info: dict[str, object]) -> str:
    """Format `device_info` for people."""
    lines = [device_name(device)]
    for key, label in INFO_LABELS.items():
        value = info[key]
        if value is None:
            text = "no answer"
        elif key == "application_running":
            text = "application" if value else "bootloader"
        elif key.startswith("max_"):
            text = f"{value} bytes"
        else:
            text = str(value)
        lines.append(f"  {label:<17}{text}")
    return "\n".join(lines)


async def light_level(
    client: DynetClient, device: Address, source: Address, timeout: float
) -> int:
    """Ask a sensor for its light level in lux."""
    request = Dynet2StatusRequest(
        device_code=device[0],
        box=device[1],
        source_device_code=source[0],
        source_box=source[1],
        query=StatusQuery.PE_CELL_LIGHT_LEVEL,
    )
    report = await client.query(request, timeout=timeout)
    return report.value


MOTION_STATES: Final = {
    "motion_timer": PhysicalStateType.MOTION_TIMER,
    "state_0x0d": 0x0D,
    "state_0x10": 0x10,
}
"""The readings `motion_state` asks for, by name. A D5Sen answers all three;
only the motion timer's meaning is known."""

MOTION_LABELS: Final = {
    "motion_timer": "motion timer",
    "state_0x0d": "reading 0x0d",
    "state_0x10": "reading 0x10",
    "motion_level": "motion level",
}


async def motion_state(
    client: DynetClient, device: Address, timeout: float
) -> dict[str, int | None]:
    """Ask a motion sensor for its motion readings, with DyNet 1 requests.

    Returns each raw value by name (see `MOTION_LABELS`), or None where the
    sensor didn't answer. Sends four requests.
    """
    code, box = device
    result: dict[str, int | None] = {}
    for name, state_type in MOTION_STATES.items():
        request = RequestPhysicalState(device_code=code, box=box, state_type=state_type)
        report = await _ask(client.query(request, timeout=timeout))
        result[name] = None if report is None else report.value
    level = await _ask(
        client.query(RequestMotionLevel(device_code=code, box=box), timeout=timeout)
    )
    result["motion_level"] = None if level is None else level.level_raw
    return result


def motion_timer_seconds(raw: int | None) -> int | None:
    """Return the no-motion countdown: seconds left, or negative once it ran out.

    The sensor counts a 16-bit value down through zero and on from 0xFFFF
    (see aiodynet's `PhysicalStateReport.motion_timer_s`).
    """
    if raw is None:
        return None
    return motion_timer_s(raw)


def render_motion(device: Address, state: Mapping[str, int | None]) -> str:
    """Format `motion_state` for people."""
    lines = [device_name(device)]
    for key, label in MOTION_LABELS.items():
        value = state[key]
        if value is None:
            text = "no answer"
        elif key == "motion_timer":
            text = motion_timer_text(value)
        else:
            text = str(value)
        lines.append(f"  {label:<13}{text}")
    return "\n".join(lines)


async def bus_voltage(
    client: DynetClient,
    device: Address,
    source: Address,
    *,
    timeout: float,
    dynet2: bool = False,
) -> float:
    """Ask a device for the DyNet bus voltage it measures, in volts.

    Panels and relay controllers answered the DyNet 1 request at one site;
    System Builder asked sensors with the DyNet 2 one (`dynet2`). Raises
    `TimeoutError` if no answer arrives in `timeout` seconds.
    """
    code, box = device
    if not dynet2:
        report = await client.query(
            RequestDeviceStatus(
                device_code=code, box=box, status_type=DeviceStatusType.BUS_VOLTAGE
            ),
            timeout=timeout,
        )
        assert report.volts is not None  # noqa: S101 - query matched the type
        return report.volts
    loop = asyncio.get_running_loop()
    back: asyncio.Future[float] = loop.create_future()

    def match(received: Received) -> None:
        message = received.message
        if (
            isinstance(message, Dynet2StatusReply)
            and (message.device_code, message.box) == device
            and message.volts is not None
            and not back.done()
        ):
            back.set_result(message.volts)

    unsubscribe = client.subscribe(match)
    try:
        async with asyncio.timeout(timeout):
            await client.send(
                Dynet2StatusRequest(
                    device_code=code,
                    box=box,
                    source_device_code=source[0],
                    source_box=source[1],
                    query=StatusQuery.BUS_VOLTAGE,
                    first=0,
                    last=0,
                )
            )
            return await back
    finally:
        unsubscribe()


async def read_memory(  # noqa: PLR0913
    client: DynetClient,
    device: Address,
    source: Address,
    address: int,
    length: int,
    *,
    selector: bytes = MAIN_EEPROM,
    timeout: float,
    retries: int = 0,
    progress: Callable[[int], None] | None = None,
    stop_at_end: bool = False,
) -> bytes:
    """Read `length` bytes from `address`, in chunks a 128-byte frame holds.

    Each chunk is asked for up to ``1 + retries`` times before giving up, and
    `progress` is called with the number of bytes read so far after each.

    A device refuses a read that starts past the end of its memory, which
    raises `MemoryReadError`. With `stop_at_end`, a refusal instead ends the
    read: the end is found exactly, with one-byte reads inside the last chunk
    (the device pads a read that runs past its end with 0xFF), and the bytes
    up to it are returned, so the result can be shorter than `length`. A
    refusal of the first chunk still raises, as there is nothing to return.
    """
    data = bytearray()
    last = 0
    while len(data) < length:
        start = address + len(data)
        size = min(MAX_MEMORY_CHUNK, length - len(data))
        try:
            chunk = await _read_chunk(
                client, device, source, start, size, selector, timeout, retries
            )
        except MemoryReadError:
            if not (stop_at_end and data):
                raise
            end = await _find_end(
                client, device, source, start - last, start, selector, timeout, retries
            )
            del data[end - address :]
            return bytes(data)
        data += chunk
        last = len(chunk)
        if progress is not None:
            progress(len(data))
    return bytes(data)


async def _find_end(  # noqa: PLR0913, PLR0917
    client: DynetClient,
    device: Address,
    source: Address,
    good: int,
    refused: int,
    selector: bytes,
    timeout: float,
    retries: int,
) -> int:
    """Find the first address the device refuses, between `good` and `refused`."""
    while refused - good > 1:
        middle = (good + refused) // 2
        try:
            await _read_chunk(
                client, device, source, middle, 1, selector, timeout, retries
            )
        except MemoryReadError:
            refused = middle
        else:
            good = middle
    return refused


async def _read_chunk(  # noqa: PLR0913, PLR0917
    client: DynetClient,
    device: Address,
    source: Address,
    start: int,
    size: int,
    selector: bytes,
    timeout: float,
    retries: int,
) -> bytes:
    for attempt in range(retries + 1):
        request = Dynet2ReadMemory(
            device_code=device[0],
            box=device[1],
            source_device_code=source[0],
            source_box=source[1],
            address=start,
            length=size,
            selector_raw=selector,
        )
        try:
            reply = await client.query(request, timeout=timeout)
        except TimeoutError as err:
            if attempt < retries:
                continue
            msg = f"no answer for {size} byte(s) at 0x{start:04x}"
            raise NoReplyError(msg) from err
        if len(reply.data) != size:
            msg = f"asked for {size} byte(s) at 0x{start:04x}, got {len(reply.data)}"
            raise DynetError(msg)
        return reply.data
    msg = "unreachable"  # pragma: no cover - the loop returns or raises
    raise AssertionError(msg)  # pragma: no cover


BLANK: Final = 0xFF
"""Erased EEPROM reads as 0xFF."""


def compact_hex_dump(address: int, data: bytes) -> str:
    """Like `hex_dump`, but runs of blank (all 0xFF) lines become one line."""
    lines: list[str] = []
    blank_from: int | None = None
    for offset in range(0, len(data), HEX_DUMP_WIDTH):
        row = data[offset : offset + HEX_DUMP_WIDTH]
        if row == bytes((BLANK,)) * len(row):
            if blank_from is None:
                blank_from = address + offset
            continue
        if blank_from is not None:
            lines.append(_blank_line(blank_from, address + offset))
            blank_from = None
        lines.append(f"0x{address + offset:04x}  {row.hex(' ')}")
    if blank_from is not None:
        lines.append(_blank_line(blank_from, address + len(data)))
    return "\n".join(lines)


def _blank_line(start: int, end: int) -> str:
    return f"0x{start:04x}  ff … (blank to 0x{end - 1:04x}, {end - start} bytes)"


MERGE_GAP: Final = 64
"""Blank gaps shorter than this don't split a data range in a summary."""


def data_ranges(
    address: int, data: bytes, *, merge_gap: int = 0
) -> list[tuple[int, int]]:
    """Find the runs that aren't blank 0xFF, as (first, last) addresses.

    Runs separated by fewer than `merge_gap` blank bytes are joined, so a
    table with blank padding in each entry reads as one range.
    """
    ranges: list[tuple[int, int]] = []
    start: int | None = None
    for offset, byte in enumerate(data):
        if byte != BLANK and start is None:
            start = offset
        elif byte == BLANK and start is not None:
            ranges.append((address + start, address + offset - 1))
            start = None
    if start is not None:
        ranges.append((address + start, address + len(data) - 1))
    merged: list[tuple[int, int]] = []
    for first, last in ranges:
        if merged and first - merged[-1][1] - 1 < merge_gap:
            merged[-1] = (merged[-1][0], last)
        else:
            merged.append((first, last))
    return merged


def hex_dump(address: int, data: bytes) -> str:
    """Format memory as lines of 16 bytes, each with its address."""
    return "\n".join(
        f"0x{address + offset:04x}  {data[offset : offset + HEX_DUMP_WIDTH].hex(' ')}"
        for offset in range(0, len(data), HEX_DUMP_WIDTH)
    )


async def flash(  # noqa: PLR0913
    client: DynetClient,
    device: Address,
    source: Address,
    *,
    count: int,
    interval: float = FLASH_INTERVAL,
    sent: Callable[[Dynet2DeviceRequest], None],
) -> None:
    """Make a device flash `count` times, then always tell it to go back to work.

    This is System Builder's "flash": "Silence. Listen to me" makes the device
    blink three times and stop sending, and "Go back to work" ends that. The
    second is sent even if the first part is interrupted, so the device isn't
    left silent. `sent` is called with each command once it has gone out.
    """
    try:
        for _ in range(count):
            silence = device_request(device, source, Dynet2Command.SILENCE)
            await client.send(silence)
            sent(silence)
            await asyncio.sleep(interval)
    finally:
        await go_back_to_work(client, device, source, sent=sent)


async def go_back_to_work(
    client: DynetClient,
    device: Address,
    source: Address,
    *,
    sent: Callable[[Dynet2DeviceRequest], None],
) -> None:
    """Tell a device to go back to work, ending a "silence"."""
    back = device_request(device, source, Dynet2Command.GO_BACK_TO_WORK)
    await client.send(back)
    sent(back)


async def reset(
    client: DynetClient, device: Address, source: Address, *, timeout: float
) -> DeviceIdentify:
    """Restart a device and wait for it to announce itself.

    This is System Builder's "Reset the device", which it sends after every
    configuration write. The device restarts with the configuration it has
    stored, so settings that were only changed at run time go back to what
    was programmed. It answers with a `DeviceIdentify` that has `after_reset`
    set. Raises `NoReplyError` if that doesn't arrive in `timeout` seconds.
    """
    loop = asyncio.get_running_loop()
    back: asyncio.Future[DeviceIdentify] = loop.create_future()

    def match(received: Received) -> None:
        message = received.message
        if (
            isinstance(message, DeviceIdentify)
            and message.after_reset
            and (message.device_code, message.box) == device
            and not back.done()
        ):
            back.set_result(message)

    unsubscribe = client.subscribe(match)
    try:
        await client.send(device_request(device, source, Dynet2Command.RESET))
        try:
            async with asyncio.timeout(timeout):
                return await back
        except TimeoutError as err:
            msg = f"no Device Identify after the reset within {timeout:g}s"
            raise NoReplyError(msg) from err
    finally:
        unsubscribe()
