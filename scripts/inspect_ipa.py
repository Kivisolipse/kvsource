#!/usr/bin/env python3
"""
Inspect iOS .ipa Info.plist metadata from a local file or a remote HTTP(S) URL.

For remote URLs, reads only the ZIP End-of-Central-Directory, Central Directory,
and the single Payload/*.app/Info.plist entry using HTTP Range requests,
avoiding downloading 100+ MB IPA files.
"""

from __future__ import annotations

import io
import json
import plistlib
import re
import struct
import sys
import urllib.error
import urllib.request
import zipfile
import zlib
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Optional

USER_AGENT = "FeatherRepoBuilder/1.0 (+https://github.com)"
INFO_PLIST_RE = re.compile(r"^Payload/[^/]+\.app/Info\.plist$")


@dataclass
class IpaMetadata:
    bundle_identifier: Optional[str] = None
    name: Optional[str] = None
    version: Optional[str] = None
    build_version: Optional[str] = None
    min_os_version: Optional[str] = None
    size: Optional[int] = None
    icon_names: Optional[list[str]] = None
    privacy: Optional[dict[str, str]] = None


def _extract_primary_icon_names(plist_data: dict) -> list[str]:
    names: list[str] = []
    for key in ("CFBundleIcons~ipad", "CFBundleIcons"):
        icons_dict = plist_data.get(key)
        if not isinstance(icons_dict, dict):
            continue
        primary = icons_dict.get("CFBundlePrimaryIcon")
        if not isinstance(primary, dict):
            continue
        icon_name = primary.get("CFBundleIconName")
        if isinstance(icon_name, str) and icon_name:
            names.append(icon_name)
        icon_files = primary.get("CFBundleIconFiles")
        if isinstance(icon_files, list):
            for f in icon_files:
                if isinstance(f, str) and f:
                    names.append(f)
    legacy = plist_data.get("CFBundleIconFiles")
    if isinstance(legacy, list):
        for f in legacy:
            if isinstance(f, str) and f:
                names.append(f)
    seen: set[str] = set()
    out: list[str] = []
    for n in names:
        if n not in seen:
            seen.add(n)
            out.append(n)
    return out


def _extract_privacy_descriptions(plist_data: dict) -> dict[str, str]:
    privacy: dict[str, str] = {}
    for k, v in plist_data.items():
        if isinstance(k, str) and k.startswith("NS") and k.endswith("UsageDescription") and isinstance(v, str):
            val = v.strip()
            if val:
                privacy[k] = val
    return dict(sorted(privacy.items()))


def _parse_plist_bytes(raw: bytes, size: Optional[int] = None) -> IpaMetadata:
    data = plistlib.loads(raw)
    name = (
        data.get("CFBundleDisplayName")
        or data.get("CFBundleName")
        or data.get("CFBundleExecutable")
    )
    version = data.get("CFBundleShortVersionString")
    build_version = data.get("CFBundleVersion")
    min_os = data.get("MinimumOSVersion")
    bundle_id = data.get("CFBundleIdentifier")

    return IpaMetadata(
        bundle_identifier=str(bundle_id) if bundle_id else None,
        name=str(name) if name else None,
        version=str(version) if version else None,
        build_version=str(build_version) if build_version else None,
        min_os_version=str(min_os) if min_os else None,
        size=size,
        icon_names=_extract_primary_icon_names(data),
        privacy=_extract_privacy_descriptions(data),
    )


def decgbi(data: bytes) -> bytes:
    """Convert Apple Xcode CgBI-crushed PNG into a standard RGBA PNG."""
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        return data
    pos = 8
    is_cgbi = False
    ihdr: Optional[bytes] = None
    idat_parts: list[bytes] = []
    other_chunks: list[tuple[bytes, bytes]] = []
    while pos + 8 <= len(data):
        length = struct.unpack(">I", data[pos : pos + 4])[0]
        ctype = data[pos + 4 : pos + 8]
        cdata = data[pos + 8 : pos + 8 + length]
        pos += 12 + length
        if ctype == b"CgBI":
            is_cgbi = True
        elif ctype == b"IHDR":
            ihdr = cdata
        elif ctype == b"IDAT":
            idat_parts.append(cdata)
        elif ctype == b"IEND":
            break
        elif ctype not in (b"iDOT",):
            other_chunks.append((ctype, cdata))

    if not is_cgbi or ihdr is None:
        return data

    width, height = struct.unpack(">II", ihdr[:8])
    raw = zlib.decompress(b"".join(idat_parts), -zlib.MAX_WBITS)
    stride = width * 4
    out = bytearray()
    for y in range(height):
        row_start = y * (1 + stride)
        out.append(raw[row_start])
        row = raw[row_start + 1 : row_start + 1 + stride]
        for x in range(0, stride, 4):
            b, g, r, a = row[x], row[x + 1], row[x + 2], row[x + 3]
            if 0 < a < 255:
                r = min(255, int(r * 255 / a))
                g = min(255, int(g * 255 / a))
                b = min(255, int(b * 255 / a))
            out.extend((r, g, b, a))

    def _chunk(ct: bytes, cd: bytes) -> bytes:
        crc = zlib.crc32(ct + cd) & 0xFFFFFFFF
        return struct.pack(">I", len(cd)) + ct + cd + struct.pack(">I", crc)

    res = bytearray(b"\x89PNG\r\n\x1a\n")
    res += _chunk(b"IHDR", ihdr)
    for ct, cd in other_chunks:
        res += _chunk(ct, cd)
    res += _chunk(b"IDAT", zlib.compress(bytes(out)))
    res += _chunk(b"IEND", b"")
    return bytes(res)


def inspect_local_ipa(path: str | Path) -> IpaMetadata:
    p = Path(path)
    size = p.stat().st_size
    with zipfile.ZipFile(p, "r") as zf:
        for member in zf.namelist():
            if INFO_PLIST_RE.match(member):
                return _parse_plist_bytes(zf.read(member), size=size)
    raise ValueError(f"Info.plist not found inside {path}")


def _http_range_get(url: str, start: int, end: int, timeout: int = 20) -> tuple[bytes, Optional[int]]:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Range": f"bytes={start}-{end}",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        status = resp.status
        body = resp.read()
        content_range = resp.headers.get("Content-Range", "")
        total_size: Optional[int] = None
        if "/" in content_range:
            tail = content_range.rsplit("/", 1)[-1].strip()
            if tail.isdigit():
                total_size = int(tail)
        if status == 200:
            total_size = len(body)
        return body, total_size


def _http_head_size(url: str, timeout: int = 15) -> Optional[int]:
    req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            cl = resp.headers.get("Content-Length")
            if cl and cl.isdigit():
                return int(cl)
    except Exception:
        return None
    return None


def _find_eocd(buf: bytes) -> tuple[int, int, int]:
    """Return (cd_size, cd_offset, eocd_pos_in_buf) from a tail buffer."""
    sig = b"PK\x05\x06"
    pos = buf.rfind(sig)
    if pos == -1 or pos + 22 > len(buf):
        raise ValueError("ZIP End-of-Central-Directory record not found")
    _, _, _, _, _, cd_size, cd_offset, _ = struct.unpack_from("<4sHHHHIIH", buf, pos)
    return cd_size, cd_offset, pos


def _iter_cd_entries(cd_bytes: bytes):
    """Yield (name, comp_method, comp_size, uncomp_size, local_offset) for each ZIP CD entry."""
    offset = 0
    cd_len = len(cd_bytes)
    while offset + 46 <= cd_len:
        if cd_bytes[offset : offset + 4] != b"PK\x01\x02":
            break
        (
            _,
            _,
            _,
            _,
            comp_method,
            _,
            _,
            _,
            comp_size,
            uncomp_size,
            name_len,
            extra_len,
            comment_len,
            _,
            _,
            _,
            local_offset,
        ) = struct.unpack_from("<4sHHHHHHIIIHHHHHII", cd_bytes, offset)
        name_start = offset + 46
        name_end = name_start + name_len
        name = cd_bytes[name_start:name_end].decode("utf-8", errors="replace")
        if local_offset == 0xFFFFFFFF or comp_size == 0xFFFFFFFF:
            extra = cd_bytes[name_end : name_end + extra_len]
            e_off = 0
            while e_off + 4 <= len(extra):
                hdr_id, data_sz = struct.unpack_from("<HH", extra, e_off)
                e_off += 4
                if hdr_id == 0x0001:
                    z_off = e_off
                    if uncomp_size == 0xFFFFFFFF and z_off + 8 <= e_off + data_sz:
                        uncomp_size = struct.unpack_from("<Q", extra, z_off)[0]
                        z_off += 8
                    if comp_size == 0xFFFFFFFF and z_off + 8 <= e_off + data_sz:
                        comp_size = struct.unpack_from("<Q", extra, z_off)[0]
                        z_off += 8
                    if local_offset == 0xFFFFFFFF and z_off + 8 <= e_off + data_sz:
                        local_offset = struct.unpack_from("<Q", extra, z_off)[0]
                    break
                e_off += data_sz
        yield name, comp_method, comp_size, uncomp_size, local_offset
        offset = name_end + extra_len + comment_len


def _fetch_remote_cd(url: str, known_size: Optional[int], timeout: int) -> tuple[bytes, int]:
    total_size = known_size or _http_head_size(url, timeout=timeout)
    if not total_size or total_size < 64:
        req = urllib.request.Request(
            url,
            headers={"User-Agent": USER_AGENT, "Range": "bytes=-65536"},
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            tail = resp.read()
            cr = resp.headers.get("Content-Range", "")
            if "/" in cr and cr.rsplit("/", 1)[-1].strip().isdigit():
                total_size = int(cr.rsplit("/", 1)[-1].strip())
            else:
                total_size = len(tail)
    else:
        tail_len = min(65557, total_size)
        tail, detected_size = _http_range_get(
            url, total_size - tail_len, total_size - 1, timeout=timeout
        )
        if detected_size:
            total_size = detected_size

    cd_size, cd_offset, eocd_pos = _find_eocd(tail)
    if cd_offset == 0xFFFFFFFF or cd_size == 0xFFFFFFFF:
        loc_pos = eocd_pos - 20
        if loc_pos >= 0 and tail[loc_pos : loc_pos + 4] == b"PK\x06\x07":
            _, _, z64_eocd_offset, _ = struct.unpack_from("<4sIQI", tail, loc_pos)
            z64_buf, _ = _http_range_get(url, z64_eocd_offset, z64_eocd_offset + 56, timeout=timeout)
            if z64_buf[:4] == b"PK\x06\x06":
                cd_size, cd_offset = struct.unpack_from("<QQ", z64_buf, 40)

    if cd_size > 16 * 1024 * 1024:
        raise ValueError(f"ZIP Central Directory too large ({cd_size} bytes)")

    cd_bytes, _ = _http_range_get(url, cd_offset, cd_offset + cd_size - 1, timeout=timeout)
    return cd_bytes, total_size


def _read_remote_entry(
    url: str,
    total_size: int,
    comp_method: int,
    comp_size: int,
    local_offset: int,
    timeout: int = 20,
) -> bytes:
    fetch_len = 30 + 512 + comp_size
    local_buf, _ = _http_range_get(
        url, local_offset, min(total_size - 1, local_offset + fetch_len - 1), timeout=timeout
    )
    if local_buf[:4] != b"PK\x03\x04":
        raise ValueError("Invalid ZIP local file header")
    _, _, _, _, _, _, _, _, _, fname_len, extra_len = struct.unpack_from("<4sHHHHHIIIHH", local_buf, 0)
    data_start = 30 + fname_len + extra_len
    data_end = data_start + comp_size
    if data_end > len(local_buf):
        extra_needed = data_end - len(local_buf)
        more, _ = _http_range_get(
            url,
            local_offset + len(local_buf),
            local_offset + len(local_buf) + extra_needed - 1,
            timeout=timeout,
        )
        local_buf += more
    payload = local_buf[data_start:data_end]
    if comp_method == 0:
        return payload
    if comp_method == 8:
        return zlib.decompress(payload, -zlib.MAX_WBITS)
    raise ValueError(f"Unsupported ZIP compression method: {comp_method}")


def inspect_remote_ipa(url: str, known_size: Optional[int] = None, timeout: int = 20) -> IpaMetadata:
    """
    Read Info.plist from a remote IPA using HTTP Range requests.
    Typically transfers < 256 KB regardless of IPA size.
    """
    cd_bytes, total_size = _fetch_remote_cd(url, known_size, timeout)
    for name, comp_method, comp_size, _uncomp_size, local_offset in _iter_cd_entries(cd_bytes):
        if INFO_PLIST_RE.match(name):
            raw_plist = _read_remote_entry(url, total_size, comp_method, comp_size, local_offset, timeout)
            return _parse_plist_bytes(raw_plist, size=total_size)
    raise ValueError("Payload/*.app/Info.plist not found in ZIP Central Directory")


def extract_remote_ipa_icon(
    url: str,
    known_size: Optional[int] = None,
    icon_names: Optional[list[str]] = None,
    timeout: int = 20,
) -> Optional[bytes]:
    """
    Extract the largest primary AppIcon PNG directly from a remote IPA via HTTP Range
    and decode Apple CgBI crushing into a standard PNG.
    """
    cd_bytes, total_size = _fetch_remote_cd(url, known_size, timeout)

    # Determine primary icon prefixes from Info.plist if not provided
    prefixes = list(icon_names or [])
    app_prefix: Optional[str] = None
    entries = list(_iter_cd_entries(cd_bytes))

    for name, comp_method, comp_size, _uncomp_size, local_offset in entries:
        if INFO_PLIST_RE.match(name):
            app_prefix = name.rsplit("/", 1)[0] + "/"
            if not prefixes:
                raw_plist = _read_remote_entry(url, total_size, comp_method, comp_size, local_offset, timeout)
                meta = _parse_plist_bytes(raw_plist, size=total_size)
                prefixes = meta.icon_names or []
            break

    if not app_prefix:
        return None
    if not prefixes:
        prefixes = ["AppIcon"]

    candidates: list[tuple[int, int, int, int]] = []
    for name, comp_method, comp_size, uncomp_size, local_offset in entries:
        if not name.startswith(app_prefix) or not name.lower().endswith(".png"):
            continue
        rel = name[len(app_prefix) :]
        if "/" in rel:
            continue  # Skip PlugIns / nested bundles
        stem = rel[:-4]
        for pref in prefixes:
            if stem == pref or stem.startswith(pref):
                # Prefer highest resolution / largest PNG
                candidates.append((uncomp_size, comp_method, comp_size, local_offset))
                break

    if not candidates:
        return None

    candidates.sort(key=lambda x: -x[0])
    _, comp_method, comp_size, local_offset = candidates[0]
    raw_png = _read_remote_entry(url, total_size, comp_method, comp_size, local_offset, timeout)
    return decgbi(raw_png)


def main() -> int:
    if len(sys.argv) < 2:
        print("Usage: inspect_ipa.py <local_ipa_path_or_https_url>", file=sys.stderr)
        return 2
    target = sys.argv[1]
    if target.startswith(("http://", "https://")):
        meta = inspect_remote_ipa(target)
    else:
        meta = inspect_local_ipa(target)
    print(json.dumps(asdict(meta), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
