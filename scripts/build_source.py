#!/usr/bin/env python3
"""
Automated AltStore v2 / Feather Source Builder.

Aggregates apps from:
  1. GitHub Releases (githubApps)
  2. Third-party AltStore / Feather JSON sources with filtering (upstreamSources)
  3. Custom / self-uploaded IPA entries (customApps)

Follows Feather (ASRepository.swift) & AltStore v2 best practices:
  - Strict URL validation & guaranteed non-empty iconURL (prevents Feather decode failures)
  - Unique (version + buildVersion) IDs per app (prevents SwiftUI ForEach collisions)
  - Automatic primary AppIcon extraction from IPAs (with Apple CgBI decode & caching) + iTunes fallback
  - Automatic Info.plist privacy permissions extraction (appPermissions.privacy)
  - Automatic stripping of AltStore PAL marketplaceID / non-IPA .adp entries
  - Bidirectional screenshots / screenshotURLs compatibility
  - Official AltStore category enum normalization & release note sanitization
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from inspect_ipa import IpaMetadata, extract_remote_ipa_icon, inspect_remote_ipa

ROOT_DIR = Path(__file__).resolve().parent.parent
CONFIG_PATH = ROOT_DIR / "config.json"
SOURCE_PATH = ROOT_DIR / "source.json"
DOCS_DIR = ROOT_DIR / "docs"
ICONS_DIR = DOCS_DIR / "icons"
CACHE_PATH = ROOT_DIR / ".cache" / "ipa_meta.json"

USER_AGENT = "KVSourceBuilder/2.0 (+https://github.com)"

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

RESERVED_ICON_FILES = {"source-icon.png", "default-app.png"}


def iso_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def load_json(path: Path, default: Any = None) -> Any:
    if not path.exists():
        return default
    with path.open("r", encoding="utf-8") as f:
        return json.load(f)


def save_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")


def is_valid_http_url(url: Any) -> bool:
    if not isinstance(url, str):
        return False
    u = url.strip()
    if not u or any(ch.isspace() for ch in u):
        return False
    parsed = urllib.parse.urlparse(u)
    return parsed.scheme in ("http", "https") and bool(parsed.netloc)


def clean_version(raw: str) -> str:
    """Normalize a tag/version string such as 'v1.6.1' -> '1.6.1'."""
    s = (raw or "").strip()
    m = re.search(r"(\d+(?:\.\d+)+(?:[-+][A-Za-z0-9._-]+)?)", s)
    if m:
        return m.group(1)
    return s.lstrip("vV") or "1.0.0"


def sanitize_release_notes(text: str, max_len: int = 1600) -> str:
    """Clean GitHub markdown noise so release notes read nicely in Feather / AltStore."""
    t = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    t = re.sub(r"<!--.*?-->", "", t, flags=re.DOTALL)
    t = re.sub(r"^>\s*\[!(NOTE|TIP|IMPORTANT|WARNING|CAUTION)\]\s*", "", t, flags=re.MULTILINE)
    t = re.sub(r"\n{3,}", "\n\n", t).strip()
    if len(t) <= max_len:
        return t
    return t[: max_len - 3].rstrip() + "..."


def normalize_tint_color(color: Optional[str]) -> Optional[str]:
    if not color or not isinstance(color, str):
        return None
    c = color.strip().lstrip("#")
    if re.fullmatch(r"[0-9A-Fa-f]{6}", c) or re.fullmatch(r"[0-9A-Fa-f]{8}", c):
        return c.upper()
    return None


def normalize_category(category: Optional[str]) -> str:
    if isinstance(category, str):
        c = category.strip().lower()
        if c in VALID_CATEGORIES:
            return c
    return "other"


def extract_screenshot_urls(screenshots: Any, screenshot_urls: Any) -> list[str]:
    """Flatten AltStore v2 `screenshots` and legacy `screenshotURLs` into valid HTTP(S) URLs for Feather."""
    urls: list[str] = []
    seen: set[str] = set()

    def push(candidate: Any) -> None:
        if isinstance(candidate, str) and is_valid_http_url(candidate):
            u = candidate.strip()
            if u not in seen:
                seen.add(u)
                urls.append(u)
        elif isinstance(candidate, dict):
            u = candidate.get("imageURL") or candidate.get("url")
            if isinstance(u, str) and is_valid_http_url(u):
                u = u.strip()
                if u not in seen:
                    seen.add(u)
                    urls.append(u)

    if isinstance(screenshot_urls, list):
        for item in screenshot_urls:
            push(item)

    if isinstance(screenshots, list):
        for item in screenshots:
            push(item)
    elif isinstance(screenshots, dict):
        for device_key in ("iphone", "ipad"):
            arr = screenshots.get(device_key)
            if isinstance(arr, list):
                for item in arr:
                    push(item)

    return urls


def http_get_json(url: str, headers: Optional[dict[str, str]] = None, timeout: int = 25) -> Any:
    req_headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, headers=req_headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def get_github_headers() -> dict[str, str]:
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token.strip()}"
    return headers


def github_get_json(endpoint: str) -> Any:
    """
    Fetch JSON from GitHub REST API (endpoint e.g. 'repos/owner/repo').
    Uses GITHUB_TOKEN/GH_TOKEN via urllib when set, and falls back to `gh api`
    when running locally without a token if GitHub rate-limits unauthenticated calls.
    """
    url = f"https://api.github.com/{endpoint.lstrip('/')}"
    headers = get_github_headers()
    try:
        return http_get_json(url, headers=headers)
    except urllib.error.HTTPError as exc:
        if exc.code == 403 and shutil.which("gh") and "Authorization" not in headers:
            proc = subprocess.run(
                ["gh", "api", endpoint.lstrip("/")],
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                return json.loads(proc.stdout)
        raise


def inspect_cached_ipa(
    url: str,
    known_size: Optional[int],
    cache: dict[str, dict[str, Any]],
    enabled: bool = True,
) -> Optional[IpaMetadata]:
    if not enabled or not url:
        return None
    cached = cache.get(url)
    if (
        cached
        and "privacy" in cached
        and "icon_names" in cached
        and (known_size is None or cached.get("size") == known_size)
    ):
        return IpaMetadata(
            bundle_identifier=cached.get("bundle_identifier"),
            name=cached.get("name"),
            version=cached.get("version"),
            build_version=cached.get("build_version"),
            min_os_version=cached.get("min_os_version"),
            size=cached.get("size"),
            icon_names=cached.get("icon_names"),
            privacy=cached.get("privacy"),
        )
    try:
        meta = inspect_remote_ipa(url, known_size=known_size, timeout=20)
        cache[url] = {
            "bundle_identifier": meta.bundle_identifier,
            "name": meta.name,
            "version": meta.version,
            "build_version": meta.build_version,
            "min_os_version": meta.min_os_version,
            "size": meta.size or known_size,
            "icon_names": meta.icon_names,
            "privacy": meta.privacy or {},
        }
        return meta
    except Exception as exc:
        print(f"  [warn] IPA inspect failed for {url}: {exc}", file=sys.stderr)
        return None


def lookup_itunes_icon(bundle_id: str) -> Optional[str]:
    """Query Apple iTunes Lookup API for official 512px App Store icon."""
    if not bundle_id or "." not in bundle_id:
        return None
    try:
        url = f"https://itunes.apple.com/lookup?bundleId={urllib.parse.quote(bundle_id)}"
        data = http_get_json(url, timeout=15)
        results = data.get("results") or []
        if results and isinstance(results[0], dict):
            icon = results[0].get("artworkUrl512") or results[0].get("artworkUrl100")
            if is_valid_http_url(icon):
                return icon
    except Exception:
        return None
    return None


def get_site_base_url(config: dict[str, Any]) -> str:
    src = config.get("source") or {}
    website = (src.get("website") or "").strip().rstrip("/")
    if is_valid_http_url(website):
        return website
    src_url = (src.get("sourceURL") or "").strip()
    if is_valid_http_url(src_url) and "/" in src_url[8:]:
        return src_url.rsplit("/", 1)[0]
    return ""


def get_default_icon_url(site_base_url: str, filename: str = "default-app.png") -> str:
    if site_base_url:
        return f"{site_base_url}/icons/{filename}"
    return f"https://raw.githubusercontent.com/Kivisolipse/kvsource/main/docs/icons/{filename}"


def resolve_app_icon(
    explicit_icon_url: str,
    bundle_id: str,
    latest_ipa_url: str,
    latest_ipa_size: Optional[int],
    icon_names: Optional[list[str]],
    site_base_url: str,
    cache: dict[str, Any],
    fallback_url: str = "",
) -> str:
    """
    Resolve an authentic, guaranteed-valid HTTP(S) app icon URL:
      1. Explicit user-configured iconURL in config.json (if valid URL)
      2. Cached extracted primary AppIcon from docs/icons/<bundleId>.png (if IPA URL unchanged)
      3. Newly extracted primary AppIcon directly from the .ipa (decoded from Apple CgBI)
      4. Official App Store artwork via Apple iTunes Lookup API
      5. Fallback URL or guaranteed default-app.png (Feather crashes if iconURL is empty!)
    """
    if is_valid_http_url(explicit_icon_url):
        return explicit_icon_url.strip()

    safe_bid = re.sub(r"[^A-Za-z0-9._-]+", "_", bundle_id or "app")
    local_icon = ICONS_DIR / f"{safe_bid}.png"
    icon_cache: dict[str, str] = cache.setdefault("_icons", {})

    if site_base_url and latest_ipa_url:
        # Fast path: skip remote ZIP fetch if we already extracted the icon for this exact IPA URL
        if local_icon.exists() and icon_cache.get(safe_bid) == latest_ipa_url:
            return f"{site_base_url}/icons/{safe_bid}.png"
        try:
            png_bytes = extract_remote_ipa_icon(
                latest_ipa_url, known_size=latest_ipa_size, icon_names=icon_names, timeout=20
            )
            if png_bytes:
                ICONS_DIR.mkdir(parents=True, exist_ok=True)
                local_icon.write_bytes(png_bytes)
                icon_cache[safe_bid] = latest_ipa_url
                print(f"  [icon] Extracted real IPA icon -> docs/icons/{safe_bid}.png")
                return f"{site_base_url}/icons/{safe_bid}.png"
        except Exception as exc:
            print(f"  [warn] IPA icon extract failed for {bundle_id}: {exc}", file=sys.stderr)
            if local_icon.exists():
                return f"{site_base_url}/icons/{safe_bid}.png"

    itunes_icon = lookup_itunes_icon(bundle_id)
    if itunes_icon:
        print(f"  [icon] Resolved official App Store icon for {bundle_id}")
        return itunes_icon

    if local_icon.exists() and site_base_url:
        return f"{site_base_url}/icons/{safe_bid}.png"

    if is_valid_http_url(fallback_url):
        return fallback_url.strip()

    return get_default_icon_url(site_base_url, "default-app.png")


def finalize_app_entry(app: dict[str, Any], site_base_url: str = "") -> dict[str, Any]:
    """
    Normalize an app entry to conform strictly to Feather (ASRepository.swift)
    AND AltStore v2 specifications:
      - Valid HTTP(S) downloadURL and iconURL (never empty!)
      - Globally unique Version.id (`version + (buildVersion or "")`) within versions[]
      - No AltStore PAL `marketplaceID`
      - Flattened `screenshotURLs` for Feather + preserved `screenshots` for AltStore
      - Valid AltStore `category` enum and 6/8-digit Hex `tintColor`
    """
    versions = app.get("versions") or []
    seen_urls: set[str] = set()
    seen_version_ids: set[str] = set()
    clean_versions: list[dict[str, Any]] = []

    for v in versions:
        if not isinstance(v, dict):
            continue
        dl = (v.get("downloadURL") or "").strip()
        if not is_valid_http_url(dl) or dl in seen_urls:
            continue
        # Reject AltStore PAL manifest.json / .adp entries that Feather cannot install
        if dl.lower().endswith(("manifest.json", ".adp")):
            continue

        ver_str = str(v.get("version") or "1.0.0").strip() or "1.0.0"
        build_ver = str(v["buildVersion"]).strip() if v.get("buildVersion") else ""
        tag_hint = str(v.get("_tag") or "").strip()

        # Feather uses `Version.id = version + (build ?? "")` inside SwiftUI ForEach.
        # Keep the newest version (index 0) untouched for exact iOS version comparison;
        # if an older version collides on (version + buildVersion), disambiguate via tag or skip duplicate.
        vid = ver_str + build_ver
        if vid in seen_version_ids:
            if tag_hint:
                candidate_build = f"{build_ver}-{tag_hint}" if build_ver else tag_hint
                candidate_id = ver_str + candidate_build
                if candidate_id in seen_version_ids:
                    continue
                build_ver = candidate_build
                vid = candidate_id
            else:
                continue

        seen_urls.add(dl)
        seen_version_ids.add(vid)

        entry: dict[str, Any] = {
            "version": ver_str,
            "date": str(v.get("date") or iso_now()).strip(),
            "localizedDescription": str(v.get("localizedDescription") or "").strip(),
            "downloadURL": dl,
            "size": max(0, int(v.get("size") or 0)),
        }
        if build_ver:
            entry["buildVersion"] = build_ver
        if v.get("marketingVersion"):
            entry["marketingVersion"] = str(v["marketingVersion"]).strip()
        if v.get("minOSVersion"):
            entry["minOSVersion"] = str(v["minOSVersion"]).strip()
        if v.get("maxOSVersion"):
            entry["maxOSVersion"] = str(v["maxOSVersion"]).strip()
        if v.get("sha256"):
            entry["sha256"] = str(v["sha256"]).strip()
        clean_versions.append(entry)

    icon_url = (app.get("iconURL") or "").strip()
    if not is_valid_http_url(icon_url):
        icon_url = get_default_icon_url(site_base_url, "default-app.png")

    out: dict[str, Any] = {
        "name": str(app.get("name") or "Unnamed App").strip() or "Unnamed App",
        "bundleIdentifier": str(app.get("bundleIdentifier") or "com.unknown.app").strip(),
        "developerName": str(app.get("developerName") or "Unknown").strip() or "Unknown",
        "subtitle": str(app.get("subtitle") or "").strip(),
        "localizedDescription": str(app.get("localizedDescription") or "").strip(),
        "iconURL": icon_url,
        "category": normalize_category(app.get("category")),
        "versions": clean_versions,
    }

    tint = normalize_tint_color(app.get("tintColor"))
    if tint:
        out["tintColor"] = tint

    if app.get("beta") is True:
        out["beta"] = True

    # Flatten screenshots into valid screenshotURLs for Feather, and keep screenshots for AltStore v2
    flat_shots = extract_screenshot_urls(app.get("screenshots"), app.get("screenshotURLs"))
    if flat_shots:
        out["screenshotURLs"] = flat_shots
        out["screenshots"] = flat_shots

    # Preserve or include valid appPermissions (dict format supported by both AltStore v2 & Feather)
    perms = app.get("appPermissions")
    if isinstance(perms, dict):
        clean_perms: dict[str, Any] = {}
        ent = perms.get("entitlements")
        if isinstance(ent, list):
            clean_perms["entitlements"] = [str(e) for e in ent if isinstance(e, str) and e.strip()]
        else:
            clean_perms["entitlements"] = []
        priv = perms.get("privacy")
        if isinstance(priv, dict):
            clean_priv = {
                str(k): str(v) for k, v in priv.items() if isinstance(k, str) and isinstance(v, str) and v.strip()
            }
            clean_perms["privacy"] = clean_priv
        elif isinstance(priv, list):
            clean_priv = {}
            for p in priv:
                if isinstance(p, dict) and p.get("name") and p.get("usageDescription"):
                    clean_priv[str(p["name"])] = str(p["usageDescription"])
            clean_perms["privacy"] = clean_priv
        else:
            clean_perms["privacy"] = {}
        out["appPermissions"] = clean_perms
    else:
        out["appPermissions"] = {"entitlements": [], "privacy": {}}

    # Top-level legacy fields for Feather / ESign / SideStore compatibility
    if clean_versions:
        latest = clean_versions[0]
        out["version"] = latest["version"]
        out["versionDate"] = latest["date"]
        out["versionDescription"] = latest["localizedDescription"]
        out["downloadURL"] = latest["downloadURL"]
        out["size"] = latest["size"]

    return out


def build_github_app(
    item: dict[str, Any],
    cache: dict[str, Any],
    warnings: list[str],
    site_base_url: str = "",
) -> Optional[dict[str, Any]]:
    repo = item.get("repo", "").strip().strip("/")
    if not repo or "/" not in repo:
        warnings.append(f"Invalid GitHub repo entry: {item}")
        return None

    print(f"[GitHub] Fetching {repo} ...")
    try:
        repo_info = github_get_json(f"repos/{repo}")
        releases = github_get_json(f"repos/{repo}/releases?per_page=30")
    except Exception as exc:
        warnings.append(f"GitHub fetch failed for {repo}: {exc}")
        return None

    asset_regex = item.get("assetRegex") or r"\.ipa$"
    try:
        pattern = re.compile(asset_regex, re.IGNORECASE)
    except re.error as exc:
        warnings.append(f"Invalid assetRegex for {repo} ({asset_regex}): {exc}")
        pattern = re.compile(r"\.ipa$", re.IGNORECASE)

    include_prereleases = bool(item.get("includePrereleases", False))
    max_versions = max(1, int(item.get("maxVersions", 5)))
    inspect_ipa = bool(item.get("inspectIpa", True))
    version_source = (item.get("versionSource") or "auto").lower()

    versions: list[dict[str, Any]] = []
    detected_bundle_id: Optional[str] = None
    detected_name: Optional[str] = None
    latest_icon_names: Optional[list[str]] = None
    latest_privacy: dict[str, str] = {}
    latest_is_beta = False

    for rel in releases:
        if rel.get("draft"):
            continue
        if rel.get("prerelease") and not include_prereleases:
            continue

        matched_asset = None
        for asset in rel.get("assets") or []:
            aname = asset.get("name", "")
            if aname.lower().endswith(".ipa") and pattern.search(aname):
                matched_asset = asset
                break
        if not matched_asset:
            continue

        dl_url = matched_asset["browser_download_url"]
        size = int(matched_asset.get("size") or 0)
        pub_date = rel.get("published_at") or rel.get("created_at") or iso_now()
        tag_name = (rel.get("tag_name") or "").strip()
        tag_ver = clean_version(tag_name)

        meta = inspect_cached_ipa(dl_url, size, cache, enabled=inspect_ipa)
        if meta:
            if not detected_bundle_id and meta.bundle_identifier:
                detected_bundle_id = meta.bundle_identifier
            if not detected_name and meta.name:
                detected_name = meta.name
            if latest_icon_names is None and meta.icon_names:
                latest_icon_names = meta.icon_names
            if not latest_privacy and meta.privacy:
                latest_privacy = meta.privacy

        if not versions and rel.get("prerelease"):
            latest_is_beta = True

        if version_source == "tag":
            ver_str = tag_ver
            build_ver = (meta.build_version if meta else None) or tag_ver
        elif version_source == "ipa":
            ver_str = meta.version if meta and meta.version else tag_ver
            build_ver = meta.build_version if meta else None
        else:
            ver_str = meta.version if meta and meta.version else tag_ver
            build_ver = meta.build_version if meta else None

        body = sanitize_release_notes(rel.get("body") or f"Release {tag_name}")
        marketing_ver: Optional[str] = None
        if tag_name and tag_ver != ver_str:
            marketing_ver = f"{ver_str} ({tag_name})"
            body = f"[{tag_name}]\n{body}"

        v_entry: dict[str, Any] = {
            "version": ver_str,
            "date": pub_date,
            "localizedDescription": body,
            "downloadURL": dl_url,
            "size": size,
            "_tag": tag_name,
        }
        if build_ver:
            v_entry["buildVersion"] = build_ver
        if marketing_ver:
            v_entry["marketingVersion"] = marketing_ver
        if item.get("minOSVersion"):
            v_entry["minOSVersion"] = str(item["minOSVersion"])
        elif meta and meta.min_os_version:
            v_entry["minOSVersion"] = meta.min_os_version

        digest = matched_asset.get("digest") or ""
        if isinstance(digest, str) and digest.startswith("sha256:"):
            v_entry["sha256"] = digest.split(":", 1)[1]

        versions.append(v_entry)
        if len(versions) >= max_versions:
            break

    if not versions:
        warnings.append(f"No matching .ipa release found for {repo} (regex: {asset_regex})")
        return None

    owner_name = (repo_info.get("owner") or {}).get("login") or repo.split("/")[0]
    owner_avatar = (repo_info.get("owner") or {}).get("avatar_url") or ""
    repo_desc = (repo_info.get("description") or f"GitHub release from {repo}").strip()
    bundle_id = item.get("bundleIdentifier") or detected_bundle_id or f"com.github.{repo.replace('/', '.').lower()}"
    icon_url = resolve_app_icon(
        explicit_icon_url=item.get("iconURL") or "",
        bundle_id=bundle_id,
        latest_ipa_url=versions[0]["downloadURL"],
        latest_ipa_size=versions[0]["size"],
        icon_names=latest_icon_names,
        site_base_url=site_base_url,
        cache=cache,
        fallback_url=owner_avatar,
    )

    app = {
        "name": item.get("name") or detected_name or repo_info.get("name") or repo.split("/")[1],
        "bundleIdentifier": bundle_id,
        "developerName": item.get("developerName") or owner_name,
        "subtitle": item.get("subtitle") or sanitize_release_notes(repo_desc, 80),
        "localizedDescription": item.get("localizedDescription") or repo_desc,
        "iconURL": icon_url,
        "tintColor": item.get("tintColor"),
        "category": item.get("category") or "other",
        "beta": latest_is_beta,
        "screenshotURLs": item.get("screenshotURLs") or [],
        "screenshots": item.get("screenshots") or [],
        "appPermissions": {"entitlements": [], "privacy": latest_privacy},
        "versions": versions,
    }
    return finalize_app_entry(app, site_base_url=site_base_url)


def build_upstream_source(
    src_cfg: dict[str, Any],
    warnings: list[str],
    site_base_url: str = "",
) -> list[dict[str, Any]]:
    url = (src_cfg.get("url") or "").strip()
    if not url:
        return []

    print(f"[Upstream] Fetching {url} ...")
    try:
        data = http_get_json(url, timeout=25)
    except Exception as exc:
        warnings.append(f"Upstream source failed ({url}): {exc}")
        return []

    raw_apps = data.get("apps") if isinstance(data, dict) else None
    if not isinstance(raw_apps, list):
        warnings.append(f"Upstream source has no apps[] array: {url}")
        return []

    include_ids = {s.strip() for s in (src_cfg.get("includeBundleIds") or []) if s and s.strip()}
    exclude_ids = {s.strip() for s in (src_cfg.get("excludeBundleIds") or []) if s and s.strip()}
    name_regex_str = (src_cfg.get("nameRegex") or "").strip()
    name_re = re.compile(name_regex_str, re.IGNORECASE) if name_regex_str else None
    overrides = src_cfg.get("overrides") or {}
    max_versions = max(1, int(src_cfg.get("maxVersions", 5)))

    matched: list[dict[str, Any]] = []
    for raw in raw_apps:
        if not isinstance(raw, dict):
            continue
        bid = str(raw.get("bundleIdentifier") or "").strip()
        name = str(raw.get("name") or "").strip()
        if include_ids and bid not in include_ids:
            continue
        if bid in exclude_ids:
            continue
        if name_re and not name_re.search(name):
            continue

        app_copy = dict(raw)
        # Strip AltStore PAL marketplaceID (causes Feather Error 112789!)
        app_copy.pop("marketplaceID", None)

        if not app_copy.get("versions") and app_copy.get("downloadURL"):
            app_copy["versions"] = [
                {
                    "version": app_copy.get("version") or "1.0.0",
                    "date": app_copy.get("versionDate") or iso_now(),
                    "localizedDescription": app_copy.get("versionDescription") or "",
                    "downloadURL": app_copy["downloadURL"],
                    "size": int(app_copy.get("size") or 0),
                }
            ]
        if isinstance(app_copy.get("versions"), list):
            app_copy["versions"] = app_copy["versions"][:max_versions]

        if bid in overrides and isinstance(overrides[bid], dict):
            app_copy.update({k: v for k, v in overrides[bid].items() if v is not None})

        finalized = finalize_app_entry(app_copy, site_base_url=site_base_url)
        if not finalized.get("versions"):
            warnings.append(f"Skipped upstream app '{name or bid}' from {url} (no valid .ipa downloadURL)")
            continue
        matched.append(finalized)

    if include_ids and not matched:
        warnings.append(f"No apps matched includeBundleIds {sorted(include_ids)} in {url}")
    return matched


def build_custom_app(
    item: dict[str, Any],
    cache: dict[str, Any],
    warnings: list[str],
    site_base_url: str = "",
) -> Optional[dict[str, Any]]:
    raw_versions = list(item.get("versions") or [])
    if not raw_versions and item.get("downloadURL"):
        raw_versions = [
            {
                "version": item.get("version") or "",
                "buildVersion": item.get("buildVersion"),
                "date": item.get("date") or item.get("versionDate") or iso_now(),
                "localizedDescription": item.get("versionDescription")
                or item.get("localizedDescription")
                or "",
                "downloadURL": item["downloadURL"],
                "size": item.get("size") or 0,
                "minOSVersion": item.get("minOSVersion"),
            }
        ]

    if not raw_versions:
        warnings.append(f"Custom app '{item.get('name', 'unknown')}' has no downloadURL/versions")
        return None

    inspect_ipa = bool(item.get("inspectIpa", True))
    detected_bundle_id: Optional[str] = None
    detected_name: Optional[str] = None
    latest_icon_names: Optional[list[str]] = None
    latest_privacy: dict[str, str] = {}
    built_versions: list[dict[str, Any]] = []

    print(f"[Custom] Processing {item.get('name') or item.get('bundleIdentifier') or 'custom app'} ...")
    for v in raw_versions:
        dl_url = (v.get("downloadURL") or "").strip()
        if not is_valid_http_url(dl_url):
            continue
        known_size = int(v["size"]) if v.get("size") else None
        needs_inspect = inspect_ipa and (
            not item.get("bundleIdentifier")
            or not v.get("version")
            or not known_size
            or not item.get("iconURL")
        )
        meta = inspect_cached_ipa(dl_url, known_size, cache, enabled=needs_inspect)
        if meta:
            if not detected_bundle_id and meta.bundle_identifier:
                detected_bundle_id = meta.bundle_identifier
            if not detected_name and meta.name:
                detected_name = meta.name
            if latest_icon_names is None and meta.icon_names:
                latest_icon_names = meta.icon_names
            if not latest_privacy and meta.privacy:
                latest_privacy = meta.privacy

        v_entry: dict[str, Any] = {
            "version": str(v.get("version") or (meta.version if meta and meta.version else "1.0.0")),
            "date": str(v.get("date") or iso_now()),
            "localizedDescription": str(v.get("localizedDescription") or ""),
            "downloadURL": dl_url,
            "size": int(known_size or (meta.size if meta and meta.size else 0)),
        }
        if v.get("buildVersion") or (meta and meta.build_version):
            v_entry["buildVersion"] = str(v.get("buildVersion") or meta.build_version)
        if v.get("minOSVersion") or (meta and meta.min_os_version):
            v_entry["minOSVersion"] = str(v.get("minOSVersion") or meta.min_os_version)
        built_versions.append(v_entry)

    if not built_versions:
        return None

    bundle_id = item.get("bundleIdentifier") or detected_bundle_id or "com.custom.ipa"
    icon_url = resolve_app_icon(
        explicit_icon_url=item.get("iconURL") or "",
        bundle_id=bundle_id,
        latest_ipa_url=built_versions[0]["downloadURL"],
        latest_ipa_size=built_versions[0]["size"],
        icon_names=latest_icon_names,
        site_base_url=site_base_url,
        cache=cache,
        fallback_url="",
    )

    app = {
        "name": item.get("name") or detected_name or "Custom IPA",
        "bundleIdentifier": bundle_id,
        "developerName": item.get("developerName") or "Custom",
        "subtitle": item.get("subtitle") or "自传 IPA",
        "localizedDescription": item.get("localizedDescription") or "用户自定义上传的 IPA 应用。",
        "iconURL": icon_url,
        "tintColor": item.get("tintColor"),
        "category": item.get("category") or "other",
        "screenshotURLs": item.get("screenshotURLs") or [],
        "screenshots": item.get("screenshots") or [],
        "appPermissions": {"entitlements": [], "privacy": latest_privacy},
        "versions": built_versions,
    }
    return finalize_app_entry(app, site_base_url=site_base_url)


def main() -> int:
    config = load_json(CONFIG_PATH)
    if not config:
        print(f"Error: {CONFIG_PATH} not found or empty.", file=sys.stderr)
        return 1

    site_base_url = get_site_base_url(config)
    prev_source = load_json(SOURCE_PATH, default={}) or {}
    prev_apps_by_id: dict[str, dict[str, Any]] = {
        a.get("bundleIdentifier", ""): a
        for a in (prev_source.get("apps") or [])
        if isinstance(a, dict) and a.get("bundleIdentifier")
    }

    cache: dict[str, Any] = load_json(CACHE_PATH, default={}) or {}
    warnings: list[str] = []
    apps: list[dict[str, Any]] = []
    catalog_meta: dict[str, dict[str, Any]] = {}
    seen_bundle_ids: set[str] = set()

    def add_app(app: dict[str, Any], origin_meta: dict[str, Any]) -> None:
        if not app.get("versions"):
            return
        bid = app["bundleIdentifier"]
        if bid in seen_bundle_ids:
            for existing in apps:
                if existing["bundleIdentifier"] == bid:
                    existing["versions"] = existing["versions"] + app["versions"]
                    updated = finalize_app_entry(existing, site_base_url=site_base_url)
                    existing.clear()
                    existing.update(updated)
                    return
        seen_bundle_ids.add(bid)
        apps.append(app)
        catalog_meta[bid] = origin_meta

    # 1. GitHub Releases apps
    for item in config.get("githubApps") or []:
        if item.get("enabled", True) is False:
            continue
        app = build_github_app(item, cache, warnings, site_base_url=site_base_url)
        if app:
            add_app(
                app,
                {
                    "origin": "github",
                    "repo": item.get("repo"),
                    "assetRegex": item.get("assetRegex") or r"\.ipa$",
                    "repoUrl": f"https://github.com/{item.get('repo', '')}",
                },
            )
        else:
            fb_id = item.get("bundleIdentifier")
            if fb_id and fb_id in prev_apps_by_id:
                print(f"  [fallback] Keeping previous cached entry for {fb_id}")
                add_app(
                    finalize_app_entry(prev_apps_by_id[fb_id], site_base_url=site_base_url),
                    {
                        "origin": "github",
                        "repo": item.get("repo"),
                        "repoUrl": f"https://github.com/{item.get('repo', '')}",
                        "stale": True,
                    },
                )

    # 2. Third-party upstream AltStore / Feather sources
    for src_cfg in config.get("upstreamSources") or []:
        if src_cfg.get("enabled", True) is False:
            continue
        matched = build_upstream_source(src_cfg, warnings, site_base_url=site_base_url)
        if matched:
            for app in matched:
                add_app(
                    app,
                    {
                        "origin": "upstream",
                        "sourceName": src_cfg.get("name") or src_cfg.get("url"),
                        "sourceUrl": src_cfg.get("url"),
                    },
                )
        else:
            for bid in src_cfg.get("includeBundleIds") or []:
                if bid in prev_apps_by_id:
                    print(f"  [fallback] Keeping previous cached entry for {bid}")
                    add_app(
                        finalize_app_entry(prev_apps_by_id[bid], site_base_url=site_base_url),
                        {
                            "origin": "upstream",
                            "sourceName": src_cfg.get("name") or src_cfg.get("url"),
                            "sourceUrl": src_cfg.get("url"),
                            "stale": True,
                        },
                    )

    # 3. Custom / self-uploaded IPAs
    for item in config.get("customApps") or []:
        if item.get("enabled", True) is False:
            continue
        app = build_custom_app(item, cache, warnings, site_base_url=site_base_url)
        if app:
            add_app(
                app,
                {
                    "origin": "custom",
                    "note": item.get("note") or "",
                },
            )

    if not apps:
        print("Error: Zero apps built. Refusing to overwrite source.json with an empty apps[] list.", file=sys.stderr)
        return 1

    src_info = config.get("source") or {}
    source_icon_url = (src_info.get("iconURL") or "").strip()
    if not is_valid_http_url(source_icon_url):
        if (ICONS_DIR / "source-icon.png").exists() and site_base_url:
            source_icon_url = f"{site_base_url}/icons/source-icon.png"
        else:
            source_icon_url = apps[0]["iconURL"]

    source_json: dict[str, Any] = {
        "name": (src_info.get("name") or "KVSource").strip(),
        "identifier": (src_info.get("identifier") or "com.kivisolipse.kvsource").strip(),
        "subtitle": (src_info.get("subtitle") or "自动更新的个人 iOS IPA 应用源").strip(),
        "description": (src_info.get("description") or "Managed with KVSource").strip(),
        "iconURL": source_icon_url,
        "tintColor": normalize_tint_color(src_info.get("tintColor")) or "0A84FF",
        "nsfw": bool(src_info.get("nsfw", False)),
        "featuredApps": [a["bundleIdentifier"] for a in apps[:5]],
        "apps": apps,
        "news": src_info.get("news") or [],
    }
    if is_valid_http_url(src_info.get("headerURL")):
        source_json["headerURL"] = src_info["headerURL"].strip()
    if is_valid_http_url(src_info.get("website")):
        source_json["website"] = src_info["website"].strip()
    if is_valid_http_url(src_info.get("sourceURL")):
        source_json["sourceURL"] = src_info["sourceURL"].strip()

    save_json(CACHE_PATH, cache)
    save_json(SOURCE_PATH, source_json)
    save_json(DOCS_DIR / "source.json", source_json)
    shutil.copy2(CONFIG_PATH, DOCS_DIR / "config.json")

    catalog = {
        "generatedAt": iso_now(),
        "appCount": len(apps),
        "origins": catalog_meta,
        "warnings": warnings,
    }
    save_json(DOCS_DIR / "catalog.json", catalog)

    print(f"\nDone! Built {len(apps)} apps -> {SOURCE_PATH} & {DOCS_DIR / 'source.json'}")
    if warnings:
        print("Warnings:")
        for w in warnings:
            print(f"  - {w}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
