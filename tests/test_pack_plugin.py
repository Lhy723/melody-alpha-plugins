#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""scripts/pack_plugin.py 的单元测试（仅标准库 unittest，全部本地 fixture）。"""

from __future__ import annotations

import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import pack_plugin as pack  # noqa: E402

WASM = b"\x00asm\x01\x00\x00\x00"
PLUGIN_ID = "melody.packdemo"


def sidecar_manifest(entry: str, entries: dict[str, str]) -> str:
    lines = [
        f'id = "{PLUGIN_ID}"',
        'name = "打包演示"',
        'version = "0.1.0"',
        'description = "打包测试"',
        f'entry = "{entry}"',
        'runtime_tier = "sidecar"',
        "",
        "[navigation]",
        'icon = "terminal"',
        'label = "打包"',
        "",
        "[sidecar_entries]",
    ]
    for key, path in entries.items():
        lines.append(f'"{key}" = "{path}"')
    return "\n".join(lines) + "\n"


class PackPluginSidecarTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def make_plugin(
        self, manifest: str, files: dict[str, bytes] | None = None
    ) -> Path:
        plugin_dir = self.root / "plugin"
        plugin_dir.mkdir()
        (plugin_dir / "plugin.toml").write_text(manifest, encoding="utf-8")
        for name, data in (files or {}).items():
            target = plugin_dir / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        return plugin_dir

    def args(self, plugin_dir: Path):
        return pack.build_parser().parse_args(
            [str(plugin_dir), "--author", "tester", "-o", str(self.root / "dist")]
        )

    def test_sidecar_packs_entry_and_platform_binaries(self) -> None:
        entries = {"worker": "bin/worker", "macos-aarch64": "bin/worker"}
        plugin_dir = self.make_plugin(
            sidecar_manifest("bin/worker", entries),
            {"bin/worker": b"#!/bin/sh\necho ok\n"},
        )
        result = pack.pack(self.args(plugin_dir))
        with zipfile.ZipFile(result.zip_path) as archive:
            self.assertEqual(
                sorted(archive.namelist()), ["bin/worker", "plugin.toml"]
            )
        self.assertEqual(result.entry["runtime_tier"], "sidecar")
        self.assertEqual(result.entry["sidecar_entries"], entries)

    def test_sidecar_entry_must_be_listed_in_sidecar_entries(self) -> None:
        plugin_dir = self.make_plugin(
            sidecar_manifest("bin/other", {"worker": "bin/worker"}),
            {
                "bin/worker": b"#!/bin/sh\necho worker\n",
                "bin/other": b"#!/bin/sh\necho other\n",
            },
        )
        with self.assertRaises(pack.PackError) as caught:
            pack.pack(self.args(plugin_dir))
        self.assertIn("未列入", str(caught.exception))

    def test_sidecar_fallback_entry_must_exist(self) -> None:
        plugin_dir = self.make_plugin(
            sidecar_manifest("plugin.wasm", {"worker": "bin/worker"}),
            {"bin/worker": b"#!/bin/sh\necho worker\n"},
        )
        with self.assertRaises(pack.PackError) as caught:
            pack.pack(self.args(plugin_dir))
        self.assertIn("plugin.wasm", str(caught.exception))

    def test_sidecar_without_sidecar_entries_is_rejected(self) -> None:
        plugin_dir = self.make_plugin(
            sidecar_manifest("bin/worker", {}),
            {"bin/worker": b"#!/bin/sh\necho ok\n"},
        )
        with self.assertRaises(pack.PackError) as caught:
            pack.pack(self.args(plugin_dir))
        self.assertIn("非空", str(caught.exception))

    def test_wasm_pack_still_requires_flat_wasm_entry(self) -> None:
        manifest = (
            f'id = "{PLUGIN_ID}"\n'
            'name = "打包演示"\n'
            'version = "0.1.0"\n'
            'description = "打包测试"\n'
            'entry = "plugin.wasm"\n\n'
            "[navigation]\n"
            'icon = "sparkles"\n'
        )
        plugin_dir = self.make_plugin(
            manifest, {"plugin.wasm": WASM, "bin/extra": b"x"}
        )
        with self.assertRaises(pack.PackError) as caught:
            pack.pack(self.args(plugin_dir))
        self.assertIn("扁平", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
