#!/usr/bin/env python3
"""校验 runtimes.json 结构与安全约束，并提供本地产物 SHA-256 / 字节数计算工具。"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import urllib.request
from pathlib import Path
from typing import Any

SAFE_ID_RE = re.compile(r"^[A-Za-z0-9_-][A-Za-z0-9_.-]{0,63}$")
SAFE_FILE_RE = re.compile(r"^[A-Za-z0-9._-]+$")
SEMVER_RE = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+([+-][0-9A-Za-z.-]+)?$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")

ALLOWED_CATEGORIES = {
    "ocr-runtime",
    "ocr-model",
    "stt-runtime",
    "tts-runtime",
    "llm-runtime",
    "vision-model",
}
ALLOWED_PLATFORMS = {"windows", "macos", "linux"}
ALLOWED_ARCHES = {"x86_64", "aarch64"}


class RuntimeValidationError(ValueError):
    """runtimes.json 校验失败异常。"""


def validate_runtimes_doc(doc: Any, *, allow_zero_placeholder: bool = False) -> list[str]:
    """校验 runtimes.json 文档结构，返回错误列表（为空表示通过）。"""
    errors: list[str] = []
    if not isinstance(doc, dict):
        return ["顶层必须是 JSON 对象"]

    if doc.get("schemaVersion") != 1:
        errors.append(f"schemaVersion 必须为 1，当前为: {doc.get('schemaVersion')!r}")

    packages = doc.get("packages")
    if not isinstance(packages, list):
        errors.append("packages 必须是数组")
        return errors

    seen_keys: set[tuple[str, str, tuple[str, ...], tuple[str, ...]]] = set()

    for idx, pkg in enumerate(packages):
        prefix = f"packages[{idx}]"
        if not isinstance(pkg, dict):
            errors.append(f"{prefix}: 必须是对象")
            continue

        pkg_id = pkg.get("id")
        if not isinstance(pkg_id, str) or not SAFE_ID_RE.match(pkg_id) or ".." in pkg_id:
            errors.append(f"{prefix}.id 非法: {pkg_id!r}")

        category = pkg.get("category")
        if category not in ALLOWED_CATEGORIES:
            errors.append(f"{prefix}.category 不在允许列表 {sorted(ALLOWED_CATEGORIES)} 中: {category!r}")

        name = pkg.get("name")
        if not isinstance(name, str) or not name.strip():
            errors.append(f"{prefix}.name 不能为空")

        version = pkg.get("version")
        if not isinstance(version, str) or not SEMVER_RE.match(version):
            errors.append(f"{prefix}.version 必须是合法 SemVer: {version!r}")

        platforms = pkg.get("platforms", [])
        if not isinstance(platforms, list) or any(p not in ALLOWED_PLATFORMS for p in platforms):
            errors.append(f"{prefix}.platforms 包含非法平台: {platforms!r}")

        arches = pkg.get("arches", [])
        if not isinstance(arches, list) or any(a not in ALLOWED_ARCHES for a in arches):
            errors.append(f"{prefix}.arches 包含非法架构: {arches!r}")

        if isinstance(pkg_id, str) and isinstance(category, str) and isinstance(platforms, list) and isinstance(arches, list):
            dedup_key = (
                category,
                pkg_id,
                tuple(sorted(platforms)),
                tuple(sorted(arches)),
            )
            if dedup_key in seen_keys:
                errors.append(f"{prefix}: 存在重复包条目 {dedup_key}")
            seen_keys.add(dedup_key)

        entry_binary = pkg.get("entryBinary")
        if isinstance(category, str) and category.endswith("-runtime"):
            if not isinstance(entry_binary, str) or not entry_binary.strip():
                errors.append(f"{prefix}.entryBinary: runtime 类别必须声明入口可执行文件")
            elif ".." in entry_binary or entry_binary.startswith(("/", "\\")):
                errors.append(f"{prefix}.entryBinary 包含非法路径: {entry_binary!r}")

        files = pkg.get("files")
        if not isinstance(files, list) or len(files) == 0:
            errors.append(f"{prefix}.files 必须是非空数组")
            continue

        for f_idx, f_item in enumerate(files):
            fp = f"{prefix}.files[{f_idx}]"
            if not isinstance(f_item, dict):
                errors.append(f"{fp}: 必须是对象")
                continue

            fname = f_item.get("name")
            if not isinstance(fname, str) or not SAFE_FILE_RE.match(fname) or ".." in fname:
                errors.append(f"{fp}.name 非法: {fname!r}")

            urls = f_item.get("urls")
            if not isinstance(urls, list) or len(urls) == 0:
                errors.append(f"{fp}.urls 必须是非空 HTTPS URL 数组")
            else:
                for u_idx, url in enumerate(urls):
                    if not isinstance(url, str) or not url.startswith("https://"):
                        errors.append(f"{fp}.urls[{u_idx}] 必须是 https:// 链接: {url!r}")

            sha = f_item.get("sha256")
            if not isinstance(sha, str) or not SHA256_RE.match(sha):
                errors.append(f"{fp}.sha256 必须是 64 位小写十六进制字符串: {sha!r}")
            elif not allow_zero_placeholder and len(set(sha)) == 1:
                errors.append(f"{fp}.sha256 不允许使用全重复占位摘要: {sha}")

            size_bytes = f_item.get("sizeBytes")
            if size_bytes is not None and (not isinstance(size_bytes, int) or size_bytes <= 0):
                errors.append(f"{fp}.sizeBytes 必须是正整数或 null: {size_bytes!r}")

            extract_zip = f_item.get("extractZip", False)
            if not isinstance(extract_zip, bool):
                errors.append(f"{fp}.extractZip 必须是布尔值: {extract_zip!r}")

    return errors


def compute_file_digest(file_path: Path) -> dict[str, Any]:
    h = hashlib.sha256()
    total = 0
    with file_path.open("rb") as fh:
        while True:
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
            total += len(chunk)
    return {
        "name": file_path.name,
        "sha256": h.hexdigest(),
        "sizeBytes": total,
        "extractZip": file_path.suffix.lower() == ".zip",
    }


def check_urls_reachable(doc: dict[str, Any], timeout: float = 10.0) -> list[str]:
    errors: list[str] = []
    for pkg in doc.get("packages", []):
        for f_item in pkg.get("files", []):
            ok_any = False
            last_err = ""
            for url in f_item.get("urls", []):
                req = urllib.request.Request(
                    url,
                    method="HEAD",
                    headers={"User-Agent": "lukit-store-validator/1.0"},
                )
                try:
                    with urllib.request.urlopen(req, timeout=timeout) as resp:
                        if 200 <= resp.status < 400:
                            ok_any = True
                            break
                except Exception as exc:  # noqa: BLE001
                    last_err = str(exc)
            if not ok_any:
                errors.append(
                    f"包 {pkg.get('id')} 文件 {f_item.get('name')} 所有镜像源均不可达: {last_err}"
                )
    return errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="校验 Lukit runtimes.json 清单")
    parser.add_argument(
        "manifest",
        nargs="?",
        default="runtimes.json",
        help="待校验的 runtimes.json 路径（默认 runtimes.json）",
    )
    parser.add_argument(
        "--allow-placeholder",
        action="store_true",
        help="允许模板示例中的占位 SHA-256（仅用于校验 runtimes.example.json）",
    )
    parser.add_argument(
        "--check-urls",
        action="store_true",
        help="执行远程 HTTP HEAD 检查每个文件至少有一个可用镜像源",
    )
    parser.add_argument(
        "--hash-file",
        type=Path,
        default=None,
        help="计算本地压缩包/模型文件的 sha256 与 sizeBytes 并输出 JSON 片段",
    )
    args = parser.parse_args(argv)

    if args.hash_file is not None:
        if not args.hash_file.is_file():
            print(f"[error] 文件不存在: {args.hash_file}", file=sys.stderr)
            return 1
        print(json.dumps(compute_file_digest(args.hash_file), indent=2, ensure_ascii=False))
        return 0

    manifest_path = Path(args.manifest)
    if not manifest_path.is_file():
        print(f"[error] 清单文件不存在: {manifest_path}", file=sys.stderr)
        return 1

    try:
        doc = json.loads(manifest_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        print(f"[error] JSON 解析失败: {exc}", file=sys.stderr)
        return 1

    errors = validate_runtimes_doc(doc, allow_zero_placeholder=args.allow_placeholder)
    if not errors and args.check_urls:
        errors.extend(check_urls_reachable(doc))

    if errors:
        print(f"[FAIL] {manifest_path} 校验发现 {len(errors)} 项问题：", file=sys.stderr)
        for err in errors:
            print(f"  - {err}", file=sys.stderr)
        return 1

    pkg_count = len(doc.get("packages", []))
    print(f"[OK] {manifest_path} 校验通过（共 {pkg_count} 个运行时/模型包）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
