"""採取容量の負例は専用measurement fakeで作り、diskを枯渇させない。"""

from copy import deepcopy
from pathlib import Path
import unittest

from .build_inputs import canonical, digest
from .contracts import ContractError
from .postgresql_snapshot_capacity import verify_snapshot_capacity
from .test_postgresql_capacity import fixture


class SnapshotCapacityTests(unittest.TestCase):
    def setUp(self):
        pg, arguments, self.live = fixture("SNAPSHOT")
        self.operation = arguments.pop("operation")
        self.now = arguments.pop("now_ms")
        self.approval = arguments
        self.media_root = Path("C:/media")
        self.measurement = deepcopy(pg["volumes"]["1"]["measurement"])
        self.approval["measure"] = lambda path: deepcopy(self.measurement if Path(path) == self.media_root else self.live[str(path)])
        self.value = dict(format=1, postgresql=pg, media=dict(path=str(self.media_root),
            measurement=deepcopy(self.measurement), estimates=dict(fileBytes=40, archiveBytes=50, concurrentBytes=0, marginBytes=10)))

    def verify(self):
        raw = canonical(self.value)
        return verify_snapshot_capacity(raw, digest(raw), operation=self.operation, media_root=self.media_root,
            minimum_file_bytes=40, now_ms=self.now, approval=self.approval)

    def test_capture_purpose_and_same_volume_combined_budget(self):
        self.verify()
        self.assertEqual("SNAPSHOT", self.operation["purpose"])
        self.measurement.update(freeBytes=150, usedBytes=850)
        with self.assertRaises(ContractError):
            self.verify()

    def test_source_identity_operation_and_request_cannot_change(self):
        for name in ("operationId", "requestSha256", "purpose", "worldUuid", "generation", "databaseUuid"):
            with self.subTest(name=name):
                original = deepcopy(self.operation)
                target = self.operation["target"] if name in self.operation["target"] else self.operation
                target[name] += "x"
                with self.assertRaises(ContractError): self.verify()
                self.operation = original

    def test_media_path_device_or_recorded_space_mismatch(self):
        for name in ("path", "device", "free"):
            with self.subTest(name=name):
                original = deepcopy(self.value)
                if name == "path": self.value["media"]["path"] = "C:/other"
                if name == "device": self.measurement["device"] = 2
                if name == "free": self.value["media"]["measurement"].update(freeBytes=1, usedBytes=999)
                with self.assertRaises(ContractError): self.verify()
                self.value = original
                self.measurement = deepcopy(original["media"]["measurement"])

    def test_file_and_expanded_archive_estimates_cannot_be_short(self):
        for name, value in (("fileBytes", 39), ("archiveBytes", 19), ("archiveBytes", 0)):
            with self.subTest(name=name):
                original = deepcopy(self.value)
                self.value["media"]["estimates"][name] = value
                with self.assertRaises(ContractError): self.verify()
                self.value = original

    def test_expired_confirmation_is_rejected(self):
        self.now = self.value["postgresql"]["expiresAtMs"]
        with self.assertRaises(ContractError): self.verify()

    def test_extra_fields_and_wrong_confirmation_hash_are_rejected(self):
        self.value["media"]["ignored"] = True
        with self.assertRaises(ContractError): self.verify()
        self.value["media"].pop("ignored")
        with self.assertRaises(ContractError):
            verify_snapshot_capacity(canonical(self.value), "0" * 64, operation=self.operation,
                media_root=self.media_root, minimum_file_bytes=0, now_ms=self.now, approval=self.approval)

    def test_separate_media_volume_does_not_use_pg_free_space(self):
        self.measurement.update(device=3, freeBytes=99, usedBytes=901)
        self.value["media"]["measurement"] = deepcopy(self.measurement)
        with self.assertRaises(ContractError): self.verify()
        self.measurement.update(freeBytes=100, usedBytes=900)
        self.value["media"]["measurement"] = deepcopy(self.measurement)
        self.verify()


if __name__ == "__main__":
    unittest.main()
