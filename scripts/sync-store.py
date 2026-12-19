#!/usr/bin/env python3
"""Lukit 插件商店元数据聚合脚本（纯 Python 3 标准库，零外部依赖）。

职责：
1. 读取人工维护的 registry.json（仅记录插件 ID、独立 GitHub 仓库与可选覆盖字段）。
2. 通过 GitHub Releases API 拉取每个插件仓库的全部已发布 Release，统计所有历史版本插件包的总下载量（downloads）。
3. 定位最新正式版 Release 的插件 .zip 资产：
   - 若资产与现有 store.json 缓存一致（assetId + assetUpdatedAt + downloadUrl 未变，且无旧版 data: 图标），
     直接复用已校验的 sha256 与 manifest 元数据，避免定时同步重复下载 .zip 导致 GitHub 下载量虚增；
   - 若发现新版本或资产更新，则下载 .zip 计算真实 SHA-256，执行与 Lukit 客户端一致的安全校验
     （Zip Slip 防护、单文件 20 MB / 解压总计 50 MB / 最多 500 条目限制），并提取 manifest.json 元数据
     （含 icon/iconUrl、screenshots/previews、highlights、detailDescription）。
4. 图标一律以轻量化 URL 路径写入 store.json（不写 Base64 Data URL）：
   - 优先使用源插件仓库的 raw.githubusercontent.com/{repo}/{tag}/{icon}（通过 HEAD 探测可达性）；
   - 若源仓库路径不可达（如构建产物目录与源码目录不一致导致 404），自动从 .zip 提取图标文件落盘至
     本仓库 assets/icons/<id><ext>，并在 store.json 中指向本仓库 raw URL。
5. 输出与 Lukit 客户端完全兼容的 store.json（无实质变更时不改动 updatedAt，避免产生无意义 commit）。
"""

from __future__ import annotations

import argparse
import fnmatch
import hashlib
import io
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_REGISTRY_PATH = ROOT / "registry.json"
DEFAULT_STORE_PATH = ROOT / "store.json"
DEFAULT_ICONS_DIR = ROOT / "assets" / "icons"
DEFAULT_STORE_REPO = os.environ.get("GITHUB_REPOSITORY") or "taolito/lukit-store"
DEFAULT_STORE_BRANCH = "main"

GITHUB_API_BASE = "https://api.github.com"
USER_AGENT = "lukit-store-sync/2.2"

# 与 Lukit src-tauri/src/store/mod.rs 保持完全一致的安全阈值
MAX_ZIP_ENTRIES = 500
MAX_SINGLE_FILE_BYTES = 20 * 1024 * 1024
MAX_TOTAL_EXTRACTED_BYTES = 50 * 1024 * 1024

# 兜底提取到 assets/icons/ 的单图标体积上限
MAX_FALLBACK_ICON_BYTES = 512 * 1024
MAX_SCREENSHOTS = 10
MAX_HIGHLIGHTS = 12

ALLOWED_ICON_EXTENSIONS = {".svg", ".png", ".webp", ".jpg", ".jpeg", ".gif", ".ico"}

ALLOWED_CATEGORIES = {"dev", "productivity", "design"}
REPO_PATTERN = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
SHA256_PATTERN = re.compile(r"^[0-9a-f]{64}$")


class SyncError(Exception):
    """插件元数据同步或校验失败。"""


def validate_plugin_id(plugin_id: str) -> None:
    """与 Lukit src-tauri/src/plugin/manifest.rs::validate_plugin_id 一致。"""
    if (
        not isinstance(plugin_id, str)
        or not plugin_id
        or len(plugin_id) > 64
        or plugin_id.startswith(".")
        or ".." in plugin_id
        or not all(c.isascii() and (c.isalnum() or c in "-_.") for c in plugin_id)
    ):
        raise SyncError(f"非法的插件 ID: {plugin_id!r}")


def format_size(num_bytes: int) -> str:
    if num_bytes < 1024:
        return f"{num_bytes} B"
    kb = num_bytes / 1024
    if kb < 1024:
        return f"{kb:.1f} KB" if kb < 10 else f"{round(kb)} KB"
    mb = kb / 1024
    return f"{mb:.2f} MB" if mb < 10 else f"{mb:.1f} MB"


def dedup_preserve_order(items: list[Any], limit: int | None = None) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for item in items:
        if not isinstance(item, str):
            continue
        cleaned = item.strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            result.append(cleaned)
            if limit is not None and len(result) >= limit:
                break
    return result


def is_safe_zip_member(name: str) -> bool:
    """拒绝绝对路径、Windows 盘符、反斜杠穿越与 .. 路径穿越（Zip Slip 防护）。"""
    if not name or "\\" in name:
        return False
    p = PurePosixPath(name)
    if p.is_absolute():
        return False
    if any(part in ("..", "") for part in p.parts):
        return False
    if p.parts and ":" in p.parts[0]:
        return False
    return True


def normalize_relative_asset_path(raw_path: str) -> str:
    """规范化并校验仓库/包内相对路径（拒绝路径穿越与危险协议）。"""
    cleaned = raw_path.strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    if not cleaned or not is_safe_zip_member(cleaned):
        raise SyncError(f"非法的资源相对路径: {raw_path!r}")
    return cleaned


def build_raw_github_url(repo: str, ref: str, rel_path: str) -> str:
    safe_rel = normalize_relative_asset_path(rel_path)
    encoded_ref = urllib.parse.quote(ref, safe="/")
    encoded_path = urllib.parse.quote(safe_rel, safe="/")
    return f"https://raw.githubusercontent.com/{repo}/{encoded_ref}/{encoded_path}"


def resolve_media_url(
    raw_value: str,
    repo: str,
    ref: str,
    *,
    field_name: str = "url",
) -> str:
    """解析媒体地址：仅允许 https:// 或安全相对路径（自动转为 raw.githubusercontent.com URL），拒绝 data:/http:/javascript:/file:。"""
    val = raw_value.strip()
    if not val:
        raise SyncError(f"{field_name} 不能为空")

    lower = val.lower()
    if lower.startswith("https://"):
        parsed = urllib.parse.urlparse(val)
        if not parsed.netloc:
            raise SyncError(f"{field_name} 缺少有效主机名: {val!r}")
        return val

    if "://" in val or lower.startswith(("javascript:", "file:", "http:", "data:")):
        raise SyncError(f"{field_name} 使用了不受支持或不安全的协议: {val!r}")

    return build_raw_github_url(repo, ref, val)


def resolve_screenshots_list(
    raw_items: list[Any],
    repo: str,
    ref: str,
) -> list[str]:
    resolved: list[str] = []
    seen: set[str] = set()
    for item in raw_items:
        if not isinstance(item, str) or not item.strip():
            continue
        url = resolve_media_url(item, repo, ref, field_name="screenshots")
        if url not in seen:
            seen.add(url)
            resolved.append(url)
            if len(resolved) >= MAX_SCREENSHOTS:
                break
    return resolved


def try_extract_zip_icon(
    zf: zipfile.ZipFile,
    root_prefix: str,
    rel_icon_path: str,
    file_name_set: set[str],
) -> tuple[str, bytes] | None:
    """从插件包内提取图标原始字节及规范扩展名，用于源仓库 raw 链接 404 时兜底落盘到 assets/icons/。"""
    safe_rel = normalize_relative_asset_path(rel_icon_path)
    ext = PurePosixPath(safe_rel).suffix.lower()
    if ext not in ALLOWED_ICON_EXTENSIONS:
        return None

    member = f"{root_prefix}{safe_rel}"
    if member not in file_name_set:
        return None

    info = zf.getinfo(member)
    if info.file_size == 0 or info.file_size > MAX_FALLBACK_ICON_BYTES:
        return None

    raw_bytes = zf.read(member)
    if not raw_bytes or len(raw_bytes) > MAX_FALLBACK_ICON_BYTES:
        return None

    return ext, raw_bytes


def inspect_plugin_zip(zip_bytes: bytes, expected_plugin_id: str) -> dict[str, Any]:
    """校验插件 .zip 安全性并提取 manifest.json 元数据（含图标路径/原始字节、预览图、亮点、富文本介绍）与真实 SHA-256。"""
    validate_plugin_id(expected_plugin_id)
    sha256_hex = hashlib.sha256(zip_bytes).hexdigest()

    try:
        zf = zipfile.ZipFile(io.BytesIO(zip_bytes), "r")
    except zipfile.BadZipFile as exc:
        raise SyncError(f"下载的文件不是有效的 ZIP 归档: {exc}") from exc

    with zf:
        infos = zf.infolist()
        if len(infos) > MAX_ZIP_ENTRIES:
            raise SyncError(
                f"插件包条目数 ({len(infos)}) 超过安全上限 ({MAX_ZIP_ENTRIES})"
            )

        total_extracted = 0
        file_names: list[str] = []
        for info in infos:
            member_name = info.filename
            # 目录条目以 / 结尾，去除尾部斜杠后再做安全路径校验
            trimmed = member_name.rstrip("/")
            if trimmed and not is_safe_zip_member(trimmed):
                raise SyncError(f"检测到非法路径条目（Zip Slip 防护）: {member_name!r}")

            if info.file_size > MAX_SINGLE_FILE_BYTES:
                raise SyncError(
                    f"单文件 {member_name!r} 体积 ({info.file_size} B) 超出 20 MB 上限"
                )
            total_extracted += info.file_size
            if total_extracted > MAX_TOTAL_EXTRACTED_BYTES:
                raise SyncError("插件包解压后总体积超出 50 MB 上限")

            if not info.is_dir():
                file_names.append(member_name)

        file_name_set = set(file_names)

        # 支持根目录直接放 manifest.json，或单层子目录包裹 manifest.json（与 Lukit resolve_extracted_root 一致）
        manifest_member: str | None = None
        root_prefix = ""
        if "manifest.json" in file_name_set:
            manifest_member = "manifest.json"
            root_prefix = ""
        else:
            top_levels = {PurePosixPath(name).parts[0] for name in file_names if name}
            if len(top_levels) == 1:
                only_dir = next(iter(top_levels))
                candidate = f"{only_dir}/manifest.json"
                if candidate in file_name_set:
                    manifest_member = candidate
                    root_prefix = f"{only_dir}/"

        if manifest_member is None:
            raise SyncError("插件包根目录（或单层子目录）未找到 manifest.json")

        try:
            manifest_raw = zf.read(manifest_member).decode("utf-8")
            manifest = json.loads(manifest_raw)
        except Exception as exc:
            raise SyncError(f"manifest.json 解析失败: {exc}") from exc

        if not isinstance(manifest, dict):
            raise SyncError("manifest.json 根节点必须为 JSON 对象")

        manifest_id = manifest.get("id")
        if manifest_id != expected_plugin_id:
            raise SyncError(
                f"manifest.id ({manifest_id!r}) 与 registry.json 中声明的 id ({expected_plugin_id!r}) 不一致"
            )

        name = str(manifest.get("name") or "").strip()
        version = str(manifest.get("version") or "").strip()
        if not name or not version:
            raise SyncError("manifest.json 缺少必填字段 name 或 version")

        permissions = dedup_preserve_order(
            manifest.get("permissions") if isinstance(manifest.get("permissions"), list) else []
        )

        cmds: list[str] = []
        regex_cmds: list[str] = []
        features = manifest.get("features")
        if isinstance(features, list):
            for feat in features:
                if not isinstance(feat, dict):
                    continue
                if isinstance(feat.get("cmds"), list):
                    cmds.extend(feat["cmds"])
                raw_regex = feat.get("regexCmds")
                if not isinstance(raw_regex, list):
                    raw_regex = feat.get("matchRegex")
                if isinstance(raw_regex, list):
                    regex_cmds.extend(raw_regex)

        # 提取图标声明：兼容 manifest.iconUrl / manifest.icon；若为相对路径同时保留包内原始字节供 404 时兜底
        raw_icon = manifest.get("iconUrl")
        if not isinstance(raw_icon, str) or not raw_icon.strip():
            raw_icon = manifest.get("icon")

        manifest_icon_ref: str | None = None
        zip_icon_asset: tuple[str, bytes] | None = None
        if isinstance(raw_icon, str) and raw_icon.strip():
            icon_str = raw_icon.strip()
            icon_lower = icon_str.lower()
            if icon_lower.startswith("https://"):
                manifest_icon_ref = icon_str
            elif "://" not in icon_str and not icon_lower.startswith(("javascript:", "file:", "http:", "data:")):
                manifest_icon_ref = normalize_relative_asset_path(icon_str)
                zip_icon_asset = try_extract_zip_icon(zf, root_prefix, manifest_icon_ref, file_name_set)
            else:
                raise SyncError(f"manifest 图标地址使用了不受支持或不安全的协议: {icon_str!r}")

        # 提取预览图：兼容 manifest.screenshots / manifest.previews
        raw_screenshots = manifest.get("screenshots")
        if not isinstance(raw_screenshots, list):
            raw_screenshots = manifest.get("previews")
        manifest_screenshots = (
            dedup_preserve_order(raw_screenshots, limit=MAX_SCREENSHOTS)
            if isinstance(raw_screenshots, list)
            else []
        )

        # 提取核心亮点与多行 Markdown 详细介绍
        raw_highlights = manifest.get("highlights")
        manifest_highlights = (
            dedup_preserve_order(raw_highlights, limit=MAX_HIGHLIGHTS)
            if isinstance(raw_highlights, list)
            else []
        )

        raw_detail = manifest.get("detailDescription")
        manifest_detail = (
            raw_detail.strip()
            if isinstance(raw_detail, str) and raw_detail.strip()
            else None
        )

    return {
        "id": manifest_id,
        "name": name,
        "version": version,
        "description": str(manifest.get("description") or "").strip(),
        "author": str(manifest.get("author") or "").strip(),
        "permissions": permissions,
        "cmds": dedup_preserve_order(cmds),
        "regexCmds": dedup_preserve_order(regex_cmds),
        "iconUrl": manifest_icon_ref,
        "zipIconAsset": zip_icon_asset,
        "screenshots": manifest_screenshots,
        "highlights": manifest_highlights,
        "detailDescription": manifest_detail,
        "sha256": sha256_hex,
        "size": format_size(len(zip_bytes)),
        "sizeBytes": len(zip_bytes),
    }


def match_release_assets(assets: list[dict[str, Any]], pattern: str) -> list[dict[str, Any]]:
    matched: list[dict[str, Any]] = []
    for asset in assets:
        if not isinstance(asset, dict):
            continue
        name = str(asset.get("name") or "")
        if not name.lower().endswith(".zip"):
            continue
        if fnmatch.fnmatch(name, pattern):
            matched.append(asset)
    return matched


def aggregate_releases(
    releases: list[dict[str, Any]],
    asset_pattern: str = "*.zip",
    include_prerelease: bool = False,
) -> tuple[dict[str, Any], dict[str, Any], int, int]:
    """从全部 Releases 中筛选最新版本插件包，并统计全历史版本总下载量。

    返回: (latest_release, latest_asset, total_downloads, latest_release_downloads)
    """
    published = [r for r in releases if isinstance(r, dict) and not r.get("draft")]
    total_downloads = 0
    latest_release: dict[str, Any] | None = None
    latest_asset: dict[str, Any] | None = None
    latest_release_downloads = 0

    # 按发布时间倒序排列，确保首个符合条件的就是最新版本
    def sort_key(rel: dict[str, Any]) -> str:
        return str(rel.get("published_at") or rel.get("created_at") or "")

    for rel in sorted(published, key=sort_key, reverse=True):
        assets = rel.get("assets") if isinstance(rel.get("assets"), list) else []
        matched = match_release_assets(assets, asset_pattern)
        rel_downloads = sum(int(a.get("download_count") or 0) for a in matched)
        total_downloads += rel_downloads

        if latest_release is None:
            if rel.get("prerelease") and not include_prerelease:
                continue
            if matched:
                # 若同一 Release 存在多个匹配 zip，按名称排序取稳定首个
                matched_sorted = sorted(matched, key=lambda a: str(a.get("name") or ""))
                latest_release = rel
                latest_asset = matched_sorted[0]
                latest_release_downloads = rel_downloads

    if latest_release is None or latest_asset is None:
        raise SyncError(
            f"未找到包含匹配资产 ({asset_pattern}) 的已发布 Release"
        )

    return latest_release, latest_asset, total_downloads, latest_release_downloads


@dataclass
class GitHubClient:
    token: str | None = None
    timeout: int = 30

    def _headers(self, accept: str = "application/vnd.github+json") -> dict[str, str]:
        headers = {
            "Accept": accept,
            "User-Agent": USER_AGENT,
            "X-GitHub-Api-Version": "2022-11-28",
        }
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        return headers

    def get_json(self, url: str) -> tuple[Any, dict[str, str]]:
        req = urllib.request.Request(url, headers=self._headers())
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read().decode("utf-8")
                headers = {k.lower(): v for k, v in resp.headers.items()}
                return json.loads(raw), headers
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")[:300]
            raise SyncError(f"GitHub API HTTP {exc.code} ({url}): {body}") from exc
        except urllib.error.URLError as exc:
            raise SyncError(f"GitHub API 请求失败 ({url}): {exc}") from exc

    def download_bytes(self, url: str) -> bytes:
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": USER_AGENT,
                "Accept": "application/octet-stream",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=max(self.timeout, 60)) as resp:
                data = resp.read(MAX_TOTAL_EXTRACTED_BYTES + 1)
                if len(data) > MAX_TOTAL_EXTRACTED_BYTES:
                    raise SyncError("插件 .zip 压缩包体积超出 50 MB 上限")
                return data
        except urllib.error.HTTPError as exc:
            raise SyncError(f"下载插件包失败 HTTP {exc.code} ({url})") from exc
        except urllib.error.URLError as exc:
            raise SyncError(f"下载插件包网络异常 ({url}): {exc}") from exc

    def url_exists(self, url: str) -> bool:
        """通过 HTTP HEAD 探测远程资源是否存在（2xx 返回 True，404/异常返回 False）。"""
        req = urllib.request.Request(
            url,
            method="HEAD",
            headers={"User-Agent": USER_AGENT},
        )
        try:
            with urllib.request.urlopen(req, timeout=min(self.timeout, 15)) as resp:
                return 200 <= resp.status < 300
        except urllib.error.HTTPError as exc:
            if exc.code == 405:
                # 某些节点不支持 HEAD 时用 Range GET 探测 1 字节
                get_req = urllib.request.Request(
                    url,
                    headers={"User-Agent": USER_AGENT, "Range": "bytes=0-0"},
                )
                try:
                    with urllib.request.urlopen(get_req, timeout=min(self.timeout, 15)) as resp:
                        return 200 <= resp.status < 300
                except Exception:
                    return False
            return False
        except urllib.error.URLError:
            return False

    def fetch_repo(self, repo: str) -> dict[str, Any]:
        data, _ = self.get_json(f"{GITHUB_API_BASE}/repos/{repo}")
        if not isinstance(data, dict):
            raise SyncError(f"仓库接口返回格式异常: {repo}")
        return data

    def fetch_all_releases(self, repo: str) -> list[dict[str, Any]]:
        releases: list[dict[str, Any]] = []
        next_url: str | None = (
            f"{GITHUB_API_BASE}/repos/{repo}/releases?per_page=100&page=1"
        )
        while next_url:
            page_data, headers = self.get_json(next_url)
            if not isinstance(page_data, list):
                raise SyncError(f"Releases 接口返回格式异常: {repo}")
            releases.extend(page_data)
            next_url = _parse_next_link(headers.get("link"))
        return releases


def _parse_next_link(link_header: str | None) -> str | None:
    if not link_header:
        return None
    for part in link_header.split(","):
        segments = [s.strip() for s in part.split(";")]
        if len(segments) >= 2 and segments[1] == 'rel="next"':
            url = segments[0]
            if url.startswith("<") and url.endswith(">"):
                return url[1:-1]
    return None


def validate_registry(registry: Any) -> list[dict[str, Any]]:
    if not isinstance(registry, dict):
        raise SyncError("registry.json 根节点必须为 JSON 对象")
    if not isinstance(registry.get("name"), str) or not registry["name"].strip():
        raise SyncError("registry.json 缺少有效的 name 字段")
    plugins = registry.get("plugins")
    if not isinstance(plugins, list):
        raise SyncError("registry.json 缺少 plugins 数组")

    seen_ids: set[str] = set()
    seen_repos: set[str] = set()
    validated: list[dict[str, Any]] = []

    for idx, item in enumerate(plugins):
        if not isinstance(item, dict):
            raise SyncError(f"registry.json plugins[{idx}] 必须为对象")
        plugin_id = item.get("id")
        repo = item.get("repo")
        validate_plugin_id(plugin_id)

        if not isinstance(repo, str) or not REPO_PATTERN.match(repo):
            raise SyncError(f"插件 {plugin_id} 的 repo 格式非法: {repo!r}（应为 owner/repo）")

        if plugin_id in seen_ids:
            raise SyncError(f"registry.json 中存在重复的插件 ID: {plugin_id}")
        seen_ids.add(plugin_id)

        repo_lower = repo.lower()
        if repo_lower in seen_repos:
            raise SyncError(f"registry.json 中存在重复的仓库: {repo}")
        seen_repos.add(repo_lower)

        category = item.get("category")
        if category is not None and category not in ALLOWED_CATEGORIES:
            raise SyncError(
                f"插件 {plugin_id} 的 category ({category!r}) 不在允许列表 {sorted(ALLOWED_CATEGORIES)} 中"
            )

        icon_url = item.get("iconUrl")
        if icon_url is not None and (not isinstance(icon_url, str) or not icon_url.strip()):
            raise SyncError(f"插件 {plugin_id} 的 iconUrl 必须为非空字符串")

        screenshots = item.get("screenshots")
        if screenshots is not None:
            if not isinstance(screenshots, list) or not all(
                isinstance(s, str) and s.strip() for s in screenshots
            ):
                raise SyncError(f"插件 {plugin_id} 的 screenshots 必须为非空字符串数组")

        highlights = item.get("highlights")
        if highlights is not None:
            if not isinstance(highlights, list) or not all(
                isinstance(h, str) and h.strip() for h in highlights
            ):
                raise SyncError(f"插件 {plugin_id} 的 highlights 必须为非空字符串数组")

        validated.append(item)

    return validated


def can_reuse_cached_package(
    cached: dict[str, Any] | None,
    latest_asset: dict[str, Any],
    force_download: bool,
) -> bool:
    if force_download or not isinstance(cached, dict):
        return False
    # 若旧缓存中使用了 Base64 data: 图标，强制刷新一次以自动迁移为 URL 路径
    cached_icon = str(cached.get("iconUrl") or "")
    if cached_icon.lower().startswith("data:"):
        return False
    asset_id = latest_asset.get("id")
    asset_updated = latest_asset.get("updated_at")
    download_url = latest_asset.get("browser_download_url")
    sha256 = str(cached.get("sha256") or "")
    return (
        cached.get("assetId") == asset_id
        and cached.get("assetUpdatedAt") == asset_updated
        and cached.get("downloadUrl") == download_url
        and bool(SHA256_PATTERN.match(sha256))
        and bool(cached.get("name"))
        and bool(cached.get("version"))
    )


def resolve_plugin_icon_url(
    *,
    plugin_id: str,
    repo: str,
    media_ref: str,
    reg_icon_url: str | None,
    pkg_icon_ref: str | None,
    zip_icon_asset: tuple[str, bytes] | None,
    client: GitHubClient,
    icons_dir: Path,
    store_repo: str,
    store_branch: str,
    write_assets: bool,
) -> tuple[str | None, str | None]:
    """方案 1 图标解析：优先源仓库 raw URL，若 404 则将包内图标落盘至 assets/icons/<id><ext>。

    返回: (resolved_icon_url, fallback_icon_filename_or_None)
    """
    # 1. registry.json 显式指定优先
    if reg_icon_url:
        return (
            resolve_media_url(reg_icon_url, repo, media_ref, field_name="iconUrl"),
            None,
        )

    if not pkg_icon_ref:
        return None, None

    # 2. 已是完整 https:// URL（含缓存复用场景）
    if pkg_icon_ref.lower().startswith("https://"):
        url = resolve_media_url(pkg_icon_ref, repo, media_ref, field_name="iconUrl")
        # 若复用缓存中的本仓库兜底图标 URL，记录对应文件名避免被误清理
        prefix = f"https://raw.githubusercontent.com/{store_repo}/{store_branch}/assets/icons/"
        if url.startswith(prefix):
            fname = urllib.parse.unquote(url[len(prefix):])
            return url, fname
        return url, None

    # 3. 相对路径：优先探测源插件仓库 raw.githubusercontent.com/{repo}/{ref}/{rel_path}
    candidate_url = build_raw_github_url(repo, media_ref, pkg_icon_ref)
    if client.url_exists(candidate_url):
        return candidate_url, None

    # 4. 源仓库路径不可达（例如构建产物目录与源码目录不一致）-> 兜底提取包内图标落盘到 assets/icons/
    if zip_icon_asset is not None:
        ext, raw_bytes = zip_icon_asset
        filename = f"{plugin_id}{ext}"
        if write_assets:
            icons_dir.mkdir(parents=True, exist_ok=True)
            target_path = icons_dir / filename
            if not target_path.exists() or target_path.read_bytes() != raw_bytes:
                target_path.write_bytes(raw_bytes)
        fallback_url = build_raw_github_url(
            store_repo, store_branch, f"assets/icons/{filename}"
        )
        return fallback_url, filename

    # 若包内也没有对应文件，仍回退到源仓库候选 URL（客户端加载失败会自动降级为内置图标）
    return candidate_url, None


def sync_single_plugin(
    reg_item: dict[str, Any],
    client: GitHubClient,
    cached_entry: dict[str, Any] | None,
    force_download: bool = False,
    *,
    icons_dir: Path = DEFAULT_ICONS_DIR,
    store_repo: str = DEFAULT_STORE_REPO,
    store_branch: str = DEFAULT_STORE_BRANCH,
    write_assets: bool = True,
) -> tuple[dict[str, Any], bool, str | None]:
    """同步单个插件元数据。返回 (store_entry, downloaded_zip, fallback_icon_filename)。"""
    plugin_id: str = reg_item["id"]
    repo: str = reg_item["repo"]
    asset_pattern: str = str(reg_item.get("assetPattern") or "*.zip")
    include_prerelease: bool = bool(reg_item.get("includePrerelease", False))

    repo_info = client.fetch_repo(repo)
    releases = client.fetch_all_releases(repo)
    latest_release, latest_asset, total_downloads, latest_downloads = aggregate_releases(
        releases,
        asset_pattern=asset_pattern,
        include_prerelease=include_prerelease,
    )

    download_url = str(latest_asset.get("browser_download_url") or "")
    if not download_url.startswith("https://"):
        raise SyncError(f"插件 {plugin_id} 的资产下载地址无效: {download_url!r}")

    release_tag = str(latest_release.get("tag_name") or "").strip()
    media_ref = release_tag or str(repo_info.get("default_branch") or "main")

    downloaded = False
    if can_reuse_cached_package(cached_entry, latest_asset, force_download):
        assert cached_entry is not None
        pkg_meta = {
            "name": cached_entry["name"],
            "version": cached_entry["version"],
            "description": cached_entry.get("description", ""),
            "author": cached_entry.get("author", ""),
            "permissions": cached_entry.get("permissions", []),
            "cmds": cached_entry.get("cmds", []),
            "regexCmds": cached_entry.get("regexCmds", []),
            "iconUrl": cached_entry.get("iconUrl"),
            "zipIconAsset": None,
            "screenshots": cached_entry.get("screenshots", []),
            "highlights": cached_entry.get("highlights", []),
            "detailDescription": cached_entry.get("detailDescription"),
            "sha256": cached_entry["sha256"],
            "size": cached_entry.get("size") or format_size(int(latest_asset.get("size") or 0)),
        }
    else:
        zip_bytes = client.download_bytes(download_url)
        pkg_meta = inspect_plugin_zip(zip_bytes, expected_plugin_id=plugin_id)
        downloaded = True

    repo_html_url = str(repo_info.get("html_url") or f"https://github.com/{repo}")
    default_author = str((repo_info.get("owner") or {}).get("login") or repo.split("/")[0])
    author = str(reg_item.get("author") or pkg_meta["author"] or default_author).strip()
    description = pkg_meta["description"] or str(repo_info.get("description") or "").strip()

    # 图标解析（方案 1）：优先源仓库 raw URL，404 时兜底落盘 assets/icons/<id><ext>
    icon_url, fallback_icon_file = resolve_plugin_icon_url(
        plugin_id=plugin_id,
        repo=repo,
        media_ref=media_ref,
        reg_icon_url=reg_item.get("iconUrl"),
        pkg_icon_ref=pkg_meta.get("iconUrl"),
        zip_icon_asset=pkg_meta.get("zipIconAsset"),
        client=client,
        icons_dir=icons_dir,
        store_repo=store_repo,
        store_branch=store_branch,
        write_assets=write_assets,
    )

    # 预览图解析：registry.screenshots 优先，其次 manifest.screenshots / previews
    raw_screenshots = (
        reg_item["screenshots"]
        if isinstance(reg_item.get("screenshots"), list)
        else pkg_meta.get("screenshots") or []
    )
    screenshots = resolve_screenshots_list(raw_screenshots, repo, media_ref)

    # 核心亮点：registry.highlights 优先，其次 manifest.highlights
    raw_highlights = (
        reg_item["highlights"]
        if isinstance(reg_item.get("highlights"), list)
        else pkg_meta.get("highlights") or []
    )
    highlights = dedup_preserve_order(raw_highlights, limit=MAX_HIGHLIGHTS)

    # 富文本/多行功能介绍：registry.detailDescription 优先，其次 manifest.detailDescription
    raw_detail = reg_item.get("detailDescription") or pkg_meta.get("detailDescription")
    detail_description = (
        str(raw_detail).strip() if isinstance(raw_detail, str) and raw_detail.strip() else None
    )

    entry: dict[str, Any] = {
        "id": plugin_id,
        "name": pkg_meta["name"],
        "version": pkg_meta["version"],
        "description": description,
        "author": author,
        "downloadUrl": download_url,
        "sha256": pkg_meta["sha256"],
        "permissions": pkg_meta["permissions"],
        "size": pkg_meta["size"],
        "cmds": pkg_meta["cmds"],
        "regexCmds": pkg_meta["regexCmds"],
        "repo": repo,
        "repoUrl": repo_html_url,
        "homepage": str(reg_item.get("homepage") or repo_info.get("homepage") or repo_html_url),
        "releaseTag": release_tag,
        "releaseUrl": str(latest_release.get("html_url") or repo_html_url),
        "publishedAt": latest_release.get("published_at") or latest_release.get("created_at"),
        "downloads": total_downloads,
        "latestReleaseDownloads": latest_downloads,
        "stars": int(repo_info.get("stargazers_count") or 0),
        "assetId": latest_asset.get("id"),
        "assetUpdatedAt": latest_asset.get("updated_at"),
    }

    if reg_item.get("category"):
        entry["category"] = reg_item["category"]
    if icon_url:
        entry["iconUrl"] = icon_url
    if screenshots:
        entry["screenshots"] = screenshots
    if highlights:
        entry["highlights"] = highlights
    if detail_description:
        entry["detailDescription"] = detail_description

    return entry, downloaded, fallback_icon_file


def cleanup_unused_fallback_icons(icons_dir: Path, active_files: set[str]) -> None:
    if not icons_dir.is_dir():
        return
    for p in icons_dir.iterdir():
        if p.is_file() and p.name not in active_files:
            p.unlink()


def load_existing_store(store_path: Path) -> tuple[dict[str, Any] | None, dict[str, dict[str, Any]]]:
    if not store_path.exists():
        return None, {}
    try:
        doc = json.loads(store_path.read_text(encoding="utf-8"))
        plugins = doc.get("plugins") if isinstance(doc, dict) else []
        by_id = {
            p["id"]: p
            for p in plugins
            if isinstance(p, dict) and isinstance(p.get("id"), str)
        }
        return doc, by_id
    except Exception:
        return None, {}


def store_payload_changed(old_doc: dict[str, Any] | None, new_doc: dict[str, Any]) -> bool:
    if not isinstance(old_doc, dict):
        return True
    keys = ("name", "schemaVersion", "pluginCount", "totalDownloads", "plugins")
    return any(old_doc.get(k) != new_doc.get(k) for k in keys)


def write_step_summary(
    summary_path: Path,
    entries: list[dict[str, Any]],
    total_downloads: int,
    warnings: list[str],
    downloaded_ids: list[str],
) -> None:
    lines = [
        "### Lukit 插件商店元数据同步摘要",
        "",
        f"- 收录插件数：**{len(entries)}**",
        f"- 历史累计总下载量：**{total_downloads:,}**",
        f"- 本次新拉取并校验包：{', '.join(f'`{i}`' for i in downloaded_ids) if downloaded_ids else '无（全部命中缓存）'}",
        "",
    ]
    if entries:
        lines.extend(
            [
                "| 插件 ID | 名称 | 最新版本 | 总下载量 | 图标 | 预览图 | 仓库 |",
                "| :--- | :--- | :--- | ---: | :---: | ---: | :--- |",
            ]
        )
        for p in entries:
            has_icon = "✅" if p.get("iconUrl") else "—"
            shot_cnt = len(p.get("screenshots") or [])
            lines.append(
                f"| `{p['id']}` | {p['name']} | `{p['version']}` | {p.get('downloads', 0):,} | {has_icon} | {shot_cnt} | [{p['repo']}]({p['repoUrl']}) |"
            )
        lines.append("")
    if warnings:
        lines.append("#### 告警 / 回退项")
        for w in warnings:
            lines.append(f"- {w}")
        lines.append("")

    with open(summary_path, "a", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


def main() -> int:
    parser = argparse.ArgumentParser(
        description="从独立 GitHub 插件仓库聚合 Lukit store.json 元数据与总下载量"
    )
    parser.add_argument("--registry", type=Path, default=DEFAULT_REGISTRY_PATH)
    parser.add_argument("--output", type=Path, default=DEFAULT_STORE_PATH)
    parser.add_argument("--icons-dir", type=Path, default=DEFAULT_ICONS_DIR)
    parser.add_argument("--store-repo", default=DEFAULT_STORE_REPO)
    parser.add_argument("--store-branch", default=DEFAULT_STORE_BRANCH)
    parser.add_argument(
        "--validate-only",
        action="store_true",
        help="仅校验 registry.json 与远程插件包，不写入 store.json 或 assets/icons",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="严格模式：任一插件同步失败即返回非零退出码（用于 PR 校验）",
    )
    parser.add_argument(
        "--force-download",
        action="store_true",
        help="忽略缓存强制重新下载并校验所有插件 .zip（注意会增加 GitHub 下载计数）",
    )
    parser.add_argument(
        "--summary-file",
        type=Path,
        default=Path(os.environ["GITHUB_STEP_SUMMARY"])
        if os.environ.get("GITHUB_STEP_SUMMARY")
        else None,
        help="可选：将 Markdown 同步摘要追加写入指定文件",
    )
    args = parser.parse_args()

    try:
        registry_doc = json.loads(args.registry.read_text(encoding="utf-8"))
        reg_plugins = validate_registry(registry_doc)
    except Exception as exc:
        print(f"[ERROR] registry 校验失败: {exc}", file=sys.stderr)
        return 1

    old_doc, cached_by_id = load_existing_store(args.output)
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    client = GitHubClient(token=token)

    entries: list[dict[str, Any]] = []
    warnings: list[str] = []
    downloaded_ids: list[str] = []
    active_fallback_icons: set[str] = set()
    has_failure = False

    for reg_item in sorted(reg_plugins, key=lambda x: x["id"]):
        plugin_id = reg_item["id"]
        cached = cached_by_id.get(plugin_id)
        try:
            entry, downloaded, fallback_icon = sync_single_plugin(
                reg_item,
                client=client,
                cached_entry=cached,
                force_download=args.force_download or args.validate_only,
                icons_dir=args.icons_dir,
                store_repo=args.store_repo,
                store_branch=args.store_branch,
                write_assets=not args.validate_only,
            )
            entries.append(entry)
            if fallback_icon:
                active_fallback_icons.add(fallback_icon)
            if downloaded:
                downloaded_ids.append(plugin_id)
            mode_label = "downloaded+verified" if downloaded else "cached"
            print(
                f"[OK] {plugin_id}@{entry['version']} "
                f"downloads={entry['downloads']} "
                f"icon={'fallback' if fallback_icon else ('remote' if entry.get('iconUrl') else 'none')} "
                f"screenshots={len(entry.get('screenshots') or [])} ({mode_label})"
            )
        except Exception as exc:
            has_failure = True
            msg = f"{plugin_id} ({reg_item['repo']}): {exc}"
            print(f"[WARN] 同步失败 -> {msg}", file=sys.stderr)
            warnings.append(msg)
            if not args.strict and cached is not None:
                entries.append(cached)
                cached_url = str(cached.get("iconUrl") or "")
                prefix = f"https://raw.githubusercontent.com/{args.store_repo}/{args.store_branch}/assets/icons/"
                if cached_url.startswith(prefix):
                    active_fallback_icons.add(urllib.parse.unquote(cached_url[len(prefix):]))
                print(f"[INFO] 保留 {plugin_id} 的上次缓存条目", file=sys.stderr)

    if has_failure and args.strict:
        return 1

    if not args.validate_only:
        cleanup_unused_fallback_icons(args.icons_dir, active_fallback_icons)

    total_downloads = sum(int(e.get("downloads") or 0) for e in entries)
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    new_doc: dict[str, Any] = {
        "name": str(registry_doc["name"]).strip(),
        "schemaVersion": 2,
        "updatedAt": now_iso,
        "pluginCount": len(entries),
        "totalDownloads": total_downloads,
        "plugins": entries,
    }

    if not store_payload_changed(old_doc, new_doc):
        # 内容未变化时保留原有 updatedAt，避免产生无意义 commit
        new_doc["updatedAt"] = old_doc.get("updatedAt") if isinstance(old_doc, dict) else None
        print("[INFO] 插件元数据与下载量无变化，跳过更新时间戳。")
    elif not args.validate_only:
        args.output.write_text(
            json.dumps(new_doc, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        print(
            f"[DONE] 已写入 {args.output}：共 {len(entries)} 个插件，总下载量 {total_downloads}"
        )
    else:
        print(
            f"[DONE] 校验通过（validate-only）：共 {len(entries)} 个插件，总下载量 {total_downloads}"
        )

    if args.summary_file is not None:
        write_step_summary(
            args.summary_file,
            entries=entries,
            total_downloads=total_downloads,
            warnings=warnings,
            downloaded_ids=downloaded_ids,
        )

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
