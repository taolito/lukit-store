#!/usr/bin/env python3
"""Lukit 插件商店元数据聚合与静态资源优化脚本。

职责：
1. 读取人工维护的 registry.json（仅记录插件 ID、独立 GitHub 仓库与可选覆盖字段）。
2. 通过 GitHub Releases API 拉取每个插件仓库的全部已发布 Release，统计所有历史版本插件包的总下载量（downloads）。
3. 内部同步缓存与公开清单解耦（.sync-state.json）：
   - assetId / assetUpdatedAt / mediaCache 等仅用于同步去重的内部状态写入 .sync-state.json，不污染公开 store.json；
   - 资产未变时直接复用缓存，避免定时同步重复下载 .zip 导致 GitHub 下载量虚增。
4. 两级索引输出（清单瘦身 + 按需加载）：
   - store.json & store.min.json：仅包含列表页首屏所需轻量字段 + detailPath / detailUrl；
   - details/<id>.json：按插件拆分的详情元数据（detailDescription、highlights、screenshots、screenshotThumbs）。
5. 图标与预览图自动优化（纯 URL 路径，不写 Base64）：
   - 图标优先指向源仓库 raw URL（HEAD 探测可达），404 时兜底提取至 assets/icons/<id>.<ext>（光栅图自动缩至 <=128px WebP）；
   - 预览图在 Pillow 可用时自动压缩为分级 WebP：details 缩略图（<=640px）与灯箱大图（<=1440px）存至 assets/media/<id>/，
     并记录源 URL 缓存避免重复下载转码。
"""

from __future__ import annotations

import argparse
import fnmatch
import hashlib
import io
import json
import os
import re
import shutil
import sys
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any

try:
    from PIL import Image, ImageOps

    HAS_PILLOW = True
except ImportError:
    Image = None  # type: ignore[assignment]
    ImageOps = None  # type: ignore[assignment]
    HAS_PILLOW = False

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_REGISTRY_PATH = ROOT / "registry.json"
DEFAULT_STORE_PATH = ROOT / "store.json"
DEFAULT_STORE_MIN_PATH = ROOT / "store.min.json"
DEFAULT_STATE_PATH = ROOT / ".sync-state.json"
DEFAULT_DETAILS_DIR = ROOT / "details"
DEFAULT_ICONS_DIR = ROOT / "assets" / "icons"
DEFAULT_MEDIA_DIR = ROOT / "assets" / "media"
DEFAULT_STORE_REPO = os.environ.get("GITHUB_REPOSITORY") or "taolito/lukit-store"
DEFAULT_STORE_BRANCH = "main"

GITHUB_API_BASE = "https://api.github.com"
USER_AGENT = "lukit-store-sync/3.0"

# 与 Lukit src-tauri/src/store/mod.rs 保持完全一致的安全阈值
MAX_ZIP_ENTRIES = 500
MAX_SINGLE_FILE_BYTES = 20 * 1024 * 1024
MAX_TOTAL_EXTRACTED_BYTES = 50 * 1024 * 1024

MAX_FALLBACK_ICON_BYTES = 512 * 1024
MAX_SCREENSHOT_DOWNLOAD_BYTES = 15 * 1024 * 1024
MAX_SCREENSHOTS = 10
MAX_HIGHLIGHTS = 12

ICON_MAX_EDGE = 128
SCREENSHOT_FULL_MAX_WIDTH = 1440
SCREENSHOT_THUMB_MAX_WIDTH = 640

ALLOWED_ICON_EXTENSIONS = {".svg", ".png", ".webp", ".jpg", ".jpeg", ".gif", ".ico"}
RASTER_ICON_EXTENSIONS = {".png", ".webp", ".jpg", ".jpeg"}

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


def encode_webp_resized(
    raw_bytes: bytes,
    *,
    max_width: int,
    max_height: int | None = None,
    quality: int = 80,
) -> bytes:
    """使用 Pillow 将图片按比例缩放并编码为 WebP（保持透明通道与 EXIF 方向）。"""
    if not HAS_PILLOW or Image is None or ImageOps is None:
        raise SyncError("当前环境未安装 Pillow，无法执行 WebP 压缩")
    with Image.open(io.BytesIO(raw_bytes)) as img:
        img = ImageOps.exif_transpose(img)
        if img.mode not in ("RGB", "RGBA"):
            has_alpha = "A" in img.getbands() or (
                img.mode == "P" and "transparency" in img.info
            )
            img = img.convert("RGBA" if has_alpha else "RGB")

        w, h = img.size
        target_h = max_height if max_height is not None else max(h, 1)
        scale = min(1.0, max_width / max(w, 1), target_h / max(h, 1))
        if scale < 1.0:
            new_size = (max(1, round(w * scale)), max(1, round(h * scale)))
            img = img.resize(new_size, Image.Resampling.LANCZOS)

        out = io.BytesIO()
        img.save(out, format="WEBP", quality=quality, method=4)
        return out.getvalue()


def optimize_fallback_icon(ext: str, raw_bytes: bytes, optimize_media: bool) -> tuple[str, bytes]:
    """光栅兜底图标自动压缩至 <=128×128 WebP；SVG/ICO/GIF 保持原格式。"""
    if optimize_media and HAS_PILLOW and ext in RASTER_ICON_EXTENSIONS:
        try:
            webp_bytes = encode_webp_resized(
                raw_bytes,
                max_width=ICON_MAX_EDGE,
                max_height=ICON_MAX_EDGE,
                quality=88,
            )
            return ".webp", webp_bytes
        except Exception:
            return ext, raw_bytes
    return ext, raw_bytes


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

        raw_screenshots = manifest.get("screenshots")
        if not isinstance(raw_screenshots, list):
            raw_screenshots = manifest.get("previews")
        manifest_screenshots = (
            dedup_preserve_order(raw_screenshots, limit=MAX_SCREENSHOTS)
            if isinstance(raw_screenshots, list)
            else []
        )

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


def filter_releases_by_tag_prefix(
    releases: list[dict[str, Any]],
    tag_prefix: str | None = None,
) -> list[dict[str, Any]]:
    if not tag_prefix:
        return releases
    return [
        rel
        for rel in releases
        if isinstance(rel, dict) and str(rel.get("tag_name") or "").startswith(tag_prefix)
    ]


def aggregate_releases(
    releases: list[dict[str, Any]],
    asset_pattern: str = "*.zip",
    include_prerelease: bool = False,
    tag_prefix: str | None = None,
) -> tuple[dict[str, Any], dict[str, Any], int, int]:
    """从全部 Releases 中筛选最新版本插件包，并统计全历史版本总下载量。"""
    scoped = filter_releases_by_tag_prefix(releases, tag_prefix)
    published = [r for r in scoped if isinstance(r, dict) and not r.get("draft")]
    total_downloads = 0
    latest_release: dict[str, Any] | None = None
    latest_asset: dict[str, Any] | None = None
    latest_release_downloads = 0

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
                matched_sorted = sorted(matched, key=lambda a: str(a.get("name") or ""))
                latest_release = rel
                latest_asset = matched_sorted[0]
                latest_release_downloads = rel_downloads

    if latest_release is None or latest_asset is None:
        raise SyncError(f"未找到包含匹配资产 ({asset_pattern}) 的已发布 Release")

    return latest_release, latest_asset, total_downloads, latest_release_downloads


def parse_iso_datetime(raw: str) -> datetime:
    cleaned = raw.strip()
    if not cleaned:
        raise SyncError("时间字符串不能为空")
    normalized = cleaned[:-1] + "+00:00" if cleaned.endswith(("Z", "z")) else cleaned
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise SyncError(f"非法的 ISO-8601 时间格式: {raw!r}") from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def resolve_earliest_release_time(
    releases: list[dict[str, Any]],
    *,
    include_prerelease: bool = False,
    tag_prefix: str | None = None,
    asset_pattern: str | None = None,
) -> str | None:
    """从历史 Release 中提取最早的有效发布时间（用于首次自动确定 listedAt）。"""
    candidates: list[tuple[datetime, str]] = []
    for rel in filter_releases_by_tag_prefix(releases, tag_prefix):
        if not isinstance(rel, dict) or rel.get("draft"):
            continue
        if rel.get("prerelease") and not include_prerelease:
            continue
        if asset_pattern and asset_pattern != "*.zip":
            assets = rel.get("assets") if isinstance(rel.get("assets"), list) else []
            if not match_release_assets(assets, asset_pattern):
                continue
        raw_ts = rel.get("published_at") or rel.get("created_at")
        if not isinstance(raw_ts, str) or not raw_ts.strip():
            continue
        try:
            dt = parse_iso_datetime(raw_ts)
            candidates.append((dt, raw_ts.strip()))
        except SyncError:
            continue
    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0])
    return candidates[0][1]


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

    def download_bytes(self, url: str, max_bytes: int = MAX_TOTAL_EXTRACTED_BYTES) -> bytes:
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": USER_AGENT,
                "Accept": "*/*",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=max(self.timeout, 60)) as resp:
                data = resp.read(max_bytes + 1)
                if len(data) > max_bytes:
                    raise SyncError(f"下载资源体积超出上限 ({max_bytes} B): {url}")
                return data
        except urllib.error.HTTPError as exc:
            raise SyncError(f"下载资源失败 HTTP {exc.code} ({url})") from exc
        except urllib.error.URLError as exc:
            raise SyncError(f"下载资源网络异常 ({url}): {exc}") from exc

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
    seen_repo_targets: set[tuple[str, str, str, str]] = set()
    seen_repo_paths: set[tuple[str, str]] = set()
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

        raw_path = item.get("path")
        norm_path = ""
        if raw_path is not None:
            if not isinstance(raw_path, str) or not raw_path.strip():
                raise SyncError(f"插件 {plugin_id} 的 path 必须为非空字符串")
            norm_path = normalize_relative_asset_path(raw_path).rstrip("/")

        raw_tag_prefix = item.get("tagPrefix")
        tag_prefix = ""
        if raw_tag_prefix is not None:
            if not isinstance(raw_tag_prefix, str) or not raw_tag_prefix.strip():
                raise SyncError(f"插件 {plugin_id} 的 tagPrefix 必须为非空字符串")
            tag_prefix = raw_tag_prefix.strip()

        asset_pattern = str(item.get("assetPattern") or "*.zip").strip() or "*.zip"

        legacy_dl = item.get("legacyDownloads")
        if legacy_dl is not None and (
            isinstance(legacy_dl, bool) or not isinstance(legacy_dl, int) or legacy_dl < 0
        ):
            raise SyncError(f"插件 {plugin_id} 的 legacyDownloads 必须为非负整数")

        repo_lower = repo.lower()
        target_key = (repo_lower, norm_path, tag_prefix, asset_pattern)
        if target_key in seen_repo_targets:
            raise SyncError(
                f"registry.json 中存在冲突的仓库目标: {repo} (path={norm_path!r}, tagPrefix={tag_prefix!r}, assetPattern={asset_pattern!r})"
            )
        seen_repo_targets.add(target_key)
        if norm_path:
            path_key = (repo_lower, norm_path)
            if path_key in seen_repo_paths:
                raise SyncError(f"registry.json 中同一仓库路径重复: {repo}/{norm_path}")
            seen_repo_paths.add(path_key)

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

        listed_at = item.get("listedAt")
        if listed_at is not None:
            if not isinstance(listed_at, str) or not listed_at.strip():
                raise SyncError(f"插件 {plugin_id} 的 listedAt 必须为非空 ISO-8601 字符串")
            parse_iso_datetime(listed_at)

        item_featured = item.get("featured")
        if item_featured is not None and not isinstance(item_featured, bool):
            raise SyncError(f"插件 {plugin_id} 的 featured 必须为布尔值")

        validated.append(item)

    raw_featured = registry.get("featured")
    if raw_featured is not None:
        if not isinstance(raw_featured, list):
            raise SyncError("registry.json 的 featured 必须为字符串数组")
        for idx, fid in enumerate(raw_featured):
            if not isinstance(fid, str) or not fid.strip():
                raise SyncError(f"registry.json featured[{idx}] 必须为非空插件 ID 字符串")
            cleaned_fid = fid.strip()
            validate_plugin_id(cleaned_fid)
            if cleaned_fid not in seen_ids:
                raise SyncError(f"registry.json featured 引用了未注册的插件 ID: {cleaned_fid}")

    return validated


def extract_featured_ids(registry: dict[str, Any], active_ids: set[str]) -> list[str]:
    """按配置顺序合并顶层 featured 列表与单插件 featured: true 标记，并去重过滤至有效插件。"""
    result: list[str] = []
    seen: set[str] = set()
    raw_featured = registry.get("featured")
    if isinstance(raw_featured, list):
        for fid in raw_featured:
            if not isinstance(fid, str):
                continue
            cleaned = fid.strip()
            if cleaned and cleaned in active_ids and cleaned not in seen:
                seen.add(cleaned)
                result.append(cleaned)
    raw_plugins = registry.get("plugins")
    if isinstance(raw_plugins, list):
        for item in raw_plugins:
            if not isinstance(item, dict) or item.get("featured") is not True:
                continue
            pid = str(item.get("id") or "").strip()
            if pid and pid in active_ids and pid not in seen:
                seen.add(pid)
                result.append(pid)
    return result


def can_reuse_cached_state(
    state_entry: dict[str, Any] | None,
    latest_asset: dict[str, Any],
    force_download: bool,
) -> bool:
    if force_download or not isinstance(state_entry, dict):
        return False
    pkg_meta = state_entry.get("pkgMeta")
    if not isinstance(pkg_meta, dict):
        return False
    cached_icon = str(pkg_meta.get("iconUrl") or "")
    if cached_icon.lower().startswith("data:"):
        return False
    asset_id = latest_asset.get("id")
    asset_updated = latest_asset.get("updated_at")
    download_url = latest_asset.get("browser_download_url")
    sha256 = str(pkg_meta.get("sha256") or "")
    return (
        state_entry.get("assetId") == asset_id
        and state_entry.get("assetUpdatedAt") == asset_updated
        and state_entry.get("downloadUrl") == download_url
        and bool(SHA256_PATTERN.match(sha256))
        and bool(pkg_meta.get("name"))
        and bool(pkg_meta.get("version"))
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
    optimize_media: bool,
) -> tuple[str | None, str | None]:
    """方案 1 图标解析：优先源仓库 raw URL，若 404 则将包内图标压缩并落盘至 assets/icons/<id><ext>。"""
    if reg_icon_url:
        return (
            resolve_media_url(reg_icon_url, repo, media_ref, field_name="iconUrl"),
            None,
        )

    if not pkg_icon_ref:
        return None, None

    if pkg_icon_ref.lower().startswith("https://"):
        url = resolve_media_url(pkg_icon_ref, repo, media_ref, field_name="iconUrl")
        prefix = f"https://raw.githubusercontent.com/{store_repo}/{store_branch}/assets/icons/"
        if url.startswith(prefix):
            fname = urllib.parse.unquote(url[len(prefix):])
            return url, fname
        return url, None

    candidate_url = build_raw_github_url(repo, media_ref, pkg_icon_ref)
    if client.url_exists(candidate_url):
        return candidate_url, None

    if zip_icon_asset is not None:
        ext, raw_bytes = zip_icon_asset
        out_ext, out_bytes = optimize_fallback_icon(ext, raw_bytes, optimize_media=optimize_media)
        filename = f"{plugin_id}{out_ext}"
        if write_assets:
            icons_dir.mkdir(parents=True, exist_ok=True)
            target_path = icons_dir / filename
            if not target_path.exists() or target_path.read_bytes() != out_bytes:
                target_path.write_bytes(out_bytes)
        fallback_url = build_raw_github_url(
            store_repo, store_branch, f"assets/icons/{filename}"
        )
        return fallback_url, filename

    return candidate_url, None


def optimize_screenshots_to_webp(
    *,
    plugin_id: str,
    source_urls: list[str],
    client: GitHubClient,
    media_dir: Path,
    store_repo: str,
    store_branch: str,
    prev_media_cache: dict[str, Any],
    write_assets: bool,
    optimize_media: bool,
) -> tuple[list[str], list[str], dict[str, Any], set[str]]:
    """将预览图自动压缩为 WebP 原图（<=1440px）与缩略图（<=640px）并缓存。

    返回: (screenshots, screenshot_thumbs, new_media_cache, active_media_files)
    """
    if not source_urls:
        return [], [], {}, set()

    if not optimize_media or not HAS_PILLOW or not write_assets:
        return source_urls, list(source_urls), {}, set()

    plugin_media_dir = media_dir / plugin_id
    full_urls: list[str] = []
    thumb_urls: list[str] = []
    new_cache: dict[str, Any] = {}
    active_files: set[str] = set()

    for idx, src_url in enumerate(source_urls, start=1):
        full_name = f"shot-{idx}.webp"
        thumb_name = f"shot-{idx}-thumb.webp"
        full_path = plugin_media_dir / full_name
        thumb_path = plugin_media_dir / thumb_name

        cached_item = prev_media_cache.get(src_url)
        if (
            isinstance(cached_item, dict)
            and cached_item.get("full") == full_name
            and cached_item.get("thumb") == thumb_name
            and full_path.exists()
            and thumb_path.exists()
        ):
            full_urls.append(
                build_raw_github_url(
                    store_repo, store_branch, f"assets/media/{plugin_id}/{full_name}"
                )
            )
            thumb_urls.append(
                build_raw_github_url(
                    store_repo, store_branch, f"assets/media/{plugin_id}/{thumb_name}"
                )
            )
            new_cache[src_url] = {"full": full_name, "thumb": thumb_name}
            active_files.update({full_name, thumb_name})
            continue

        try:
            raw_img = client.download_bytes(src_url, max_bytes=MAX_SCREENSHOT_DOWNLOAD_BYTES)
            full_webp = encode_webp_resized(
                raw_img, max_width=SCREENSHOT_FULL_MAX_WIDTH, quality=82
            )
            thumb_webp = encode_webp_resized(
                raw_img, max_width=SCREENSHOT_THUMB_MAX_WIDTH, quality=78
            )
            plugin_media_dir.mkdir(parents=True, exist_ok=True)
            full_path.write_bytes(full_webp)
            thumb_path.write_bytes(thumb_webp)

            full_urls.append(
                build_raw_github_url(
                    store_repo, store_branch, f"assets/media/{plugin_id}/{full_name}"
                )
            )
            thumb_urls.append(
                build_raw_github_url(
                    store_repo, store_branch, f"assets/media/{plugin_id}/{thumb_name}"
                )
            )
            new_cache[src_url] = {"full": full_name, "thumb": thumb_name}
            active_files.update({full_name, thumb_name})
        except Exception as exc:
            print(
                f"[WARN] 预览图 WebP 压缩失败，回退原链接 ({plugin_id} #{idx}): {exc}",
                file=sys.stderr,
            )
            full_urls.append(src_url)
            thumb_urls.append(src_url)

    return full_urls, thumb_urls, new_cache, active_files


def sync_single_plugin(
    reg_item: dict[str, Any],
    client: GitHubClient,
    state_entry: dict[str, Any] | None,
    force_download: bool = False,
    *,
    existing_entry: dict[str, Any] | None = None,
    repo_cache: dict[str, tuple[dict[str, Any], list[dict[str, Any]]]] | None = None,
    icons_dir: Path = DEFAULT_ICONS_DIR,
    media_dir: Path = DEFAULT_MEDIA_DIR,
    store_repo: str = DEFAULT_STORE_REPO,
    store_branch: str = DEFAULT_STORE_BRANCH,
    write_assets: bool = True,
    optimize_media: bool = True,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], bool, str | None, set[str]]:
    """同步单个插件元数据。

    返回: (list_entry, detail_doc, new_state_entry, downloaded_zip, fallback_icon_file, active_media_files)
    """
    plugin_id: str = reg_item["id"]
    repo: str = reg_item["repo"]
    repo_subpath = (
        normalize_relative_asset_path(reg_item["path"]).rstrip("/")
        if isinstance(reg_item.get("path"), str) and reg_item["path"].strip()
        else ""
    )
    tag_prefix: str | None = (
        reg_item["tagPrefix"].strip()
        if isinstance(reg_item.get("tagPrefix"), str) and reg_item["tagPrefix"].strip()
        else None
    )
    legacy_downloads: int = int(reg_item.get("legacyDownloads") or 0)
    asset_pattern: str = str(reg_item.get("assetPattern") or "*.zip")
    include_prerelease: bool = bool(reg_item.get("includePrerelease", False))

    cache_key = repo.lower()
    if repo_cache is not None and cache_key in repo_cache:
        repo_info, releases = repo_cache[cache_key]
    else:
        repo_info = client.fetch_repo(repo)
        releases = client.fetch_all_releases(repo)
        if repo_cache is not None:
            repo_cache[cache_key] = (repo_info, releases)

    latest_release, latest_asset, repo_downloads, latest_downloads = aggregate_releases(
        releases,
        asset_pattern=asset_pattern,
        include_prerelease=include_prerelease,
        tag_prefix=tag_prefix,
    )
    total_downloads = repo_downloads + legacy_downloads

    download_url = str(latest_asset.get("browser_download_url") or "")
    if not download_url.startswith("https://"):
        raise SyncError(f"插件 {plugin_id} 的资产下载地址无效: {download_url!r}")

    release_tag = str(latest_release.get("tag_name") or "").strip()
    default_branch = str(repo_info.get("default_branch") or "main")
    media_ref = release_tag or default_branch

    downloaded = False
    if can_reuse_cached_state(state_entry, latest_asset, force_download):
        assert state_entry is not None
        pkg_meta = dict(state_entry["pkgMeta"])
        pkg_meta["zipIconAsset"] = None
    else:
        zip_bytes = client.download_bytes(download_url)
        pkg_meta = inspect_plugin_zip(zip_bytes, expected_plugin_id=plugin_id)
        downloaded = True

    repo_html_url = str(repo_info.get("html_url") or f"https://github.com/{repo}")
    default_author = str((repo_info.get("owner") or {}).get("login") or repo.split("/")[0])
    author = str(reg_item.get("author") or pkg_meta.get("author") or default_author).strip()
    description = pkg_meta.get("description") or str(repo_info.get("description") or "").strip()

    def prefix_repo_rel(raw_ref: str | None) -> str | None:
        if not raw_ref or not repo_subpath:
            return raw_ref
        lower = raw_ref.strip().lower()
        if lower.startswith("https://") or "://" in raw_ref:
            return raw_ref
        return f"{repo_subpath}/{normalize_relative_asset_path(raw_ref)}"

    reg_icon_url = reg_item.get("iconUrl")
    pkg_icon_ref = prefix_repo_rel(pkg_meta.get("iconUrl"))

    icon_url, fallback_icon_file = resolve_plugin_icon_url(
        plugin_id=plugin_id,
        repo=repo,
        media_ref=media_ref,
        reg_icon_url=prefix_repo_rel(reg_icon_url) if reg_icon_url else None,
        pkg_icon_ref=pkg_icon_ref,
        zip_icon_asset=pkg_meta.get("zipIconAsset"),
        client=client,
        icons_dir=icons_dir,
        store_repo=store_repo,
        store_branch=store_branch,
        write_assets=write_assets,
        optimize_media=optimize_media,
    )

    raw_screenshots = (
        reg_item["screenshots"]
        if isinstance(reg_item.get("screenshots"), list)
        else pkg_meta.get("screenshots") or []
    )
    scoped_screenshots = [prefix_repo_rel(s) or s for s in raw_screenshots if isinstance(s, str)]
    source_screenshots = resolve_screenshots_list(scoped_screenshots, repo, media_ref)

    prev_media_cache = (
        state_entry.get("mediaCache")
        if isinstance(state_entry, dict) and isinstance(state_entry.get("mediaCache"), dict)
        else {}
    )
    screenshots, screenshot_thumbs, new_media_cache, active_media_files = (
        optimize_screenshots_to_webp(
            plugin_id=plugin_id,
            source_urls=source_screenshots,
            client=client,
            media_dir=media_dir,
            store_repo=store_repo,
            store_branch=store_branch,
            prev_media_cache=prev_media_cache,
            write_assets=write_assets,
            optimize_media=optimize_media,
        )
    )

    raw_highlights = (
        reg_item["highlights"]
        if isinstance(reg_item.get("highlights"), list)
        else pkg_meta.get("highlights") or []
    )
    highlights = dedup_preserve_order(raw_highlights, limit=MAX_HIGHLIGHTS)

    raw_detail = reg_item.get("detailDescription") or pkg_meta.get("detailDescription")
    detail_description = (
        str(raw_detail).strip() if isinstance(raw_detail, str) and raw_detail.strip() else None
    )

    detail_path = f"details/{plugin_id}.json"
    detail_url = build_raw_github_url(store_repo, store_branch, detail_path)
    published_at = latest_release.get("published_at") or latest_release.get("created_at")
    asset_updated_at = latest_asset.get("updated_at")
    updated_at = max(
        [ts for ts in (published_at, asset_updated_at) if isinstance(ts, str) and ts.strip()],
        default=published_at,
    )
    reg_listed_at = reg_item.get("listedAt")
    state_listed_at = state_entry.get("listedAt") if isinstance(state_entry, dict) else None
    existing_listed_at = existing_entry.get("listedAt") if isinstance(existing_entry, dict) else None
    listed_at = (
        (str(reg_listed_at).strip() if isinstance(reg_listed_at, str) and reg_listed_at.strip() else None)
        or (str(state_listed_at).strip() if isinstance(state_listed_at, str) and state_listed_at.strip() else None)
        or (str(existing_listed_at).strip() if isinstance(existing_listed_at, str) and existing_listed_at.strip() else None)
        or resolve_earliest_release_time(
            releases,
            include_prerelease=include_prerelease,
            tag_prefix=tag_prefix,
            asset_pattern=asset_pattern,
        )
        or published_at
    )
    default_homepage = (
        f"{repo_html_url}/tree/{default_branch}/{repo_subpath}"
        if repo_subpath
        else repo_html_url
    )
    homepage = str(reg_item.get("homepage") or repo_info.get("homepage") or default_homepage)
    release_url = str(latest_release.get("html_url") or repo_html_url)

    # 列表页轻量条目（不含重型 Markdown/截图数组与内部缓存字段）
    list_entry: dict[str, Any] = {
        "id": plugin_id,
        "name": pkg_meta["name"],
        "version": pkg_meta["version"],
        "description": description,
        "author": author,
        "downloadUrl": download_url,
        "sha256": pkg_meta["sha256"],
        "permissions": pkg_meta.get("permissions", []),
        "size": pkg_meta.get("size") or format_size(int(latest_asset.get("size") or 0)),
        "cmds": pkg_meta.get("cmds", []),
        "regexCmds": pkg_meta.get("regexCmds", []),
        "repo": repo,
        "repoUrl": repo_html_url,
        "homepage": homepage,
        "releaseTag": release_tag,
        "releaseUrl": release_url,
        "listedAt": listed_at,
        "publishedAt": published_at,
        "updatedAt": updated_at,
        "downloads": total_downloads,
        "latestReleaseDownloads": latest_downloads,
        "stars": int(repo_info.get("stargazers_count") or 0),
        "detailPath": detail_path,
        "detailUrl": detail_url,
    }
    if reg_item.get("category"):
        list_entry["category"] = reg_item["category"]
    if icon_url:
        list_entry["iconUrl"] = icon_url
    if reg_item.get("featured") is True:
        list_entry["featured"] = True

    # 按需懒加载的插件详情文档（details/<id>.json）
    detail_doc: dict[str, Any] = {
        "id": plugin_id,
        "version": pkg_meta["version"],
        "releaseTag": release_tag,
        "releaseUrl": release_url,
        "listedAt": listed_at,
        "publishedAt": published_at,
        "updatedAt": updated_at,
        "repo": repo,
        "repoUrl": repo_html_url,
        "homepage": homepage,
    }
    if detail_description:
        detail_doc["detailDescription"] = detail_description
    if highlights:
        detail_doc["highlights"] = highlights
    if screenshots:
        detail_doc["screenshots"] = screenshots
        detail_doc["screenshotThumbs"] = screenshot_thumbs

    # 供下次定时同步复用的内部缓存状态（存入 .sync-state.json）
    persisted_pkg_meta = {
        "name": pkg_meta["name"],
        "version": pkg_meta["version"],
        "description": pkg_meta.get("description", ""),
        "author": pkg_meta.get("author", ""),
        "permissions": pkg_meta.get("permissions", []),
        "cmds": pkg_meta.get("cmds", []),
        "regexCmds": pkg_meta.get("regexCmds", []),
        "iconUrl": icon_url if (not reg_item.get("iconUrl") and icon_url) else pkg_meta.get("iconUrl"),
        "screenshots": pkg_meta.get("screenshots", []),
        "highlights": pkg_meta.get("highlights", []),
        "detailDescription": pkg_meta.get("detailDescription"),
        "sha256": pkg_meta["sha256"],
        "size": list_entry["size"],
    }
    new_state_entry: dict[str, Any] = {
        "assetId": latest_asset.get("id"),
        "assetUpdatedAt": latest_asset.get("updated_at"),
        "downloadUrl": download_url,
        "releaseTag": release_tag,
        "listedAt": listed_at,
        "pkgMeta": persisted_pkg_meta,
        "mediaCache": new_media_cache,
    }

    return list_entry, detail_doc, new_state_entry, downloaded, fallback_icon_file, active_media_files


def cleanup_unused_fallback_icons(icons_dir: Path, active_files: set[str]) -> None:
    if not icons_dir.is_dir():
        return
    for p in icons_dir.iterdir():
        if p.is_file() and p.name not in active_files:
            p.unlink()


def cleanup_unused_details(details_dir: Path, active_ids: set[str]) -> None:
    if not details_dir.is_dir():
        return
    expected = {f"{pid}.json" for pid in active_ids}
    for p in details_dir.iterdir():
        if p.is_file() and p.suffix == ".json" and p.name not in expected:
            p.unlink()


def cleanup_unused_media(media_dir: Path, active_media_by_id: dict[str, set[str]]) -> None:
    if not media_dir.is_dir():
        return
    for sub in media_dir.iterdir():
        if not sub.is_dir():
            continue
        keep = active_media_by_id.get(sub.name)
        if not keep:
            shutil.rmtree(sub)
            continue
        for f in sub.iterdir():
            if f.is_file() and f.name not in keep:
                f.unlink()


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


def load_sync_state(state_path: Path) -> dict[str, dict[str, Any]]:
    if not state_path.exists():
        return {}
    try:
        doc = json.loads(state_path.read_text(encoding="utf-8"))
        plugins = doc.get("plugins") if isinstance(doc, dict) else {}
        return plugins if isinstance(plugins, dict) else {}
    except Exception:
        return {}


def store_payload_changed(old_doc: dict[str, Any] | None, new_doc: dict[str, Any]) -> bool:
    if not isinstance(old_doc, dict):
        return True
    keys = ("name", "schemaVersion", "featured", "pluginCount", "totalDownloads", "plugins")
    return any(old_doc.get(k) != new_doc.get(k) for k in keys)


def write_step_summary(
    summary_path: Path,
    entries: list[dict[str, Any]],
    details_by_id: dict[str, dict[str, Any]],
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
        f"- WebP 媒体优化：{'已启用 (Pillow)' if HAS_PILLOW else '未启用（未安装 Pillow）'}",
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
            detail = details_by_id.get(p["id"], {})
            shot_cnt = len(detail.get("screenshots") or [])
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
        description="从独立 GitHub 插件仓库聚合 Lukit store.json、store.min.json、details/*.json 与优化媒体资源"
    )
    parser.add_argument("--registry", type=Path, default=DEFAULT_REGISTRY_PATH)
    parser.add_argument("--output", type=Path, default=DEFAULT_STORE_PATH)
    parser.add_argument("--min-output", type=Path, default=DEFAULT_STORE_MIN_PATH)
    parser.add_argument("--state-file", type=Path, default=DEFAULT_STATE_PATH)
    parser.add_argument("--details-dir", type=Path, default=DEFAULT_DETAILS_DIR)
    parser.add_argument("--icons-dir", type=Path, default=DEFAULT_ICONS_DIR)
    parser.add_argument("--media-dir", type=Path, default=DEFAULT_MEDIA_DIR)
    parser.add_argument("--store-repo", default=DEFAULT_STORE_REPO)
    parser.add_argument("--store-branch", default=DEFAULT_STORE_BRANCH)
    parser.add_argument(
        "--no-optimize-media",
        action="store_true",
        help="禁用预览图与兜底图标的 WebP 压缩（保留原始链接）",
    )
    parser.add_argument(
        "--validate-only",
        action="store_true",
        help="仅校验 registry.json 与远程插件包，不写入任何产物文件",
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

    old_doc, old_store_by_id = load_existing_store(args.output)
    sync_state = load_sync_state(args.state_file)
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    client = GitHubClient(token=token)

    entries: list[dict[str, Any]] = []
    details_by_id: dict[str, dict[str, Any]] = {}
    new_state_plugins: dict[str, dict[str, Any]] = {}
    warnings: list[str] = []
    downloaded_ids: list[str] = []
    active_fallback_icons: set[str] = set()
    active_media_by_id: dict[str, set[str]] = {}
    repo_cache: dict[str, tuple[dict[str, Any], list[dict[str, Any]]]] = {}
    has_failure = False
    optimize_media = not args.no_optimize_media

    for reg_item in sorted(reg_plugins, key=lambda x: x["id"]):
        plugin_id = reg_item["id"]
        state_entry = sync_state.get(plugin_id)
        try:
            (
                list_entry,
                detail_doc,
                new_state_entry,
                downloaded,
                fallback_icon,
                active_media,
            ) = sync_single_plugin(
                reg_item,
                client=client,
                state_entry=state_entry,
                force_download=args.force_download or args.validate_only,
                existing_entry=old_store_by_id.get(plugin_id),
                repo_cache=repo_cache,
                icons_dir=args.icons_dir,
                media_dir=args.media_dir,
                store_repo=args.store_repo,
                store_branch=args.store_branch,
                write_assets=not args.validate_only,
                optimize_media=optimize_media,
            )
            entries.append(list_entry)
            details_by_id[plugin_id] = detail_doc
            new_state_plugins[plugin_id] = new_state_entry
            if fallback_icon:
                active_fallback_icons.add(fallback_icon)
            if active_media:
                active_media_by_id[plugin_id] = active_media
            if downloaded:
                downloaded_ids.append(plugin_id)
            mode_label = "downloaded+verified" if downloaded else "cached"
            print(
                f"[OK] {plugin_id}@{list_entry['version']} "
                f"downloads={list_entry['downloads']} "
                f"icon={'fallback' if fallback_icon else ('remote' if list_entry.get('iconUrl') else 'none')} "
                f"screenshots={len(detail_doc.get('screenshots') or [])} ({mode_label})"
            )
        except Exception as exc:
            has_failure = True
            msg = f"{plugin_id} ({reg_item['repo']}): {exc}"
            print(f"[WARN] 同步失败 -> {msg}", file=sys.stderr)
            warnings.append(msg)
            old_entry = old_store_by_id.get(plugin_id)
            if not args.strict and old_entry is not None:
                entries.append(old_entry)
                if state_entry is not None:
                    new_state_plugins[plugin_id] = state_entry
                cached_url = str(old_entry.get("iconUrl") or "")
                prefix = f"https://raw.githubusercontent.com/{args.store_repo}/{args.store_branch}/assets/icons/"
                if cached_url.startswith(prefix):
                    active_fallback_icons.add(urllib.parse.unquote(cached_url[len(prefix):]))
                if isinstance(state_entry, dict) and isinstance(state_entry.get("mediaCache"), dict):
                    keep_files: set[str] = set()
                    for item in state_entry["mediaCache"].values():
                        if isinstance(item, dict):
                            if item.get("full"):
                                keep_files.add(str(item["full"]))
                            if item.get("thumb"):
                                keep_files.add(str(item["thumb"]))
                    if keep_files:
                        active_media_by_id[plugin_id] = keep_files
                print(f"[INFO] 保留 {plugin_id} 的上次缓存条目", file=sys.stderr)

    if has_failure and args.strict:
        return 1

    active_ids = {e["id"] for e in entries}

    if not args.validate_only:
        cleanup_unused_fallback_icons(args.icons_dir, active_fallback_icons)
        cleanup_unused_details(args.details_dir, active_ids)
        cleanup_unused_media(args.media_dir, active_media_by_id)

        # 写入按插件拆分的详情文件（details/<id>.json，紧凑 JSON）
        if details_by_id:
            args.details_dir.mkdir(parents=True, exist_ok=True)
            for pid, detail_doc in sorted(details_by_id.items()):
                detail_file = args.details_dir / f"{pid}.json"
                serialized = json.dumps(detail_doc, ensure_ascii=False, separators=(",", ":")) + "\n"
                if not detail_file.exists() or detail_file.read_text(encoding="utf-8") != serialized:
                    detail_file.write_text(serialized, encoding="utf-8")

        # 写入内部同步状态（.sync-state.json）
        state_doc = {"version": 1, "plugins": new_state_plugins}
        state_serialized = json.dumps(state_doc, ensure_ascii=False, indent=2) + "\n"
        if not args.state_file.exists() or args.state_file.read_text(encoding="utf-8") != state_serialized:
            args.state_file.write_text(state_serialized, encoding="utf-8")

    total_downloads = sum(int(e.get("downloads") or 0) for e in entries)
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    featured_ids = extract_featured_ids(registry_doc, active_ids)

    new_doc: dict[str, Any] = {
        "name": str(registry_doc["name"]).strip(),
        "schemaVersion": 3,
        "updatedAt": now_iso,
        "featured": featured_ids,
        "pluginCount": len(entries),
        "totalDownloads": total_downloads,
        "plugins": entries,
    }

    if not store_payload_changed(old_doc, new_doc):
        new_doc["updatedAt"] = old_doc.get("updatedAt") if isinstance(old_doc, dict) else None
        if not args.validate_only and not args.min_output.exists():
            args.min_output.write_text(
                json.dumps(new_doc, ensure_ascii=False, separators=(",", ":")) + "\n",
                encoding="utf-8",
            )
        print("[INFO] 插件元数据与下载量无变化，跳过更新时间戳。")
    elif not args.validate_only:
        args.output.write_text(
            json.dumps(new_doc, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        args.min_output.write_text(
            json.dumps(new_doc, ensure_ascii=False, separators=(",", ":")) + "\n",
            encoding="utf-8",
        )
        print(
            f"[DONE] 已写入 {args.output} / {args.min_output} 与 {len(details_by_id)} 份详情："
            f"共 {len(entries)} 个插件，总下载量 {total_downloads}"
        )
    else:
        print(
            f"[DONE] 校验通过（validate-only）：共 {len(entries)} 个插件，总下载量 {total_downloads}"
        )

    if args.summary_file is not None:
        write_step_summary(
            args.summary_file,
            entries=entries,
            details_by_id=details_by_id,
            total_downloads=total_downloads,
            warnings=warnings,
            downloaded_ids=downloaded_ids,
        )

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
