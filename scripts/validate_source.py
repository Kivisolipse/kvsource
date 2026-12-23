#!/usr/bin/env python3
"""
Strict AltStore v2 & Feather (ASRepository.swift) source validator.

Run in CI before committing/deploying to guarantee source.json will never
fail decoding or break SwiftUI rendering in Feather, AltStore, or SideStore.
"""

from __future__ import annotations

import json
import re
import sys
import urllib.parse
from datetime import datetime
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
DEFAULT_TARGETS = [ROOT_DIR / "source.json", ROOT_DIR / "docs" / "source.json"]

VALID_CATEGORIES = {
    "developer",
    "entertainment",
    "games",
    "lifestyle",
    "other",
    "photo-video",
    "social",
    "utilities",
}


def is_valid_http_url(val: object) -> bool:
    if not isinstance(val, str):
        return False
    u = val.strip()
    if not u or any(ch.isspace() for ch in u):
        return False
    p = urllib.parse.urlparse(u)
    return p.scheme in ("http", "https") and bool(p.netloc)


def is_valid_hex_color(val: object) -> bool:
    if not isinstance(val, str):
        return False
    c = val.strip().lstrip("#")
    return bool(re.fullmatch(r"[0-9A-Fa-f]{6}([0-9A-Fa-f]{2})?", c))


def is_valid_iso_date(val: object) -> bool:
    if not isinstance(val, str) or not val.strip():
        return False
    s = val.strip()
    for fmt in ("%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%dT%H:%M:%S.%fZ", "%Y-%m-%d"):
        try:
            datetime.strptime(s, fmt)
            return True
        except ValueError:
            pass
    try:
        datetime.fromisoformat(s.replace("Z", "+00:00"))
        return True
    except ValueError:
        return False


def validate_file(path: Path) -> list[str]:
    errors: list[str] = []
    if not path.exists():
        return [f"{path}: file not found"]

    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        return [f"{path}: invalid JSON ({exc})"]

    if not isinstance(data, dict):
        return [f"{path}: root must be a JSON object"]

    if not isinstance(data.get("name"), str) or not data["name"].strip():
        errors.append("root.name must be a non-empty string")
    if not isinstance(data.get("identifier"), str) or not data["identifier"].strip():
        errors.append("root.identifier must be a non-empty string")

    for opt_url_key in ("iconURL", "headerURL", "website", "sourceURL"):
        if opt_url_key in data and not is_valid_http_url(data[opt_url_key]):
            errors.append(f"root.{opt_url_key} is present but not a valid HTTP(S) URL: {data[opt_url_key]!r}")

    if "tintColor" in data and not is_valid_hex_color(data["tintColor"]):
        errors.append(f"root.tintColor is invalid hex: {data['tintColor']!r}")

    apps = data.get("apps")
    if not isinstance(apps, list) or len(apps) == 0:
        errors.append("root.apps must be a non-empty array (Feather rejects empty sources with error 44521)")
        return errors

    seen_bids: set[str] = set()
    for idx, app in enumerate(apps):
        prefix = f"apps[{idx}]"
        if not isinstance(app, dict):
            errors.append(f"{prefix}: must be an object")
            continue

        name = app.get("name")
        bid = app.get("bundleIdentifier")
        if not isinstance(name, str) or not name.strip():
            errors.append(f"{prefix}.name must be non-empty")
        if not isinstance(bid, str) or not bid.strip():
            errors.append(f"{prefix}.bundleIdentifier must be non-empty")
        elif bid in seen_bids:
            errors.append(f"{prefix}.bundleIdentifier duplicate: {bid!r}")
        else:
            seen_bids.add(bid)

        # Feather ASRepository.swift throws error 112789 if marketplaceID is present
        if app.get("marketplaceID"):
            errors.append(f"{prefix} ({bid}): marketplaceID is forbidden by Feather")

        # Feather decodes iconURL as non-optional URL
        if not is_valid_http_url(app.get("iconURL")):
            errors.append(f"{prefix} ({bid}): iconURL must be a valid HTTP(S) URL, got {app.get('iconURL')!r}")

        if "tintColor" in app and not is_valid_hex_color(app["tintColor"]):
            errors.append(f"{prefix} ({bid}): invalid tintColor {app['tintColor']!r}")

        cat = app.get("category")
        if cat is not None and cat not in VALID_CATEGORIES:
            errors.append(f"{prefix} ({bid}): invalid category {cat!r} (allowed: {sorted(VALID_CATEGORIES)})")

        if "screenshotURLs" in app:
            shots = app["screenshotURLs"]
            if not isinstance(shots, list) or any(not is_valid_http_url(u) for u in shots):
                errors.append(f"{prefix} ({bid}): screenshotURLs must contain only valid HTTP(S) URLs")

        versions = app.get("versions")
        if not isinstance(versions, list) or len(versions) == 0:
            errors.append(f"{prefix} ({bid}): versions must be a non-empty array")
            continue

        seen_vids: set[str] = set()
        for v_idx, v in enumerate(versions):
            vp = f"{prefix} ({bid}).versions[{v_idx}]"
            if not isinstance(v, dict):
                errors.append(f"{vp}: must be an object")
                continue
            ver = v.get("version")
            build = v.get("buildVersion") or ""
            if not isinstance(ver, str) or not ver.strip():
                errors.append(f"{vp}.version must be non-empty")
            vid = f"{ver}{build}"
            if vid in seen_vids:
                errors.append(f"{vp}: duplicate Feather Version.id ({vid!r}) breaks SwiftUI ForEach")
            seen_vids.add(vid)

            if not is_valid_http_url(v.get("downloadURL")):
                errors.append(f"{vp}.downloadURL invalid: {v.get('downloadURL')!r}")
            if not is_valid_iso_date(v.get("date")):
                errors.append(f"{vp}.date not valid ISO 8601: {v.get('date')!r}")
            if not isinstance(v.get("size"), int) or v["size"] < 0:
                errors.append(f"{vp}.size must be non-negative int: {v.get('size')!r}")

        # Top-level legacy sync check
        if app.get("downloadURL") != versions[0].get("downloadURL"):
            errors.append(f"{prefix} ({bid}): top-level downloadURL out of sync with versions[0]")

    return errors


def main() -> int:
    targets = [Path(p) for p in sys.argv[1:]] if len(sys.argv) > 1 else DEFAULT_TARGETS
    failed = False
    for path in targets:
        errs = validate_file(path)
        if errs:
            failed = True
            print(f"FAIL {path}:", file=sys.stderr)
            for e in errs:
                print(f"  - {e}", file=sys.stderr)
        else:
            data = json.loads(path.read_text(encoding="utf-8"))
            print(f"OK   {path} ({len(data['apps'])} apps, all Feather & AltStore v2 checks passed)")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
