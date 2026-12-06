#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""scripts/verify_pr_packages.py 的单元测试（仅标准库 unittest）。"""

from __future__ import annotations

import hashlib
import json
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import verify_pr_packages as vp  # noqa: E402

PLUGIN_ID = "melody.test"
VERSION = "0.1.0"
WASM = b"\x00asm\x01\x00\x00\x00"


def default_permissions(**overrides: Any) -> dict[str, Any]:
    permissions: dict[str, Any] = {
        "fs_read": False,
        "fs_write": False,
        "http_domains": [],
        "kv": False,
        "notifications": False,
        "process_exec": False,
        "pty": False,
        "background_daemon": False,
        "local_server": False,
        "os_automation": False,
        "bus_invoke": [],
    }
    permissions.update(overrides)
    return permissions


def plugin_toml(
    *,
    plugin_id: str = PLUGIN_ID,
    version: str = VERSION,
    permissions: dict[str, Any] | None = None,
    entry: str = "plugin.wasm",
    include_permissions: bool = True,
    runtime_tier: str | None = None,
    sidecar_entries: dict[str, str] | None = None,
) -> bytes:
    permissions = default_permissions() if permissions is None else permissions
    lines = [
        f'id = "{plugin_id}"',
        'name = "测试插件"',
        f'version = "{version}"',
        'description = "用于单元测试的插件"',
        f'entry = "{entry}"',
    ]
    if runtime_tier is not None:
        lines.append(f'runtime_tier = "{runtime_tier}"')
    lines.extend(
        [
            "",
            "[navigation]",
            'icon = "sparkles"',
            'label = "测试"',
            "order = 100",
        ]
    )
    if sidecar_entries:
        lines.extend(["", "[sidecar_entries]"])
        for key, path in sidecar_entries.items():
            lines.append(f'"{key}" = "{path}"')
    if include_permissions:
        lines.extend(["", "[permissions]"])
        for key in (
            "fs_read",
            "fs_write",
            "http_domains",
            "kv",
            "notifications",
            "process_exec",
            "pty",
            "background_daemon",
            "local_server",
            "os_automation",
            "bus_invoke",
        ):
            value = permissions.get(
                key, False if key not in ("http_domains", "bus_invoke") else []
            )
            lines.append(f"{key} = {json.dumps(value, ensure_ascii=False)}")
    return ("\n".join(lines) + "\n").encode("utf-8")


def make_package(
    path: Path,
    *,
    wrapped: bool = False,
    manifest_permissions: dict[str, Any] | None = None,
    manifest_id: str = PLUGIN_ID,
    manifest_version: str = VERSION,
    manifest_entry: str = "plugin.wasm",
    entry_bytes: bytes = WASM,
    extra: dict[str, bytes] | None = None,
    include_permissions: bool = True,
    include_entry: bool = True,
    runtime_tier: str | None = None,
    sidecar_entries: dict[str, str] | None = None,
    directory_entries: list[str] | None = None,
    modes: dict[str, int] | None = None,
) -> Path:
    prefix = f"{PLUGIN_ID}/" if wrapped else ""
    files: dict[str, bytes] = {
        f"{prefix}plugin.toml": plugin_toml(
            plugin_id=manifest_id,
            version=manifest_version,
            permissions=manifest_permissions,
            entry=manifest_entry,
            include_permissions=include_permissions,
            runtime_tier=runtime_tier,
            sidecar_entries=sidecar_entries,
        ),
    }
    if include_entry:
        files[f"{prefix}{manifest_entry}"] = entry_bytes
    if extra:
        files.update(extra)

    modes = modes or {}
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        for name in directory_entries or []:
            directory_name = name if name.endswith("/") else f"{name}/"
            info = zipfile.ZipInfo(directory_name)
            info.external_attr = (0o040755 << 16) | 0x10
            archive.writestr(info, b"")
        for name, data in files.items():
            info = zipfile.ZipInfo(name)
            info.external_attr = modes.get(name, 0o100644) << 16
            archive.writestr(info, data)
    return path


def entry_for(
    package_path: Path,
    *,
    version: str = VERSION,
    permissions: dict[str, Any] | None = None,
    sha256: str | None = None,
    download_url: str | None = None,
    **overrides: Any,
) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "id": PLUGIN_ID,
        "name": "测试插件",
        "version": version,
        "author": "tester",
        "description": "用于单元测试的插件",
        "icon": "sparkles",
        "category": "productivity",
        "tags": ["test"],
        "permissions": permissions or default_permissions(),
        "homepage": "",
        "download_url": download_url or package_path.as_uri(),
        "sha256": (
            sha256
            if sha256 is not None
            else hashlib.sha256(package_path.read_bytes()).hexdigest()
        ),
        "min_host_version": "0.1.0",
    }
    entry.update(overrides)
    return entry


class VerifyPrPackagesTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def audit(
        self,
        entry: dict[str, Any],
        base_entry: dict[str, Any] | None = None,
        *,
        mode: str = "pr",
    ) -> vp.EntryAudit:
        return vp.audit_entry(
            entry,
            base_entry,
            mode=mode,
            allow_local_url=True,
        )

    def test_flat_package_passes(self) -> None:
        package = make_package(self.root / "flat.zip")
        result = self.audit(entry_for(package), mode="all")
        self.assertTrue(result.success, result.errors)
        self.assertTrue(result.sha256_ok)
        self.assertEqual(result.package_size, package.stat().st_size)

    def test_single_directory_package_passes(self) -> None:
        package = make_package(self.root / "wrapped.zip", wrapped=True)
        result = self.audit(entry_for(package), mode="all")
        self.assertTrue(result.success, result.errors)

    def test_sha256_mismatch_rejected(self) -> None:
        package = make_package(self.root / "sha.zip")
        entry = entry_for(package, sha256="0" * 64)
        result = self.audit(entry, mode="all")
        self.assertFalse(result.success)
        self.assertFalse(result.sha256_ok)
        self.assertTrue(any("SHA-256" in error for error in result.errors))

    def test_permission_spoof_rejected(self) -> None:
        package = make_package(
            self.root / "spoof.zip",
            manifest_permissions=default_permissions(fs_write=True),
        )
        entry = entry_for(package, permissions=default_permissions(fs_write=False))
        result = self.audit(entry, mode="all")
        self.assertFalse(result.success)
        self.assertTrue(any("权限声明不一致" in error for error in result.errors))
        self.assertTrue(any("fs_write" in error for error in result.errors))
        self.assertTrue(result.manifest_permissions["fs_write"])

    def test_zip_slip_rejected(self) -> None:
        package = make_package(
            self.root / "slip.zip",
            extra={"../evil.txt": b"evil"},
        )
        result = self.audit(entry_for(package), mode="all")
        self.assertFalse(result.success)
        self.assertTrue(
            any(".." in error or "路径" in error for error in result.errors)
        )

    def test_non_wasm_entry_rejected(self) -> None:
        package = make_package(
            self.root / "not-wasm.zip",
            entry_bytes=b"this is not wasm",
        )
        result = self.audit(entry_for(package), mode="all")
        self.assertFalse(result.success)
        self.assertTrue(any("WASM" in error for error in result.errors))

    def test_v3_permissions_are_compared(self) -> None:
        permissions = default_permissions(
            pty=True,
            background_daemon=True,
            local_server=True,
            os_automation=True,
        )
        package = make_package(
            self.root / "v3.zip", manifest_permissions=permissions
        )
        result = self.audit(
            entry_for(package, permissions=permissions), mode="all"
        )
        self.assertTrue(result.success, result.errors)
        self.assertTrue(result.manifest_permissions["pty"])
        self.assertTrue(result.manifest_permissions["background_daemon"])
        self.assertTrue(result.manifest_permissions["local_server"])
        self.assertTrue(result.manifest_permissions["os_automation"])

    def test_v3_permission_spoof_rejected(self) -> None:
        package = make_package(
            self.root / "v3-spoof.zip",
            manifest_permissions=default_permissions(os_automation=True),
        )
        result = self.audit(entry_for(package), mode="all")
        self.assertFalse(result.success)
        self.assertTrue(
            any("os_automation" in error for error in result.errors)
        )

    def test_sidecar_package_without_wasm_passes(self) -> None:
        sidecar_entries = {"worker": "bin/worker"}
        for wrapped in (False, True):
            package = make_package(
                self.root / f"sidecar-{wrapped}.zip",
                wrapped=wrapped,
                manifest_entry="bin/worker",
                entry_bytes=b"#!/bin/sh\necho ok\n",
                runtime_tier="sidecar",
                sidecar_entries=sidecar_entries,
            )
            result = self.audit(
                entry_for(
                    package,
                    runtime_tier="sidecar",
                    sidecar_entries=sidecar_entries,
                ),
                mode="all",
            )
            self.assertTrue(result.success, result.errors)
            self.assertEqual(result.runtime_tier, "sidecar")

    def test_wrapped_sidecar_with_directory_entries_passes(self) -> None:
        sidecar_entries = {"worker": "bin/worker"}
        package = make_package(
            self.root / "sidecar-dirs.zip",
            wrapped=True,
            manifest_entry="bin/worker",
            entry_bytes=b"#!/bin/sh\n",
            runtime_tier="sidecar",
            sidecar_entries=sidecar_entries,
            directory_entries=[f"{PLUGIN_ID}/bin/"],
        )
        result = self.audit(
            entry_for(
                package,
                runtime_tier="sidecar",
                sidecar_entries=sidecar_entries,
            ),
            mode="all",
        )
        self.assertTrue(result.success, result.errors)

    def test_sidecar_missing_declared_binary_rejected(self) -> None:
        sidecar_entries = {"worker": "bin/worker", "helper": "bin/missing-helper"}
        package = make_package(
            self.root / "sidecar-missing.zip",
            manifest_entry="bin/worker",
            entry_bytes=b"#!/bin/sh\n",
            runtime_tier="sidecar",
            sidecar_entries=sidecar_entries,
        )
        result = self.audit(
            entry_for(
                package,
                runtime_tier="sidecar",
                sidecar_entries=sidecar_entries,
            ),
            mode="all",
        )
        self.assertFalse(result.success)
        self.assertTrue(any("不存在" in error for error in result.errors))

    def test_sidecar_entry_must_be_listed_in_sidecar_entries(self) -> None:
        package = make_package(
            self.root / "sidecar-entry-unlisted.zip",
            manifest_entry="bin/other",
            entry_bytes=b"#!/bin/sh\necho other\n",
            runtime_tier="sidecar",
            sidecar_entries={"worker": "bin/worker"},
            extra={"bin/worker": b"#!/bin/sh\necho worker\n"},
        )
        result = self.audit(
            entry_for(
                package,
                runtime_tier="sidecar",
                sidecar_entries={"worker": "bin/worker"},
            ),
            mode="all",
        )
        self.assertFalse(result.success)
        self.assertTrue(
            any("未列入 sidecar_entries" in error for error in result.errors)
        )

    def test_sidecar_fallback_entry_must_exist(self) -> None:
        package = make_package(
            self.root / "sidecar-no-fallback.zip",
            include_entry=False,
            runtime_tier="sidecar",
            sidecar_entries={"worker": "bin/worker"},
            extra={"bin/worker": b"#!/bin/sh\necho worker\n"},
        )
        result = self.audit(
            entry_for(
                package,
                runtime_tier="sidecar",
                sidecar_entries={"worker": "bin/worker"},
            ),
            mode="all",
        )
        self.assertFalse(result.success)
        self.assertTrue(
            any("plugin.wasm" in error for error in result.errors)
        )

    def test_sidecar_with_platform_key_requires_fallback_entry(self) -> None:
        sidecar_entries = {
            "worker": "bin/worker",
            "macos-aarch64": "bin/worker",
        }
        package = make_package(
            self.root / "sidecar-platform.zip",
            include_entry=False,
            runtime_tier="sidecar",
            sidecar_entries=sidecar_entries,
            extra={"bin/worker": b"#!/bin/sh\necho worker\n"},
        )
        result = self.audit(
            entry_for(
                package,
                runtime_tier="sidecar",
                sidecar_entries=sidecar_entries,
            ),
            mode="all",
        )
        self.assertFalse(result.success)
        self.assertTrue(
            any("回退入口" in error for error in result.errors)
        )

    def test_sidecar_without_sidecar_entries_rejected(self) -> None:
        package = make_package(
            self.root / "sidecar-empty-map.zip",
            manifest_entry="bin/worker",
            entry_bytes=b"#!/bin/sh\n",
            runtime_tier="sidecar",
            sidecar_entries={},
        )
        result = self.audit(
            entry_for(package, runtime_tier="sidecar", sidecar_entries={}),
            mode="all",
        )
        self.assertFalse(result.success)
        self.assertTrue(
            any("非空" in error for error in result.errors)
        )

    def test_sidecar_path_traversal_rejected(self) -> None:
        package = make_package(
            self.root / "sidecar-traversal.zip",
            manifest_entry="bin/worker",
            entry_bytes=b"#!/bin/sh\n",
            runtime_tier="sidecar",
            sidecar_entries={"worker": "../evil"},
        )
        result = self.audit(
            entry_for(
                package,
                runtime_tier="sidecar",
                sidecar_entries={"worker": "../evil"},
            ),
            mode="all",
        )
        self.assertFalse(result.success)
        self.assertTrue(
            any("安全相对路径" in error for error in result.errors)
        )

    def test_sidecar_tier_must_be_declared_in_index(self) -> None:
        sidecar_entries = {"worker": "bin/worker"}
        package = make_package(
            self.root / "sidecar-tier.zip",
            manifest_entry="bin/worker",
            entry_bytes=b"#!/bin/sh\n",
            runtime_tier="sidecar",
            sidecar_entries=sidecar_entries,
        )
        result = self.audit(entry_for(package), mode="all")
        self.assertFalse(result.success)
        self.assertTrue(
            any("运行时档位不一致" in error for error in result.errors)
        )

    def test_sidecar_entries_must_match_index(self) -> None:
        package = make_package(
            self.root / "sidecar-entries.zip",
            manifest_entry="bin/worker",
            entry_bytes=b"#!/bin/sh\n",
            runtime_tier="sidecar",
            sidecar_entries={"worker": "bin/worker"},
        )
        result = self.audit(
            entry_for(
                package,
                runtime_tier="sidecar",
                sidecar_entries={"worker": "bin/other"},
            ),
            mode="all",
        )
        self.assertFalse(result.success)
        self.assertTrue(
            any("sidecar_entries 声明不一致" in error for error in result.errors)
        )

    def test_wasm_package_still_rejects_subdirectories(self) -> None:
        package = make_package(
            self.root / "wasm-subdir.zip",
            extra={"bin/worker": b"#!/bin/sh\n"},
        )
        result = self.audit(entry_for(package), mode="all")
        self.assertFalse(result.success)
        self.assertTrue(
            any("不允许子目录" in error for error in result.errors)
        )

    def test_same_version_silent_swap_rejected(self) -> None:
        old_package = make_package(
            self.root / "old.zip", extra={"readme.txt": b"old"}
        )
        new_package = make_package(
            self.root / "new.zip", extra={"readme.txt": b"new"}
        )
        base_entry = entry_for(old_package, version=VERSION)
        current_entry = entry_for(new_package, version=VERSION)
        result = self.audit(current_entry, base_entry)
        self.assertFalse(result.success)
        self.assertTrue(
            any("同版本" in error or "静默" in error for error in result.errors)
        )

    def test_version_rollback_rejected(self) -> None:
        package = make_package(self.root / "rollback.zip")
        base_entry = entry_for(package, version="0.2.0")
        current_entry = entry_for(package, version="0.1.0")
        result = self.audit(current_entry, base_entry)
        self.assertFalse(result.success)
        self.assertTrue(any("版本回退" in error for error in result.errors))

    def test_version_bump_passes(self) -> None:
        old_package = make_package(
            self.root / "v1.zip", extra={"readme.txt": b"v1"}
        )
        new_package = make_package(
            self.root / "v2.zip",
            manifest_version="0.2.0",
            extra={"readme.txt": b"v2"},
        )
        base_entry = entry_for(old_package, version="0.1.0")
        current_entry = entry_for(new_package, version="0.2.0")
        result = self.audit(current_entry, base_entry)
        self.assertTrue(result.success, result.errors)

    def test_settings_json_rejected(self) -> None:
        package = make_package(
            self.root / "settings.zip", extra={"settings.json": b"{}"}
        )
        result = self.audit(entry_for(package), mode="all")
        self.assertFalse(result.success)
        self.assertTrue(any("settings.json" in error for error in result.errors))

    def test_symlink_entry_rejected(self) -> None:
        package = make_package(
            self.root / "symlink.zip",
            extra={"link.txt": b"/etc/passwd"},
            modes={"link.txt": 0o120777},
        )
        result = self.audit(entry_for(package), mode="all")
        self.assertFalse(result.success)
        self.assertTrue(any("符号链接" in error for error in result.errors))

    def test_manifest_id_mismatch_rejected(self) -> None:
        package = make_package(
            self.root / "id.zip", manifest_id="melody.other"
        )
        result = self.audit(entry_for(package), mode="all")
        self.assertFalse(result.success)
        self.assertTrue(any("manifest.id" in error for error in result.errors))

    def test_permissions_default_to_false_and_empty(self) -> None:
        package = make_package(
            self.root / "defaults.zip", include_permissions=False
        )
        result = self.audit(entry_for(package), mode="all")
        self.assertTrue(result.success, result.errors)
        self.assertEqual(result.permissions, default_permissions())

    def test_report_generation(self) -> None:
        package = make_package(self.root / "report.zip")
        success = self.audit(entry_for(package), mode="all")
        report = vp.render_report(
            mode="all",
            base_ref=None,
            audits=[success],
            global_errors=[],
            index_label="index.json",
            allow_local_url=True,
        )
        self.assertIn("# Melody Alpha 插件包审查报告", report)
        self.assertIn(PLUGIN_ID, report)
        self.assertIn("SHA-256", report)
        self.assertIn("权限", report)
        self.assertIn("✅ 通过", report)

        bad_package = make_package(self.root / "report-bad.zip")
        failure = self.audit(
            entry_for(bad_package, sha256="0" * 64), mode="all"
        )
        failure_report = vp.render_report(
            mode="all",
            base_ref=None,
            audits=[failure],
            global_errors=[],
            index_label="index.json",
            allow_local_url=False,
        )
        self.assertIn("❌ 失败", failure_report)
        self.assertIn("失败原因", failure_report)
        self.assertIn("SHA-256 不匹配", failure_report)

        report_path = self.root / "review" / "pr-review-report.md"
        vp.write_report(report_path, failure_report)
        self.assertEqual(
            report_path.read_text(encoding="utf-8"), failure_report
        )

    def test_pr_selection_only_changed_entries(self) -> None:
        base = [
            {"id": "melody.a", "version": "1.0.0"},
            {"id": "melody.b", "version": "1.0.0"},
        ]
        current = [
            {"id": "melody.a", "version": "1.0.0"},
            {"id": "melody.b", "version": "1.1.0"},
            {"id": "melody.c", "version": "0.1.0"},
        ]
        selected = vp.select_entries(current, base, "pr")
        self.assertEqual(
            [entry["id"] for entry, _ in selected],
            ["melody.b", "melody.c"],
        )

    def test_empty_change_report(self) -> None:
        selected = vp.select_entries([], [], "pr")
        self.assertEqual(selected, [])
        report = vp.render_report(
            mode="pr",
            base_ref="origin/main",
            audits=[],
            global_errors=[],
            index_label="index.json",
            allow_local_url=False,
        )
        self.assertIn("没有新增或修改", report)

    def test_semver_comparison(self) -> None:
        self.assertGreater(vp.compare_semver("0.2.0", "0.1.9"), 0)
        self.assertLess(vp.compare_semver("0.1.0-rc.1", "0.1.0"), 0)
        self.assertLess(
            vp.compare_semver("0.1.0-alpha.1", "0.1.0-alpha.beta"), 0
        )
        self.assertEqual(vp.compare_semver("1.0.0+build.1", "1.0.0+build.2"), 0)


if __name__ == "__main__":
    unittest.main()
