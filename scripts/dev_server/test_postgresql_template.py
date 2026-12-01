"""独立復元済みPG templateの証拠連結。M/Dataは専用fake、Registry/FSは実体。"""

from copy import deepcopy
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from .build_inputs import canonical, digest
from .postgresql_template import validate_template
from .snapshot_data import entry
from .template_control import TemplateControl
from .registry import RegistryError
from . import test_template_control as template_tests, storage


class PostgresqlTemplateTests(unittest.TestCase):
    def setUp(self):
        self.f = template_tests.TemplateTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        f = self.f
        self.registry = f.registry
        with self.registry.transaction(read_only=True) as c:
            self.row = dict(self.registry._instance(c, "persistent-02"))
        self.run, self.saved = self.registry.snapshot.stopped(self.row, f.restored)
        original = json.loads((f.root / "snapshots/candidate-01/manifest.json").read_bytes())
        self.manifest = dict(original, schemaVersion=2)
        self.operation = "pg-template-restore"
        self.payload = dict(f.other, action="validate", fixture="smoke-v1", snapshotId="candidate-01", validationId="pg-validation")
        self.root = f.root / "snapshots/candidate-01/data"
        self.receipt = dict(state="ADOPTED", data=dict(status=dict(sha256="a"*64)))
        allocation = "00000000-0000-4000-8000-000000000054"
        self.record = dict(version=2, operationId="pg-media-prepare-" + self.operation,
            allocationOperationId=allocation, allocationReceiptSha256=digest(canonical(self.receipt)))
        (f.restored / "generation.json").write_bytes(canonical(self.record))
        restore_payload = dict(f.other, snapshotId="candidate-01", artifactId=f.artifact, generationId=self.row["generation"], acceptEula=True)
        fingerprint = digest(canonical(dict(command="restore", payload=restore_payload)))
        self.journal = self.registry.generation._journal(self.operation)
        storage.mkdir(self.journal)
        self.intent = dict(command="restore", payload=restore_payload, postgresqlMediaRestore=True,
            sourceManifestSha256=digest(canonical(self.manifest)), fingerprint=fingerprint)
        storage.write(self.journal / "requested.json", canonical(self.intent))
        storage.write(self.journal / "adopted.json", canonical(self.receipt))
        with self.registry.transaction() as c:
            c.execute("INSERT INTO runtime_operations VALUES(?,?,?,?,?,?)", (self.operation, fingerprint, "restore", self.row["id"], "COMPLETED", "{}"))
        self.registry.runtime.postgresql[self.row["id"]] = SimpleNamespace(_allocation=lambda op:
            (dict(target=dict(generation=self.row["generation"])), deepcopy(self.receipt)))
        self.media = self.root.parent / "postgresql"
        storage.mkdir(self.media)
        storage.mkdir(self.media / "world")
        world_files = {}
        for name in f.fixture_names:
            if name.startswith("world/"):
                relative = name.removeprefix("world/")
                path = self.media / "world" / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                raw = (self.root / name).read_bytes()
                path.write_bytes(raw)
                world_files[relative] = dict(type="file", bytes=len(raw), sha256=digest(raw))
        storage.write(self.media / "manifest.json", canonical(dict(plan=dict(worldFiles=world_files))))
        for target, value in ((self.registry.runtime, f.restored), (self.registry.snapshot, (self.run, self.saved))):
            method = "_active_generation" if target is self.registry.runtime else "stopped"
            mock = patch.object(target, method, return_value=value)
            mock.start()
            self.addCleanup(mock.stop)
        self.control = TemplateControl(self.registry)

    def validate(self):
        return validate_template(self.control, self.payload, self.row, self.manifest, self.root)

    def test_public_adopt_and_independent_api_reports_produce_existing_validation_contract(self):
        result = self.validate()
        self.assertEqual("pg-validation", result["validationId"])
        self.assertEqual("persistent-02", result["restoredInstanceId"])
        self.assertIn("pg-adopted.json", {item["path"] for item in result["reportFiles"]})

    def test_wrong_origin_adopt_or_world_content_rejects_without_publishing(self):
        original = (self.journal / "requested.json").read_bytes()
        for mode in ("source", "receipt", "file"):
            with self.subTest(mode=mode):
                if mode == "source":
                    value = deepcopy(self.intent)
                    value["sourceManifestSha256"] = "b"*64
                    (self.journal / "requested.json").write_bytes(canonical(value))
                elif mode == "receipt":
                    (self.journal / "adopted.json").write_bytes(b"changed")
                else:
                    (self.media / "world/fixture-marker.txt").write_bytes(b"changed")
                with self.assertRaises(RegistryError): self.validate()
                (self.journal / "requested.json").write_bytes(original)
                (self.journal / "adopted.json").write_bytes(canonical(self.receipt))
        self.assertFalse((self.f.root / "manager/audit/validation-pg-validation.json").exists())


class TemplateRuntimeTests(unittest.TestCase):
    def test_pg_template_requires_same_os_architecture_layout_and_minecraft(self):
        import platform
        import tempfile
        from .template_initialization import check_runtime
        from .contracts import POSTGRESQL_LAYOUT_ID, LAYOUT_ID
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary).resolve()
            source, target = base / "source", base / "target"
            for root in (source, target):
                (root / "launch").mkdir(parents=True)
            profile = dict(version=1, platform=platform.system(), machine=platform.machine())
            (source / "launch/profiles.json").write_bytes(canonical(profile))
            (target / "launch/profiles.json").write_bytes(canonical(profile))
            runtime = dict(layoutId=POSTGRESQL_LAYOUT_ID, tools=[dict(name="minecraft", version="fixture")])
            manifest = dict(sourceRuntime=deepcopy(runtime), layout=dict(layoutId=POSTGRESQL_LAYOUT_ID))
            check_runtime(manifest, runtime, target, source_bundle=source)
            for field, value in (("platform", "unsupported-os"), ("machine", "unsupported-arch")):
                with self.subTest(field=field):
                    (source / "launch/profiles.json").write_bytes(canonical(dict(profile, **{field:value})))
                    with self.assertRaises(RegistryError):
                        check_runtime(manifest, runtime, target, source_bundle=source)
            (source / "launch/profiles.json").write_bytes(canonical(profile))
            with self.assertRaises(RegistryError): check_runtime(manifest, runtime, target)
            with self.assertRaises(RegistryError):
                check_runtime(manifest, dict(runtime, layoutId=LAYOUT_ID), target, source_bundle=source)
            changed = deepcopy(manifest)
            changed["sourceRuntime"]["tools"][0]["version"] = "other"
            with self.assertRaises(RegistryError): check_runtime(changed, runtime, target, source_bundle=source)
