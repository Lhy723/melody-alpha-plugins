#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""scripts/sync_releases.py 的单元测试（仅标准库，全部本地 fixture）。"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import sync_releases as sync  # noqa: E402

WASM = b"\x00asm\x01\x00\x00\x00"
PLUGIN_ID = "melody.test"


def default_permissions(**overrides):
    permissions = {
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
    plugin_id: str,
    version: str,
    permissions: dict | None = None,
    *,
    entry: str = "plugin.wasm",
    runtime_tier: str | None = None,
    sidecar_entries: dict[str, str] | None = None,
) -> bytes:
    permissions = default_permissions() if permissions is None else permissions
    lines = [
        f'id = "{plugin_id}"',
        'name = "测试插件"',
        f'version = "{version}"',
        'description = "用于自动同步测试的插件"',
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
    plugin_id: str,
    version: str,
    permissions: dict | None = None,
    *,
    entry: str = "plugin.wasm",
    entry_bytes: bytes = WASM,
    runtime_tier: str | None = None,
    sidecar_entries: dict[str, str] | None = None,
    extra: dict[str, bytes] | None = None,
) -> Path:
    files = {
        "plugin.toml": plugin_toml(
            plugin_id,
            version,
            permissions,
            entry=entry,
            runtime_tier=runtime_tier,
            sidecar_entries=sidecar_entries,
        ),
        entry: entry_bytes,
    }
    if extra:
        files.update(extra)
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in files.items():
            info = zipfile.ZipInfo(name)
            info.external_attr = 0o100644 << 16
            archive.writestr(info, data)
    return path


def make_entry(
    plugin_id: str,
    version: str = "0.1.0",
    permissions: dict | None = None,
    repo: str | None = None,
    *,
    runtime_tier: str | None = None,
    sidecar_entries: dict[str, str] | None = None,
) -> dict:
    repo = repo or f"acme/{plugin_id.replace('.', '-')}"
    entry = {
        "id": plugin_id,
        "name": "测试插件",
        "version": version,
        "author": "tester",
        "description": "用于自动同步测试的插件",
        "icon": "sparkles",
        "category": "productivity",
        "tags": ["test"],
        "permissions": default_permissions()
        if permissions is None
        else permissions,
        "homepage": f"https://github.com/{repo}",
        "download_url": (
            f"https://github.com/{repo}/releases/download/"
            f"v{version}/{plugin_id}-{version}.zip"
        ),
        "sha256": "0" * 64,
        "min_host_version": "0.1.0",
    }
    if runtime_tier is not None:
        entry["runtime_tier"] = runtime_tier
    if sidecar_entries:
        entry["sidecar_entries"] = dict(sidecar_entries)
    return entry


def make_release(
    plugin_id: str,
    version: str,
    repo: str,
    *,
    asset_name: str | None = None,
) -> dict:
    asset_name = asset_name or f"{plugin_id}-{version}.zip"
    asset_url = (
        f"https://github.com/{repo}/releases/download/"
        f"v{version}/{asset_name}"
    )
    return {
        "tag_name": f"v{version}",
        "name": f"v{version}",
        "draft": False,
        "prerelease": False,
        "html_url": f"https://github.com/{repo}/releases/tag/v{version}",
        "assets": [
            {
                "name": asset_name,
                "browser_download_url": asset_url,
                "size": 1234,
                "state": "uploaded",
            }
        ],
    }


def fake_download_factory(package_map: dict[str, Path]):
    def fake_download(url: str, allow_local_url: bool):
        source = package_map[url]
        file_descriptor, temporary_name = tempfile.mkstemp(suffix=".zip")
        os.close(file_descriptor)
        destination = Path(temporary_name)
        shutil.copyfile(source, destination)
        return destination, destination.stat().st_size

    return fake_download


class SyncReleasesTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def write_index(self, entries: list[dict], updated_at: str = "2026-12-03T00:00:00Z") -> Path:
        path = self.root / "index.json"
        path.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "updated_at": updated_at,
                    "plugins": entries,
                },
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        return path

    def run_sync(
        self,
        index_path: Path,
        releases: dict[str, dict],
        package_map: dict[str, Path],
        *,
        plugin_id: str | None = None,
    ) -> sync.SyncResult:
        with mock.patch.object(
            sync.verify,
            "download_package",
            side_effect=fake_download_factory(package_map),
        ):
            return sync.run_sync(
                index_path,
                plugin_id=plugin_id,
                release_fetcher=lambda repo, token: releases[repo.full_name],
            )

    def assert_valid_index(self, index_path: Path) -> None:
        proc = subprocess.run(
            [sys.executable, str(sync.VALIDATE_SCRIPT), str(index_path)],
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def fixture(
        self,
        plugin_id: str,
        *,
        old_permissions: dict | None = None,
        new_permissions: dict | None = None,
        repo: str | None = None,
        entry_bytes: bytes = WASM,
        new_version: str = "0.2.0",
        entry: str = "plugin.wasm",
        old_runtime_tier: str | None = None,
        new_runtime_tier: str | None = None,
        old_sidecar_entries: dict[str, str] | None = None,
        new_sidecar_entries: dict[str, str] | None = None,
        extra: dict[str, bytes] | None = None,
    ):
        repo = repo or f"acme/{plugin_id.replace('.', '-')}"
        package = make_package(
            self.root / f"{plugin_id}-{new_version}.zip",
            plugin_id,
            new_version,
            new_permissions,
            entry=entry,
            entry_bytes=entry_bytes,
            runtime_tier=new_runtime_tier,
            sidecar_entries=new_sidecar_entries,
            extra=extra,
        )
        entry_data = make_entry(
            plugin_id,
            "0.1.0",
            old_permissions,
            repo=repo,
            runtime_tier=old_runtime_tier,
            sidecar_entries=old_sidecar_entries,
        )
        release = make_release(plugin_id, new_version, repo)
        asset_url = release["assets"][0]["browser_download_url"]
        return entry_data, release, asset_url, package

    def test_groups_and_single_plugin_isolation(self) -> None:
        good_entry, good_release, good_url, good_package = self.fixture(
            "melody.good",
            old_permissions=default_permissions(fs_read=True),
            new_permissions=default_permissions(fs_read=True),
            repo="acme/good",
        )
        perm_entry, perm_release, perm_url, perm_package = self.fixture(
            "melody.perm",
            old_permissions=default_permissions(fs_write=False),
            new_permissions=default_permissions(fs_write=True),
            repo="acme/perm",
        )
        bad_entry, bad_release, bad_url, bad_package = self.fixture(
            "melody.bad",
            repo="acme/bad",
            entry_bytes=b"not wasm",
        )
        same_entry = make_entry(
            "melody.same", "0.2.0", repo="acme/same"
        )
        same_release = make_release("melody.same", "0.2.0", "acme/same")

        index = self.write_index(
            [good_entry, perm_entry, bad_entry, same_entry]
        )
        result = self.run_sync(
            index,
            {
                "acme/good": good_release,
                "acme/perm": perm_release,
                "acme/bad": bad_release,
                "acme/same": same_release,
            },
            {
                good_url: good_package,
                perm_url: perm_package,
                bad_url: bad_package,
            },
        )

        self.assertEqual(result.checked, 4)
        self.assertEqual(
            [update.id for update in result.safe_updates], ["melody.good"]
        )
        self.assertEqual(
            [update.id for update in result.permission_review_updates],
            ["melody.perm"],
        )
        self.assertEqual(
            [item["id"] for item in result.errors], ["melody.bad"]
        )
        self.assertEqual(
            [item["id"] for item in result.skipped], ["melody.same"]
        )
        self.assertEqual(
            result.safe_updates[0].entry["version"], "0.2.0"
        )
        self.assertTrue(
            result.permission_review_updates[0].permission_diff.expanded
        )

    def test_apply_safe_writes_only_safe_updates_and_validates(self) -> None:
        good_entry, good_release, good_url, good_package = self.fixture(
            "melody.good", repo="acme/good"
        )
        perm_entry, perm_release, perm_url, perm_package = self.fixture(
            "melody.perm",
            old_permissions=default_permissions(fs_write=False),
            new_permissions=default_permissions(fs_write=True),
            repo="acme/perm",
        )
        index = self.write_index([good_entry, perm_entry])
        result = self.run_sync(
            index,
            {"acme/good": good_release, "acme/perm": perm_release},
            {good_url: good_package, perm_url: perm_package},
        )

        applied = sync.apply_updates(index, result.safe_updates)
        self.assertEqual(applied, ["melody.good"])
        data = json.loads(index.read_text(encoding="utf-8"))
        by_id = {entry["id"]: entry for entry in data["plugins"]}
        self.assertEqual(by_id["melody.good"]["version"], "0.2.0")
        self.assertEqual(by_id["melody.perm"]["version"], "0.1.0")
        self.assertNotEqual(data["updated_at"], "2026-12-03T00:00:00Z")
        self.assertEqual(by_id["melody.good"]["name"], "测试插件")
        self.assertEqual(
            by_id["melody.good"]["sha256"],
            result.safe_updates[0].sha256,
        )
        self.assert_valid_index(index)

    def test_apply_plugin_writes_permission_review_update(self) -> None:
        perm_entry, perm_release, perm_url, perm_package = self.fixture(
            "melody.perm",
            old_permissions=default_permissions(fs_write=False),
            new_permissions=default_permissions(fs_write=True),
            repo="acme/perm",
        )
        index = self.write_index([perm_entry])
        result = self.run_sync(
            index,
            {"acme/perm": perm_release},
            {perm_url: perm_package},
        )
        self.assertEqual(len(result.permission_review_updates), 1)

        applied = sync.apply_updates(
            index, result.permission_review_updates
        )
        self.assertEqual(applied, ["melody.perm"])
        data = json.loads(index.read_text(encoding="utf-8"))
        entry = data["plugins"][0]
        self.assertEqual(entry["version"], "0.2.0")
        self.assertTrue(entry["permissions"]["fs_write"])
        self.assert_valid_index(index)

    def test_v3_high_risk_permissions_require_review(self) -> None:
        new_permissions = default_permissions(
            pty=True,
            background_daemon=True,
            local_server=True,
            os_automation=True,
        )
        entry, release, asset_url, package = self.fixture(
            "melody.v3", new_permissions=new_permissions, repo="acme/v3"
        )
        index = self.write_index([entry])
        result = self.run_sync(
            index, {"acme/v3": release}, {asset_url: package}
        )

        self.assertEqual(result.safe_updates, [])
        self.assertEqual(
            [update.id for update in result.permission_review_updates],
            ["melody.v3"],
        )
        update = result.permission_review_updates[0]
        for key in (
            "pty",
            "background_daemon",
            "local_server",
            "os_automation",
        ):
            self.assertTrue(update.permission_diff.added[key])
            self.assertIn(key, update.pr_body)
            self.assertIn(key, update.permission_diff.summary)

    def test_wasm_to_sidecar_requires_permission_review(self) -> None:
        sidecar_entries = {"worker": "bin/worker"}
        for old_tier in (None, "wasm"):
            with self.subTest(old_tier=old_tier):
                plugin_id = f"melody.sidecar{old_tier or 'legacy'}"
                entry, release, asset_url, package = self.fixture(
                    plugin_id,
                    repo=f"acme/{plugin_id.replace('.', '-')}",
                    entry="bin/worker",
                    entry_bytes=b"#!/bin/sh\necho ok\n",
                    old_runtime_tier=old_tier,
                    new_runtime_tier="sidecar",
                    new_sidecar_entries=sidecar_entries,
                )
                index = self.write_index([entry])
                result = self.run_sync(
                    index,
                    {f"acme/{plugin_id.replace('.', '-')}": release},
                    {asset_url: package},
                )

                self.assertEqual(result.safe_updates, [])
                self.assertEqual(
                    [update.id for update in result.permission_review_updates],
                    [plugin_id],
                )
                update = result.permission_review_updates[0]
                self.assertTrue(update.permission_diff.sidecar_escalation)
                self.assertIn(
                    "原生可信进程（Sidecar），不受 WASM 权限沙箱限制，需人工审批",
                    update.pr_body,
                )
                self.assertEqual(update.entry["runtime_tier"], "sidecar")
                self.assertEqual(
                    update.entry["sidecar_entries"], sidecar_entries
                )

                applied = sync.apply_updates(
                    index, result.permission_review_updates
                )
                self.assertEqual(applied, [plugin_id])
                data = json.loads(index.read_text(encoding="utf-8"))
                stored = data["plugins"][0]
                self.assertEqual(stored["runtime_tier"], "sidecar")
                self.assertEqual(
                    stored["sidecar_entries"], sidecar_entries
                )
                self.assert_valid_index(index)

    def test_sidecar_entry_not_listed_is_rejected_by_sync(self) -> None:
        entry, release, asset_url, package = self.fixture(
            "melody.unlisted",
            repo="acme/unlisted",
            entry="bin/other",
            entry_bytes=b"#!/bin/sh\necho other\n",
            old_runtime_tier="sidecar",
            new_runtime_tier="sidecar",
            new_sidecar_entries={"worker": "bin/worker"},
            extra={"bin/worker": b"#!/bin/sh\necho worker\n"},
        )
        index = self.write_index([entry])
        result = self.run_sync(
            index, {"acme/unlisted": release}, {asset_url: package}
        )

        self.assertEqual(result.safe_updates, [])
        self.assertEqual(result.permission_review_updates, [])
        self.assertEqual([item["id"] for item in result.errors], ["melody.unlisted"])
        self.assertTrue(
            any(
                "未列入" in item["message"]
                for item in result.errors
            )
        )

    def test_version_equal_or_lower_is_skipped(self) -> None:
        same_entry = make_entry("melody.same", "0.2.0", repo="acme/same")
        index = self.write_index([same_entry])
        for tag in ("v0.2.0", "v0.1.9"):
            result = self.run_sync(
                index,
                {"acme/same": make_release("melody.same", tag.lstrip("v"), "acme/same")},
                {},
            )
            self.assertEqual(result.safe_updates, [])
            self.assertEqual(result.permission_review_updates, [])
            self.assertEqual(len(result.skipped), 1)
            self.assertEqual(result.errors, [])

    def test_compare_permissions(self) -> None:
        base = default_permissions()
        same = sync.compare_permissions(base, base)
        self.assertFalse(same.expanded)
        self.assertEqual(same.added, {})
        self.assertEqual(same.removed, {})

        narrowed = sync.compare_permissions(
            default_permissions(fs_read=True), default_permissions(fs_read=False)
        )
        self.assertFalse(narrowed.expanded)
        self.assertTrue(narrowed.removed["fs_read"])

        bool_expanded = sync.compare_permissions(
            default_permissions(fs_write=False),
            default_permissions(fs_write=True),
        )
        self.assertTrue(bool_expanded.expanded)
        self.assertTrue(bool_expanded.added["fs_write"])

        domain_expanded = sync.compare_permissions(
            default_permissions(http_domains=[]),
            default_permissions(http_domains=["api.example.com"]),
        )
        self.assertTrue(domain_expanded.expanded)
        self.assertEqual(
            domain_expanded.added["http_domains"], ["api.example.com"]
        )

        bus_expanded = sync.compare_permissions(
            default_permissions(bus_invoke=[]),
            default_permissions(bus_invoke=["melody.notes"]),
        )
        self.assertTrue(bus_expanded.expanded)
        self.assertEqual(bus_expanded.added["bus_invoke"], ["melody.notes"])

        v3_expanded = sync.compare_permissions(
            default_permissions(),
            default_permissions(
                pty=True,
                background_daemon=True,
                local_server=True,
                os_automation=True,
            ),
        )
        self.assertTrue(v3_expanded.expanded)
        for key in (
            "pty",
            "background_daemon",
            "local_server",
            "os_automation",
        ):
            self.assertTrue(v3_expanded.added[key])

        sidecar_escalation = sync.compare_permissions(
            default_permissions(),
            default_permissions(),
            old_runtime_tier="wasm",
            new_runtime_tier="sidecar",
            new_sidecar_entries={"worker": "bin/worker"},
        )
        self.assertTrue(sidecar_escalation.expanded)
        self.assertTrue(sidecar_escalation.sidecar_escalation)
        self.assertIn("runtime_tier", sidecar_escalation.summary)

        sidecar_unchanged = sync.compare_permissions(
            default_permissions(),
            default_permissions(),
            old_runtime_tier="sidecar",
            new_runtime_tier="sidecar",
        )
        self.assertFalse(sidecar_unchanged.expanded)
        self.assertFalse(sidecar_unchanged.sidecar_escalation)

        sidecar_downgrade = sync.compare_permissions(
            default_permissions(),
            default_permissions(),
            old_runtime_tier="sidecar",
            new_runtime_tier="wasm",
        )
        self.assertFalse(sidecar_downgrade.expanded)
        self.assertFalse(sidecar_downgrade.sidecar_escalation)

        narrowed_domain = sync.compare_permissions(
            default_permissions(http_domains=["a.example.com"]),
            default_permissions(http_domains=[]),
        )
        self.assertFalse(narrowed_domain.expanded)
        self.assertEqual(
            narrowed_domain.removed["http_domains"], ["a.example.com"]
        )

        mixed = sync.compare_permissions(
            default_permissions(http_domains=["old.example.com"]),
            default_permissions(http_domains=["new.example.com"]),
        )
        self.assertTrue(mixed.expanded)
        self.assertEqual(mixed.added["http_domains"], ["new.example.com"])
        self.assertEqual(mixed.removed["http_domains"], ["old.example.com"])

    def test_asset_matching(self) -> None:
        release = {
            "assets": [
                {
                    "name": "other.zip",
                    "browser_download_url": "https://example.com/other.zip",
                    "state": "uploaded",
                },
                {
                    "name": f"{PLUGIN_ID}-0.2.0.zip",
                    "browser_download_url": "https://example.com/exact.zip",
                    "state": "uploaded",
                },
            ]
        }
        asset = sync.match_zip_asset(release, PLUGIN_ID, "0.2.0")
        self.assertEqual(asset["name"], f"{PLUGIN_ID}-0.2.0.zip")

        unique = {
            "assets": [
                {
                    "name": "bundle.zip",
                    "browser_download_url": "https://example.com/bundle.zip",
                    "state": "uploaded",
                }
            ]
        }
        self.assertEqual(
            sync.match_zip_asset(unique, PLUGIN_ID, "0.2.0")["name"],
            "bundle.zip",
        )

        with self.assertRaises(sync.SyncError):
            sync.match_zip_asset({"assets": []}, PLUGIN_ID, "0.2.0")
        with self.assertRaises(sync.SyncError):
            sync.match_zip_asset(
                {
                    "assets": [
                        {
                            "name": "a.zip",
                            "browser_download_url": "https://example.com/a.zip",
                            "state": "uploaded",
                        },
                        {
                            "name": "b.zip",
                            "browser_download_url": "https://example.com/b.zip",
                            "state": "uploaded",
                        },
                    ]
                },
                PLUGIN_ID,
                "0.2.0",
            )

    def test_parse_github_repo(self) -> None:
        repo = sync.parse_github_repo(
            {
                "homepage": "https://github.com/Acme/Repo",
                "download_url": "https://example.com/ignored.zip",
            }
        )
        self.assertIsNotNone(repo)
        self.assertEqual(repo.full_name, "Acme/Repo")

        fallback = sync.parse_github_repo(
            {
                "homepage": "https://example.com/project",
                "download_url": "https://github.com/acme/plugins/releases/download/v1.0/a.zip",
            }
        )
        self.assertIsNotNone(fallback)
        self.assertEqual(fallback.full_name, "acme/plugins")

        self.assertIsNone(
            sync.parse_github_repo(
                {
                    "homepage": "https://example.com",
                    "download_url": "https://example.com/a.zip",
                }
            )
        )

    def test_parse_tag_version(self) -> None:
        self.assertEqual(sync.parse_tag_version("v0.2.0"), "0.2.0")
        self.assertEqual(sync.parse_tag_version("0.2.0"), "0.2.0")
        self.assertEqual(sync.parse_tag_version("V0.2.0"), "0.2.0")
        with self.assertRaises(sync.SyncError):
            sync.parse_tag_version("release-0.2.0")

    def test_non_github_repository_is_skipped(self) -> None:
        entry = make_entry("melody.web", repo="not-github")
        entry["homepage"] = "https://example.com/project"
        entry["download_url"] = "https://example.com/releases/a.zip"
        index = self.write_index([entry])
        result = self.run_sync(index, {}, {})
        self.assertEqual(len(result.skipped), 1)
        self.assertIn("GitHub", result.skipped[0]["reason"])
        self.assertEqual(result.errors, [])

    def test_fetch_latest_release_sends_token(self) -> None:
        response = mock.MagicMock()
        response.read.return_value = json.dumps(
            {"tag_name": "v0.2.0", "assets": []}
        ).encode("utf-8")
        response.__enter__.return_value = response
        with mock.patch.object(
            sync.urllib.request, "urlopen", return_value=response
        ) as urlopen:
            release = sync.fetch_latest_release(
                sync.GitHubRepo("acme", "repo"), "secret-token"
            )
        self.assertEqual(release["tag_name"], "v0.2.0")
        request = urlopen.call_args[0][0]
        self.assertEqual(
            request.get_header("Authorization"), "Bearer secret-token"
        )

    def test_report_and_pr_bodies(self) -> None:
        good_entry, good_release, good_url, good_package = self.fixture(
            "melody.good", repo="acme/good"
        )
        perm_entry, perm_release, perm_url, perm_package = self.fixture(
            "melody.perm",
            old_permissions=default_permissions(fs_write=False),
            new_permissions=default_permissions(fs_write=True),
            repo="acme/perm",
        )
        bad_entry, bad_release, bad_url, bad_package = self.fixture(
            "melody.bad", repo="acme/bad", entry_bytes=b"not wasm"
        )
        index = self.write_index([good_entry, perm_entry, bad_entry])
        result = self.run_sync(
            index,
            {
                "acme/good": good_release,
                "acme/perm": perm_release,
                "acme/bad": bad_release,
            },
            {
                good_url: good_package,
                perm_url: perm_package,
                bad_url: bad_package,
            },
        )

        summary = sync.render_summary(result)
        self.assertIn("安全更新", summary)
        self.assertIn("待审批", summary)
        self.assertIn("错误", summary)
        self.assertIn("melody.good", summary)
        self.assertIn("melody.bad", summary)

        permission_body = result.permission_review_updates[0].pr_body
        self.assertIn("| 权限 | 旧值 | 新值 | 变化 |", permission_body)
        self.assertIn("fs_write", permission_body)
        self.assertIn("⚠️", permission_body)

        self.assertIn("melody.good", result.safe_pr_body)
        self.assertIn("权限未变化", result.safe_pr_body)

    def test_write_outputs(self) -> None:
        entry, release, asset_url, package = self.fixture(
            "melody.good", repo="acme/good"
        )
        index = self.write_index([entry])
        result = self.run_sync(
            index, {"acme/good": release}, {asset_url: package}
        )
        result.summary_markdown = sync.render_summary(result)
        json_path = self.root / "out" / "sync.json"
        summary_path = self.root / "out" / "summary.md"
        sync.write_outputs(result, json_path, summary_path)

        data = json.loads(json_path.read_text(encoding="utf-8"))
        self.assertIn("safe_updates", data)
        self.assertEqual(data["safe_updates"][0]["id"], "melody.good")
        self.assertIn("插件 Release 自动同步报告", summary_path.read_text(encoding="utf-8"))

    def test_main_dry_run_does_not_modify_index(self) -> None:
        entry, release, asset_url, package = self.fixture(
            "melody.good", repo="acme/good"
        )
        index = self.write_index([entry])
        result = self.run_sync(
            index, {"acme/good": release}, {asset_url: package}
        )
        original = index.read_text(encoding="utf-8")
        with mock.patch.object(sync, "run_sync", return_value=result):
            code = sync.main(["--dry-run", "--index", str(index)])
        self.assertEqual(code, 0)
        self.assertEqual(index.read_text(encoding="utf-8"), original)


if __name__ == "__main__":
    unittest.main()
