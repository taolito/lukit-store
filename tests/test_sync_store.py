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
    def __init__(
        self,
        repo_info: dict,
        releases: list[dict],
        zip_map: dict[str, bytes],
        reachable_urls: set[str] | None = None,
    ):
        self.repo_info = repo_info
        self.releases = releases
        self.zip_map = zip_map
        self.reachable_urls = reachable_urls or set()
        self.download_calls: list[str] = []
        self.head_calls: list[str] = []

    def fetch_repo(self, repo: str) -> dict:
        return self.repo_info

    def fetch_all_releases(self, repo: str) -> list[dict]:
        return self.releases

    def download_bytes(self, url: str) -> bytes:
        self.download_calls.append(url)
        return self.zip_map[url]

    def url_exists(self, url: str) -> bool:
        self.head_calls.append(url)
        return url in self.reachable_urls


class SyncStoreTests(unittest.TestCase):
    def test_validate_plugin_id(self) -> None:
        sync_store.validate_plugin_id("timestamp-tool")
        sync_store.validate_plugin_id("com.taolito.ocr_v2")
        for bad in ("", ".hidden", "a..b", "has space", "中文", "a" * 65, "../evil"):
            with self.assertRaises(sync_store.SyncError):
                sync_store.validate_plugin_id(bad)

    def test_inspect_plugin_zip_extracts_relative_icon_bytes_and_media(self) -> None:
        svg_icon = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24"></svg>'
        manifest = {
            "id": "demo-tool",
            "name": "演示插件",
            "version": "1.2.0",
            "description": "测试用插件",
            "detailDescription": "## 核心功能\n\n- 支持 **快捷粘贴**\n- 内置 `UTF-8` 校验",
            "author": "taolito",
            "icon": "assets/icon.svg",
            "previews": [
                "docs/preview-1.png",
                "https://cdn.example.com/demo/preview-2.webp",
            ],
            "highlights": ["毫秒级响应", "完全本地离线运行", "毫秒级响应"],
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
        zbytes = make_zip(
            {
                "demo-tool-1.2.0/manifest.json": json.dumps(manifest),
                "demo-tool-1.2.0/assets/icon.svg": svg_icon,
                "demo-tool-1.2.0/index.html": "<h1>ok</h1>",
            }
        )
        meta = sync_store.inspect_plugin_zip(zbytes, expected_plugin_id="demo-tool")
        self.assertEqual(meta["version"], "1.2.0")
        self.assertEqual(meta["permissions"], ["clipboard.read", "clipboard.write"])
        self.assertEqual(meta["cmds"], ["demo", "演示"])
        self.assertEqual(meta["regexCmds"], ["^\\d{10}$"])
        self.assertEqual(meta["sha256"], hashlib.sha256(zbytes).hexdigest())
        self.assertEqual(meta["iconUrl"], "assets/icon.svg")
        self.assertEqual(meta["zipIconAsset"], (".svg", svg_icon.encode("utf-8")))
        self.assertEqual(
            meta["screenshots"],
            ["docs/preview-1.png", "https://cdn.example.com/demo/preview-2.webp"],
        )
        self.assertEqual(meta["highlights"], ["毫秒级响应", "完全本地离线运行"])
        self.assertIn("## 核心功能", meta["detailDescription"])

    def test_inspect_plugin_zip_rejects_zip_slip_and_id_mismatch(self) -> None:
        manifest = json.dumps({"id": "demo-tool", "name": "Demo", "version": "1.0.0"})
        evil_zip = make_zip({"../escape.txt": "pwn", "manifest.json": manifest})
        with self.assertRaises(sync_store.SyncError):
            sync_store.inspect_plugin_zip(evil_zip, expected_plugin_id="demo-tool")

        valid_zip = make_zip({"manifest.json": manifest})
        with self.assertRaises(sync_store.SyncError):
            sync_store.inspect_plugin_zip(valid_zip, expected_plugin_id="other-id")

    def test_resolve_media_url_security_and_rejects_data_uri(self) -> None:
        self.assertEqual(
            sync_store.resolve_media_url(
                "./docs/preview 1.png", "taolito/lukit-plugin-clip", "v0.1.7"
            ),
            "https://raw.githubusercontent.com/taolito/lukit-plugin-clip/v0.1.7/docs/preview%201.png",
        )
        self.assertEqual(
            sync_store.resolve_media_url(
                "https://cdn.example.com/a.png", "taolito/lukit-plugin-clip", "v0.1.7"
            ),
            "https://cdn.example.com/a.png",
        )
        for bad in (
            "http://insecure.example.com/a.png",
            "javascript:alert(1)",
            "file:///etc/passwd",
            "../secret.png",
            "data:image/png;base64,iVBORw0KGgo=",
        ):
            with self.assertRaises(sync_store.SyncError):
                sync_store.resolve_media_url(bad, "taolito/lukit-plugin-clip", "v0.1.7")

    def test_icon_scheme1_prefers_source_repo_and_falls_back_to_store_assets(self) -> None:
        svg_bytes = b'<svg xmlns="http://www.w3.org/2000/svg"></svg>'
        manifest = json.dumps(
            {
                "id": "clip",
                "name": "剪切板",
                "version": "1.0.0",
                "icon": "icon.svg",
            }
        )
        zbytes = make_zip({"manifest.json": manifest, "icon.svg": svg_bytes})
        zip_url = "https://github.com/taolito/lukit-plugin-clip/releases/download/v1.0.0/clip.zip"
        repo_info = {
            "html_url": "https://github.com/taolito/lukit-plugin-clip",
            "stargazers_count": 5,
            "owner": {"login": "taolito"},
        }
        releases = [
            {
                "tag_name": "v1.0.0",
                "draft": False,
                "prerelease": False,
                "published_at": "2026-12-19T08:00:00Z",
                "html_url": "https://github.com/taolito/lukit-plugin-clip/releases/tag/v1.0.0",
                "assets": [
                    {
                        "id": 701,
                        "name": "clip.zip",
                        "size": len(zbytes),
                        "updated_at": "2026-12-19T08:01:00Z",
                        "download_count": 10,
                        "browser_download_url": zip_url,
                    }
                ],
            }
        ]
        reg_item = {"id": "clip", "repo": "taolito/lukit-plugin-clip", "category": "productivity"}
        source_raw_icon = "https://raw.githubusercontent.com/taolito/lukit-plugin-clip/v1.0.0/icon.svg"

        with tempfile.TemporaryDirectory() as tmp:
            icons_dir = Path(tmp) / "assets" / "icons"

            # 场景 A：源仓库 raw URL 可达 -> 直接使用源仓库 URL，不落盘 assets/icons/
            client_ok = FakeGitHubClient(
                repo_info, releases, {zip_url: zbytes}, reachable_urls={source_raw_icon}
            )
            entry_ok, downloaded_ok, fallback_ok = sync_store.sync_single_plugin(
                reg_item,
                client_ok,
                cached_entry=None,
                icons_dir=icons_dir,
                store_repo="taolito/lukit-store",
                store_branch="main",
            )
            self.assertTrue(downloaded_ok)
            self.assertEqual(entry_ok["iconUrl"], source_raw_icon)
            self.assertIsNone(fallback_ok)
            self.assertFalse(icons_dir.exists())

            # 场景 B：源仓库 raw URL 404（构建产物路径不一致）-> 兜底提取到 assets/icons/clip.svg
            client_404 = FakeGitHubClient(
                repo_info, releases, {zip_url: zbytes}, reachable_urls=set()
            )
            entry_fb, downloaded_fb, fallback_fb = sync_store.sync_single_plugin(
                reg_item,
                client_404,
                cached_entry=None,
                icons_dir=icons_dir,
                store_repo="taolito/lukit-store",
                store_branch="main",
            )
            self.assertTrue(downloaded_fb)
            self.assertEqual(
                entry_fb["iconUrl"],
                "https://raw.githubusercontent.com/taolito/lukit-store/main/assets/icons/clip.svg",
            )
            self.assertEqual(fallback_fb, "clip.svg")
            self.assertTrue((icons_dir / "clip.svg").exists())
            self.assertEqual((icons_dir / "clip.svg").read_bytes(), svg_bytes)

            # 场景 C：旧缓存若含 data: Base64 图标，必须触发自动刷新迁移为 URL
            legacy_cached = dict(entry_ok, iconUrl="data:image/svg+xml;base64,PHN2Zz48L3N2Zz4=")
            self.assertFalse(
                sync_store.can_reuse_cached_package(legacy_cached, releases[0]["assets"][0], False)
            )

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
        self.assertEqual(total_dl, 435)
        self.assertEqual(latest_dl, 120)

    def test_incremental_cache_preserves_url_icon_and_updates_downloads(self) -> None:
        manifest = json.dumps(
            {
                "id": "ts-tool",
                "name": "时间戳工具",
                "version": "1.0.0",
                "description": "时间转换",
                "detailDescription": "来自 manifest 的详细介绍",
                "author": "taolito",
                "icon": "icon.png",
                "screenshots": ["docs/shot-1.png"],
                "highlights": ["秒级/毫秒级自动识别"],
                "permissions": ["clipboard.read"],
            }
        )
        png_stub = b"\x89PNG\r\n\x1a\nfake-png-bytes"
        zbytes = make_zip({"manifest.json": manifest, "icon.png": png_stub})
        url = "https://github.com/taolito/lukit-plugin-ts/releases/download/v1.0.0/ts-tool-1.0.0.zip"
        raw_icon = "https://raw.githubusercontent.com/taolito/lukit-plugin-ts/v1.0.0/icon.png"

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

        with tempfile.TemporaryDirectory() as tmp:
            icons_dir = Path(tmp) / "assets" / "icons"
            client1 = FakeGitHubClient(
                repo_info, releases_run1, {url: zbytes}, reachable_urls={raw_icon}
            )
            entry1, downloaded1, _ = sync_store.sync_single_plugin(
                reg_item, client1, cached_entry=None, icons_dir=icons_dir
            )
            self.assertTrue(downloaded1)
            self.assertEqual(entry1["iconUrl"], raw_icon)

            # 第二次同步：资产未变，下载量涨到 98，命中缓存不重下载
            releases_run2 = json.loads(json.dumps(releases_run1))
            releases_run2[0]["assets"][0]["download_count"] = 98
            repo_info2 = dict(repo_info, stargazers_count=20)
            client2 = FakeGitHubClient(
                repo_info2, releases_run2, {url: zbytes}, reachable_urls={raw_icon}
            )
            entry2, downloaded2, _ = sync_store.sync_single_plugin(
                reg_item, client2, cached_entry=entry1, icons_dir=icons_dir
            )
            self.assertFalse(downloaded2)
            self.assertEqual(len(client2.download_calls), 0)
            self.assertEqual(entry2["downloads"], 98)
            self.assertEqual(entry2["iconUrl"], raw_icon)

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
