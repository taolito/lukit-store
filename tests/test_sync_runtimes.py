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

    def test_build_and_merge_runtime_and_manifest_models(self) -> None:
        rt_hash = "1234567890abcdef" * 4
        v6_small_hash = "fedcba0987654321" * 4
        v6_tiny_hash = "0011223344556677" * 4
        releases = [
            {
                "tag_name": "v0.1.0",
                "draft": False,
                "prerelease": False,
                "assets": [
                    {
                        "name": "lukit-ocr-runtime-0.1.0-windows-x86_64.zip",
                        "size": 16000000,
                        "browser_download_url": "https://github.com/taolito/lukit-ocr-runtime/releases/download/v0.1.0/lukit-ocr-runtime-0.1.0-windows-x86_64.zip",
                    },
                    {
                        "name": "SHA256SUMS.txt",
                        "size": 128,
                        "browser_download_url": "https://example.invalid/rt-sums",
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
                        "name": "pp-ocrv6-tiny-6.0.0.zip",
                        "size": 6500000,
                        "browser_download_url": "https://github.com/taolito/lukit-ocr-runtime/releases/download/models-v6.0.0/pp-ocrv6-tiny-6.0.0.zip",
                    },
                    {
                        "name": "models-manifest.json",
                        "size": 1024,
                        "browser_download_url": "https://example.invalid/models-manifest.json",
                    },
                ],
            },
        ]

        manifest_payload = {
            "schemaVersion": 1,
            "packages": [
                {
                    "id": "pp-ocrv6-small",
                    "category": "ocr-model",
                    "name": "PP-OCRv6 多语种标准模型（推荐）",
                    "version": "6.0.0",
                    "description": "PP-OCRv6 small",
                    "platforms": [],
                    "arches": [],
                    "entryBinary": None,
                    "meta": {"recommended": True, "modelFamily": "PP-OCRv6-small"},
                    "file": {
                        "name": "pp-ocrv6-small-6.0.0.zip",
                        "sha256": v6_small_hash,
                        "sizeBytes": 31000000,
                        "extractZip": True,
                    },
                },
                {
                    "id": "pp-ocrv6-tiny",
                    "category": "ocr-model",
                    "name": "PP-OCRv6 多语种极速轻量模型",
                    "version": "6.0.0",
                    "description": "PP-OCRv6 tiny",
                    "platforms": [],
                    "arches": [],
                    "entryBinary": None,
                    "meta": {"recommended": False, "modelFamily": "PP-OCRv6-tiny"},
                    "file": {
                        "name": "pp-ocrv6-tiny-6.0.0.zip",
                        "sha256": v6_tiny_hash,
                        "sizeBytes": 6500000,
                        "extractZip": True,
                    },
                },
            ],
        }

        url_map = {
            "https://example.invalid/rt-sums": f"{rt_hash}  lukit-ocr-runtime-0.1.0-windows-x86_64.zip (16000000 bytes)\n",
            "https://example.invalid/models-manifest.json": json.dumps(manifest_payload),
        }

        synced = sync_mod.build_synced_packages(
            releases,
            text_fetcher=lambda url: url_map[url],
            remote_hasher=lambda url: self.fail(f"不应回退下载: {url}"),
        )
        self.assertEqual(len(synced), 3)
        self.assertEqual([p["id"] for p in synced], ["lukit-ocr-runtime", "pp-ocrv6-small", "pp-ocrv6-tiny"])

        existing = {
            "schemaVersion": 1,
            "updatedAt": "2026-12-27T15:00:00Z",
            "packages": [
                {
                    "id": "custom-stt",
                    "category": "stt-runtime",
                    "name": "Custom STT",
                    "version": "1.0.0",
                    "platforms": ["windows"],
                    "arches": ["x86_64"],
                    "entryBinary": "stt.exe",
                    "files": [
                        {
                            "name": "stt.zip",
                            "urls": ["https://example.com/stt.zip"],
                            "sha256": "abcdef0123456789" * 4,
                            "sizeBytes": 1024,
                            "extractZip": True,
                        }
                    ],
                }
            ],
        }

        merged, changed = sync_mod.merge_runtimes_doc(
            existing, synced, now_iso="2026-12-28T02:15:00Z"
        )
        self.assertTrue(changed)
        self.assertEqual(len(merged["packages"]), 4)
        self.assertEqual(merged["updatedAt"], "2026-12-28T02:15:00Z")
        self.assertEqual(val_mod.validate_runtimes_doc(merged), [])

        # 二次合并相同内容应无变更且保持 updatedAt 不变
        merged2, changed2 = sync_mod.merge_runtimes_doc(
            merged, synced, now_iso="2026-12-29T02:15:00Z"
        )
        self.assertFalse(changed2)
        self.assertEqual(merged2["updatedAt"], "2026-12-28T02:15:00Z")


if __name__ == "__main__":
    unittest.main()
