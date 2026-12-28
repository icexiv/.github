#!/usr/bin/env python3
"""Verify release manifests against GitHub Release assets, verify mirrored CDN URLs, and clean stale TOS objects."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable, Iterable
from urllib.parse import urlsplit

DEFAULT_CDN_BASE_URL = "https://cdn.icexiv.top"
DEFAULT_GITHUB_ORG = "icexiv"
MAX_MANIFEST_BYTES = 256 * 1024
SAFE_TOKEN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]{0,127}$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
COMMIT_HEX_RE = re.compile(r"^[0-9a-f]{7,}$")
BUILD_INT_STR_RE = re.compile(r"^[1-9][0-9]*$")
IMMUTABLE_SUBPATH_RE = re.compile(r"^(?:[0-9a-f]{7}|build-[1-9][0-9]*)$")
APP_CHANNELS = ("stable", "dev")
HISTORICAL_VERIFY_MODES = ("full", "head")
ROLLING_TAGS = ("dev-build",)
ROLLING_CHANNELS = ("dev",)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def validate_safe_token(label: str, value: str) -> None:
    if not isinstance(value, str) or not SAFE_TOKEN_RE.fullmatch(value) or ".." in value:
        raise ValueError(f"invalid {label}: {value!r}")


def is_rolling_release(tag: str, merge_channel: str | None = None) -> bool:
    return tag in ROLLING_TAGS or merge_channel in ROLLING_CHANNELS


def resolve_immutable_subpath(
    incoming: dict[str, Any] | None,
    *,
    tag: str,
    merge_channel: str | None = None,
) -> str | None:
    """Resolve an immutable TOS subpath for rolling releases (commit[:7] -> build-<build> -> None)."""
    if not is_rolling_release(tag, merge_channel) or not isinstance(incoming, dict):
        return None

    entry: dict[str, Any] | None = None
    channels = incoming.get("channels")
    if isinstance(channels, dict):
        if merge_channel and isinstance(channels.get(merge_channel), dict):
            entry = channels[merge_channel]
        elif isinstance(channels.get("dev"), dict):
            entry = channels["dev"]
        else:
            for ch_name in APP_CHANNELS:
                cand = channels.get(ch_name)
                if isinstance(cand, dict) and cand.get("tag") == tag:
                    entry = cand
                    break
    else:
        entry = incoming

    if not isinstance(entry, dict):
        return None

    commit = entry.get("commit")
    if isinstance(commit, str):
        norm_commit = commit.strip().lower()
        if COMMIT_HEX_RE.fullmatch(norm_commit):
            subpath = norm_commit[:7]
            validate_safe_token("subpath", subpath)
            return subpath

    build = entry.get("build")
    if isinstance(build, int) and not isinstance(build, bool) and build > 0:
        subpath = f"build-{build}"
        validate_safe_token("subpath", subpath)
        return subpath
    if isinstance(build, str) and BUILD_INT_STR_RE.fullmatch(build.strip()):
        subpath = f"build-{build.strip()}"
        validate_safe_token("subpath", subpath)
        return subpath

    return None


def expected_cdn_url(
    cdn_base_url: str,
    repo: str,
    tag: str,
    filename: str,
    *,
    subpath: str | None = None,
) -> str:
    base = cdn_base_url.rstrip("/")
    parsed = urlsplit(base)
    if parsed.scheme != "https" or not parsed.netloc or parsed.query or parsed.fragment:
        raise ValueError(f"cdn_base_url must be a clean https:// origin, got {cdn_base_url!r}")
    if subpath is not None:
        validate_safe_token("subpath", subpath)
        return f"{base}/releases/{repo}/{tag}/{subpath}/{filename}"
    return f"{base}/releases/{repo}/{tag}/{filename}"


def expected_github_url(org: str, repo: str, tag: str, filename: str) -> str:
    return f"https://github.com/{org}/{repo}/releases/download/{tag}/{filename}"


def _parse_model_entry_tag(url: str, base_prefix: str, filename: str, label: str) -> str:
    """Extract and validate `<entry_tag>` from a strict `<base_prefix><entry_tag>/<filename>` URL."""
    prefix = base_prefix.rstrip("/") + "/"
    if not isinstance(url, str) or not url.startswith(prefix):
        raise ValueError(f"{label}: {url!r} does not match expected prefix {prefix!r}")
    rel = url[len(prefix) :]
    parts = rel.split("/")
    if len(parts) != 2:
        raise ValueError(f"{label}: expected '<tag>/<filename>' under {prefix!r}, got {url!r}")
    entry_tag, entry_file = parts
    try:
        validate_safe_token("tag", entry_tag)
    except ValueError as exc:
        raise ValueError(f"{label}: invalid tag in {url!r}: {exc}") from exc
    if entry_file != filename:
        raise ValueError(f"{label}: filename mismatch in {url!r} (expected {filename!r})")
    return entry_tag


def _extract_model_url_tag(
    url: str,
    filename: str,
    *,
    cn_base: str | None = None,
) -> str | None:
    if isinstance(cn_base, str) and cn_base.strip():
        prefix = cn_base.rstrip("/") + "/"
        if url.startswith(prefix):
            rel = url[len(prefix) :]
            parts = rel.split("/")
            if len(parts) == 2 and parts[1] == filename:
                return parts[0]
    parsed = urlsplit(url)
    parts = [part for part in parsed.path.split("/") if part]
    if len(parts) >= 2 and parts[-1] == filename:
        return parts[-2]
    return None


def verify_asset_file(
    assets_dir: Path,
    filename: str,
    expected_sha256: str,
    expected_size: int,
) -> None:
    validate_safe_token("filename", filename)
    if not isinstance(expected_sha256, str) or not SHA256_RE.fullmatch(expected_sha256):
        raise ValueError(f"{filename}: invalid sha256 digest {expected_sha256!r}")
    if not isinstance(expected_size, int) or isinstance(expected_size, bool) or expected_size <= 0:
        raise ValueError(f"{filename}: invalid positive integer size {expected_size!r}")

    asset_path = assets_dir / filename
    if not asset_path.is_file() or asset_path.is_symlink():
        raise ValueError(f"missing release asset file: {asset_path}")

    actual_size = asset_path.stat().st_size
    if actual_size != expected_size:
        raise ValueError(
            f"{filename}: size mismatch (manifest={expected_size}, actual={actual_size})"
        )

    actual_sha = sha256_file(asset_path)
    if actual_sha != expected_sha256:
        raise ValueError(
            f"{filename}: sha256 mismatch (manifest={expected_sha256}, actual={actual_sha})"
        )


def empty_app_manifest() -> dict[str, Any]:
    return {
        "schema": 1,
        "source": "cdn",
        "channels": {
            "stable": None,
            "dev": None,
        },
    }


def fetch_live_manifest(url: str, timeout: float = 15.0) -> dict[str, Any] | None:
    parsed = urlsplit(url)
    if parsed.scheme != "https" or not parsed.netloc:
        raise ValueError(f"live_manifest_url must be https://, got {url!r}")
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "icexiv-mirror-release/1",
            "Cache-Control": "no-cache",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read(MAX_MANIFEST_BYTES + 1)
    except urllib.error.HTTPError as err:
        if err.code == 404:
            return None
        raise RuntimeError(f"failed to fetch live manifest {url}: HTTP {err.code}") from err
    if len(raw) > MAX_MANIFEST_BYTES:
        raise ValueError(f"live manifest {url} exceeds {MAX_MANIFEST_BYTES} bytes")
    return json.loads(raw.decode("utf-8"))


def _validate_app_shell(manifest: dict[str, Any], label: str) -> None:
    if not isinstance(manifest, dict):
        raise ValueError(f"{label} must be a JSON object")
    if manifest.get("schema") != 1:
        raise ValueError(f"{label}: expected schema == 1, got {manifest.get('schema')!r}")
    if manifest.get("source") != "cdn":
        raise ValueError(f"{label}: expected source == 'cdn', got {manifest.get('source')!r}")
    channels = manifest.get("channels")
    if not isinstance(channels, dict) or set(channels.keys()) != set(APP_CHANNELS):
        raise ValueError(f"{label}: channels must have exact keys {APP_CHANNELS}")


def _validate_and_prepare_app_channel(
    channel_name: str,
    channel_data: dict[str, Any],
    *,
    repo: str,
    tag: str,
    assets_dir: Path,
    cdn_base_url: str,
    github_org: str,
    subpath: str | None = None,
) -> dict[str, Any]:
    if not isinstance(channel_data, dict):
        raise ValueError(f"channel {channel_name!r} must be a JSON object")
    for field in ("version", "tag", "published_at"):
        val = channel_data.get(field)
        if not isinstance(val, str) or not val.strip():
            raise ValueError(f"channel {channel_name!r}: missing or empty field {field!r}")
    if channel_data["tag"] != tag:
        raise ValueError(
            f"channel {channel_name!r}: manifest tag {channel_data['tag']!r} != release tag {tag!r}"
        )
    if "commit" in channel_data and channel_data["commit"] is not None:
        commit_val = channel_data["commit"]
        if not isinstance(commit_val, str) or not re.fullmatch(r"[0-9a-fA-F]{40}", commit_val):
            raise ValueError(f"channel {channel_name!r}: invalid 40-char commit SHA")

    assets = channel_data.get("assets")
    if not isinstance(assets, dict) or not assets:
        raise ValueError(f"channel {channel_name!r}: assets map must be non-empty")

    prepared = json.loads(json.dumps(channel_data))
    for platform, entry in prepared["assets"].items():
        if not isinstance(entry, dict):
            raise ValueError(f"channel {channel_name!r} platform {platform!r}: asset must be object")
        filename = entry.get("filename")
        sha256 = entry.get("sha256")
        size = entry.get("size")
        url = entry.get("url")
        fallback_url = entry.get("fallback_url")

        verify_asset_file(assets_dir, filename, sha256, size)

        flat_cdn = expected_cdn_url(cdn_base_url, repo, tag, filename)
        target_cdn = expected_cdn_url(cdn_base_url, repo, tag, filename, subpath=subpath)
        allowed_urls = {flat_cdn, target_cdn} if subpath is not None else {flat_cdn}
        if url not in allowed_urls:
            raise ValueError(
                f"channel {channel_name!r} platform {platform!r}: url {url!r} != 1:1 CDN URL {target_cdn!r}"
            )
        entry["url"] = target_cdn

        if fallback_url is not None:
            want_gh = expected_github_url(github_org, repo, tag, filename)
            if fallback_url != want_gh:
                raise ValueError(
                    f"channel {channel_name!r} platform {platform!r}: fallback_url {fallback_url!r} != 1:1 GitHub URL {want_gh!r}"
                )

    return prepared


def verify_and_prepare_app_manifest(
    incoming: dict[str, Any],
    *,
    repo: str,
    tag: str,
    assets_dir: Path,
    cdn_base_url: str = DEFAULT_CDN_BASE_URL,
    github_org: str = DEFAULT_GITHUB_ORG,
    merge_channel: str | None = None,
    existing_manifest: dict[str, Any] | None = None,
) -> dict[str, Any]:
    _validate_app_shell(incoming, "incoming manifest")
    subpath = resolve_immutable_subpath(incoming, tag=tag, merge_channel=merge_channel)

    if merge_channel is not None:
        if merge_channel not in APP_CHANNELS:
            raise ValueError(f"merge_channel must be one of {APP_CHANNELS}, got {merge_channel!r}")
        target_entry = incoming["channels"][merge_channel]
        if target_entry is None:
            raise ValueError(f"incoming manifest has null channel {merge_channel!r}")

        prepared_entry = _validate_and_prepare_app_channel(
            merge_channel,
            target_entry,
            repo=repo,
            tag=tag,
            assets_dir=assets_dir,
            cdn_base_url=cdn_base_url,
            github_org=github_org,
            subpath=subpath,
        )

        if existing_manifest is None:
            merged = empty_app_manifest()
        else:
            _validate_app_shell(existing_manifest, "existing live manifest")
            merged = json.loads(json.dumps(existing_manifest))

        previous = merged["channels"].get(merge_channel)
        if (
            isinstance(previous, dict)
            and isinstance(previous.get("build"), int)
            and isinstance(prepared_entry.get("build"), int)
            and previous["build"] > prepared_entry["build"]
        ):
            raise ValueError(
                f"refusing to overwrite newer {merge_channel!r} build "
                f"({previous['build']} > {prepared_entry['build']})"
            )

        merged["channels"][merge_channel] = prepared_entry
        return merged

    prepared_manifest = json.loads(json.dumps(incoming))
    validated_count = 0
    for ch_name in APP_CHANNELS:
        ch_entry = incoming["channels"][ch_name]
        if ch_entry is None:
            continue
        prepared_manifest["channels"][ch_name] = _validate_and_prepare_app_channel(
            ch_name,
            ch_entry,
            repo=repo,
            tag=tag,
            assets_dir=assets_dir,
            cdn_base_url=cdn_base_url,
            github_org=github_org,
            subpath=subpath,
        )
        validated_count += 1

    if validated_count == 0:
        raise ValueError("app manifest must contain at least one non-null channel")

    return prepared_manifest


def verify_model_catalog_manifest(
    manifest: dict[str, Any],
    *,
    repo: str,
    tag: str,
    assets_dir: Path,
    cdn_base_url: str = DEFAULT_CDN_BASE_URL,
    github_org: str = DEFAULT_GITHUB_ORG,
) -> dict[str, Any]:
    if manifest.get("schema_version") != 1:
        raise ValueError(
            f"model manifest: expected schema_version == 1, got {manifest.get('schema_version')!r}"
        )
    mirrors = manifest.get("base_mirrors")
    if not isinstance(mirrors, dict):
        raise ValueError("model manifest: missing base_mirrors object")

    want_cn_base = f"{cdn_base_url.rstrip('/')}/releases/{repo}"
    want_gh_base = f"https://github.com/{github_org}/{repo}/releases/download"
    if mirrors.get("cn_cdn") != want_cn_base:
        raise ValueError(
            f"model manifest: base_mirrors.cn_cdn {mirrors.get('cn_cdn')!r} != {want_cn_base!r}"
        )
    if mirrors.get("github_release") != want_gh_base:
        raise ValueError(
            f"model manifest: base_mirrors.github_release {mirrors.get('github_release')!r} != {want_gh_base!r}"
        )

    models = manifest.get("models")
    if not isinstance(models, list) or not models:
        raise ValueError("model manifest: models must be a non-empty list")

    want_cn_prefix = f"{want_cn_base}/"
    want_gh_prefix = f"{want_gh_base}/"
    by_id: dict[str, dict[str, Any]] = {}
    current_filenames: set[str] = set()
    historical_filenames: set[str] = set()
    seen_tag_files: set[tuple[str, str]] = set()
    current_tag_count = 0

    for entry in models:
        if not isinstance(entry, dict):
            raise ValueError("model manifest: each model entry must be an object")
        mid = entry.get("id")
        if not isinstance(mid, str) or not mid:
            raise ValueError("model manifest: model entry missing id")
        if mid in by_id:
            raise ValueError(f"model manifest: duplicate model id {mid!r}")
        by_id[mid] = entry

        filename = entry.get("filename")
        sha256 = entry.get("sha256")
        size_bytes = entry.get("size_bytes")
        validate_safe_token("filename", filename)
        if not isinstance(sha256, str) or not SHA256_RE.fullmatch(sha256):
            raise ValueError(f"model {mid!r} ({filename}): invalid sha256 digest {sha256!r}")
        if not isinstance(size_bytes, int) or isinstance(size_bytes, bool) or size_bytes <= 0:
            raise ValueError(
                f"model {mid!r} ({filename}): invalid positive integer size {size_bytes!r}"
            )

        urls = entry.get("urls")
        if not isinstance(urls, dict):
            raise ValueError(f"model {mid!r}: missing urls object")

        cn_url = urls.get("cn_cdn")
        gh_url = urls.get("github_release")
        cn_tag = _parse_model_entry_tag(
            cn_url,
            want_cn_prefix,
            filename,
            f"model {mid!r}: urls.cn_cdn (1:1 CDN URL)",
        )
        gh_tag = _parse_model_entry_tag(
            gh_url,
            want_gh_prefix,
            filename,
            f"model {mid!r}: urls.github_release (1:1 GitHub URL)",
        )
        if cn_tag != gh_tag:
            raise ValueError(
                f"model {mid!r}: urls.github_release tag {gh_tag!r} != "
                f"urls.cn_cdn tag {cn_tag!r} (1:1 GitHub URL)"
            )

        entry_tag = cn_tag
        want_cdn = expected_cdn_url(cdn_base_url, repo, entry_tag, filename)
        want_gh = expected_github_url(github_org, repo, entry_tag, filename)
        if cn_url != want_cdn:
            raise ValueError(
                f"model {mid!r}: urls.cn_cdn {cn_url!r} != 1:1 CDN URL {want_cdn!r}"
            )
        if gh_url != want_gh:
            raise ValueError(
                f"model {mid!r}: urls.github_release {gh_url!r} != 1:1 GitHub URL {want_gh!r}"
            )

        tag_file = (entry_tag, filename)
        if tag_file in seen_tag_files:
            raise ValueError(f"model manifest: duplicate (tag, filename) pair {tag_file!r}")
        seen_tag_files.add(tag_file)

        if entry_tag == tag:
            current_tag_count += 1
            verify_asset_file(assets_dir, filename, sha256, size_bytes)
            current_filenames.add(filename)
        else:
            historical_filenames.add(filename)

    if current_tag_count < 1:
        raise ValueError(
            f"model manifest: no model entry matches release tag {tag!r} (1:1 CDN URL)"
        )

    for hist_filename in sorted(historical_filenames - current_filenames):
        stray_path = assets_dir / hist_filename
        if stray_path.exists() or stray_path.is_symlink():
            raise ValueError(
                f"model manifest: unexpected historical model asset present in assets_dir: {stray_path}"
            )

    default_id = manifest.get("default_model_id")
    if default_id not in by_id or by_id[default_id].get("deprecated"):
        raise ValueError(f"model manifest: invalid default_model_id {default_id!r}")

    return json.loads(json.dumps(manifest))


def verify_and_prepare_manifest(
    incoming: dict[str, Any],
    *,
    repo: str,
    tag: str,
    assets_dir: Path,
    cdn_base_url: str = DEFAULT_CDN_BASE_URL,
    github_org: str = DEFAULT_GITHUB_ORG,
    merge_channel: str | None = None,
    existing_manifest: dict[str, Any] | None = None,
) -> dict[str, Any]:
    validate_safe_token("repo", repo)
    validate_safe_token("tag", tag)
    if not assets_dir.is_dir():
        raise ValueError(f"assets_dir does not exist: {assets_dir}")

    if "channels" in incoming:
        return verify_and_prepare_app_manifest(
            incoming,
            repo=repo,
            tag=tag,
            assets_dir=assets_dir,
            cdn_base_url=cdn_base_url,
            github_org=github_org,
            merge_channel=merge_channel,
            existing_manifest=existing_manifest,
        )
    if "models" in incoming:
        if merge_channel:
            raise ValueError("merge_channel is only supported for app channel manifests")
        return verify_model_catalog_manifest(
            incoming,
            repo=repo,
            tag=tag,
            assets_dir=assets_dir,
            cdn_base_url=cdn_base_url,
            github_org=github_org,
        )
    raise ValueError("unrecognized manifest shape: expected 'channels' (app) or 'models' (catalog)")


def collect_manifest_cdn_assets_classified(
    manifest: dict[str, Any],
    *,
    tag: str | None = None,
    merge_channel: str | None = None,
) -> list[tuple[str, str, int, str, bool]]:
    """Collect (label, url, expected_size, expected_sha256, is_historical) tuples to verify on CDN."""
    targets: list[tuple[str, str, int, str, bool]] = []
    if "channels" in manifest:
        _validate_app_shell(manifest, "verified manifest")
        if merge_channel is not None:
            if merge_channel not in APP_CHANNELS:
                raise ValueError(f"invalid merge_channel: {merge_channel!r}")
            channel_names = [merge_channel]
        else:
            channel_names = [
                ch
                for ch in APP_CHANNELS
                if isinstance(manifest["channels"].get(ch), dict)
                and (tag is None or manifest["channels"][ch].get("tag") == tag)
            ]

        for ch_name in channel_names:
            ch_entry = manifest["channels"].get(ch_name)
            if not isinstance(ch_entry, dict):
                raise ValueError(f"verified manifest has null channel {ch_name!r}")
            assets = ch_entry.get("assets")
            if not isinstance(assets, dict) or not assets:
                raise ValueError(f"channel {ch_name!r} has empty assets map")
            for platform, entry in sorted(assets.items()):
                if not isinstance(entry, dict):
                    raise ValueError(f"channel {ch_name!r} platform {platform!r}: asset must be object")
                filename = entry.get("filename")
                url = entry.get("url")
                size = entry.get("size")
                sha256 = entry.get("sha256")
                validate_safe_token("filename", filename)
                if not isinstance(url, str) or not url.strip():
                    raise ValueError(f"{ch_name}/{platform}: missing url")
                if not isinstance(size, int) or isinstance(size, bool) or size <= 0:
                    raise ValueError(f"{ch_name}/{platform}: invalid size {size!r}")
                if not isinstance(sha256, str) or not SHA256_RE.fullmatch(sha256.lower()):
                    raise ValueError(f"{ch_name}/{platform}: invalid sha256 {sha256!r}")
                targets.append((f"{ch_name}/{platform} ({filename})", url, size, sha256.lower(), False))
    elif "models" in manifest:
        models = manifest.get("models")
        if not isinstance(models, list) or not models:
            raise ValueError("verified model manifest has empty models list")
        mirrors = manifest.get("base_mirrors")
        cn_base = mirrors.get("cn_cdn") if isinstance(mirrors, dict) else None
        for entry in models:
            if not isinstance(entry, dict):
                raise ValueError("model entry must be object")
            mid = entry.get("id")
            filename = entry.get("filename")
            size = entry.get("size_bytes")
            sha256 = entry.get("sha256")
            urls = entry.get("urls")
            url = urls.get("cn_cdn") if isinstance(urls, dict) else None
            if not isinstance(mid, str) or not mid:
                raise ValueError("model entry missing id")
            validate_safe_token("filename", filename)
            if not isinstance(url, str) or not url.strip():
                raise ValueError(f"model {mid!r}: missing urls.cn_cdn")
            if not isinstance(size, int) or isinstance(size, bool) or size <= 0:
                raise ValueError(f"model {mid!r}: invalid size_bytes {size!r}")
            if not isinstance(sha256, str) or not SHA256_RE.fullmatch(sha256.lower()):
                raise ValueError(f"model {mid!r}: invalid sha256 {sha256!r}")
            is_historical = False
            if tag is not None:
                entry_tag = _extract_model_url_tag(url, filename, cn_base=cn_base)
                is_historical = entry_tag is not None and entry_tag != tag
            targets.append((f"model/{mid} ({filename})", url, size, sha256.lower(), is_historical))
    else:
        raise ValueError("unrecognized manifest shape: expected 'channels' or 'models'")

    if not targets:
        raise ValueError("no CDN assets found in manifest to verify")
    return targets


def collect_manifest_cdn_assets(
    manifest: dict[str, Any],
    *,
    tag: str | None = None,
    merge_channel: str | None = None,
) -> list[tuple[str, str, int, str]]:
    """Collect (label, url, expected_size, expected_sha256) tuples to verify on CDN."""
    return [
        (label, url, size, sha256)
        for label, url, size, sha256, _ in collect_manifest_cdn_assets_classified(
            manifest,
            tag=tag,
            merge_channel=merge_channel,
        )
    ]


def verify_remote_asset(
    url: str,
    expected_size: int,
    expected_sha256: str,
    *,
    timeout: float = 60.0,
    attempts: int = 4,
    backoff_base: float = 3.0,
    urlopen_fn: Callable[..., Any] | None = None,
    sleep_fn: Callable[[float], None] | None = None,
) -> tuple[int, str]:
    """Stream-download a remote HTTPS CDN asset and verify HTTP 200, byte size, and SHA-256."""
    open_url = urlopen_fn or urllib.request.urlopen
    sleep = sleep_fn or time.sleep
    parsed = urlsplit(url)
    if parsed.scheme != "https" or not parsed.netloc or parsed.username or parsed.password:
        raise ValueError(f"CDN URL must be a clean https:// URL, got {url!r}")
    if attempts <= 0:
        raise ValueError(f"attempts must be positive, got {attempts!r}")

    expected_sha = expected_sha256.lower()
    last_error: Exception | None = None

    for attempt in range(1, attempts + 1):
        req = urllib.request.Request(
            url,
            headers={"User-Agent": "icexiv-mirror-release/1"},
        )
        try:
            with open_url(req, timeout=timeout) as resp:
                status = getattr(resp, "status", None)
                if status is None and hasattr(resp, "getcode"):
                    status = resp.getcode()
                if status is not None and status != 200:
                    raise RuntimeError(f"unexpected HTTP status {status}")

                headers = getattr(resp, "headers", None)
                if headers is not None:
                    content_length = headers.get("Content-Length")
                    if content_length is not None:
                        try:
                            declared = int(str(content_length).strip())
                        except ValueError:
                            declared = -1
                        if declared != expected_size:
                            raise ValueError(
                                f"Content-Length mismatch (expected={expected_size}, header={content_length!r})"
                            )

                hasher = hashlib.sha256()
                total = 0
                while True:
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > expected_size:
                        raise ValueError(
                            f"size mismatch (expected={expected_size}, downloaded>{expected_size})"
                        )
                    hasher.update(chunk)

                if total != expected_size:
                    raise ValueError(f"size mismatch (expected={expected_size}, actual={total})")

                actual_sha = hasher.hexdigest()
                if actual_sha != expected_sha:
                    raise ValueError(
                        f"sha256 mismatch (expected={expected_sha}, actual={actual_sha})"
                    )
                return total, actual_sha
        except Exception as exc:  # noqa: BLE001
            last_error = exc
            if attempt < attempts:
                delay = backoff_base * (2 ** (attempt - 1))
                print(
                    f"retrying CDN verification ({attempt}/{attempts}) for {url}: {exc} (waiting {delay:.1f}s)",
                    file=sys.stderr,
                )
                sleep(delay)

    raise RuntimeError(
        f"CDN verification failed for {url} after {attempts} attempt(s): {last_error}"
    ) from last_error


def verify_remote_asset_head(
    url: str,
    expected_size: int,
    *,
    timeout: float = 60.0,
    attempts: int = 4,
    backoff_base: float = 3.0,
    urlopen_fn: Callable[..., Any] | None = None,
    sleep_fn: Callable[[float], None] | None = None,
) -> int:
    """Issue an HTTPS HEAD request for a CDN asset and verify HTTP 200 and exact Content-Length."""
    open_url = urlopen_fn or urllib.request.urlopen
    sleep = sleep_fn or time.sleep
    parsed = urlsplit(url)
    if parsed.scheme != "https" or not parsed.netloc or parsed.username or parsed.password:
        raise ValueError(f"CDN URL must be a clean https:// URL, got {url!r}")
    if attempts <= 0:
        raise ValueError(f"attempts must be positive, got {attempts!r}")

    last_error: Exception | None = None

    for attempt in range(1, attempts + 1):
        req = urllib.request.Request(
            url,
            headers={"User-Agent": "icexiv-mirror-release/1"},
            method="HEAD",
        )
        try:
            with open_url(req, timeout=timeout) as resp:
                status = getattr(resp, "status", None)
                if status is None and hasattr(resp, "getcode"):
                    status = resp.getcode()
                if status is not None and status != 200:
                    raise RuntimeError(f"unexpected HTTP status {status}")

                headers = getattr(resp, "headers", None)
                content_length = headers.get("Content-Length") if headers is not None else None
                if content_length is None:
                    raise ValueError("missing Content-Length header in HEAD response")
                try:
                    declared = int(str(content_length).strip())
                except ValueError:
                    declared = -1
                if declared != expected_size:
                    raise ValueError(
                        f"Content-Length mismatch (expected={expected_size}, header={content_length!r})"
                    )
                return declared
        except Exception as exc:  # noqa: BLE001
            last_error = exc
            if attempt < attempts:
                delay = backoff_base * (2 ** (attempt - 1))
                print(
                    f"retrying CDN HEAD verification ({attempt}/{attempts}) for {url}: {exc} (waiting {delay:.1f}s)",
                    file=sys.stderr,
                )
                sleep(delay)

    raise RuntimeError(
        f"CDN HEAD verification failed for {url} after {attempts} attempt(s): {last_error}"
    ) from last_error


def verify_cdn_manifest(
    manifest: dict[str, Any],
    *,
    tag: str | None = None,
    merge_channel: str | None = None,
    historical_verify: str = "full",
    timeout: float = 60.0,
    attempts: int = 4,
    backoff_base: float = 3.0,
    urlopen_fn: Callable[..., Any] | None = None,
    sleep_fn: Callable[[float], None] | None = None,
) -> list[tuple[str, str, int, str]]:
    """Verify every published CDN URL in a verified manifest returns HTTP 200 with exact size and SHA-256."""
    if historical_verify not in HISTORICAL_VERIFY_MODES:
        raise ValueError(
            f"historical_verify must be one of {HISTORICAL_VERIFY_MODES}, got {historical_verify!r}"
        )
    targets = collect_manifest_cdn_assets_classified(
        manifest,
        tag=tag,
        merge_channel=merge_channel,
    )
    verified: list[tuple[str, str, int, str]] = []
    for label, url, expected_size, expected_sha, is_historical in targets:
        if is_historical and historical_verify == "head":
            actual_size = verify_remote_asset_head(
                url,
                expected_size,
                timeout=timeout,
                attempts=attempts,
                backoff_base=backoff_base,
                urlopen_fn=urlopen_fn,
                sleep_fn=sleep_fn,
            )
            print(f"CDN OK [historical/head]: {label} -> {url} ({actual_size} bytes)")
            verified.append((label, url, actual_size, expected_sha))
        else:
            actual_size, actual_sha = verify_remote_asset(
                url,
                expected_size,
                expected_sha,
                timeout=timeout,
                attempts=attempts,
                backoff_base=backoff_base,
                urlopen_fn=urlopen_fn,
                sleep_fn=sleep_fn,
            )
            role_tag = "historical/full" if is_historical else "current"
            print(
                f"CDN OK [{role_tag}]: {label} -> {url} ({actual_size} bytes, sha256={actual_sha[:12]}...)"
            )
            verified.append((label, url, actual_size, actual_sha))
    return verified


def select_stale_tos_keys(
    keys: Iterable[str],
    *,
    repo: str,
    tag: str,
    current_subpath: str,
    require_current_present: bool = True,
) -> list[str]:
    """Select only stale TOS object keys under releases/<repo>/<tag>/ outside <current_subpath>/."""
    validate_safe_token("repo", repo)
    validate_safe_token("tag", tag)
    if not isinstance(current_subpath, str) or not current_subpath.strip():
        raise ValueError("current_subpath must be a non-empty immutable subpath")
    validate_safe_token("subpath", current_subpath)
    if not IMMUTABLE_SUBPATH_RE.fullmatch(current_subpath):
        raise ValueError(
            f"current_subpath must match 7-char lowercase hex or build-<N>, got {current_subpath!r}"
        )

    tag_prefix = f"releases/{repo}/{tag}/"
    keep_prefix = f"releases/{repo}/{tag}/{current_subpath}/"
    keep_marker = keep_prefix.rstrip("/")

    # Hard defensive invariants against accidental broad prefix deletion.
    if (
        not tag_prefix.startswith("releases/")
        or tag_prefix.count("/") != 3
        or not keep_prefix.startswith(tag_prefix)
        or keep_prefix == tag_prefix
    ):
        raise ValueError(f"unsafe TOS cleanup prefixes: tag={tag_prefix!r}, keep={keep_prefix!r}")

    has_current = False
    stale: set[str] = set()
    for key in keys:
        if not isinstance(key, str) or not key:
            continue
        # Strictly ignore any key outside releases/<repo>/<tag>/.
        if not key.startswith(tag_prefix) or len(key) <= len(tag_prefix):
            continue
        if key.startswith(keep_prefix) or key == keep_marker:
            if key.startswith(keep_prefix) and len(key) > len(keep_prefix):
                has_current = True
            continue
        stale.add(key)

    if require_current_present and not has_current:
        raise ValueError(
            f"refusing TOS cleanup: no objects found under active prefix {keep_prefix!r}"
        )

    return sorted(stale)


def list_tos_keys(bucket: str, endpoint: str, prefix: str) -> list[str]:
    validate_safe_token("bucket", bucket)
    parsed = urlsplit(endpoint)
    if parsed.scheme != "https" or not parsed.netloc:
        raise ValueError(f"tos endpoint must be https://, got {endpoint!r}")
    if not prefix or not prefix.startswith("releases/") or not prefix.endswith("/"):
        raise ValueError(f"refusing to list unsafe TOS prefix: {prefix!r}")

    cmd = [
        "aws",
        "s3api",
        "list-objects-v2",
        "--bucket",
        bucket,
        "--prefix",
        prefix,
        "--endpoint-url",
        endpoint,
        "--output",
        "json",
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise RuntimeError(
            f"aws s3api list-objects-v2 failed (rc={proc.returncode}): {proc.stderr.strip()}"
        )
    stdout = proc.stdout.strip()
    if not stdout:
        return []
    payload = json.loads(stdout)
    contents = payload.get("Contents") or []
    return [
        item["Key"]
        for item in contents
        if isinstance(item, dict) and isinstance(item.get("Key"), str)
    ]


def delete_tos_key(bucket: str, endpoint: str, key: str) -> None:
    validate_safe_token("bucket", bucket)
    parsed = urlsplit(endpoint)
    if parsed.scheme != "https" or not parsed.netloc:
        raise ValueError(f"tos endpoint must be https://, got {endpoint!r}")
    if not key or not key.startswith("releases/") or key.endswith("/"):
        raise ValueError(f"refusing to delete unsafe TOS key: {key!r}")

    cmd = [
        "aws",
        "s3api",
        "delete-object",
        "--bucket",
        bucket,
        "--key",
        key,
        "--endpoint-url",
        endpoint,
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise RuntimeError(
            f"aws s3api delete-object failed for {key!r} (rc={proc.returncode}): {proc.stderr.strip()}"
        )


def cleanup_stale_tos_objects(
    *,
    bucket: str,
    endpoint: str,
    repo: str,
    tag: str,
    current_subpath: str,
    list_keys_fn: Callable[[str, str, str], list[str]] | None = None,
    delete_key_fn: Callable[[str, str, str], None] | None = None,
) -> dict[str, Any]:
    """List and delete stale TOS objects under releases/<repo>/<tag>/ excluding <current_subpath>/."""
    list_fn = list_keys_fn or list_tos_keys
    delete_fn = delete_key_fn or delete_tos_key
    validate_safe_token("bucket", bucket)
    validate_safe_token("repo", repo)
    validate_safe_token("tag", tag)
    if not isinstance(current_subpath, str) or not IMMUTABLE_SUBPATH_RE.fullmatch(current_subpath):
        raise ValueError(f"invalid immutable current_subpath: {current_subpath!r}")

    tag_prefix = f"releases/{repo}/{tag}/"
    keep_prefix = f"releases/{repo}/{tag}/{current_subpath}/"

    all_keys = list_fn(bucket, endpoint, tag_prefix)
    stale_keys = select_stale_tos_keys(
        all_keys,
        repo=repo,
        tag=tag,
        current_subpath=current_subpath,
        require_current_present=True,
    )

    deleted: list[str] = []
    failed: list[tuple[str, str]] = []
    for key in stale_keys:
        if not key.startswith(tag_prefix) or key.startswith(keep_prefix):
            raise RuntimeError(f"internal guard blocked unexpected key deletion: {key!r}")
        try:
            delete_fn(bucket, endpoint, key)
            deleted.append(key)
        except Exception as exc:  # noqa: BLE001
            failed.append((key, str(exc)))

    return {
        "tag_prefix": tag_prefix,
        "keep_prefix": keep_prefix,
        "deleted": deleted,
        "failed": failed,
    }


def write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    encoded = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    if len(encoded.encode("utf-8")) > MAX_MANIFEST_BYTES:
        raise ValueError(f"output manifest exceeds {MAX_MANIFEST_BYTES} bytes")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(encoded, encoding="utf-8")
    tmp.replace(path)


def write_github_outputs(path: Path, values: dict[str, str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        for key, value in values.items():
            if "\n" in key or "\n" in value or "\r" in key or "\r" in value:
                raise ValueError(f"multiline GitHub output value is not allowed for {key!r}")
            handle.write(f"{key}={value}\n")


def main_prepare(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        description="Verify release manifest integrity, resolve immutable subpath, and optionally merge app channels."
    )
    parser.add_argument("--repo", required=True, help="Repository name under icexiv")
    parser.add_argument("--tag", required=True, help="GitHub Release tag")
    parser.add_argument(
        "--assets-dir",
        type=Path,
        required=True,
        help="Directory containing downloaded GitHub Release assets",
    )
    parser.add_argument("--manifest", type=Path, required=True, help="Incoming manifest JSON")
    parser.add_argument("--output", type=Path, required=True, help="Verified output manifest JSON")
    parser.add_argument("--cdn-base-url", default=DEFAULT_CDN_BASE_URL)
    parser.add_argument("--github-org", default=DEFAULT_GITHUB_ORG)
    parser.add_argument("--merge-channel", choices=APP_CHANNELS, default=None)
    parser.add_argument(
        "--existing-manifest",
        type=Path,
        default=None,
        help="Local existing manifest JSON to merge into (overrides --live-manifest-url)",
    )
    parser.add_argument(
        "--live-manifest-url",
        default=None,
        help="Remote https:// live manifest URL to fetch when merging channels (404 -> empty shell)",
    )
    parser.add_argument(
        "--github-output",
        type=Path,
        default=None,
        help="Optional GITHUB_OUTPUT path to append tos_subpath and tos_prefix",
    )
    args = parser.parse_args(argv)

    raw_incoming = args.manifest.read_bytes()
    if len(raw_incoming) > MAX_MANIFEST_BYTES:
        raise ValueError(f"incoming manifest exceeds {MAX_MANIFEST_BYTES} bytes")
    incoming = json.loads(raw_incoming.decode("utf-8"))

    existing: dict[str, Any] | None = None
    if args.merge_channel:
        if args.existing_manifest is not None:
            if args.existing_manifest.is_file():
                existing = json.loads(args.existing_manifest.read_text(encoding="utf-8"))
        elif args.live_manifest_url:
            existing = fetch_live_manifest(args.live_manifest_url)

    verified = verify_and_prepare_manifest(
        incoming,
        repo=args.repo,
        tag=args.tag,
        assets_dir=args.assets_dir,
        cdn_base_url=args.cdn_base_url,
        github_org=args.github_org,
        merge_channel=args.merge_channel,
        existing_manifest=existing,
    )
    subpath = resolve_immutable_subpath(
        incoming,
        tag=args.tag,
        merge_channel=args.merge_channel,
    )
    tos_prefix = (
        f"releases/{args.repo}/{args.tag}/{subpath}/"
        if subpath
        else f"releases/{args.repo}/{args.tag}/"
    )

    write_json_atomic(args.output, verified)
    if args.github_output is not None:
        write_github_outputs(
            args.github_output,
            {
                "tos_subpath": subpath or "",
                "tos_prefix": tos_prefix,
            },
        )
    print(
        f"OK: verified {args.repo}@{args.tag} -> {args.output}"
        + (f" (merged channel={args.merge_channel})" if args.merge_channel else "")
        + (f" (subpath={subpath})" if subpath else "")
    )
    return 0


def main_verify_cdn(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="mirror_release.py verify-cdn",
        description="Verify mirrored CDN asset URLs return HTTP 200 with exact size and SHA-256.",
    )
    parser.add_argument("--manifest", type=Path, required=True, help="Verified manifest JSON")
    parser.add_argument("--tag", default=None, help="Release tag to select matching channel")
    parser.add_argument("--merge-channel", choices=APP_CHANNELS, default=None)
    parser.add_argument(
        "--historical-verify",
        choices=HISTORICAL_VERIFY_MODES,
        default="full",
        help="Verification mode for historical model catalog entries (full=GET+SHA-256, head=HEAD+Content-Length)",
    )
    parser.add_argument("--timeout", type=float, default=60.0)
    parser.add_argument("--attempts", type=int, default=4)
    parser.add_argument("--backoff-base", type=float, default=3.0)
    args = parser.parse_args(argv)

    raw = args.manifest.read_bytes()
    if len(raw) > MAX_MANIFEST_BYTES:
        raise ValueError(f"manifest exceeds {MAX_MANIFEST_BYTES} bytes")
    manifest = json.loads(raw.decode("utf-8"))
    verify_cdn_manifest(
        manifest,
        tag=args.tag,
        merge_channel=args.merge_channel,
        historical_verify=args.historical_verify,
        timeout=args.timeout,
        attempts=args.attempts,
        backoff_base=args.backoff_base,
    )
    return 0


def main_cleanup_tos(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="mirror_release.py cleanup-tos",
        description="Clean up stale TOS objects under a rolling tag prefix outside the active subpath.",
    )
    parser.add_argument("--bucket", required=True)
    parser.add_argument("--endpoint", required=True)
    parser.add_argument("--repo", required=True)
    parser.add_argument("--tag", required=True)
    parser.add_argument("--subpath", required=True)
    parser.add_argument(
        "--warn-only",
        action="store_true",
        help="Emit GitHub Actions ::warning:: and exit 0 on cleanup errors",
    )
    args = parser.parse_args(argv)

    try:
        result = cleanup_stale_tos_objects(
            bucket=args.bucket,
            endpoint=args.endpoint,
            repo=args.repo,
            tag=args.tag,
            current_subpath=args.subpath,
        )
    except Exception as exc:  # noqa: BLE001
        if args.warn_only:
            print(f"::warning::Stale TOS cleanup skipped for {args.repo}@{args.tag}: {exc}")
            return 0
        raise

    for key in result["deleted"]:
        print(f"Deleted stale TOS object: {key}")
    if result["failed"]:
        for key, err in result["failed"]:
            print(f"::warning::Failed to delete stale TOS object {key}: {err}")
        if not args.warn_only:
            raise RuntimeError(
                f"failed to delete {len(result['failed'])} stale TOS object(s) under {result['tag_prefix']}"
            )
    print(
        f"Cleanup summary for {result['tag_prefix']} (kept {result['keep_prefix']}): "
        f"deleted={len(result['deleted'])}, failed={len(result['failed'])}"
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    args_list = list(sys.argv[1:] if argv is None else argv)
    if args_list and args_list[0] == "verify-cdn":
        return main_verify_cdn(args_list[1:])
    if args_list and args_list[0] == "cleanup-tos":
        return main_cleanup_tos(args_list[1:])
    return main_prepare(args_list)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        raise SystemExit(1)
