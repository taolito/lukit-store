#!/usr/bin/env python3
"""validate-runtimes.py 单元测试。"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT_PATH = REPO_ROOT / "scripts" / "validate-runtimes.py"
SPEC = importlib.util.spec_from_file_location("validate_runtimes", SCRIPT_PATH)
assert SPEC and SPEC.loader
vr = importlib.util.module_from_spec(SPEC)
sys.modules["validate_runtimes"] = vr
SPEC.loader.exec_module(vr)


class ValidateRuntimesTests(unittest.TestCase):
    def test_root_runtimes_json_is_valid(self) -> None:
        doc = json.loads((REPO_ROOT / "runtimes.json").read_text(encoding="utf-8"))
        self.assertEqual(vr.validate_runtimes_doc(doc), [])

    def test_example_runtimes_json_is_valid_with_placeholder(self) -> None:
        doc = json.loads(
            (REPO_ROOT / "schemas" / "runtimes.example.json").read_text(encoding="utf-8")
        )
        # 严格模式下应拦截全 0 / 全 1 占位 SHA-256
        strict_errors = vr.validate_runtimes_doc(doc, allow_zero_placeholder=False)
        self.assertTrue(any("占位摘要" in e for e in strict_errors))
        # 示例校验模式下结构应完全合法
        self.assertEqual(vr.validate_runtimes_doc(doc, allow_zero_placeholder=True), [])

    def test_rejects_bad_sha_http_url_and_missing_entry_binary(self) -> None:
        bad_doc = {
            "schemaVersion": 1,
            "packages": [
                {
                    "id": "lukit-ocr-runtime",
                    "category": "ocr-runtime",
                    "name": "Bad Runtime",
                    "version": "1.0.0",
                    "platforms": ["windows"],
                    "arches": ["x86_64"],
                    "files": [
                        {
                            "name": "runtime.zip",
                            "urls": ["http://insecure.example.com/runtime.zip"],
                            "sha256": "not-a-sha256",
                            "extractZip": True,
                        }
                    ],
                }
            ],
        }
        errors = vr.validate_runtimes_doc(bad_doc)
        self.assertTrue(any("entryBinary" in e for e in errors))
        self.assertTrue(any("https://" in e for e in errors))
        self.assertTrue(any("sha256" in e for e in errors))

    def test_compute_file_digest(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "demo.zip"
            payload = b"lukit-ocr-runtime-payload"
            p.write_bytes(payload)
            meta = vr.compute_file_digest(p)
            self.assertEqual(meta["name"], "demo.zip")
            self.assertEqual(meta["sha256"], hashlib.sha256(payload).hexdigest())
            self.assertEqual(meta["sizeBytes"], len(payload))
            self.assertTrue(meta["extractZip"])


if __name__ == "__main__":
    unittest.main()
