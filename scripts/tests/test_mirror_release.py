import hashlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import mirror_release  # noqa: E402


def _make_asset(directory: Path, filename: str, payload: bytes) -> tuple[str, int]:
    path = directory / filename
    path.write_bytes(payload)
    return hashlib.sha256(payload).hexdigest(), len(payload)


def _make_app_channel(
    repo: str,
    tag: str,
    version: str,
    build: int | None,
    filename: str,
    sha256: str,
    size: int,
    *,
    commit: str | None = "a" * 40,
    cdn_url: str | None = None,
    fallback_url: str | None = None,
) -> dict:
    entry = {
        "version": version,
        "tag": tag,
        "published_at": "2026-12-25T12:00:00Z",
        "release_notes": f"Release {version}",
        "min_updater_version": "0.1.0",
        "assets": {
            "linux-x86_64": {
                "filename": filename,
                "url": cdn_url or f"https://cdn.icexiv.top/releases/{repo}/{tag}/{filename}",
                "fallback_url": fallback_url
                or f"https://github.com/icexiv/{repo}/releases/download/{tag}/{filename}",
                "sha256": sha256,
                "size": size,
                "experimental": False,
            }
        },
    }
    if commit is not None:
        entry["commit"] = commit
    if build is not None:
        entry["build"] = build
    return entry


class _FakeHttpResponse:
    def __init__(self, body: bytes, *, status: int = 200, content_length: str | None = None) -> None:
        self._buf = io.BytesIO(body)
        self.status = status
        self.headers = {}
        if content_length is not None:
            self.headers["Content-Length"] = content_length

    def read(self, size: int = -1) -> bytes:
        return self._buf.read(size)

    def __enter__(self) -> "_FakeHttpResponse":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        return None


class MirrorReleaseTests(unittest.TestCase):
    def test_app_dual_channel_merge_preserves_other_channel_and_rewrites_dev_subpath(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            assets_dir = tmp / "assets"
            assets_dir.mkdir()

            # 1. Start from empty shell (simulating 404 live manifest) and publish stable.
            stable_file = "icexiv-craft-helper-v0.1.0-linux-x86_64.tar.gz"
            stable_sha, stable_size = _make_asset(assets_dir, stable_file, b"stable-payload")
            incoming_stable = {
                "schema": 1,
                "source": "cdn",
                "channels": {
                    "stable": _make_app_channel(
                        "icexiv-craft-helper",
                        "v0.1.0",
                        "0.1.0",
                        10,
                        stable_file,
                        stable_sha,
                        stable_size,
                    ),
                    "dev": None,
                },
            }
            after_stable = mirror_release.verify_and_prepare_manifest(
                incoming_stable,
                repo="icexiv-craft-helper",
                tag="v0.1.0",
                assets_dir=assets_dir,
                merge_channel="stable",
                existing_manifest=None,
            )
            self.assertEqual(after_stable["channels"]["stable"]["version"], "0.1.0")
            self.assertEqual(
                after_stable["channels"]["stable"]["assets"]["linux-x86_64"]["url"],
                f"https://cdn.icexiv.top/releases/icexiv-craft-helper/v0.1.0/{stable_file}",
            )
            self.assertIsNone(after_stable["channels"]["dev"])

            # 2. Publish dev channel; stable must be preserved untouched and dev URL gets <sha7> subpath.
            dev_assets = tmp / "dev-assets"
            dev_assets.mkdir()
            dev_file = "icexiv-craft-helper-dev-build-linux-x86_64.tar.gz"
            dev_sha, dev_size = _make_asset(dev_assets, dev_file, b"dev-payload-v2")
            dev_commit = "8BB477E06deb5e2d00dd95b6f33a064832e6d89d"
            incoming_dev = {
                "schema": 1,
                "source": "cdn",
                "channels": {
                    "stable": None,
                    "dev": _make_app_channel(
                        "icexiv-craft-helper",
                        "dev-build",
                        "dev-build",
                        11,
                        dev_file,
                        dev_sha,
                        dev_size,
                        commit=dev_commit,
                    ),
                },
            }
            merged = mirror_release.verify_and_prepare_manifest(
                incoming_dev,
                repo="icexiv-craft-helper",
                tag="dev-build",
                assets_dir=dev_assets,
                merge_channel="dev",
                existing_manifest=after_stable,
            )
            self.assertEqual(merged["channels"]["stable"], after_stable["channels"]["stable"])
            self.assertEqual(merged["channels"]["dev"]["version"], "dev-build")
            self.assertEqual(
                merged["channels"]["dev"]["assets"]["linux-x86_64"]["url"],
                f"https://cdn.icexiv.top/releases/icexiv-craft-helper/dev-build/8bb477e/{dev_file}",
            )
            self.assertEqual(
                merged["channels"]["dev"]["assets"]["linux-x86_64"]["fallback_url"],
                f"https://github.com/icexiv/icexiv-craft-helper/releases/download/dev-build/{dev_file}",
            )

            # 3. Updating stable again preserves dev untouched (including its <sha7> URL).
            stable2_assets = tmp / "stable2-assets"
            stable2_assets.mkdir()
            stable2_file = "icexiv-craft-helper-v1.0.0-linux-x86_64.tar.gz"
            s2_sha, s2_size = _make_asset(stable2_assets, stable2_file, b"stable-1.0.0")
            incoming_stable2 = {
                "schema": 1,
                "source": "cdn",
                "channels": {
                    "stable": _make_app_channel(
                        "icexiv-craft-helper",
                        "v1.0.0",
                        "1.0.0",
                        20,
                        stable2_file,
                        s2_sha,
                        s2_size,
                    ),
                    "dev": None,
                },
            }
            merged2 = mirror_release.verify_and_prepare_manifest(
                incoming_stable2,
                repo="icexiv-craft-helper",
                tag="v1.0.0",
                assets_dir=stable2_assets,
                merge_channel="stable",
                existing_manifest=merged,
            )
            self.assertEqual(merged2["channels"]["stable"]["version"], "1.0.0")
            self.assertEqual(
                merged2["channels"]["stable"]["assets"]["linux-x86_64"]["url"],
                f"https://cdn.icexiv.top/releases/icexiv-craft-helper/v1.0.0/{stable2_file}",
            )
            self.assertEqual(merged2["channels"]["dev"], merged["channels"]["dev"])

    def test_dev_build_subpath_resolution_and_fallbacks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            assets_dir = Path(tmp_str)
            fname = "icexiv-craft-helper-dev-build-windows-x86_64.zip"
            sha, size = _make_asset(assets_dir, fname, b"zip-payload")

            # 1. Fallback to build-<build> when commit is absent.
            no_commit = {
                "schema": 1,
                "source": "cdn",
                "channels": {
                    "stable": None,
                    "dev": _make_app_channel(
                        "icexiv-craft",
                        "dev-build",
                        "dev-build",
                        42,
                        fname,
                        sha,
                        size,
                        commit=None,
                    ),
                },
            }
            self.assertEqual(
                mirror_release.resolve_immutable_subpath(
                    no_commit, tag="dev-build", merge_channel="dev"
                ),
                "build-42",
            )
            verified_build = mirror_release.verify_and_prepare_manifest(
                no_commit,
                repo="icexiv-craft",
                tag="dev-build",
                assets_dir=assets_dir,
                merge_channel="dev",
            )
            self.assertEqual(
                verified_build["channels"]["dev"]["assets"]["linux-x86_64"]["url"],
                f"https://cdn.icexiv.top/releases/icexiv-craft/dev-build/build-42/{fname}",
            )
            self.assertEqual(
                verified_build["channels"]["dev"]["assets"]["linux-x86_64"]["fallback_url"],
                f"https://github.com/icexiv/icexiv-craft/releases/download/dev-build/{fname}",
            )

            # 2. Fallback to flat path (no subpath) when neither commit nor build exists.
            neither = {
                "schema": 1,
                "source": "cdn",
                "channels": {
                    "stable": None,
                    "dev": _make_app_channel(
                        "icexiv-craft",
                        "dev-build",
                        "dev-build",
                        None,
                        fname,
                        sha,
                        size,
                        commit=None,
                    ),
                },
            }
            self.assertIsNone(
                mirror_release.resolve_immutable_subpath(
                    neither, tag="dev-build", merge_channel="dev"
                )
            )
            verified_flat = mirror_release.verify_and_prepare_manifest(
                neither,
                repo="icexiv-craft",
                tag="dev-build",
                assets_dir=assets_dir,
                merge_channel="dev",
            )
            self.assertEqual(
                verified_flat["channels"]["dev"]["assets"]["linux-x86_64"]["url"],
                f"https://cdn.icexiv.top/releases/icexiv-craft/dev-build/{fname}",
            )

            # 3. Stable tag never receives an immutable subpath even with commit + build.
            stable_manifest = {
                "schema": 1,
                "source": "cdn",
                "channels": {
                    "stable": _make_app_channel(
                        "icexiv-craft",
                        "v1.0.0",
                        "1.0.0",
                        50,
                        fname,
                        sha,
                        size,
                        commit="1234567" + "0" * 33,
                    ),
                    "dev": None,
                },
            }
            self.assertIsNone(
                mirror_release.resolve_immutable_subpath(
                    stable_manifest, tag="v1.0.0", merge_channel="stable"
                )
            )

    def test_select_stale_tos_keys_only_targets_old_objects_within_tag(self) -> None:
        all_keys = [
            # Legacy flat files in dev-build/ -> must be deleted
            "releases/icexiv-craft/dev-build/icexiv-craft-helper-dev-build-linux-x86_64.tar.gz",
            "releases/icexiv-craft/dev-build/icexiv-craft-helper-dev-build-windows-x86_64.zip",
            "releases/icexiv-craft/dev-build/icexiv-craft-helper.json",
            # Earlier sha7 directory -> must be deleted
            "releases/icexiv-craft/dev-build/68f3fc9/icexiv-craft-helper-dev-build-linux-x86_64.tar.gz",
            "releases/icexiv-craft/dev-build/68f3fc9/icexiv-craft-helper-dev-build-windows-x86_64.zip",
            # Earlier build-* directory -> must be deleted
            "releases/icexiv-craft/dev-build/build-28/icexiv-craft-helper-dev-build-linux-x86_64.tar.gz",
            # Current active sha7 directory -> MUST BE KEPT
            "releases/icexiv-craft/dev-build/8bb477e/icexiv-craft-helper-dev-build-linux-x86_64.tar.gz",
            "releases/icexiv-craft/dev-build/8bb477e/icexiv-craft-helper-dev-build-windows-x86_64.zip",
            "releases/icexiv-craft/dev-build/8bb477e/icexiv-craft-helper.json",
            # Sibling prefix starting with active sha7 without slash -> stale, delete
            "releases/icexiv-craft/dev-build/8bb477e-old/foo.tar.gz",
            # Other tags & repos -> MUST NEVER BE DELETED
            "releases/icexiv-craft/v0.1.0/icexiv-craft-helper-v0.1.0-linux-x86_64.tar.gz",
            "releases/icexiv-craft/v1.0.0/icexiv-craft-helper-v1.0.0-linux-x86_64.tar.gz",
            "releases/icexiv-craft/dev-build-2/icexiv-craft-helper-dev-build-linux-x86_64.tar.gz",
            "releases/icexiv-craft/model-v1/craft-rl-v1.bin",
            "releases/eorzea/dev-build/eorzea-dev-linux-x86_64.tar.gz",
            "releases/icexiv-craft/dev-build/",
        ]
        stale = mirror_release.select_stale_tos_keys(
            all_keys,
            repo="icexiv-craft",
            tag="dev-build",
            current_subpath="8bb477e",
        )
        self.assertEqual(
            stale,
            [
                "releases/icexiv-craft/dev-build/68f3fc9/icexiv-craft-helper-dev-build-linux-x86_64.tar.gz",
                "releases/icexiv-craft/dev-build/68f3fc9/icexiv-craft-helper-dev-build-windows-x86_64.zip",
                "releases/icexiv-craft/dev-build/8bb477e-old/foo.tar.gz",
                "releases/icexiv-craft/dev-build/build-28/icexiv-craft-helper-dev-build-linux-x86_64.tar.gz",
                "releases/icexiv-craft/dev-build/icexiv-craft-helper-dev-build-linux-x86_64.tar.gz",
                "releases/icexiv-craft/dev-build/icexiv-craft-helper-dev-build-windows-x86_64.zip",
                "releases/icexiv-craft/dev-build/icexiv-craft-helper.json",
            ],
        )

    def test_select_stale_tos_keys_defensive_guards(self) -> None:
        # Rejects invalid or empty subpath.
        for bad_subpath in ("", " ", "..", "a/b", "*", "dev-build", "8bb477", "8bb477eg", "build-0"):
            with self.assertRaises(ValueError):
                mirror_release.select_stale_tos_keys(
                    ["releases/icexiv-craft/dev-build/old.tar.gz"],
                    repo="icexiv-craft",
                    tag="dev-build",
                    current_subpath=bad_subpath,
                )

        # Refuses cleanup when active subpath has zero uploaded objects present.
        with self.assertRaisesRegex(ValueError, "no objects found under active prefix"):
            mirror_release.select_stale_tos_keys(
                [
                    "releases/icexiv-craft/dev-build/old.tar.gz",
                    "releases/icexiv-craft/dev-build/68f3fc9/old.tar.gz",
                ],
                repo="icexiv-craft",
                tag="dev-build",
                current_subpath="8bb477e",
            )

    def test_cleanup_stale_tos_objects_and_warn_only_cli(self) -> None:
        deleted: list[str] = []

        def fake_list(bucket: str, endpoint: str, prefix: str) -> list[str]:
            self.assertEqual(bucket, "icexiv")
            self.assertEqual(prefix, "releases/icexiv-craft/dev-build/")
            return [
                "releases/icexiv-craft/dev-build/8bb477e/a.tar.gz",
                "releases/icexiv-craft/dev-build/old.tar.gz",
                "releases/icexiv-craft/dev-build/68f3fc9/a.tar.gz",
                "releases/icexiv-craft/v1.0.0/keep.tar.gz",
            ]

        def fake_delete(bucket: str, endpoint: str, key: str) -> None:
            deleted.append(key)

        summary = mirror_release.cleanup_stale_tos_objects(
            bucket="icexiv",
            endpoint="https://tos-s3-cn-beijing.volces.com",
            repo="icexiv-craft",
            tag="dev-build",
            current_subpath="8bb477e",
            list_keys_fn=fake_list,
            delete_key_fn=fake_delete,
        )
        self.assertEqual(
            deleted,
            [
                "releases/icexiv-craft/dev-build/68f3fc9/a.tar.gz",
                "releases/icexiv-craft/dev-build/old.tar.gz",
            ],
        )
        self.assertEqual(summary["deleted"], deleted)
        self.assertEqual(summary["failed"], [])

        # --warn-only never fails the release even if TOS list fails.
        with mock.patch.object(
            mirror_release,
            "list_tos_keys",
            side_effect=RuntimeError("AccessDenied"),
        ):
            with mock.patch("sys.stdout", new=io.StringIO()) as fake_out:
                rc = mirror_release.main(
                    [
                        "cleanup-tos",
                        "--bucket",
                        "icexiv",
                        "--endpoint",
                        "https://tos-s3-cn-beijing.volces.com",
                        "--repo",
                        "icexiv-craft",
                        "--tag",
                        "dev-build",
                        "--subpath",
                        "8bb477e",
                        "--warn-only",
                    ]
                )
            self.assertEqual(rc, 0)
            self.assertIn("::warning::", fake_out.getvalue())
            self.assertIn("AccessDenied", fake_out.getvalue())

            with self.assertRaisesRegex(RuntimeError, "AccessDenied"):
                mirror_release.main(
                    [
                        "cleanup-tos",
                        "--bucket",
                        "icexiv",
                        "--endpoint",
                        "https://tos-s3-cn-beijing.volces.com",
                        "--repo",
                        "icexiv-craft",
                        "--tag",
                        "dev-build",
                        "--subpath",
                        "8bb477e",
                    ]
                )

    def test_verify_cdn_manifest_checks_status_size_and_sha256_with_retry(self) -> None:
        payload = b"cdn-verified-dev-build-binary"
        sha = hashlib.sha256(payload).hexdigest()
        size = len(payload)
        manifest = {
            "schema": 1,
            "source": "cdn",
            "channels": {
                "stable": None,
                "dev": _make_app_channel(
                    "icexiv-craft",
                    "dev-build",
                    "dev-build",
                    30,
                    "icexiv-craft-helper-dev-build-linux-x86_64.tar.gz",
                    sha,
                    size,
                    commit="8bb477e" + "0" * 33,
                    cdn_url="https://cdn.icexiv.top/releases/icexiv-craft/dev-build/8bb477e/icexiv-craft-helper-dev-build-linux-x86_64.tar.gz",
                ),
            },
        }

        calls = {"n": 0}
        sleeps: list[float] = []

        def flaky_urlopen(req, timeout=60.0):
            calls["n"] += 1
            if calls["n"] == 1:
                raise OSError("transient edge miss")
            return _FakeHttpResponse(payload, status=200, content_length=str(size))

        verified = mirror_release.verify_cdn_manifest(
            manifest,
            tag="dev-build",
            merge_channel="dev",
            attempts=3,
            backoff_base=1.0,
            urlopen_fn=flaky_urlopen,
            sleep_fn=sleeps.append,
        )
        self.assertEqual(calls["n"], 2)
        self.assertEqual(sleeps, [1.0])
        self.assertEqual(len(verified), 1)
        self.assertEqual(verified[0][2], size)
        self.assertEqual(verified[0][3], sha)

        # Corrupt bytes served by CDN must fail verification.
        with self.assertRaisesRegex(RuntimeError, "sha256 mismatch"):
            mirror_release.verify_cdn_manifest(
                manifest,
                tag="dev-build",
                merge_channel="dev",
                attempts=1,
                urlopen_fn=lambda req, timeout=60.0: _FakeHttpResponse(
                    b"X" * size, status=200, content_length=str(size)
                ),
                sleep_fn=lambda _: None,
            )

        # Wrong Content-Length must fail verification.
        with self.assertRaisesRegex(RuntimeError, "Content-Length mismatch"):
            mirror_release.verify_cdn_manifest(
                manifest,
                tag="dev-build",
                merge_channel="dev",
                attempts=1,
                urlopen_fn=lambda req, timeout=60.0: _FakeHttpResponse(
                    payload, status=200, content_length=str(size + 5)
                ),
                sleep_fn=lambda _: None,
            )

    def test_rejects_sha256_and_size_mismatch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            assets_dir = Path(tmp_str)
            fname = "icexiv-craft-helper-v0.1.0-linux-x86_64.tar.gz"
            real_sha, real_size = _make_asset(assets_dir, fname, b"authentic-archive")

            bad_sha = {
                "schema": 1,
                "source": "cdn",
                "channels": {
                    "stable": _make_app_channel(
                        "icexiv-craft-helper",
                        "v0.1.0",
                        "0.1.0",
                        1,
                        fname,
                        "0" * 64,
                        real_size,
                    ),
                    "dev": None,
                },
            }
            with self.assertRaisesRegex(ValueError, "sha256 mismatch"):
                mirror_release.verify_and_prepare_manifest(
                    bad_sha,
                    repo="icexiv-craft-helper",
                    tag="v0.1.0",
                    assets_dir=assets_dir,
                    merge_channel="stable",
                )

            bad_size = {
                "schema": 1,
                "source": "cdn",
                "channels": {
                    "stable": _make_app_channel(
                        "icexiv-craft-helper",
                        "v0.1.0",
                        "0.1.0",
                        1,
                        fname,
                        real_sha,
                        real_size + 1,
                    ),
                    "dev": None,
                },
            }
            with self.assertRaisesRegex(ValueError, "size mismatch"):
                mirror_release.verify_and_prepare_manifest(
                    bad_size,
                    repo="icexiv-craft-helper",
                    tag="v0.1.0",
                    assets_dir=assets_dir,
                    merge_channel="stable",
                )

    def test_rejects_non_symmetric_cdn_or_fallback_urls(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            assets_dir = Path(tmp_str)
            fname = "icexiv-craft-helper-v0.1.0-linux-x86_64.tar.gz"
            sha, size = _make_asset(assets_dir, fname, b"binary")

            # Legacy CAS URL must be rejected.
            cas_manifest = {
                "schema": 1,
                "source": "cdn",
                "channels": {
                    "stable": _make_app_channel(
                        "icexiv-craft-helper",
                        "v0.1.0",
                        "0.1.0",
                        1,
                        fname,
                        sha,
                        size,
                        cdn_url=f"https://cdn.icexiv.top/craft-helper/objects/sha256/{sha[:2]}/{sha[2:]}",
                    ),
                    "dev": None,
                },
            }
            with self.assertRaisesRegex(ValueError, "1:1 CDN URL"):
                mirror_release.verify_and_prepare_manifest(
                    cas_manifest,
                    repo="icexiv-craft-helper",
                    tag="v0.1.0",
                    assets_dir=assets_dir,
                    merge_channel="stable",
                )

            # Wrong GitHub fallback URL must be rejected.
            bad_fallback = {
                "schema": 1,
                "source": "cdn",
                "channels": {
                    "stable": _make_app_channel(
                        "icexiv-craft-helper",
                        "v0.1.0",
                        "0.1.0",
                        1,
                        fname,
                        sha,
                        size,
                        fallback_url=f"https://github.com/icexiv/icexiv-craft-helper/releases/download/v0.9.9/{fname}",
                    ),
                    "dev": None,
                },
            }
            with self.assertRaisesRegex(ValueError, "1:1 GitHub URL"):
                mirror_release.verify_and_prepare_manifest(
                    bad_fallback,
                    repo="icexiv-craft-helper",
                    tag="v0.1.0",
                    assets_dir=assets_dir,
                    merge_channel="stable",
                )

    def test_rejects_older_build_downgrade(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            assets_dir = Path(tmp_str)
            fname = "icexiv-craft-helper-v0.1.0-linux-x86_64.tar.gz"
            sha, size = _make_asset(assets_dir, fname, b"bin")
            existing = {
                "schema": 1,
                "source": "cdn",
                "channels": {
                    "stable": _make_app_channel(
                        "icexiv-craft-helper", "v0.1.0", "0.1.0", 12, fname, sha, size
                    ),
                    "dev": None,
                },
            }
            older = {
                "schema": 1,
                "source": "cdn",
                "channels": {
                    "stable": _make_app_channel(
                        "icexiv-craft-helper", "v0.1.0", "0.1.0", 11, fname, sha, size
                    ),
                    "dev": None,
                },
            }
            with self.assertRaisesRegex(ValueError, "refusing to overwrite newer"):
                mirror_release.verify_and_prepare_manifest(
                    older,
                    repo="icexiv-craft-helper",
                    tag="v0.1.0",
                    assets_dir=assets_dir,
                    merge_channel="stable",
                    existing_manifest=existing,
                )

    def test_rl_model_catalog_1to1_verification(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            assets_dir = tmp / "release-assets"
            assets_dir.mkdir()
            weight_bytes = b"EXPV-synthetic-craft-rl-v1-weight-bytes"
            sha, size = _make_asset(assets_dir, "craft-rl-v1.bin", weight_bytes)
            tag = "models-v1.0.0"

            catalog = {
                "schema_version": 1,
                "generated_at": "2026-12-25T14:30:00Z",
                "base_mirrors": {
                    "cn_cdn": "https://cdn.icexiv.top/releases/icexiv-craft-rl",
                    "github_release": "https://github.com/icexiv/icexiv-craft-rl/releases/download",
                },
                "default_model_id": "craft-rl-v1",
                "models": [
                    {
                        "id": "craft-rl-v1",
                        "version": "1.0.0",
                        "filename": "craft-rl-v1.bin",
                        "sha256": sha,
                        "size_bytes": size,
                        "urls": {
                            "cn_cdn": f"https://cdn.icexiv.top/releases/icexiv-craft-rl/{tag}/craft-rl-v1.bin",
                            "github_release": f"https://github.com/icexiv/icexiv-craft-rl/releases/download/{tag}/craft-rl-v1.bin",
                        },
                        "deprecated": False,
                    }
                ],
            }

            verified = mirror_release.verify_and_prepare_manifest(
                catalog,
                repo="icexiv-craft-rl",
                tag=tag,
                assets_dir=assets_dir,
            )
            self.assertEqual(verified["default_model_id"], "craft-rl-v1")

            # Non-1:1 CAS path in model catalog must fail.
            bad_catalog = json.loads(json.dumps(catalog))
            bad_catalog["models"][0]["urls"]["cn_cdn"] = (
                f"https://cdn.icexiv.top/craft-rl/objects/sha256/{sha[:2]}/{sha[2:]}"
            )
            with self.assertRaisesRegex(ValueError, "1:1 CDN URL"):
                mirror_release.verify_and_prepare_manifest(
                    bad_catalog,
                    repo="icexiv-craft-rl",
                    tag=tag,
                    assets_dir=assets_dir,
                )

            # Tampered hash in model catalog must fail.
            bad_hash = json.loads(json.dumps(catalog))
            bad_hash["models"][0]["sha256"] = "f" * 64
            with self.assertRaisesRegex(ValueError, "sha256 mismatch"):
                mirror_release.verify_and_prepare_manifest(
                    bad_hash,
                    repo="icexiv-craft-rl",
                    tag=tag,
                    assets_dir=assets_dir,
                )

    def test_rl_model_catalog_multi_tag_coexistence_verifies_only_current_tag_locally(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            assets_dir = tmp / "release-assets"
            assets_dir.mkdir()

            hist_bytes = b"ICXV-historical-model-v1-bytes"
            hist_sha = hashlib.sha256(hist_bytes).hexdigest()
            hist_size = len(hist_bytes)

            cur_bytes = b"ICXV-current-model-v1-1228-bytes-payload"
            cur_sha, cur_size = _make_asset(assets_dir, "craft-rl-v1-1228.icxv", cur_bytes)

            catalog = {
                "schema_version": 1,
                "generated_at": "2026-12-28T03:00:00Z",
                "base_mirrors": {
                    "cn_cdn": "https://cdn.icexiv.top/releases/icexiv-craft",
                    "github_release": "https://github.com/icexiv/icexiv-craft/releases/download",
                },
                "default_model_id": "craft-rl-v1-1228",
                "models": [
                    {
                        "id": "craft-rl-v1",
                        "version": "v1",
                        "filename": "craft-rl-v1.icxv",
                        "sha256": hist_sha,
                        "size_bytes": hist_size,
                        "urls": {
                            "cn_cdn": "https://cdn.icexiv.top/releases/icexiv-craft/model-v1/craft-rl-v1.icxv",
                            "github_release": "https://github.com/icexiv/icexiv-craft/releases/download/model-v1/craft-rl-v1.icxv",
                        },
                        "deprecated": False,
                    },
                    {
                        "id": "craft-rl-v1-1228",
                        "version": "v1-1228",
                        "filename": "craft-rl-v1-1228.icxv",
                        "sha256": cur_sha,
                        "size_bytes": cur_size,
                        "urls": {
                            "cn_cdn": "https://cdn.icexiv.top/releases/icexiv-craft/model-v1-1228/craft-rl-v1-1228.icxv",
                            "github_release": "https://github.com/icexiv/icexiv-craft/releases/download/model-v1-1228/craft-rl-v1-1228.icxv",
                        },
                        "deprecated": False,
                    },
                ],
            }

            verified = mirror_release.verify_and_prepare_manifest(
                catalog,
                repo="icexiv-craft",
                tag="model-v1-1228",
                assets_dir=assets_dir,
            )
            self.assertEqual(verified["default_model_id"], "craft-rl-v1-1228")
            self.assertEqual(len(verified["models"]), 2)
            self.assertEqual(
                verified["models"][0]["urls"]["cn_cdn"],
                "https://cdn.icexiv.top/releases/icexiv-craft/model-v1/craft-rl-v1.icxv",
            )
            self.assertEqual(
                verified["models"][0]["urls"]["github_release"],
                "https://github.com/icexiv/icexiv-craft/releases/download/model-v1/craft-rl-v1.icxv",
            )
            self.assertEqual(
                verified["models"][1]["urls"]["cn_cdn"],
                "https://cdn.icexiv.top/releases/icexiv-craft/model-v1-1228/craft-rl-v1-1228.icxv",
            )
            self.assertEqual(
                verified["models"][1]["urls"]["github_release"],
                "https://github.com/icexiv/icexiv-craft/releases/download/model-v1-1228/craft-rl-v1-1228.icxv",
            )

    def test_rl_model_catalog_multi_tag_rejects_missing_current_tag_entry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            assets_dir = Path(tmp_str) / "release-assets"
            assets_dir.mkdir()
            hist_sha = hashlib.sha256(b"v1-only").hexdigest()

            catalog = {
                "schema_version": 1,
                "generated_at": "2026-12-28T03:00:00Z",
                "base_mirrors": {
                    "cn_cdn": "https://cdn.icexiv.top/releases/icexiv-craft",
                    "github_release": "https://github.com/icexiv/icexiv-craft/releases/download",
                },
                "default_model_id": "craft-rl-v1",
                "models": [
                    {
                        "id": "craft-rl-v1",
                        "version": "v1",
                        "filename": "craft-rl-v1.icxv",
                        "sha256": hist_sha,
                        "size_bytes": 7,
                        "urls": {
                            "cn_cdn": "https://cdn.icexiv.top/releases/icexiv-craft/model-v1/craft-rl-v1.icxv",
                            "github_release": "https://github.com/icexiv/icexiv-craft/releases/download/model-v1/craft-rl-v1.icxv",
                        },
                        "deprecated": False,
                    }
                ],
            }

            with self.assertRaisesRegex(ValueError, "1:1 CDN URL"):
                mirror_release.verify_and_prepare_manifest(
                    catalog,
                    repo="icexiv-craft",
                    tag="model-v1-1228",
                    assets_dir=assets_dir,
                )

    def test_rl_model_catalog_multi_tag_rejects_asymmetric_historical_urls_and_bad_sha(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            assets_dir = Path(tmp_str) / "release-assets"
            assets_dir.mkdir()
            cur_sha, cur_size = _make_asset(assets_dir, "craft-rl-v1-1228.icxv", b"current-payload")
            hist_sha = hashlib.sha256(b"historical-payload").hexdigest()

            base_catalog = {
                "schema_version": 1,
                "generated_at": "2026-12-28T03:00:00Z",
                "base_mirrors": {
                    "cn_cdn": "https://cdn.icexiv.top/releases/icexiv-craft",
                    "github_release": "https://github.com/icexiv/icexiv-craft/releases/download",
                },
                "default_model_id": "craft-rl-v1-1228",
                "models": [
                    {
                        "id": "craft-rl-v1",
                        "version": "v1",
                        "filename": "craft-rl-v1.icxv",
                        "sha256": hist_sha,
                        "size_bytes": 18,
                        "urls": {
                            "cn_cdn": "https://cdn.icexiv.top/releases/icexiv-craft/model-v1/craft-rl-v1.icxv",
                            "github_release": "https://github.com/icexiv/icexiv-craft/releases/download/model-v1/craft-rl-v1.icxv",
                        },
                        "deprecated": False,
                    },
                    {
                        "id": "craft-rl-v1-1228",
                        "version": "v1-1228",
                        "filename": "craft-rl-v1-1228.icxv",
                        "sha256": cur_sha,
                        "size_bytes": cur_size,
                        "urls": {
                            "cn_cdn": "https://cdn.icexiv.top/releases/icexiv-craft/model-v1-1228/craft-rl-v1-1228.icxv",
                            "github_release": "https://github.com/icexiv/icexiv-craft/releases/download/model-v1-1228/craft-rl-v1-1228.icxv",
                        },
                        "deprecated": False,
                    },
                ],
            }

            # 1. Asymmetric tags between cn_cdn (model-v1) and github_release (model-v2).
            asym = json.loads(json.dumps(base_catalog))
            asym["models"][0]["urls"]["github_release"] = (
                "https://github.com/icexiv/icexiv-craft/releases/download/model-v2/craft-rl-v1.icxv"
            )
            with self.assertRaisesRegex(ValueError, "1:1 GitHub URL"):
                mirror_release.verify_and_prepare_manifest(
                    asym,
                    repo="icexiv-craft",
                    tag="model-v1-1228",
                    assets_dir=assets_dir,
                )

            # 2. Legacy CAS path in historical entry.
            cas_hist = json.loads(json.dumps(base_catalog))
            cas_hist["models"][0]["urls"]["cn_cdn"] = (
                f"https://cdn.icexiv.top/craft-rl/objects/sha256/{hist_sha[:2]}/{hist_sha[2:]}"
            )
            with self.assertRaisesRegex(ValueError, "1:1 CDN URL"):
                mirror_release.verify_and_prepare_manifest(
                    cas_hist,
                    repo="icexiv-craft",
                    tag="model-v1-1228",
                    assets_dir=assets_dir,
                )

            # 3. Path traversal in historical entry tag.
            traversal = json.loads(json.dumps(base_catalog))
            traversal["models"][0]["urls"]["cn_cdn"] = (
                "https://cdn.icexiv.top/releases/icexiv-craft/../model-v1/craft-rl-v1.icxv"
            )
            with self.assertRaisesRegex(ValueError, "1:1 CDN URL"):
                mirror_release.verify_and_prepare_manifest(
                    traversal,
                    repo="icexiv-craft",
                    tag="model-v1-1228",
                    assets_dir=assets_dir,
                )

            # 4. Invalid sha256 digest in historical entry.
            bad_sha = json.loads(json.dumps(base_catalog))
            bad_sha["models"][0]["sha256"] = "not-a-valid-sha256"
            with self.assertRaisesRegex(ValueError, "invalid sha256"):
                mirror_release.verify_and_prepare_manifest(
                    bad_sha,
                    repo="icexiv-craft",
                    tag="model-v1-1228",
                    assets_dir=assets_dir,
                )

            # 5. Duplicate (tag, filename) pair across distinct model ids.
            dup_pair = json.loads(json.dumps(base_catalog))
            dup_entry = json.loads(json.dumps(base_catalog["models"][0]))
            dup_entry["id"] = "craft-rl-v1-alias"
            dup_pair["models"].append(dup_entry)
            with self.assertRaisesRegex(ValueError, "duplicate \\(tag, filename\\)"):
                mirror_release.verify_and_prepare_manifest(
                    dup_pair,
                    repo="icexiv-craft",
                    tag="model-v1-1228",
                    assets_dir=assets_dir,
                )

    def test_rl_model_catalog_multi_tag_rejects_stray_historical_asset_in_assets_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            assets_dir = Path(tmp_str) / "release-assets"
            assets_dir.mkdir()
            hist_sha, hist_size = _make_asset(assets_dir, "craft-rl-v1.icxv", b"stray-old-model")
            cur_sha, cur_size = _make_asset(assets_dir, "craft-rl-v1-1228.icxv", b"new-model-bytes")

            catalog = {
                "schema_version": 1,
                "generated_at": "2026-12-28T03:00:00Z",
                "base_mirrors": {
                    "cn_cdn": "https://cdn.icexiv.top/releases/icexiv-craft",
                    "github_release": "https://github.com/icexiv/icexiv-craft/releases/download",
                },
                "default_model_id": "craft-rl-v1-1228",
                "models": [
                    {
                        "id": "craft-rl-v1",
                        "version": "v1",
                        "filename": "craft-rl-v1.icxv",
                        "sha256": hist_sha,
                        "size_bytes": hist_size,
                        "urls": {
                            "cn_cdn": "https://cdn.icexiv.top/releases/icexiv-craft/model-v1/craft-rl-v1.icxv",
                            "github_release": "https://github.com/icexiv/icexiv-craft/releases/download/model-v1/craft-rl-v1.icxv",
                        },
                        "deprecated": False,
                    },
                    {
                        "id": "craft-rl-v1-1228",
                        "version": "v1-1228",
                        "filename": "craft-rl-v1-1228.icxv",
                        "sha256": cur_sha,
                        "size_bytes": cur_size,
                        "urls": {
                            "cn_cdn": "https://cdn.icexiv.top/releases/icexiv-craft/model-v1-1228/craft-rl-v1-1228.icxv",
                            "github_release": "https://github.com/icexiv/icexiv-craft/releases/download/model-v1-1228/craft-rl-v1-1228.icxv",
                        },
                        "deprecated": False,
                    },
                ],
            }

            with self.assertRaisesRegex(ValueError, "unexpected historical model asset"):
                mirror_release.verify_and_prepare_manifest(
                    catalog,
                    repo="icexiv-craft",
                    tag="model-v1-1228",
                    assets_dir=assets_dir,
                )

    def test_verify_cdn_manifest_multi_tag_full_and_head_modes(self) -> None:
        hist_payload = b"ICXV-historical-model-v1-cdn"
        hist_sha = hashlib.sha256(hist_payload).hexdigest()
        hist_size = len(hist_payload)
        hist_url = "https://cdn.icexiv.top/releases/icexiv-craft/model-v1/craft-rl-v1.icxv"

        cur_payload = b"ICXV-current-model-v1-1228-cdn-payload"
        cur_sha = hashlib.sha256(cur_payload).hexdigest()
        cur_size = len(cur_payload)
        cur_url = "https://cdn.icexiv.top/releases/icexiv-craft/model-v1-1228/craft-rl-v1-1228.icxv"

        manifest = {
            "schema_version": 1,
            "base_mirrors": {
                "cn_cdn": "https://cdn.icexiv.top/releases/icexiv-craft",
                "github_release": "https://github.com/icexiv/icexiv-craft/releases/download",
            },
            "default_model_id": "craft-rl-v1-1228",
            "models": [
                {
                    "id": "craft-rl-v1",
                    "version": "v1",
                    "filename": "craft-rl-v1.icxv",
                    "sha256": hist_sha,
                    "size_bytes": hist_size,
                    "urls": {
                        "cn_cdn": hist_url,
                        "github_release": "https://github.com/icexiv/icexiv-craft/releases/download/model-v1/craft-rl-v1.icxv",
                    },
                    "deprecated": False,
                },
                {
                    "id": "craft-rl-v1-1228",
                    "version": "v1-1228",
                    "filename": "craft-rl-v1-1228.icxv",
                    "sha256": cur_sha,
                    "size_bytes": cur_size,
                    "urls": {
                        "cn_cdn": cur_url,
                        "github_release": "https://github.com/icexiv/icexiv-craft/releases/download/model-v1-1228/craft-rl-v1-1228.icxv",
                    },
                    "deprecated": False,
                },
            ],
        }

        # 1. Default full mode: both historical and current use GET + SHA-256.
        seen_full: list[tuple[str, str]] = []

        def fake_full_ok(req, timeout=60.0):
            seen_full.append((req.get_method(), req.full_url))
            if req.full_url == hist_url:
                return _FakeHttpResponse(hist_payload, status=200, content_length=str(hist_size))
            if req.full_url == cur_url:
                return _FakeHttpResponse(cur_payload, status=200, content_length=str(cur_size))
            raise AssertionError(f"unexpected URL {req.full_url}")

        with mock.patch("sys.stdout", new=io.StringIO()) as fake_out:
            verified_full = mirror_release.verify_cdn_manifest(
                manifest,
                tag="model-v1-1228",
                historical_verify="full",
                attempts=1,
                urlopen_fn=fake_full_ok,
                sleep_fn=lambda _: None,
            )
        self.assertEqual(seen_full, [("GET", hist_url), ("GET", cur_url)])
        self.assertEqual(len(verified_full), 2)
        self.assertIn("[historical/full]", fake_out.getvalue())
        self.assertIn("[current]", fake_out.getvalue())

        # Corrupt bytes on historical model must fail in full mode.
        def fake_full_corrupt_hist(req, timeout=60.0):
            if req.full_url == hist_url:
                return _FakeHttpResponse(b"Z" * hist_size, status=200, content_length=str(hist_size))
            return _FakeHttpResponse(cur_payload, status=200, content_length=str(cur_size))

        with self.assertRaisesRegex(RuntimeError, "sha256 mismatch"):
            mirror_release.verify_cdn_manifest(
                manifest,
                tag="model-v1-1228",
                historical_verify="full",
                attempts=1,
                urlopen_fn=fake_full_corrupt_hist,
                sleep_fn=lambda _: None,
            )

        # 2. Head mode: historical uses HEAD + Content-Length, current still uses GET + SHA-256.
        seen_head: list[tuple[str, str]] = []

        def fake_head_ok(req, timeout=60.0):
            seen_head.append((req.get_method(), req.full_url))
            if req.full_url == hist_url:
                return _FakeHttpResponse(b"", status=200, content_length=str(hist_size))
            if req.full_url == cur_url:
                return _FakeHttpResponse(cur_payload, status=200, content_length=str(cur_size))
            raise AssertionError(f"unexpected URL {req.full_url}")

        with mock.patch("sys.stdout", new=io.StringIO()) as fake_out_head:
            verified_head = mirror_release.verify_cdn_manifest(
                manifest,
                tag="model-v1-1228",
                historical_verify="head",
                attempts=1,
                urlopen_fn=fake_head_ok,
                sleep_fn=lambda _: None,
            )
        self.assertEqual(seen_head, [("HEAD", hist_url), ("GET", cur_url)])
        self.assertEqual(len(verified_head), 2)
        self.assertIn("[historical/head]", fake_out_head.getvalue())
        self.assertIn("[current]", fake_out_head.getvalue())

        # Historical 404 must fail in head mode.
        def fake_head_404(req, timeout=60.0):
            if req.full_url == hist_url:
                return _FakeHttpResponse(b"", status=404, content_length=str(hist_size))
            return _FakeHttpResponse(cur_payload, status=200, content_length=str(cur_size))

        with self.assertRaisesRegex(RuntimeError, "unexpected HTTP status 404"):
            mirror_release.verify_cdn_manifest(
                manifest,
                tag="model-v1-1228",
                historical_verify="head",
                attempts=1,
                urlopen_fn=fake_head_404,
                sleep_fn=lambda _: None,
            )

        # Historical Content-Length mismatch must fail in head mode.
        def fake_head_wrong_len(req, timeout=60.0):
            if req.full_url == hist_url:
                return _FakeHttpResponse(b"", status=200, content_length=str(hist_size + 10))
            return _FakeHttpResponse(cur_payload, status=200, content_length=str(cur_size))

        with self.assertRaisesRegex(RuntimeError, "Content-Length mismatch"):
            mirror_release.verify_cdn_manifest(
                manifest,
                tag="model-v1-1228",
                historical_verify="head",
                attempts=1,
                urlopen_fn=fake_head_wrong_len,
                sleep_fn=lambda _: None,
            )

        # CLI verify-cdn --historical-verify head wires through to verify_cdn_manifest.
        with tempfile.TemporaryDirectory() as tmp_str:
            manifest_path = Path(tmp_str) / "icexiv-craft-rl.json"
            manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
            seen_cli: list[tuple[str, str]] = []

            def fake_cli_urlopen(req, timeout=60.0):
                seen_cli.append((req.get_method(), req.full_url))
                if req.full_url == hist_url:
                    return _FakeHttpResponse(b"", status=200, content_length=str(hist_size))
                return _FakeHttpResponse(cur_payload, status=200, content_length=str(cur_size))

            with mock.patch("urllib.request.urlopen", side_effect=fake_cli_urlopen):
                with mock.patch("sys.stdout", new=io.StringIO()) as fake_cli_out:
                    rc = mirror_release.main(
                        [
                            "verify-cdn",
                            "--manifest",
                            str(manifest_path),
                            "--tag",
                            "model-v1-1228",
                            "--historical-verify",
                            "head",
                            "--attempts",
                            "1",
                        ]
                    )
            self.assertEqual(rc, 0)
            self.assertEqual(seen_cli, [("HEAD", hist_url), ("GET", cur_url)])
            self.assertIn("[historical/head]", fake_cli_out.getvalue())
            self.assertIn("[current]", fake_cli_out.getvalue())

    def test_cli_end_to_end_writes_atomic_output_and_github_output(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            assets_dir = tmp / "assets"
            assets_dir.mkdir()

            # Stable release -> empty tos_subpath
            fname = "icexiv-craft-helper-v0.1.0-linux-x86_64.tar.gz"
            sha, size = _make_asset(assets_dir, fname, b"cli-test-bytes")
            incoming = tmp / "manifest.json"
            incoming.write_text(
                json.dumps(
                    {
                        "schema": 1,
                        "source": "cdn",
                        "channels": {
                            "stable": _make_app_channel(
                                "icexiv-craft-helper", "v0.1.0", "0.1.0", 5, fname, sha, size
                            ),
                            "dev": None,
                        },
                    }
                ),
                encoding="utf-8",
            )
            out = tmp / "out" / "icexiv-craft-helper.json"
            gh_out = tmp / "gh_output_stable.txt"
            rc = mirror_release.main(
                [
                    "--repo",
                    "icexiv-craft-helper",
                    "--tag",
                    "v0.1.0",
                    "--assets-dir",
                    str(assets_dir),
                    "--manifest",
                    str(incoming),
                    "--output",
                    str(out),
                    "--merge-channel",
                    "stable",
                    "--github-output",
                    str(gh_out),
                ]
            )
            self.assertEqual(rc, 0)
            saved = json.loads(out.read_text(encoding="utf-8"))
            self.assertEqual(saved["schema"], 1)
            self.assertEqual(saved["source"], "cdn")
            self.assertEqual(saved["channels"]["stable"]["version"], "0.1.0")
            self.assertIsNone(saved["channels"]["dev"])
            self.assertEqual(
                gh_out.read_text(encoding="utf-8"),
                "tos_subpath=\ntos_prefix=releases/icexiv-craft-helper/v0.1.0/\n",
            )

            # Dev release -> 7-char lowercase sha subpath + rewritten CDN URL + fixed fallback_url
            dev_fname = "icexiv-craft-helper-dev-build-linux-x86_64.tar.gz"
            dev_sha, dev_size = _make_asset(assets_dir, dev_fname, b"cli-dev-bytes")
            dev_incoming = tmp / "dev-manifest.json"
            dev_incoming.write_text(
                json.dumps(
                    {
                        "schema": 1,
                        "source": "cdn",
                        "channels": {
                            "stable": None,
                            "dev": _make_app_channel(
                                "icexiv-craft",
                                "dev-build",
                                "dev-build",
                                30,
                                dev_fname,
                                dev_sha,
                                dev_size,
                                commit="8bb477e06deb5e2d00dd95b6f33a064832e6d89d",
                            ),
                        },
                    }
                ),
                encoding="utf-8",
            )
            dev_out = tmp / "out" / "icexiv-craft-dev.json"
            gh_out_dev = tmp / "gh_output_dev.txt"
            rc_dev = mirror_release.main(
                [
                    "--repo",
                    "icexiv-craft",
                    "--tag",
                    "dev-build",
                    "--assets-dir",
                    str(assets_dir),
                    "--manifest",
                    str(dev_incoming),
                    "--output",
                    str(dev_out),
                    "--merge-channel",
                    "dev",
                    "--github-output",
                    str(gh_out_dev),
                ]
            )
            self.assertEqual(rc_dev, 0)
            saved_dev = json.loads(dev_out.read_text(encoding="utf-8"))
            self.assertEqual(
                saved_dev["channels"]["dev"]["assets"]["linux-x86_64"]["url"],
                f"https://cdn.icexiv.top/releases/icexiv-craft/dev-build/8bb477e/{dev_fname}",
            )
            self.assertEqual(
                saved_dev["channels"]["dev"]["assets"]["linux-x86_64"]["fallback_url"],
                f"https://github.com/icexiv/icexiv-craft/releases/download/dev-build/{dev_fname}",
            )
            self.assertEqual(
                gh_out_dev.read_text(encoding="utf-8"),
                "tos_subpath=8bb477e\ntos_prefix=releases/icexiv-craft/dev-build/8bb477e/\n",
            )

    def test_mirror_workflow_immutable_subpath_order_and_cleanup(self) -> None:
        workflow_path = (
            Path(__file__).resolve().parents[2]
            / ".github"
            / "workflows"
            / "mirror-release.yml"
        )
        workflow = workflow_path.read_text(encoding="utf-8")

        # Uniform immutable Cache-Control (no legacy max-age=60 workaround).
        self.assertIn('cache_control="public, max-age=31536000, immutable"', workflow)
        self.assertNotIn("max-age=60", workflow)
        self.assertIn('--cache-control "$cache_control"', workflow)
        self.assertIn(
            'dest="s3://${TOS_BUCKET}/releases/${TARGET_REPO}/${TARGET_TAG}/${TOS_SUBPATH}/"',
            workflow,
        )
        self.assertIn(
            'dest="s3://${TOS_BUCKET}/releases/${TARGET_REPO}/${TARGET_TAG}/"',
            workflow,
        )

        # Strict execution order: prepare -> TOS upload -> CDN verify -> publish manifest -> cleanup stale TOS.
        prepare_idx = workflow.index("id: prepare")
        upload_idx = workflow.index("Mirror release assets to Volcengine TOS")
        verify_cdn_idx = workflow.index("Verify mirrored CDN assets before publishing manifest")
        publish_idx = workflow.index("Atomically publish manifest to icexiv.top/downloads")
        cleanup_idx = workflow.index("Clean up stale TOS objects under rolling tag prefix")
        self.assertLess(prepare_idx, upload_idx)
        self.assertLess(upload_idx, verify_cdn_idx)
        self.assertLess(verify_cdn_idx, publish_idx)
        self.assertLess(publish_idx, cleanup_idx)

        # Cleanup runs only when tos_subpath is non-empty and in warn-only mode.
        self.assertIn("if: steps.prepare.outputs.tos_subpath != ''", workflow)
        self.assertIn("cleanup-tos", workflow)
        self.assertIn("--warn-only", workflow)

    def test_mirror_workflow_supports_configurable_runner_and_macos_self_hosted_hygiene(self) -> None:
        workflow_path = (
            Path(__file__).resolve().parents[2]
            / ".github"
            / "workflows"
            / "mirror-release.yml"
        )
        workflow = workflow_path.read_text(encoding="utf-8")

        # Optional runs-on input defaults to ["ubuntu-latest"] for 100% backward compatibility.
        self.assertIn('default: \'["ubuntu-latest"]\'', workflow)
        self.assertIn("runs-on: ${{ fromJSON(inputs.runs-on) }}", workflow)

        # Skip actions/setup-python on self-hosted runners (which already have python3 on PATH).
        self.assertIn("if: ${{ !contains(inputs.runs-on, 'self-hosted') }}", workflow)
        self.assertIn("if: ${{ contains(inputs.runs-on, 'self-hosted') }}", workflow)

        # Clean stale working dirs before download on persistent self-hosted runners.
        self.assertIn("rm -rf ./release-assets ./manifest-stage ./verified-manifest", workflow)

        # Fast S3 multipart concurrency tuning with isolated per-run AWS_CONFIG_FILE.
        self.assertIn("AWS_CONFIG_FILE=", workflow)
        self.assertIn("aws configure set default.s3.addressing_style virtual", workflow)
        self.assertIn("aws configure set default.s3.max_concurrent_requests 16", workflow)
        self.assertIn("aws configure set default.s3.multipart_chunksize 4MB", workflow)
        self.assertIn("aws configure set default.s3.multipart_threshold 4MB", workflow)

        # Per-run isolated SSH dir/key cleaned up in if: always(); never mutate ~/.ssh persistently.
        self.assertNotIn("~/.ssh", workflow)
        self.assertIn('mktemp -d "${RUNNER_TEMP:-/tmp}/mirror-ssh.XXXXXX"', workflow)
        self.assertIn("IdentitiesOnly=yes", workflow)
        self.assertIn('rsync -t --chmod=F644 -e "$MIRROR_SSH_WRAPPER"', workflow)
        self.assertIn("if: always()", workflow)
        self.assertIn('rm -rf "$MIRROR_SSH_DIR"', workflow)
        self.assertIn('rm -rf "$MIRROR_AWS_DIR"', workflow)


if __name__ == "__main__":
    unittest.main()
