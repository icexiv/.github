#!/usr/bin/env python3
"""Verify 1:1 symmetric release manifests against downloaded GitHub Release assets and merge channels."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

DEFAULT_CDN_BASE_URL = "https://cdn.icexiv.top"
DEFAULT_GITHUB_ORG = "icexiv"
MAX_MANIFEST_BYTES = 256 * 1024
SAFE_TOKEN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]{0,127}$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
APP_CHANNELS = ("stable", "dev")


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def validate_safe_token(label: str, value: str) -> None:
    if not isinstance(value, str) or not SAFE_TOKEN_RE.fullmatch(value) or ".." in value:
        raise ValueError(f"invalid {label}: {value!r}")


def expected_cdn_url(cdn_base_url: str, repo: str, tag: str, filename: str) -> str:
    base = cdn_base_url.rstrip("/")
    parsed = urlsplit(base)
    if parsed.scheme != "https" or not parsed.netloc or parsed.query or parsed.fragment:
        raise ValueError(f"cdn_base_url must be a clean https:// origin, got {cdn_base_url!r}")
    return f"{base}/releases/{repo}/{tag}/{filename}"


def expected_github_url(org: str, repo: str, tag: str, filename: str) -> str:
    return f"https://github.com/{org}/{repo}/releases/download/{tag}/{filename}"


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


def _validate_app_channel_against_assets(
    channel_name: str,
    channel_data: dict[str, Any],
    *,
    repo: str,
    tag: str,
    assets_dir: Path,
    cdn_base_url: str,
    github_org: str,
) -> None:
    if not isinstance(channel_data, dict):
        raise ValueError(f"channel {channel_name!r} must be a JSON object")
    for field in ("version", "tag", "commit", "published_at"):
        val = channel_data.get(field)
        if not isinstance(val, str) or not val.strip():
            raise ValueError(f"channel {channel_name!r}: missing or empty field {field!r}")
    if channel_data["tag"] != tag:
        raise ValueError(
            f"channel {channel_name!r}: manifest tag {channel_data['tag']!r} != release tag {tag!r}"
        )
    if not re.fullmatch(r"[0-9a-fA-F]{40}", channel_data["commit"]):
        raise ValueError(f"channel {channel_name!r}: invalid 40-char commit SHA")

    assets = channel_data.get("assets")
    if not isinstance(assets, dict) or not assets:
        raise ValueError(f"channel {channel_name!r}: assets map must be non-empty")

    for platform, entry in assets.items():
        if not isinstance(entry, dict):
            raise ValueError(f"channel {channel_name!r} platform {platform!r}: asset must be object")
        filename = entry.get("filename")
        sha256 = entry.get("sha256")
        size = entry.get("size")
        url = entry.get("url")
        fallback_url = entry.get("fallback_url")

        verify_asset_file(assets_dir, filename, sha256, size)

        want_cdn = expected_cdn_url(cdn_base_url, repo, tag, filename)
        if url != want_cdn:
            raise ValueError(
                f"channel {channel_name!r} platform {platform!r}: url {url!r} != 1:1 CDN URL {want_cdn!r}"
            )
        if fallback_url is not None:
            want_gh = expected_github_url(github_org, repo, tag, filename)
            if fallback_url != want_gh:
                raise ValueError(
                    f"channel {channel_name!r} platform {platform!r}: fallback_url {fallback_url!r} != 1:1 GitHub URL {want_gh!r}"
                )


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

    if merge_channel is not None:
        if merge_channel not in APP_CHANNELS:
            raise ValueError(f"merge_channel must be one of {APP_CHANNELS}, got {merge_channel!r}")
        target_entry = incoming["channels"][merge_channel]
        if target_entry is None:
            raise ValueError(f"incoming manifest has null channel {merge_channel!r}")

        _validate_app_channel_against_assets(
            merge_channel,
            target_entry,
            repo=repo,
            tag=tag,
            assets_dir=assets_dir,
            cdn_base_url=cdn_base_url,
            github_org=github_org,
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
            and isinstance(target_entry.get("build"), int)
            and previous["build"] > target_entry["build"]
        ):
            raise ValueError(
                f"refusing to overwrite newer {merge_channel!r} build "
                f"({previous['build']} > {target_entry['build']})"
            )

        merged["channels"][merge_channel] = json.loads(json.dumps(target_entry))
        return merged

    validated_count = 0
    for ch_name in APP_CHANNELS:
        ch_entry = incoming["channels"][ch_name]
        if ch_entry is None:
            continue
        _validate_app_channel_against_assets(
            ch_name,
            ch_entry,
            repo=repo,
            tag=tag,
            assets_dir=assets_dir,
            cdn_base_url=cdn_base_url,
            github_org=github_org,
        )
        validated_count += 1

    if validated_count == 0:
        raise ValueError("app manifest must contain at least one non-null channel")

    return json.loads(json.dumps(incoming))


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

    by_id: dict[str, dict[str, Any]] = {}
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
        verify_asset_file(assets_dir, filename, sha256, size_bytes)

        urls = entry.get("urls")
        if not isinstance(urls, dict):
            raise ValueError(f"model {mid!r}: missing urls object")

        want_cdn = expected_cdn_url(cdn_base_url, repo, tag, filename)
        want_gh = expected_github_url(github_org, repo, tag, filename)
        if urls.get("cn_cdn") != want_cdn:
            raise ValueError(
                f"model {mid!r}: urls.cn_cdn {urls.get('cn_cdn')!r} != 1:1 CDN URL {want_cdn!r}"
            )
        if urls.get("github_release") != want_gh:
            raise ValueError(
                f"model {mid!r}: urls.github_release {urls.get('github_release')!r} != 1:1 GitHub URL {want_gh!r}"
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


def write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    encoded = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    if len(encoded.encode("utf-8")) > MAX_MANIFEST_BYTES:
        raise ValueError(f"output manifest exceeds {MAX_MANIFEST_BYTES} bytes")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(encoded, encoding="utf-8")
    tmp.replace(path)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Verify 1:1 release manifest integrity and optionally merge app channels."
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
    write_json_atomic(args.output, verified)
    print(
        f"OK: verified {args.repo}@{args.tag} -> {args.output}"
        + (f" (merged channel={args.merge_channel})" if args.merge_channel else "")
    )
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        raise SystemExit(1)
