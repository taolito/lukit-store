#!/usr/bin/env python3
"""Build all plugins under plugins/* into deterministic .zip archives,
compute SHA-256 checksums, and generate store.json for Lukit."""

import argparse
import hashlib
import json
import os
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PLUGINS_DIR = ROOT / "plugins"
DIST_DIR = ROOT / "dist"
STORE_JSON = ROOT / "store.json"


def build_zip(plugin_dir: Path, out_zip: Path) -> str:
    files = sorted(
        p for p in plugin_dir.rglob("*") if p.is_file() and p.name != ".DS_Store"
    )
    with zipfile.ZipFile(out_zip, "w", zipfile.ZIP_DEFLATED) as zf:
        for file_path in files:
            arcname = file_path.relative_to(plugin_dir).as_posix()
            # 固定时间戳确保相同源码生成一致的 SHA-256
            info = zipfile.ZipInfo(arcname, date_time=(2026, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            zf.writestr(info, file_path.read_bytes())

    h = hashlib.sha256()
    with open(out_zip, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def main() -> None:
    parser = argparse.ArgumentParser(description="Build Lukit plugin store")
    parser.add_argument(
        "--store-name",
        default="Lukit 官方社区源",
        help="Display name in store.json",
    )
    parser.add_argument(
        "--base-url",
        default="https://github.com/taolito/lukit-store/releases/download/store-latest",
        help="Base URL prefix for plugin zip downloads",
    )
    args = parser.parse_args()
    base_url = args.base_url.rstrip("/")

    DIST_DIR.mkdir(parents=True, exist_ok=True)
    entries = []

    for plugin_dir in sorted(p for p in PLUGINS_DIR.iterdir() if p.is_dir()):
        manifest_path = plugin_dir / "manifest.json"
        if not manifest_path.exists():
            continue

        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        plugin_id = manifest["id"]
        version = manifest["version"]
        zip_name = f"{plugin_id}-{version}.zip"
        out_zip = DIST_DIR / zip_name

        sha256 = build_zip(plugin_dir, out_zip)
        entries.append(
            {
                "id": plugin_id,
                "name": manifest["name"],
                "version": version,
                "description": manifest.get("description", ""),
                "author": manifest.get("author", ""),
                "downloadUrl": f"{base_url}/{zip_name}",
                "sha256": sha256,
                "permissions": manifest.get("permissions", []),
            }
        )
        print(f"Built {zip_name}  sha256={sha256}")

    store_doc = {
        "name": args.store_name,
        "plugins": entries,
    }
    STORE_JSON.write_text(
        json.dumps(store_doc, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(f"Generated {STORE_JSON} with {len(entries)} plugin(s).")


if __name__ == "__main__":
    main()
