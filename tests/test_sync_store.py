#!/usr/bin/env python3
"""sync-store.py 单元测试（纯标准库 unittest）。"""

from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

SCRIPT_PATH = Path(__file__).resolve().parent.parent / "scripts" / "sync-store.py"
SPEC = importlib.util.spec_from_file_location("sync_store", SCRIPT_PATH)
assert SPEC and SPEC.loader
sync_store = importlib.util.module_from_spec(SPEC)
sys.modules["sync_store"] = sync_store
SPEC.loader.exec_module(sync_store)


def make_zip(entries: dict[str, bytes | str]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, content in entries.items():
            data = content.encode("utf-8") if isinstance(content, str) else content
            zf.writestr(name, data)
    return buf.getvalue()


class FakeGitHubClient:
    def __init__(self, repo_info: dict, releases: list[dict], zip_map: dict[str, bytes]):
        self.repo_info = repo_info
        self.releases = releases
        self.zip_map = zip_map
        self.download_calls: list[str] = []

    def fetch_repo(self, repo: str) -> dict:
        return self.repo_info

    def fetch_all_releases(self, repo: str) -> list[dict]:
        return self.releases

    def download_bytes(self, url: str) -> bytes:
        self.download_calls.append(url)
        return self.zip_map[url]


class SyncStoreTests(unittest.TestCase):
    def test_validate_plugin_id(self) -> None:
        sync_store.validate_plugin_id("timestamp-tool")
        sync_store.validate_plugin_id("com.taolito.ocr_v2")
        for bad in ("", ".hidden", "a..b", "has space", "中文", "a" * 65, "../evil"):
            with self.assertRaises(sync_store.SyncError):
                sync_store.validate_plugin_id(bad)

    def test_inspect_plugin_zip_root_and_wrapped_manifest(self) -> None:
        manifest = {
            "id": "demo-tool",
            "name": "演示插件",
            "version": "1.2.0",
            "description": "测试用插件",
            "author": "taolito",
            "permissions": ["clipboard.read", "clipboard.read", "clipboard.write"],
            "features": [
                {
                    "code": "main",
                    "explain": "主功能",
                    "cmds": ["demo", "演示", "demo"],
                    "regexCmds": ["^\\d{10}$"],
                }
            ],
        }
        # 单层子目录包裹形式
        zbytes = make_zip(
            {
                "demo-tool-1.2.0/manifest.json": json.dumps(manifest),
                "demo-tool-1.2.0/index.html": "<h1>ok</h1>",
            }
        )
        meta = sync_store.inspect_plugin_zip(zbytes, expected_plugin_id="demo-tool")
        self.assertEqual(meta["version"], "1.2.0")
        self.assertEqual(meta["permissions"], ["clipboard.read", "clipboard.write"])
        self.assertEqual(meta["cmds"], ["demo", "演示"])
        self.assertEqual(meta["regexCmds"], ["^\\d{10}$"])
        self.assertEqual(meta["sha256"], hashlib.sha256(zbytes).hexdigest())

    def test_inspect_plugin_zip_rejects_zip_slip_and_id_mismatch(self) -> None:
        manifest = json.dumps({"id": "demo-tool", "name": "Demo", "version": "1.0.0"})
        evil_zip = make_zip({"../escape.txt": "pwn", "manifest.json": manifest})
        with self.assertRaises(sync_store.SyncError):
            sync_store.inspect_plugin_zip(evil_zip, expected_plugin_id="demo-tool")

        valid_zip = make_zip({"manifest.json": manifest})
        with self.assertRaises(sync_store.SyncError):
            sync_store.inspect_plugin_zip(valid_zip, expected_plugin_id="other-id")

    def test_aggregate_releases_total_downloads_and_prerelease_skip(self) -> None:
        releases = [
            {
                "tag_name": "v2.0.0-beta.1",
                "draft": False,
                "prerelease": True,
                "published_at": "2026-12-18T10:00:00Z",
                "assets": [
                    {
                        "id": 300,
                        "name": "demo-2.0.0-beta.1.zip",
                        "download_count": 15,
                        "browser_download_url": "https://example.com/v2beta.zip",
                    }
                ],
            },
            {
                "tag_name": "v1.2.0",
                "draft": False,
                "prerelease": False,
                "published_at": "2026-12-10T10:00:00Z",
                "assets": [
                    {
                        "id": 200,
                        "name": "demo-1.2.0.zip",
                        "download_count": 120,
                        "browser_download_url": "https://example.com/v1.2.0.zip",
                    },
                    {
                        "id": 201,
                        "name": "checksums.txt",
                        "download_count": 999,
                        "browser_download_url": "https://example.com/checksums.txt",
                    },
                ],
            },
            {
                "tag_name": "v1.0.0",
                "draft": False,
                "prerelease": False,
                "published_at": "2026-11-01T10:00:00Z",
                "assets": [
                    {
                        "id": 100,
                        "name": "demo-1.0.0.zip",
                        "download_count": 300,
                        "browser_download_url": "https://example.com/v1.0.0.zip",
                    }
                ],
            },
            {
                "tag_name": "v9.9.9-draft",
                "draft": True,
                "prerelease": False,
                "published_at": "2026-12-18T12:00:00Z",
                "assets": [
                    {
                        "id": 999,
                        "name": "demo-draft.zip",
                        "download_count": 50,
                        "browser_download_url": "https://example.com/draft.zip",
                    }
                ],
            },
        ]

        latest_rel, latest_asset, total_dl, latest_dl = sync_store.aggregate_releases(
            releases, asset_pattern="*.zip", include_prerelease=False
        )
        self.assertEqual(latest_rel["tag_name"], "v1.2.0")
        self.assertEqual(latest_asset["id"], 200)
        # 15 (beta) + 120 (v1.2.0) + 300 (v1.0.0) = 435（不含 draft 与非 zip 的 checksums.txt）
        self.assertEqual(total_dl, 435)
        self.assertEqual(latest_dl, 120)

    def test_incremental_cache_avoids_redownload_and_updates_downloads(self) -> None:
        manifest = json.dumps(
            {
                "id": "ts-tool",
                "name": "时间戳工具",
                "version": "1.0.0",
                "description": "时间转换",
                "author": "taolito",
                "permissions": ["clipboard.read"],
            }
        )
        zbytes = make_zip({"manifest.json": manifest})
        url = "https://github.com/taolito/lukit-plugin-ts/releases/download/v1.0.0/ts-tool-1.0.0.zip"

        repo_info = {
            "html_url": "https://github.com/taolito/lukit-plugin-ts",
            "stargazers_count": 12,
            "owner": {"login": "taolito"},
        }
        releases_run1 = [
            {
                "tag_name": "v1.0.0",
                "draft": False,
                "prerelease": False,
                "published_at": "2026-12-15T08:00:00Z",
                "html_url": "https://github.com/taolito/lukit-plugin-ts/releases/tag/v1.0.0",
                "assets": [
                    {
                        "id": 501,
                        "name": "ts-tool-1.0.0.zip",
                        "size": len(zbytes),
                        "updated_at": "2026-12-15T08:01:00Z",
                        "download_count": 42,
                        "browser_download_url": url,
                    }
                ],
            }
        ]
        reg_item = {"id": "ts-tool", "repo": "taolito/lukit-plugin-ts", "category": "dev"}

        # 第一次同步：无缓存，下载并校验 zip
        client1 = FakeGitHubClient(repo_info, releases_run1, {url: zbytes})
        entry1, downloaded1 = sync_store.sync_single_plugin(reg_item, client1, cached_entry=None)
        self.assertTrue(downloaded1)
        self.assertEqual(len(client1.download_calls), 1)
        self.assertEqual(entry1["downloads"], 42)
        self.assertEqual(entry1["sha256"], hashlib.sha256(zbytes).hexdigest())

        # 第二次同步：资产未变，但下载量涨到 98 -> 必须命中缓存，不重复下载 zip
        releases_run2 = json.loads(json.dumps(releases_run1))
        releases_run2[0]["assets"][0]["download_count"] = 98
        repo_info2 = dict(repo_info, stargazers_count=20)
        client2 = FakeGitHubClient(repo_info2, releases_run2, {url: zbytes})
        entry2, downloaded2 = sync_store.sync_single_plugin(reg_item, client2, cached_entry=entry1)
        self.assertFalse(downloaded2)
        self.assertEqual(len(client2.download_calls), 0)
        self.assertEqual(entry2["downloads"], 98)
        self.assertEqual(entry2["stars"], 20)
        self.assertEqual(entry2["sha256"], entry1["sha256"])

    def test_store_payload_changed_ignores_timestamp_only_diff(self) -> None:
        old_doc = {
            "name": "Lukit 官方社区源",
            "schemaVersion": 2,
            "updatedAt": "2026-12-17T00:00:00Z",
            "pluginCount": 0,
            "totalDownloads": 0,
            "plugins": [],
        }
        new_doc = dict(old_doc, updatedAt="2026-12-18T00:00:00Z")
        self.assertFalse(sync_store.store_payload_changed(old_doc, new_doc))

        changed_doc = dict(new_doc, totalDownloads=10)
        self.assertTrue(sync_store.store_payload_changed(old_doc, changed_doc))


if __name__ == "__main__":
    unittest.main()
