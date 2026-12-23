#!/usr/bin/env python3
"""
Automated AltStore / Feather Source Builder.

Aggregates apps from:
  1. GitHub Releases (githubApps)
  2. Third-party AltStore / Feather JSON sources with filtering (upstreamSources)
  3. Custom / self-uploaded IPA entries (customApps)

Outputs:
  - source.json          (standard AltStore v2 + v1-compatible source JSON)
  - docs/source.json     (GitHub Pages mirror)
  - docs/config.json     (GitHub Pages mirror for Web GUI)
  - docs/catalog.json    (UI metadata & build status for Web GUI)
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
import urllib.error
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

USER_AGENT = "FeatherRepoBuilder/1.0 (+https://github.com)"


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


def clean_version(raw: str) -> str:
    """Normalize a tag/version string such as 'v1.6.1' -> '1.6.1'."""
    s = (raw or "").strip()
    m = re.search(r"(\d+(?:\.\d+)+(?:[-+][A-Za-z0-9._-]+)?)", s)
    if m:
        return m.group(1)
    return s.lstrip("vV") or "1.0.0"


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
            import subprocess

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
    if cached and (known_size is None or cached.get("size") == known_size):
        return IpaMetadata(
            bundle_identifier=cached.get("bundle_identifier"),
            name=cached.get("name"),
            version=cached.get("version"),
            build_version=cached.get("build_version"),
            min_os_version=cached.get("min_os_version"),
            size=cached.get("size"),
            icon_names=cached.get("icon_names"),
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
        url = f"https://itunes.apple.com/lookup?bundleId={urllib.request.quote(bundle_id)}"
        data = http_get_json(url, timeout=15)
        results = data.get("results") or []
        if results and isinstance(results[0], dict):
            return results[0].get("artworkUrl512") or results[0].get("artworkUrl100")
    except Exception:
        return None
    return None


def get_site_base_url(config: dict[str, Any]) -> str:
    src = config.get("source") or {}
    website = (src.get("website") or "").strip().rstrip("/")
    if website.startswith(("http://", "https://")):
        return website
    src_url = (src.get("sourceURL") or "").strip()
    if src_url.startswith(("http://", "https://")) and "/" in src_url[8:]:
        return src_url.rsplit("/", 1)[0]
    return ""


def resolve_app_icon(
    explicit_icon_url: str,
    bundle_id: str,
    latest_ipa_url: str,
    latest_ipa_size: Optional[int],
    icon_names: Optional[list[str]],
    site_base_url: str,
    fallback_url: str = "",
) -> str:
    """
    Resolve an authentic app icon URL:
      1. Explicit user-configured iconURL in config.json
      2. Primary AppIcon extracted directly from the .ipa (decoded from Apple CgBI -> docs/icons/<bundleId>.png)
      3. Official App Store artwork via Apple iTunes Lookup API (great for tweaked App Store IPAs like YouTube)
      4. Fallback URL (if any)
    """
    if explicit_icon_url and explicit_icon_url.strip():
        return explicit_icon_url.strip()

    safe_bid = re.sub(r"[^A-Za-z0-9._-]+", "_", bundle_id or "app")
    local_icon = ICONS_DIR / f"{safe_bid}.png"

    if latest_ipa_url and site_base_url:
        try:
            png_bytes = extract_remote_ipa_icon(
                latest_ipa_url, known_size=latest_ipa_size, icon_names=icon_names, timeout=20
            )
            if png_bytes:
                ICONS_DIR.mkdir(parents=True, exist_ok=True)
                local_icon.write_bytes(png_bytes)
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

    return fallback_url


def truncate_text(text: str, max_len: int = 1800) -> str:
    t = (text or "").strip()
    if len(t) <= max_len:
        return t
    return t[: max_len - 3].rstrip() + "..."


def normalize_tint_color(color: Optional[str]) -> Optional[str]:
    if not color:
        return None
    c = color.strip().lstrip("#")
    if re.fullmatch(r"[0-9A-Fa-f]{6}", c):
        return c.upper()
    return None


def finalize_app_entry(app: dict[str, Any]) -> dict[str, Any]:
    """
    Ensure every app entry conforms cleanly to AltStore v2 AND includes
    v1 top-level fields for broad Feather / ESign / SideStore compatibility.
    """
    versions = app.get("versions") or []
    # Deduplicate versions by (downloadURL) while keeping newest order
    seen_urls: set[str] = set()
    clean_versions: list[dict[str, Any]] = []
    for v in versions:
        dl = v.get("downloadURL")
        if not dl or dl in seen_urls:
            continue
        seen_urls.add(dl)
        entry: dict[str, Any] = {
            "version": str(v.get("version") or "1.0.0"),
            "date": str(v.get("date") or iso_now()),
            "localizedDescription": str(v.get("localizedDescription") or ""),
            "downloadURL": str(dl),
            "size": int(v.get("size") or 0),
        }
        if v.get("buildVersion"):
            entry["buildVersion"] = str(v["buildVersion"])
        if v.get("minOSVersion"):
            entry["minOSVersion"] = str(v["minOSVersion"])
        if v.get("maxOSVersion"):
            entry["maxOSVersion"] = str(v["maxOSVersion"])
        if v.get("sha256"):
            entry["sha256"] = str(v["sha256"])
        clean_versions.append(entry)

    out: dict[str, Any] = {
        "name": str(app.get("name") or "Unnamed App"),
        "bundleIdentifier": str(app.get("bundleIdentifier") or "com.unknown.app"),
        "developerName": str(app.get("developerName") or "Unknown"),
        "subtitle": str(app.get("subtitle") or ""),
        "localizedDescription": str(app.get("localizedDescription") or ""),
        "iconURL": str(app.get("iconURL") or ""),
        "versions": clean_versions,
    }

    tint = normalize_tint_color(app.get("tintColor"))
    if tint:
        out["tintColor"] = tint
    if app.get("category"):
        out["category"] = str(app["category"])
    if app.get("screenshotURLs"):
        out["screenshotURLs"] = list(app["screenshotURLs"])
    if app.get("screenshots"):
        out["screenshots"] = app["screenshots"]
    if app.get("appPermissions"):
        out["appPermissions"] = app["appPermissions"]

    # Populate top-level legacy fields from latest version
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
    cache: dict[str, dict[str, Any]],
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
        tag_name = rel.get("tag_name") or ""
        tag_ver = clean_version(tag_name)

        meta = inspect_cached_ipa(dl_url, size, cache, enabled=inspect_ipa)
        if meta:
            if not detected_bundle_id and meta.bundle_identifier:
                detected_bundle_id = meta.bundle_identifier
            if not detected_name and meta.name:
                detected_name = meta.name
            if latest_icon_names is None and meta.icon_names:
                latest_icon_names = meta.icon_names

        if version_source == "tag":
            ver_str = tag_ver
            build_ver = (meta.build_version if meta else None) or tag_ver
        elif version_source == "ipa":
            ver_str = (meta.version if meta and meta.version else tag_ver)
            build_ver = meta.build_version if meta else None
        else:
            ver_str = (meta.version if meta and meta.version else tag_ver)
            build_ver = meta.build_version if meta else None

        body = truncate_text(rel.get("body") or f"Release {tag_name}")
        if tag_name and tag_ver != ver_str:
            body = f"[{tag_name}] {body}"

        v_entry: dict[str, Any] = {
            "version": ver_str,
            "date": pub_date,
            "localizedDescription": body,
            "downloadURL": dl_url,
            "size": size,
        }
        if build_ver:
            v_entry["buildVersion"] = build_ver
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
    repo_desc = repo_info.get("description") or f"GitHub release from {repo}"
    bundle_id = item.get("bundleIdentifier") or detected_bundle_id or f"com.github.{repo.replace('/', '.').lower()}"
    icon_url = resolve_app_icon(
        explicit_icon_url=item.get("iconURL") or "",
        bundle_id=bundle_id,
        latest_ipa_url=versions[0]["downloadURL"],
        latest_ipa_size=versions[0]["size"],
        icon_names=latest_icon_names,
        site_base_url=site_base_url,
        fallback_url=owner_avatar,
    )

    app = {
        "name": item.get("name") or detected_name or repo_info.get("name") or repo.split("/")[1],
        "bundleIdentifier": bundle_id,
        "developerName": item.get("developerName") or owner_name,
        "subtitle": item.get("subtitle") or truncate_text(repo_desc, 80),
        "localizedDescription": item.get("localizedDescription") or repo_desc,
        "iconURL": icon_url,
        "tintColor": item.get("tintColor"),
        "category": item.get("category") or "other",
        "screenshotURLs": item.get("screenshotURLs") or [],
        "versions": versions,
    }
    return finalize_app_entry(app)


def build_upstream_source(
    src_cfg: dict[str, Any],
    warnings: list[str],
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
        # Convert AltStore v1 app without versions[] into versions[]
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

        # Apply optional user overrides for this bundle ID
        if bid in overrides and isinstance(overrides[bid], dict):
            app_copy.update({k: v for k, v in overrides[bid].items() if v is not None})

        matched.append(finalize_app_entry(app_copy))

    if include_ids and not matched:
        warnings.append(f"No apps matched includeBundleIds {sorted(include_ids)} in {url}")
    return matched


def build_custom_app(
    item: dict[str, Any],
    cache: dict[str, dict[str, Any]],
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
    built_versions: list[dict[str, Any]] = []

    print(f"[Custom] Processing {item.get('name') or item.get('bundleIdentifier') or 'custom app'} ...")
    for v in raw_versions:
        dl_url = (v.get("downloadURL") or "").strip()
        if not dl_url:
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
        "versions": built_versions,
    }
    return finalize_app_entry(app)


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

    cache: dict[str, dict[str, Any]] = load_json(CACHE_PATH, default={}) or {}
    warnings: list[str] = []
    apps: list[dict[str, Any]] = []
    catalog_meta: dict[str, dict[str, Any]] = {}
    seen_bundle_ids: set[str] = set()

    def add_app(app: dict[str, Any], origin_meta: dict[str, Any]) -> None:
        bid = app["bundleIdentifier"]
        if bid in seen_bundle_ids:
            for existing in apps:
                if existing["bundleIdentifier"] == bid:
                    merged_v = existing["versions"] + app["versions"]
                    existing["versions"] = merged_v
                    updated = finalize_app_entry(existing)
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
                    prev_apps_by_id[fb_id],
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
        matched = build_upstream_source(src_cfg, warnings)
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
                        prev_apps_by_id[bid],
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

    src_info = config.get("source") or {}
    source_json: dict[str, Any] = {
        "name": src_info.get("name") or "My Feather Source",
        "identifier": src_info.get("identifier") or "com.custom.feather.source",
        "subtitle": src_info.get("subtitle") or "Auto-updated personal IPA repository",
        "description": src_info.get("description") or "Managed with Feather Repo Builder",
        "iconURL": src_info.get("iconURL") or "",
        "headerURL": src_info.get("headerURL") or "",
        "website": src_info.get("website") or "",
        "tintColor": normalize_tint_color(src_info.get("tintColor")) or "0A84FF",
        "featuredApps": [a["bundleIdentifier"] for a in apps[:5]],
        "apps": apps,
        "news": src_info.get("news") or [],
    }
    if src_info.get("sourceURL"):
        source_json["sourceURL"] = src_info["sourceURL"]

    # Clean empty optional string fields on root
    for opt_key in ("headerURL", "iconURL", "website"):
        if not source_json.get(opt_key):
            source_json.pop(opt_key, None)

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
