"""単一Hの固定起動選択。合成bundleであり、実sessionの受入とは区別する。"""

import json
import os
from pathlib import Path
import unittest
from unittest.mock import patch

from .contracts import ContractError
from .database_adapter import verify_host_adapter
from .postgresql_writer import writer_command
from . import test_postgresql_bundle, test_runtime_bundle


class PostgresqlWriterTests(unittest.TestCase):
    def setUp(self):
        self.pg = test_postgresql_bundle.PostgresqlBundleTests()
        self.pg.setUp()
        self.addCleanup(self.pg.doCleanups)
        self.bundle = self.pg.fixture.freeze()
        self.settings = self.pg.fixture.root / "approved-settings.json"

    def test_h_uses_formal_host_without_sources_cache_or_old_helpers(self):
        host = verify_host_adapter(self.bundle)
        self.pg.fixture.sources.rename(self.pg.fixture.root / "preserved-sources")
        (self.pg.fixture.root / "mutable-cache").rename(self.pg.fixture.root / "preserved-cache")
        command = writer_command(self.bundle, self.settings)
        java = self.bundle / "jdk/bin" / ("java.exe" if os.name == "nt" else "java")
        self.assertEqual([str(java), "-cp", os.pathsep.join(str((self.bundle / name).absolute())
                         for name in host["classpath"]),
                         "io.github.sushiericworkspace.sushiericdatamodel.database.host.PostgresWriterCli",
                         "--settings", str(self.settings)], command)
        self.assertEqual("io.github.sushiericworkspace:sushieric-datamodel-host-adapter:0.4.0", host["coordinate"])
        self.assertFalse((self.bundle / "adapter/offline-controller").exists())
        self.assertFalse(self.settings.exists())

    def test_old_bundle_cannot_select_pg_writer(self):
        old = test_runtime_bundle.RuntimeBundleTests()
        old.setUp()
        self.addCleanup(old.doCleanups)
        with self.assertRaisesRegex(ContractError, "PG固定bundle"):
            writer_command(old.freeze(), self.settings)

    def test_other_platform_or_architecture_is_rejected(self):
        for name in ("system", "machine"):
            with self.subTest(name=name), patch("dev_server.postgresql_writer.platform." + name, return_value="other"):
                with self.assertRaisesRegex(ContractError, "OS/アーキテクチャ"):
                    writer_command(self.bundle, self.settings)

    def test_changed_host_or_jdk_cannot_reach_command_selection(self):
        host = verify_host_adapter(self.bundle)
        for path in (self.bundle / host["dataModelJar"],
                     self.bundle / "jdk/bin" / ("java.exe" if os.name == "nt" else "java")):
            original = path.read_bytes()
            with self.subTest(file=path.name):
                try:
                    path.write_bytes(b"changed")
                    with self.assertRaises(ContractError):
                        writer_command(self.bundle, self.settings)
                finally:
                    path.write_bytes(original)

    def test_relative_settings_are_rejected(self):
        with self.assertRaisesRegex(ContractError, "絶対path"):
            writer_command(self.bundle, Path("settings.json"))

    def test_external_classpath_cannot_be_added_even_after_manifest_rehash(self):
        descriptor = self.bundle / "adapter/host.json"
        host = json.loads(descriptor.read_bytes())
        host["classpath"].append("files/other.jar")
        from .build_inputs import canonical
        descriptor.write_bytes(canonical(host))
        self.pg.rehash(self.bundle)
        with self.assertRaisesRegex(ContractError, "classpath"):
            writer_command(self.bundle, self.settings)

    def test_bundle_parent_cannot_inject_a_classpath_entry(self):
        parent = self.pg.fixture.root / ("bundle" + os.pathsep + "other")
        parent.mkdir()
        relocated = parent / self.bundle.name
        self.bundle.rename(relocated)
        with self.assertRaisesRegex(ContractError, "classpath区切り文字"):
            writer_command(relocated, self.settings)
