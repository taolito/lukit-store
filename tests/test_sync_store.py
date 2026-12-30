#!/usr/bin/env python3
"""sync-store.py 单元测试（含两级索引、.sync-state.json 缓存与 Pillow WebP 压缩校验）。"""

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


def make_png(width: int, height: int, color: tuple[int, int, int, int] = (64, 158, 255, 255)) -> bytes:
    if not sync_store.HAS_PILLOW:
        return b"\x89PNG\r\n\x1a\nstub"
    img = sync_store.Image.new("RGBA", (width, height), color)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


class FakeGitHubClient:
    def __init__(
        self,
        repo_info: dict,
        releases: list[dict],
        binary_map: dict[str, bytes],
        reachable_urls: set[str] | None = None,
    ):
        self.repo_info = repo_info
        self.releases = releases
        self.binary_map = binary_map
        self.reachable_urls = reachable_urls or set()
        self.download_calls: list[str] = []
        self.head_calls: list[str] = []

    def fetch_repo(self, repo: str) -> dict:
        return self.repo_info

    def fetch_all_releases(self, repo: str) -> list[dict]:
        return self.releases

    def download_bytes(self, url: str, max_bytes: int = 50 * 1024 * 1024) -> bytes:
        self.download_calls.append(url)
        return self.binary_map[url]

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
        for bad in (
            "http://insecure.example.com/a.png",
            "javascript:alert(1)",
            "file:///etc/passwd",
            "../secret.png",
            "data:image/png;base64,iVBORw0KGgo=",
        ):
            with self.assertRaises(sync_store.SyncError):
                sync_store.resolve_media_url(bad, "taolito/lukit-plugin-clip", "v0.1.7")

    def test_two_tier_split_and_webp_media_optimization(self) -> None:
        icon_png = make_png(256, 256, (104, 198, 248, 255))
        shot_png = make_png(1920, 1080, (32, 33, 37, 255))
        manifest = json.dumps(
            {
                "id": "clip",
                "name": "剪切板",
                "version": "0.2.4",
                "description": "快捷便签剪切板",
                "detailDescription": "## 功能特性\n\n- 极速检索",
                "highlights": ["离线运行", "支持图片"],
                "icon": "icon.png",
                "screenshots": ["docs/preview-1.png"],
                "permissions": ["clipboardHistory.read"],
            }
        )
        zbytes = make_zip({"manifest.json": manifest, "icon.png": icon_png})
        zip_url = "https://github.com/taolito/lukit-plugin-clip/releases/download/v0.2.4/clip.zip"
        shot_url = "https://raw.githubusercontent.com/taolito/lukit-plugin-clip/v0.2.4/docs/preview-1.png"

        repo_info = {
            "html_url": "https://github.com/taolito/lukit-plugin-clip",
            "stargazers_count": 8,
            "owner": {"login": "taolito"},
        }
        releases = [
            {
                "tag_name": "v0.2.4",
                "draft": False,
                "prerelease": False,
                "published_at": "2026-12-19T15:00:00Z",
                "html_url": "https://github.com/taolito/lukit-plugin-clip/releases/tag/v0.2.4",
                "assets": [
                    {
                        "id": 901,
                        "name": "clip.zip",
                        "size": len(zbytes),
                        "updated_at": "2026-12-19T15:01:00Z",
                        "download_count": 25,
                        "browser_download_url": zip_url,
                    }
                ],
            }
        ]
        reg_item = {"id": "clip", "repo": "taolito/lukit-plugin-clip", "category": "productivity"}

        with tempfile.TemporaryDirectory() as tmp:
            icons_dir = Path(tmp) / "assets" / "icons"
            media_dir = Path(tmp) / "assets" / "media"

            # 源仓库图标 404 -> 兜底提取并压为 <=128px WebP；预览图压为 1440px 大图 + 640px 缩略图
            client = FakeGitHubClient(
                repo_info,
                releases,
                {zip_url: zbytes, shot_url: shot_png},
                reachable_urls=set(),
            )
            list_entry, detail_doc, state_entry, downloaded, fallback_icon, active_media = (
                sync_store.sync_single_plugin(
                    reg_item,
                    client,
                    state_entry=None,
                    icons_dir=icons_dir,
                    media_dir=media_dir,
                    store_repo="taolito/lukit-store",
                    store_branch="main",
                )
            )
            self.assertTrue(downloaded)

            # 列表条目不含重型详情字段与内部同步字段
            for stripped in ("detailDescription", "highlights", "screenshots", "assetId", "assetUpdatedAt"):
                self.assertNotIn(stripped, list_entry)
            self.assertEqual(list_entry["detailPath"], "details/clip.json")
            self.assertEqual(
                list_entry["detailUrl"],
                "https://raw.githubusercontent.com/taolito/lukit-store/main/details/clip.json",
            )
            self.assertEqual(list_entry["downloads"], 25)
            # updatedAt 取 published_at 与 asset.updated_at 中较新的时间
            self.assertEqual(list_entry["publishedAt"], "2026-12-19T15:00:00Z")
            self.assertEqual(list_entry["updatedAt"], "2026-12-19T15:01:00Z")

            # 详情文档完整包含重型字段及当前版本更新时间
            self.assertEqual(detail_doc["id"], "clip")
            self.assertEqual(detail_doc["publishedAt"], "2026-12-19T15:00:00Z")
            self.assertEqual(detail_doc["updatedAt"], "2026-12-19T15:01:00Z")
            self.assertIn("## 功能特性", detail_doc["detailDescription"])
            self.assertEqual(detail_doc["highlights"], ["离线运行", "支持图片"])

            if sync_store.HAS_PILLOW:
                self.assertEqual(fallback_icon, "clip.webp")
                self.assertTrue((icons_dir / "clip.webp").exists())
                with sync_store.Image.open(icons_dir / "clip.webp") as ic:
                    self.assertLessEqual(max(ic.size), 128)

                self.assertEqual(active_media, {"shot-1.webp", "shot-1-thumb.webp"})
                self.assertEqual(
                    detail_doc["screenshots"],
                    ["https://raw.githubusercontent.com/taolito/lukit-store/main/assets/media/clip/shot-1.webp"],
                )
                self.assertEqual(
                    detail_doc["screenshotThumbs"],
                    ["https://raw.githubusercontent.com/taolito/lukit-store/main/assets/media/clip/shot-1-thumb.webp"],
                )
                with sync_store.Image.open(media_dir / "clip" / "shot-1.webp") as full_img:
                    self.assertEqual(full_img.size[0], 1440)
                with sync_store.Image.open(media_dir / "clip" / "shot-1-thumb.webp") as th_img:
                    self.assertEqual(th_img.size[0], 640)

            # 第二次同步：命中 .sync-state.json 缓存与 mediaCache，零下载调用，但下载量更新为 60
            releases2 = json.loads(json.dumps(releases))
            releases2[0]["assets"][0]["download_count"] = 60
            client2 = FakeGitHubClient(
                repo_info,
                releases2,
                {zip_url: zbytes, shot_url: shot_png},
                reachable_urls=set(),
            )
            list_entry2, detail_doc2, _, downloaded2, _, _ = sync_store.sync_single_plugin(
                reg_item,
                client2,
                state_entry=state_entry,
                icons_dir=icons_dir,
                media_dir=media_dir,
                store_repo="taolito/lukit-store",
                store_branch="main",
            )
            self.assertFalse(downloaded2)
            self.assertEqual(len(client2.download_calls), 0)
            self.assertEqual(list_entry2["downloads"], 60)
            self.assertEqual(detail_doc2["screenshots"], detail_doc["screenshots"])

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
                    }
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
        ]
        latest_rel, latest_asset, total_dl, latest_dl = sync_store.aggregate_releases(releases)
        self.assertEqual(latest_rel["tag_name"], "v1.2.0")
        self.assertEqual(latest_asset["id"], 200)
        self.assertEqual(total_dl, 435)
        self.assertEqual(latest_dl, 120)

    def test_store_payload_changed_ignores_timestamp_only_diff(self) -> None:
        old_doc = {
            "name": "Lukit 官方社区源",
            "schemaVersion": 3,
            "updatedAt": "2026-12-17T00:00:00Z",
            "pluginCount": 0,
            "totalDownloads": 0,
            "plugins": [],
        }
        new_doc = dict(old_doc, updatedAt="2026-12-18T00:00:00Z")
        self.assertFalse(sync_store.store_payload_changed(old_doc, new_doc))
        changed_doc = dict(new_doc, totalDownloads=10)
        self.assertTrue(sync_store.store_payload_changed(old_doc, changed_doc))
        featured_doc = dict(new_doc, featured=["clip"])
        self.assertTrue(sync_store.store_payload_changed(old_doc, featured_doc))

    def test_validate_registry_featured_and_listed_at(self) -> None:
        valid_reg = {
            "name": "Test Store",
            "featured": ["b-plugin", "a-plugin"],
            "plugins": [
                {
                    "id": "a-plugin",
                    "repo": "taolito/a",
                    "listedAt": "2026-12-20T00:00:00Z",
                },
                {
                    "id": "b-plugin",
                    "repo": "taolito/b",
                    "featured": True,
                },
            ],
        }
        sync_store.validate_registry(valid_reg)
        self.assertEqual(
            sync_store.extract_featured_ids(valid_reg, {"a-plugin", "b-plugin"}),
            ["b-plugin", "a-plugin"],
        )

        bad_featured = dict(valid_reg, featured=["not-exist"])
        with self.assertRaises(sync_store.SyncError):
            sync_store.validate_registry(bad_featured)

        bad_listed_at = {
            "name": "Test Store",
            "plugins": [{"id": "a-plugin", "repo": "taolito/a", "listedAt": "not-a-date"}],
        }
        with self.assertRaises(sync_store.SyncError):
            sync_store.validate_registry(bad_listed_at)

    def test_listed_at_persists_across_releases(self) -> None:
        releases = [
            {
                "tag_name": "v1.1.0",
                "draft": False,
                "prerelease": False,
                "published_at": "2026-12-26T10:00:00Z",
                "assets": [],
            },
            {
                "tag_name": "v1.0.0",
                "draft": False,
                "prerelease": False,
                "published_at": "2026-12-20T08:00:00Z",
                "assets": [],
            },
        ]
        self.assertEqual(
            sync_store.resolve_earliest_release_time(releases),
            "2026-12-20T08:00:00Z",
        )

    def test_monorepo_shared_repo_path_tag_prefix_and_cache(self) -> None:
        reg = {
            "name": "Monorepo Test",
            "plugins": [
                {
                    "id": "calc",
                    "repo": "taolito/lukit-plugins",
                    "path": "plugins/calc",
                    "tagPrefix": "calc-v",
                    "assetPattern": "calc-v*.zip",
                    "legacyDownloads": 10,
                },
                {
                    "id": "codec",
                    "repo": "taolito/lukit-plugins",
                    "path": "plugins/codec",
                    "tagPrefix": "codec-v",
                    "assetPattern": "codec-v*.zip",
                },
            ],
        }
        sync_store.validate_registry(reg)

        dup_path = {
            "name": "Dup Path",
            "plugins": [
                {"id": "a", "repo": "taolito/mono", "path": "plugins/a", "tagPrefix": "a-v"},
                {"id": "b", "repo": "taolito/mono", "path": "plugins/a", "tagPrefix": "b-v"},
            ],
        }
        with self.assertRaises(sync_store.SyncError):
            sync_store.validate_registry(dup_path)

        dup_target = {
            "name": "Dup Target",
            "plugins": [
                {"id": "a", "repo": "taolito/mono"},
                {"id": "b", "repo": "taolito/mono"},
            ],
        }
        with self.assertRaises(sync_store.SyncError):
            sync_store.validate_registry(dup_target)

        calc_zip = make_zip(
            {
                "manifest.json": json.dumps(
                    {
                        "id": "calc",
                        "name": "计算器",
                        "version": "1.0.0",
                        "icon": "icon.svg",
                        "screenshots": ["screenshots/p1.png"],
                    }
                ),
                "icon.svg": "<svg/>",
            }
        )
        codec_zip = make_zip(
            {
                "manifest.json": json.dumps(
                    {
                        "id": "codec",
                        "name": "编解码",
                        "version": "2.0.0",
                        "icon": "icon.svg",
                    }
                ),
                "icon.svg": "<svg/>",
            }
        )

        class CountingClient(FakeGitHubClient):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self.repo_calls = 0
                self.release_calls = 0

            def fetch_repo(self, repo: str) -> dict:
                self.repo_calls += 1
                return super().fetch_repo(repo)

            def fetch_all_releases(self, repo: str) -> list[dict]:
                self.release_calls += 1
                return super().fetch_all_releases(repo)

        releases = [
            {
                "tag_name": "calc-v1.0.0",
                "draft": False,
                "prerelease": False,
                "published_at": "2026-12-22T00:00:00Z",
                "html_url": "https://github.com/taolito/lukit-plugins/releases/tag/calc-v1.0.0",
                "assets": [
                    {
                        "id": 1,
                        "name": "calc-v1.0.0.zip",
                        "updated_at": "2026-12-22T00:00:00Z",
                        "download_count": 5,
                        "browser_download_url": "https://example.com/calc-v1.0.0.zip",
                    }
                ],
            },
            {
                "tag_name": "codec-v2.0.0",
                "draft": False,
                "prerelease": False,
                "published_at": "2026-12-28T00:00:00Z",
                "html_url": "https://github.com/taolito/lukit-plugins/releases/tag/codec-v2.0.0",
                "assets": [
                    {
                        "id": 2,
                        "name": "codec-v2.0.0.zip",
                        "updated_at": "2026-12-28T00:00:00Z",
                        "download_count": 7,
                        "browser_download_url": "https://example.com/codec-v2.0.0.zip",
                    }
                ],
            },
        ]
        client = CountingClient(
            repo_info={
                "html_url": "https://github.com/taolito/lukit-plugins",
                "default_branch": "main",
                "owner": {"login": "taolito"},
                "stargazers_count": 42,
            },
            releases=releases,
            binary_map={
                "https://example.com/calc-v1.0.0.zip": calc_zip,
                "https://example.com/codec-v2.0.0.zip": codec_zip,
            },
            reachable_urls={
                "https://raw.githubusercontent.com/taolito/lukit-plugins/calc-v1.0.0/plugins/calc/icon.svg",
                "https://raw.githubusercontent.com/taolito/lukit-plugins/codec-v2.0.0/plugins/codec/icon.svg",
            },
        )
        repo_cache: dict = {}
        with tempfile.TemporaryDirectory() as tmp:
            icons_dir = Path(tmp) / "icons"
            media_dir = Path(tmp) / "media"
            calc_entry, calc_detail, _, _, _, _ = sync_store.sync_single_plugin(
                reg["plugins"][0],
                client=client,
                state_entry=None,
                repo_cache=repo_cache,
                icons_dir=icons_dir,
                media_dir=media_dir,
                optimize_media=False,
            )
            codec_entry, _, _, _, _, _ = sync_store.sync_single_plugin(
                reg["plugins"][1],
                client=client,
                state_entry=None,
                repo_cache=repo_cache,
                icons_dir=icons_dir,
                media_dir=media_dir,
                optimize_media=False,
            )

        self.assertEqual(client.repo_calls, 1)
        self.assertEqual(client.release_calls, 1)
        self.assertEqual(calc_entry["downloads"], 15)
        self.assertEqual(calc_entry["listedAt"], "2026-12-22T00:00:00Z")
        self.assertEqual(codec_entry["listedAt"], "2026-12-28T00:00:00Z")
        self.assertEqual(
            calc_entry["iconUrl"],
            "https://raw.githubusercontent.com/taolito/lukit-plugins/calc-v1.0.0/plugins/calc/icon.svg",
        )
        self.assertEqual(
            calc_detail["screenshots"],
            ["https://raw.githubusercontent.com/taolito/lukit-plugins/calc-v1.0.0/plugins/calc/screenshots/p1.png"],
        )
        self.assertEqual(
            codec_entry["homepage"],
            "https://github.com/taolito/lukit-plugins/tree/main/plugins/codec",
        )


if __name__ == "__main__":
    unittest.main()
