"""0.7: convert_version rewrites a 2021+ .skp's version stamps (header, meta.dat) and strips 2025 PBR for older
targets; everything else is kept; 2020 and older are refused."""

from __future__ import annotations

import io
import struct
import zipfile
from pathlib import Path

import pytest

from plomada_bridge.skpversion import SkpVersionError, convert, read_version, target_build

MAT = (
    b'<?xml version="1.0"?><materialDocument><mat:material name="M" type="0" workflow="1" colorRed="1" '
    b'pbrPromoState="2" hasTexture="0"><mat:pbrMR xScale="1"><mat:metallicFactor>1</mat:metallicFactor>'
    b"</mat:pbrMR></mat:material></materialDocument>"
)


def _utf16(s: str) -> bytes:
    return b"\xff\xfe\xff" + bytes([len(s)]) + s.encode("utf-16-le")


def _meta(ver: str) -> bytes:
    body = b"u\x00" + struct.pack("<I", len(ver)) + ver.encode() + b"v\x00\x02\x00\x00\x00\x18\x00"
    return b"d\x00" + struct.pack("<I", len(body)) + body


def _skp(tmp: Path, ver: str = "25.0.571") -> Path:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("meta/meta.dat", _meta(ver))
        z.writestr("materials/M/material.xml", MAT)
        z.writestr("model.dat", b"\x01\x02geometry" * 1000)
    p = tmp / "m.skp"
    p.write_bytes(_utf16("SketchUp Model") + _utf16("{" + ver + "}") + b"VFF\x08\x00" + buf.getvalue())
    return p


def test_to_2021_rewrites_stamps_and_strips_pbr(tmp_path: Path) -> None:
    src = _skp(tmp_path)
    r = convert(src, tmp_path / "out.skp", 2021)
    assert (r["from"], r["to"], r["materials_without_pbr"]) == ("25.0.571", "21.0.391", 1)
    out = tmp_path / "out.skp"
    assert read_version(out) == "21.0.391"
    with zipfile.ZipFile(out) as z:
        assert z.testzip() is None
        meta = z.read("meta/meta.dat")
        assert meta == _meta("21.0.391")
        mat = z.read("materials/M/material.xml")
        assert b"pbrMR" not in mat and b"workflow" not in mat and b"pbrPromoState" not in mat
        assert b'colorRed="1"' in mat
        assert z.read("model.dat") == b"\x01\x02geometry" * 1000
    assert read_version(src) == "25.0.571", "the source is never modified"


def test_2025_and_up_keep_pbr(tmp_path: Path) -> None:
    r = convert(_skp(tmp_path, "23.0.419"), tmp_path / "out.skp", 2025)
    assert r["materials_without_pbr"] == 0
    with zipfile.ZipFile(tmp_path / "out.skp") as z:
        assert z.read("materials/M/material.xml") == MAT


@pytest.mark.parametrize("v", [2020, 2017, "19.0.685"])
def test_older_formats_refused(v) -> None:
    with pytest.raises(SkpVersionError):
        target_build(v)


def test_same_path_refused(tmp_path: Path) -> None:
    src = _skp(tmp_path)
    with pytest.raises(SkpVersionError):
        convert(src, src, 2021)
