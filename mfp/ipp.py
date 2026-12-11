"""IPP attribute parsing (RFC 8010) and a platform-level status summary.

The parser accepts a full IPP response or the bare attribute-group stream that
WinRT ``IppPrintDevice.GetPrinterAttributesAsBuffer`` returns.
"""
from __future__ import annotations

import struct
from typing import Any

DELIMITERS = {0x01, 0x02, 0x03, 0x04, 0x05, 0x06, 0x07}
END = 0x03
BEG_COLLECTION, END_COLLECTION, MEMBER_NAME = 0x34, 0x37, 0x4A
INT_TAGS = {0x21, 0x23}
TEXT_TAGS = {0x35, 0x36, 0x41, 0x42, 0x44, 0x45, 0x46, 0x47, 0x48, 0x49}
OUT_OF_BAND = {0x10: "unsupported", 0x12: "unknown", 0x13: "no-value"}

PRINTER_STATES = {3: "idle", 4: "processing", 5: "stopped"}


def _decode_value(tag: int, raw: bytes) -> Any:
    if tag in INT_TAGS:
        return struct.unpack(">i", raw)[0]
    if tag == 0x22:
        return raw[:1] == b"\x01"
    if tag == 0x33:
        lo, hi = struct.unpack(">ii", raw)
        return {"lower": lo, "upper": hi}
    if tag == 0x32:
        x, y, unit = struct.unpack(">iib", raw)
        return {"x": x, "y": y, "units": "dpi" if unit == 3 else "dpcm"}
    if tag == 0x31:
        y, mo, d, h, mi, s = struct.unpack(">HBBBBB", raw[:7])
        return f"{y:04d}-{mo:02d}-{d:02d}T{h:02d}:{mi:02d}:{s:02d}Z"
    if tag in (0x35, 0x36):
        lang_len = struct.unpack(">H", raw[:2])[0]
        txt_len = struct.unpack(">H", raw[2 + lang_len:4 + lang_len])[0]
        return raw[4 + lang_len:4 + lang_len + txt_len].decode("utf-8", "replace")
    if tag in TEXT_TAGS:
        return raw.decode("utf-8", "replace")
    if tag in OUT_OF_BAND:
        return OUT_OF_BAND[tag]
    return raw.decode("utf-8", "replace") if raw.isascii() else raw.hex()


class _Reader:
    def __init__(self, data: bytes):
        self.data, self.pos = data, 0

    def done(self) -> bool:
        return self.pos >= len(self.data)

    def byte(self) -> int:
        b = self.data[self.pos]
        self.pos += 1
        return b

    def chunk(self) -> bytes:
        n = struct.unpack(">H", self.data[self.pos:self.pos + 2])[0]
        self.pos += 2
        out = self.data[self.pos:self.pos + n]
        self.pos += n
        return out


class _Multi(list):
    """Marks a value that already holds several IPP values (1setOf)."""


def _add(target: dict, key: str | None, value: Any) -> None:
    if key in target:
        current = target[key]
        if not isinstance(current, _Multi):
            current = _Multi([current])
            target[key] = current
        current.append(value)
    else:
        target[key] = value


def _read_collection(r: _Reader) -> dict:
    result: dict = {}
    key = None
    while not r.done():
        tag = r.byte()
        r.chunk()
        raw = r.chunk()
        if tag == END_COLLECTION:
            return _plain(result)
        if tag == MEMBER_NAME:
            key = raw.decode()
            continue
        value = _read_collection(r) if tag == BEG_COLLECTION else _decode_value(tag, raw)
        _add(result, key, value)
    return _plain(result)


def _plain(d: dict) -> dict:
    return {k: list(v) if isinstance(v, _Multi) else v for k, v in d.items()}


def parse(data: bytes) -> dict[str, Any]:
    """Parse IPP-encoded attributes into ``{name: value | [values]}``."""
    r = _Reader(data)
    if data and data[0] not in DELIMITERS:
        r.pos = 8  # version(2) + status(2) + request-id(4)
    attrs: dict = {}
    current = None
    while not r.done():
        tag = r.byte()
        if tag in DELIMITERS:
            if tag == END:
                break
            continue
        name = r.chunk().decode()
        raw = r.chunk()
        value = _read_collection(r) if tag == BEG_COLLECTION else _decode_value(tag, raw)
        if name:
            current = name
        _add(attrs, current, value)
    return _plain(attrs)


def _as_list(v: Any) -> list:
    if v is None:
        return []
    return v if isinstance(v, list) else [v]


def summarize(attrs: dict[str, Any]) -> dict[str, Any]:
    """Reduce raw IPP attributes to the status the platform shows and stores.

    Identifiers that embed the serial number (printer-device-id, printer-uuid) are left out.
    """
    names = _as_list(attrs.get("marker-names"))
    levels = _as_list(attrs.get("marker-levels"))
    colors = _as_list(attrs.get("marker-colors"))
    lows = _as_list(attrs.get("marker-low-levels"))
    ink = []
    for i, name in enumerate(names):
        ink.append({
            "name": name,
            "color": colors[i] if i < len(colors) else None,
            "level": levels[i] if i < len(levels) else None,
            "low": lows[i] if i < len(lows) else None,
        })
    reasons = [r for r in _as_list(attrs.get("printer-state-reasons")) if r != "none"]
    media_ready = _as_list(attrs.get("media-ready"))
    return {
        "state": PRINTER_STATES.get(attrs.get("printer-state"), "unknown"),
        "reasons": reasons,
        "alerts": _as_list(attrs.get("printer-alert-description")),
        "ink": ink,
        "media_ready": media_ready,
        "accepting_jobs": attrs.get("printer-is-accepting-jobs", True),
        "queued_jobs": attrs.get("queued-job-count", 0),
        "model": attrs.get("printer-make-and-model"),
        "firmware": attrs.get("printer-firmware-string-version"),
        "uptime_s": attrs.get("printer-up-time"),
    }


def needs_attention(status: dict[str, Any]) -> list[str]:
    """Reasons a person has to act on (paper, jam, ink...)."""
    keys = ("media-empty", "media-needed", "media-jam", "marker-supply-empty", "door-open",
            "cover-open", "marker-waste-full", "paused", "offline")
    return [r for r in status.get("reasons", []) if any(r.startswith(k) for k in keys)]
