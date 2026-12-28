#!/usr/bin/env python3
"""从 taolito/lukit-ocr-runtime 的 GitHub Releases 自动拉取最新 OCR 运行时与模型包并同步至 runtimes.json。"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import importlib.util
import json
import os
import re
import sys
import urllib.request
from pathlib import Path
from typing import Any

USER_AGENT = "lukit-store-runtimes-sync/1.0"
DEFAULT_OCR_REPO = "taolito/lukit-ocr-runtime"

RUNTIME_TAG_RE = re.compile(r"^v([0-9]+\.[0-9]+\.[0-9]+(?:[+-][0-9A-Za-z.-]+)?)$")
MODEL_TAG_RE = re.compile(r"^models-v([0-9]+\.[0-9]+\.[0-9]+(?:[+-][0-9A-Za-z.-]+)?)$")
SHA256_LINE_RE = re.compile(r"^([0-9a-fA-F]{64})\s+\*?([^\s(]+)")

MANAGED_KEYS = {
    ("ocr-runtime", "lukit-ocr-runtime"),
    ("ocr-model", "pp-ocrv5-zh-en-mobile"),
}


def _load_validator():
    validator_path = Path(__file__).resolve().parent / "validate-runtimes.py"
    spec = importlib.util.spec_from_file_location("validate_runtimes", validator_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"无法加载校验模块：{validator_path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _build_headers(token: str | None = None) -> dict[str, str]:
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "application/vnd.github+json",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def fetch_json(url: str, *, token: str | None = None, timeout: float = 30.0) -> Any:
    req = urllib.request.Request(url, headers=_build_headers(token))
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def fetch_text(url: str, *, token: str | None = None, timeout: float = 30.0) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="replace")


def compute_remote_sha256(url: str, *, timeout: float = 120.0) -> tuple[str, int]:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    h = hashlib.sha256()
    total = 0
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        while True:
            chunk = resp.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
            total += len(chunk)
    return h.hexdigest(), total


def parse_sha256sums(text: str) -> dict[str, str]:
    """解析 SHA256SUMS.txt，支持 `<hash>  <filename>` 及 `<hash>  <filename> (123 bytes)` 格式。"""
    result: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        m = SHA256_LINE_RE.match(line)
        if m:
            result[m.group(2)] = m.group(1).lower()
    return result


def _semver_sort_key(version: str) -> tuple[int, int, int, str]:
    core = version.split("-", 1)[0].split("+", 1)[0]
    parts = core.split(".")
    nums = tuple(int(p) for p in parts[:3])
    while len(nums) < 3:
        nums = (*nums, 0)
    return (nums[0], nums[1], nums[2], version)


def _find_checksum_for_asset(
    release: dict[str, Any],
    asset: dict[str, Any],
    *,
    text_fetcher=fetch_text,
    remote_hasher=compute_remote_sha256,
) -> tuple[str, int]:
    asset_name = asset["name"]
    asset_url = asset["browser_download_url"]
    asset_size = asset.get("size")

    for candidate in release.get("assets", []):
        cname = str(candidate.get("name", ""))
        if cname.upper().startswith("SHA256SUMS") and cname.lower().endswith(".txt"):
            sums_text = text_fetcher(candidate["browser_download_url"])
            parsed = parse_sha256sums(sums_text)
            if asset_name in parsed:
                size_val = int(asset_size) if isinstance(asset_size, int) and asset_size > 0 else 0
                if size_val > 0:
                    return parsed[asset_name], size_val

    print(f"[info] 未在 SHA256SUMS 中命中 {asset_name}，回退直接下载计算 SHA-256...")
    return remote_hasher(asset_url)


def _select_latest_release(
    releases: list[dict[str, Any]],
    tag_re: re.Pattern[str],
    asset_name_fn,
) -> tuple[str, dict[str, Any], dict[str, Any]] | None:
    candidates: list[tuple[tuple[int, int, int, str], str, dict[str, Any], dict[str, Any]]] = []
    for rel in releases:
        if rel.get("draft") or rel.get("prerelease"):
            continue
        tag = str(rel.get("tag_name", ""))
        m = tag_re.match(tag)
        if not m:
            continue
        version = m.group(1)
        expected_asset = asset_name_fn(version)
        for asset in rel.get("assets", []):
            if asset.get("name") == expected_asset and asset.get("browser_download_url"):
                candidates.append((_semver_sort_key(version), version, rel, asset))
                break
    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0], reverse=True)
    _, version, rel, asset = candidates[0]
    return version, rel, asset


def build_synced_packages(
    releases: list[dict[str, Any]],
    *,
    text_fetcher=fetch_text,
    remote_hasher=compute_remote_sha256,
) -> list[dict[str, Any]]:
    synced: list[dict[str, Any]] = []

    runtime_hit = _select_latest_release(
        releases,
        RUNTIME_TAG_RE,
        lambda ver: f"lukit-ocr-runtime-{ver}-windows-x86_64.zip",
    )
    if runtime_hit is not None:
        ver, rel, asset = runtime_hit
        sha, size = _find_checksum_for_asset(
            rel, asset, text_fetcher=text_fetcher, remote_hasher=remote_hasher
        )
        synced.append(
            {
                "id": "lukit-ocr-runtime",
                "category": "ocr-runtime",
                "name": "Lukit OCR 推理运行时 (RapidOCR / ONNX Runtime)",
                "version": ver,
                "description": "独立隔离的本地离线 OCR Sidecar 进程（Windows x64 CPU 推理，含 onnxruntime.dll），空闲自动退出释放全部内存。",
                "platforms": ["windows"],
                "arches": ["x86_64"],
                "entryBinary": "lukit-ocr-sidecar.exe",
                "meta": {
                    "protocolVersion": 1,
                    "recommended": True,
                    "engine": "rapidocr",
                    "backend": "onnxruntime-cpu",
                    "license": "Apache-2.0",
                },
                "files": [
                    {
                        "name": asset["name"],
                        "urls": [asset["browser_download_url"]],
                        "sha256": sha,
                        "sizeBytes": size,
                        "extractZip": True,
                    }
                ],
            }
        )

    model_hit = _select_latest_release(
        releases,
        MODEL_TAG_RE,
        lambda ver: f"pp-ocrv5-zh-en-mobile-{ver}.zip",
    )
    if model_hit is not None:
        ver, rel, asset = model_hit
        sha, size = _find_checksum_for_asset(
            rel, asset, text_fetcher=text_fetcher, remote_hasher=remote_hasher
        )
        synced.append(
            {
                "id": "pp-ocrv5-zh-en-mobile",
                "category": "ocr-model",
                "name": "PP-OCRv5 中英混排轻量模型（推荐）",
                "version": ver,
                "description": "覆盖简体/繁体中文、英文、数字与常见符号，对深色主题、小字号代码及网页截图识别精度显著优于系统自带 OCR。",
                "platforms": [],
                "arches": [],
                "entryBinary": None,
                "meta": {
                    "recommended": True,
                    "languages": ["zh-Hans", "zh-Hant", "en"],
                    "modelFamily": "PP-OCRv5-mobile",
                    "detModel": "det.onnx",
                    "recModel": "rec.onnx",
                    "dictFile": "dict.txt",
                    "license": "Apache-2.0",
                },
                "files": [
                    {
                        "name": asset["name"],
                        "urls": [asset["browser_download_url"]],
                        "sha256": sha,
                        "sizeBytes": size,
                        "extractZip": True,
                    }
                ],
            }
        )

    return synced


def merge_runtimes_doc(
    existing_doc: dict[str, Any],
    synced_packages: list[dict[str, Any]],
    *,
    now_iso: str | None = None,
) -> tuple[dict[str, Any], bool]:
    """将自动同步的受管包合并回现有 runtimes.json，保留其他手工维护的包条目。"""
    existing_packages = existing_doc.get("packages", [])
    if not isinstance(existing_packages, list):
        existing_packages = []

    synced_keys = {(pkg["category"], pkg["id"]) for pkg in synced_packages}
    preserved = [
        pkg
        for pkg in existing_packages
        if isinstance(pkg, dict)
        and (pkg.get("category"), pkg.get("id")) not in synced_keys
    ]

    merged_packages = [*synced_packages, *preserved]
    changed = merged_packages != existing_packages

    updated_at = existing_doc.get("updatedAt")
    if changed or not isinstance(updated_at, str) or not updated_at:
        updated_at = now_iso or dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    new_doc: dict[str, Any] = {}
    if "$schema" in existing_doc:
        new_doc["$schema"] = existing_doc["$schema"]
    new_doc["schemaVersion"] = 1
    new_doc["updatedAt"] = updated_at
    new_doc["packages"] = merged_packages
    return new_doc, changed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="从 GitHub Releases 自动同步 runtimes.json")
    parser.add_argument("--repo", default=DEFAULT_OCR_REPO, help="OCR Runtime GitHub 仓库（owner/name）")
    parser.add_argument("--manifest", type=Path, default=Path("runtimes.json"), help="runtimes.json 路径")
    parser.add_argument("--dry-run", action="store_true", help="仅检查并打印结果，不写入文件")
    args = parser.parse_args(argv)

    token = os.environ.get("GITHUB_TOKEN") or None
    api_url = f"https://api.github.com/repos/{args.repo}/releases?per_page=30"
    print(f"[sync] 正在拉取 Releases: {api_url}")
    releases = fetch_json(api_url, token=token)
    if not isinstance(releases, list):
        print(f"[error] GitHub API 返回格式异常: {type(releases).__name__}", file=sys.stderr)
        return 1

    existing_doc: dict[str, Any] = {"schemaVersion": 1, "packages": []}
    if args.manifest.is_file():
        existing_doc = json.loads(args.manifest.read_text(encoding="utf-8"))

    synced = build_synced_packages(releases)
    labels = [f"{pkg['category']}/{pkg['id']}@{pkg['version']}" for pkg in synced]
    print(f"[sync] 识别到 {len(synced)} 个受管包：{labels}")

    new_doc, changed = merge_runtimes_doc(existing_doc, synced)

    validator = _load_validator()
    errors = validator.validate_runtimes_doc(new_doc)
    if errors:
        print(f"[FAIL] 同步生成的 runtimes.json 未通过校验：", file=sys.stderr)
        for err in errors:
            print(f"  - {err}", file=sys.stderr)
        return 1

    if not changed:
        print("[OK] runtimes.json 无变更，跳过写入。")
        return 0

    if args.dry_run:
        print(json.dumps(new_doc, indent=2, ensure_ascii=False))
        return 0

    args.manifest.write_text(
        json.dumps(new_doc, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    print(f"[OK] 已更新 {args.manifest}（共 {len(new_doc['packages'])} 个运行时/模型包）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
