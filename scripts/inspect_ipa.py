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
    )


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
            # Server ignored Range and returned the full body.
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


def _parse_cd_for_info_plist(cd_bytes: bytes) -> Optional[tuple[int, int, int, int]]:
    """
    Scan ZIP Central Directory for Payload/*.app/Info.plist.
    Returns (compression_method, compressed_size, uncompressed_size, local_header_offset).
    """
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
        if INFO_PLIST_RE.match(name):
            # Handle ZIP64 extra field if needed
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
            return comp_method, comp_size, uncomp_size, local_offset
        offset = name_end + extra_len + comment_len
    return None


def inspect_remote_ipa(url: str, known_size: Optional[int] = None, timeout: int = 20) -> IpaMetadata:
    """
    Read Info.plist from a remote IPA using HTTP Range requests.
    Typically transfers < 256 KB regardless of IPA size.
    """
    total_size = known_size or _http_head_size(url, timeout=timeout)
    if not total_size or total_size < 64:
        # Fallback: probe last bytes via suffix range
        req = urllib.request.Request(
            url,
            headers={"User-Agent": USER_AGENT, "Range": "bytes=-65536"},
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            tail = resp.read()
            cr = resp.headers.get("Content-Range", "")
            if "/" in cr and cr.rsplit("/", 1)[-1].strip().isdigit():
                total_size = int(cr.rsplit("/", 1)[-1].strip())
            elif resp.status == 200:
                # Full file received
                with zipfile.ZipFile(io.BytesIO(tail), "r") as zf:
                    for member in zf.namelist():
                        if INFO_PLIST_RE.match(member):
                            return _parse_plist_bytes(zf.read(member), size=len(tail))
                raise ValueError("Info.plist not found in IPA")
    else:
        tail_len = min(65557, total_size)
        tail, detected_size = _http_range_get(
            url, total_size - tail_len, total_size - 1, timeout=timeout
        )
        if detected_size:
            total_size = detected_size

    cd_size, cd_offset, eocd_pos = _find_eocd(tail)

    # Check for ZIP64 EOCD locator right before EOCD
    if cd_offset == 0xFFFFFFFF or cd_size == 0xFFFFFFFF:
        loc_pos = eocd_pos - 20
        if loc_pos >= 0 and tail[loc_pos : loc_pos + 4] == b"PK\x06\x07":
            _, _, z64_eocd_offset, _ = struct.unpack_from("<4sIQI", tail, loc_pos)
            z64_buf, _ = _http_range_get(url, z64_eocd_offset, z64_eocd_offset + 56, timeout=timeout)
            if z64_buf[:4] == b"PK\x06\x06":
                cd_size, cd_offset = struct.unpack_from("<QQ", z64_buf, 40)

    # Guard against abnormally large Central Directories (> 16 MB)
    if cd_size > 16 * 1024 * 1024:
        raise ValueError(f"ZIP Central Directory too large ({cd_size} bytes)")

    cd_bytes, _ = _http_range_get(url, cd_offset, cd_offset + cd_size - 1, timeout=timeout)
    entry = _parse_cd_for_info_plist(cd_bytes)
    if not entry:
        raise ValueError("Payload/*.app/Info.plist not found in ZIP Central Directory")

    comp_method, comp_size, _uncomp_size, local_offset = entry
    # Fetch local file header + compressed payload (add generous margin for variable extra field)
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
        raw_plist = payload
    elif comp_method == 8:
        raw_plist = zlib.decompress(payload, -zlib.MAX_WBITS)
    else:
        raise ValueError(f"Unsupported ZIP compression method: {comp_method}")

    return _parse_plist_bytes(raw_plist, size=total_size)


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
