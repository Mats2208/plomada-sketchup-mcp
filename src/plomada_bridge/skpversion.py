"""0.7: change the SketchUp version a .skp says it was saved with, within the 2021+ file family.

Since SketchUp 2021 every version writes the same container: a short UTF-16 header ("SketchUp Model",
"{25.0.571}") followed by a zip holding model.dat (the geometry, which carries no version), meta/meta.dat
(field ``u``: the version that saved it) and one material.xml per material. A newer file opens in an older 2021+
SketchUp only as far as these stamps and the material features allow, so converting means:

1. the header's version string;
2. meta.dat's ``u`` field (its length and the document length in front are kept consistent);
3. for a target before 2025, the PBR block (``<mat:pbrMR>``), ``workflow`` and ``pbrPromoState`` attributes are
   removed from every material.xml: 2025 introduced them.

Versions before 2021 use a different binary format and cannot be reached this way: refused by name.
Everything else is copied as it is; the input file is never modified.
"""

from __future__ import annotations

import re
import shutil
import struct
import tempfile
import zipfile
from pathlib import Path

# A released build per version: the stamp a file of that version carries.
BUILDS: dict[int, str] = {
    2021: "21.0.391",
    2022: "22.0.354",
    2023: "23.0.419",
    2024: "24.0.594",
    2025: "25.0.571",
    2026: "26.0.429",
}
PBR_SINCE = 2025
MAGIC = b"\xff\xfe\xff"


class SkpVersionError(ValueError):
    """The file is not a 2021+ .skp, or the target version cannot be written."""


def _read_utf16(data: bytes, pos: int) -> tuple[str, int]:
    if data[pos : pos + 3] != MAGIC:
        raise SkpVersionError("not a SketchUp 2021+ file: no UTF-16 header string where one was expected")
    n = data[pos + 3]
    start = pos + 4
    end = start + 2 * n
    return data[start:end].decode("utf-16-le"), end


def _utf16(s: str) -> bytes:
    if len(s) > 255:
        raise SkpVersionError("header string too long")
    return MAGIC + bytes([len(s)]) + s.encode("utf-16-le")


def read_version(path: str | Path) -> str:
    """The version stamp in a .skp's header, e.g. ``25.0.571``."""
    with open(path, "rb") as f:
        head = f.read(256)
    title, pos = _read_utf16(head, 0)
    if title != "SketchUp Model":
        raise SkpVersionError(f"not a SketchUp model (header says {title!r})")
    ver, _ = _read_utf16(head, pos)
    return ver.strip("{}")


def target_build(version: int | str) -> str:
    """The build stamp for a year (2021..2026) or a full build string ``23.0.419``."""
    if isinstance(version, int) or (isinstance(version, str) and re.fullmatch(r"\d{4}", version)):
        year = int(version)
        if year < 2021:
            raise SkpVersionError(
                f"SketchUp {year} uses a different file format than 2021+; it can only be written by SketchUp "
                f"{year} itself (File > Save As in that version), not by changing the stamps"
            )
        if year not in BUILDS:
            raise SkpVersionError(f"unknown version {year}; known: {', '.join(map(str, BUILDS))}")
        return BUILDS[year]
    if not re.fullmatch(r"\d{2}\.\d+\.\d+", str(version)):
        raise SkpVersionError(f"version must be a year (2021..2026) or a build like 23.0.419, got {version!r}")
    if int(str(version).split(".")[0]) < 21:
        raise SkpVersionError("versions before 21.x (2021) use a different file format")
    return str(version)


def _patch_meta(meta: bytes, build: str) -> bytes:
    """meta.dat: a ``d`` document (u16 tag, u32 length) holding tagged fields; ``u`` is the version (ASCII)."""
    if meta[:2] != b"d\x00":
        raise SkpVersionError("meta/meta.dat does not start with its document tag")
    i = meta.find(b"u\x00", 6)
    if i < 0:
        raise SkpVersionError("meta/meta.dat holds no version field")
    (n,) = struct.unpack_from("<I", meta, i + 2)
    new = build.encode("ascii")
    out = meta[: i + 2] + struct.pack("<I", len(new)) + new + meta[i + 6 + n :]
    return out[:2] + struct.pack("<I", len(out) - 6) + out[6:]


_PBR_BLOCK = re.compile(rb"\s*<mat:pbrMR\b.*?</mat:pbrMR>", re.S)
_PBR_EMPTY = re.compile(rb"\s*<mat:pbrMR\b[^>]*/>")
_PBR_ATTRS = re.compile(rb'\s(?:workflow|pbrPromoState)="[^"]*"')


def _strip_pbr(xml: bytes) -> bytes:
    xml = _PBR_BLOCK.sub(b"", xml)
    xml = _PBR_EMPTY.sub(b"", xml)
    return _PBR_ATTRS.sub(b"", xml)


def convert(src: str | Path, dst: str | Path, version: int | str) -> dict:
    """Write dst: src stamped as ``version``. Returns what changed."""
    src, dst = Path(src), Path(dst)
    if src.resolve() == dst.resolve():
        raise SkpVersionError("write the converted model to a new file, not over the original")
    build = target_build(version)
    year = 2000 + int(build.split(".")[0])
    data = src.read_bytes()
    title, pos = _read_utf16(data, 0)
    if title != "SketchUp Model":
        raise SkpVersionError(f"{src.name} is not a SketchUp model")
    old, pos = _read_utf16(data, pos)
    z0 = data.find(b"PK\x03\x04", pos)
    if z0 < 0:
        raise SkpVersionError(
            f"{src.name} is not in the 2021+ zip format (saved by SketchUp 2020 or older): nothing to convert"
        )
    header = _utf16("SketchUp Model") + _utf16("{" + build + "}") + data[pos:z0]
    stripped = 0
    with tempfile.TemporaryDirectory(prefix="plomada_skp_") as tmp:
        tmpzip = Path(tmp) / "c.zip"
        zin = zipfile.ZipFile(src)  # zipfile finds the archive behind the header by its end record
        with zipfile.ZipFile(tmpzip, "w", zipfile.ZIP_DEFLATED, allowZip64=False) as zout:
            for info in zin.infolist():
                raw = zin.read(info)
                if info.filename == "meta/meta.dat":
                    raw = _patch_meta(raw, build)
                elif year < PBR_SINCE and info.filename.endswith("material.xml"):
                    new = _strip_pbr(raw)
                    stripped += new != raw
                    raw = new
                out = zipfile.ZipInfo(info.filename, date_time=info.date_time)
                out.compress_type = info.compress_type
                out.external_attr = info.external_attr
                zout.writestr(out, raw)
        zin.close()
        with open(dst, "wb") as f:
            f.write(header)
            with open(tmpzip, "rb") as z:
                shutil.copyfileobj(z, f, 16 * 1024 * 1024)
    return {
        "from": old.strip("{}"),
        "to": build,
        "year": year,
        "materials_without_pbr": stripped,
        "path": str(dst),
        "bytes": dst.stat().st_size,
    }
