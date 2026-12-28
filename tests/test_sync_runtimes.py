import importlib.util
import json
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _load_module(name: str, rel_path: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


sync_mod = _load_module("sync_runtimes", "scripts/sync-runtimes.py")
val_mod = _load_module("validate_runtimes", "scripts/validate-runtimes.py")


class SyncRuntimesTest(unittest.TestCase):
    def test_parse_sha256sums_formats(self) -> None:
        h1 = "a" * 64
        h2 = "b" * 64
        text = f"""
        # checksums
        {h1}  lukit-ocr-runtime-0.1.0-windows-x86_64.zip (16777216 bytes)
        {h2} *pp-ocrv6-small-6.0.0.zip
        """
        parsed = sync_mod.parse_sha256sums(text)
        self.assertEqual(parsed["lukit-ocr-runtime-0.1.0-windows-x86_64.zip"], h1)
        self.assertEqual(parsed["pp-ocrv6-small-6.0.0.zip"], h2)

    def test_sync_multiple_runtime_sources_from_registry(self) -> None:
        ocr_rt_hash = "1234567890abcdef" * 4
        v6_small_hash = "fedcba0987654321" * 4
        tts_rt_hash = "0011223344556677" * 4

        registry = {
            "schemaVersion": 1,
            "sources": [
                {
                    "repo": "taolito/lukit-ocr-runtime",
                    "runtime": {
                        "id": "lukit-ocr-runtime",
                        "category": "ocr-runtime",
                        "name": "Lukit OCR 运行时",
                        "tagPattern": r"^v([0-9]+\.[0-9]+\.[0-9]+)$",
                        "assetTemplate": "lukit-ocr-runtime-{version}-windows-x86_64.zip",
                        "platforms": ["windows"],
                        "arches": ["x86_64"],
                        "entryBinary": "lukit-ocr-sidecar.exe",
                        "meta": {"protocolVersion": 1},
                    },
                    "models": {
                        "tagPattern": r"^models-v([0-9]+\.[0-9]+\.[0-9]+)$",
                        "manifestAsset": "models-manifest.json",
                    },
                },
                {
                    "repo": "taolito/lukit-tts-runtime",
                    "runtime": {
                        "id": "lukit-tts-runtime",
                        "category": "tts-runtime",
                        "name": "Lukit TTS 运行时",
                        "tagPattern": r"^v([0-9]+\.[0-9]+\.[0-9]+)$",
                        "assetTemplate": "lukit-tts-runtime-{version}-windows-x86_64.zip",
                        "platforms": ["windows"],
                        "arches": ["x86_64"],
                        "entryBinary": "lukit-tts-sidecar.exe",
                        "meta": {"protocolVersion": 1},
                    },
                },
            ],
        }

        releases_by_repo = {
            "taolito/lukit-ocr-runtime": [
                {
                    "tag_name": "v0.2.0",
                    "draft": False,
                    "prerelease": False,
                    "assets": [
                        {
                            "name": "lukit-ocr-runtime-0.2.0-windows-x86_64.zip",
                            "size": 16000000,
                            "browser_download_url": "https://github.com/taolito/lukit-ocr-runtime/releases/download/v0.2.0/lukit-ocr-runtime-0.2.0-windows-x86_64.zip",
                        },
                        {
                            "name": "SHA256SUMS.txt",
                            "size": 128,
                            "browser_download_url": "https://example.invalid/ocr-sums",
                        },
                    ],
                },
                {
                    "tag_name": "models-v6.0.0",
                    "draft": False,
                    "prerelease": False,
                    "assets": [
                        {
                            "name": "pp-ocrv6-small-6.0.0.zip",
                            "size": 31000000,
                            "browser_download_url": "https://github.com/taolito/lukit-ocr-runtime/releases/download/models-v6.0.0/pp-ocrv6-small-6.0.0.zip",
                        },
                        {
                            "name": "models-manifest.json",
                            "size": 512,
                            "browser_download_url": "https://example.invalid/ocr-manifest",
                        },
                    ],
                },
            ],
            "taolito/lukit-tts-runtime": [
                {
                    "tag_name": "v0.1.0",
                    "draft": False,
                    "prerelease": False,
                    "assets": [
                        {
                            "name": "lukit-tts-runtime-0.1.0-windows-x86_64.zip",
                            "size": 12000000,
                            "browser_download_url": "https://github.com/taolito/lukit-tts-runtime/releases/download/v0.1.0/lukit-tts-runtime-0.1.0-windows-x86_64.zip",
                        },
                        {
                            "name": "SHA256SUMS.txt",
                            "size": 128,
                            "browser_download_url": "https://example.invalid/tts-sums",
                        },
                    ],
                }
            ],
        }

        url_map = {
            "https://example.invalid/ocr-sums": f"{ocr_rt_hash}  lukit-ocr-runtime-0.2.0-windows-x86_64.zip (16000000 bytes)\n",
            "https://example.invalid/tts-sums": f"{tts_rt_hash}  lukit-tts-runtime-0.1.0-windows-x86_64.zip (12000000 bytes)\n",
            "https://example.invalid/ocr-manifest": json.dumps(
                {
                    "schemaVersion": 1,
                    "packages": [
                        {
                            "id": "pp-ocrv6-small",
                            "category": "ocr-model",
                            "name": "PP-OCRv6 small",
                            "version": "6.0.0",
                            "description": "PP-OCRv6 small",
                            "platforms": [],
                            "arches": [],
                            "entryBinary": None,
                            "meta": {"recommended": True},
                            "file": {
                                "name": "pp-ocrv6-small-6.0.0.zip",
                                "sha256": v6_small_hash,
                                "sizeBytes": 31000000,
                                "extractZip": True,
                            },
                        }
                    ],
                }
            ),
        }

        synced = sync_mod.sync_all_sources(
            registry,
            releases_fetcher=lambda repo: releases_by_repo[repo],
            text_fetcher=lambda url: url_map[url],
            remote_hasher=lambda url: self.fail(f"不应回退下载: {url}"),
        )
        self.assertEqual(
            [(p["category"], p["id"]) for p in synced],
            [
                ("ocr-runtime", "lukit-ocr-runtime"),
                ("ocr-model", "pp-ocrv6-small"),
                ("tts-runtime", "lukit-tts-runtime"),
            ],
        )

        merged, changed = sync_mod.merge_runtimes_doc(
            {"schemaVersion": 1, "updatedAt": "2026-12-27T00:00:00Z", "packages": []},
            synced,
            now_iso="2026-12-28T02:15:00Z",
        )
        self.assertTrue(changed)
        self.assertEqual(val_mod.validate_runtimes_doc(merged), [])

        merged2, changed2 = sync_mod.merge_runtimes_doc(
            merged, synced, now_iso="2027-01-04T02:15:00Z"
        )
        self.assertFalse(changed2)
        self.assertEqual(merged2["updatedAt"], "2026-12-28T02:15:00Z")


if __name__ == "__main__":
    unittest.main()
