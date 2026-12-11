"""Parse an IPP attribute buffer (RFC 8010 encoding) into JSON.

Accepts either a full IPP response (version + status + request-id header) or a bare
attribute-group stream as returned by WinRT IppPrintDevice.GetPrinterAttributesAsBuffer.

Usage: py -I ipp_parse.py <in.bin> <out.json>
"""
from __future__ import annotations

import json
import struct
import sys
from pathlib import Path

DELIMITERS = {0x01, 0x02, 0x03, 0x04, 0x05, 0x06, 0x07}
END = 0x03
BEG_COLLECTION, END_COLLECTION, MEMBER_NAME = 0x34, 0x37, 0x4A
INT_TAGS = {0x21, 0x23}  # integer, enum
TEXT_TAGS = {0x35, 0x36, 0x41, 0x42, 0x44, 0x45, 0x46, 0x47, 0x48, 0x49}
OUT_OF_BAND = {0x10: "unsupported", 0x12: "unknown", 0x13: "no-value"}


def _decode_value(tag: int, raw: bytes):
    if tag in INT_TAGS:
        return struct.unpack(">i", raw)[0]
    if tag == 0x22:  # boolean
        return raw[:1] == b"\x01"
    if tag == 0x33:  # rangeOfInteger
        lo, hi = struct.unpack(">ii", raw)
        return {"lower": lo, "upper": hi}
    if tag == 0x32:  # resolution
        x, y, unit = struct.unpack(">iib", raw)
        return {"x": x, "y": y, "units": "dpi" if unit == 3 else "dpcm"}
    if tag == 0x31:  # dateTime
        y, mo, d, h, mi, s = struct.unpack(">HBBBBB", raw[:7])
        return f"{y:04d}-{mo:02d}-{d:02d}T{h:02d}:{mi:02d}:{s:02d}"
    if tag in (0x35, 0x36):  # text/name with language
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


def _read_collection(r: _Reader) -> dict:
    result: dict = {}
    key = None
    while not r.done():
        tag = r.byte()
        r.chunk()  # name: always empty inside collections
        raw = r.chunk()
        if tag == END_COLLECTION:
            return result
        if tag == MEMBER_NAME:
            key = raw.decode()
            continue
        value = _read_collection(r) if tag == BEG_COLLECTION else _decode_value(tag, raw)
        _add(result, key, value)
    return result


def _add(target: dict, key, value) -> None:
    if key in target:
        if not isinstance(target[key], list) or not target.get(f"__list_{key}"):
            target[key] = [target[key]]
            target[f"__list_{key}"] = True
        target[key].append(value)
    else:
        target[key] = value


def parse(data: bytes) -> dict:
    r = _Reader(data)
    if data and data[0] not in DELIMITERS:
        r.pos = 8  # skip version(2) + status(2) + request-id(4)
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
    return _strip_markers(attrs)


def _strip_markers(obj):
    if isinstance(obj, dict):
        return {k: _strip_markers(v) for k, v in obj.items() if not str(k).startswith("__list_")}
    if isinstance(obj, list):
        return [_strip_markers(v) for v in obj]
    return obj


def main() -> None:
    src, dst = Path(sys.argv[1]), Path(sys.argv[2])
    attrs = parse(src.read_bytes())
    dst.write_text(json.dumps(attrs, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"{len(attrs)} attributes -> {dst}")


if __name__ == "__main__":
    main()
