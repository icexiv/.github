import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path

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
    build: int,
    filename: str,
    sha256: str,
    size: int,
    *,
    cdn_url: str | None = None,
    fallback_url: str | None = None,
) -> dict:
    return {
        "version": version,
        "tag": tag,
        "commit": "a" * 40,
        "build": build,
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


class MirrorReleaseTests(unittest.TestCase):
    def test_app_dual_channel_merge_preserves_other_channel(self) -> None:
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
            self.assertIsNone(after_stable["channels"]["dev"])

            # 2. Publish dev channel; stable must be preserved untouched.
            dev_assets = tmp / "dev-assets"
            dev_assets.mkdir()
            dev_file = "icexiv-craft-helper-dev-aaaaaaa-11-1-linux-x86_64.tar.gz"
            dev_sha, dev_size = _make_asset(dev_assets, dev_file, b"dev-payload-v2")
            incoming_dev = {
                "schema": 1,
                "source": "cdn",
                "channels": {
                    "stable": None,
                    "dev": _make_app_channel(
                        "icexiv-craft-helper",
                        "dev-build",
                        "dev-aaaaaaa-11-1",
                        11,
                        dev_file,
                        dev_sha,
                        dev_size,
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
            self.assertEqual(merged["channels"]["dev"]["version"], "dev-aaaaaaa-11-1")
            self.assertEqual(
                merged["channels"]["dev"]["assets"]["linux-x86_64"]["url"],
                f"https://cdn.icexiv.top/releases/icexiv-craft-helper/dev-build/{dev_file}",
            )

            # 3. Updating stable again preserves dev untouched.
            stable2_assets = tmp / "stable2-assets"
            stable2_assets.mkdir()
            stable2_file = "icexiv-craft-helper-v0.2.0-linux-x86_64.tar.gz"
            s2_sha, s2_size = _make_asset(stable2_assets, stable2_file, b"stable-0.2.0")
            incoming_stable2 = {
                "schema": 1,
                "source": "cdn",
                "channels": {
                    "stable": _make_app_channel(
                        "icexiv-craft-helper",
                        "v0.2.0",
                        "0.2.0",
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
                tag="v0.2.0",
                assets_dir=stable2_assets,
                merge_channel="stable",
                existing_manifest=merged,
            )
            self.assertEqual(merged2["channels"]["stable"]["version"], "0.2.0")
            self.assertEqual(merged2["channels"]["dev"], merged["channels"]["dev"])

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

    def test_cli_end_to_end_writes_atomic_output(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            assets_dir = tmp / "assets"
            assets_dir.mkdir()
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
                ]
            )
            self.assertEqual(rc, 0)
            saved = json.loads(out.read_text(encoding="utf-8"))
            self.assertEqual(saved["schema"], 1)
            self.assertEqual(saved["source"], "cdn")
            self.assertEqual(saved["channels"]["stable"]["version"], "0.1.0")
            self.assertIsNone(saved["channels"]["dev"])

    def test_mirror_workflow_uses_short_cache_control_for_dev_build(self) -> None:
        workflow_path = (
            Path(__file__).resolve().parents[2]
            / ".github"
            / "workflows"
            / "mirror-release.yml"
        )
        workflow = workflow_path.read_text(encoding="utf-8")
        self.assertIn('cache_control="public, max-age=31536000, immutable"', workflow)
        self.assertIn(
            'if [ "$TARGET_TAG" = "dev-build" ] || [ "$MERGE_CHANNEL" = "dev" ]; then',
            workflow,
        )
        self.assertIn('cache_control="public, max-age=60, must-revalidate"', workflow)
        self.assertIn('--cache-control "$cache_control"', workflow)


if __name__ == "__main__":
    unittest.main()
