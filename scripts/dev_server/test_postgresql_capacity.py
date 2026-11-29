"""容量負例は専用fakeだけで作り、実diskや共有PGを枯渇させない。"""

from copy import deepcopy
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock

from .build_inputs import canonical, digest
from .contracts import ContractError
from .postgresql_capacity import ESTIMATES, measure_volume, verify_capacity


def fixture(purpose="NEW_GAME", separate=False):
    ids = ["00000000-0000-4000-8000-%012d" % i for i in range(1, 6)]
    operation = dict(purpose=purpose, operationId=ids[0], requestSha256="a" * 64,
        target=dict(zip(("deploymentUuid", "databaseUuid", "worldUuid", "generation"), ids[1:])),
        snapshotSha256="b" * 64 if purpose == "RESTORE_EMPTY" else None)
    placements = {role: dict(path="C:/pg-" + role, device=2 if separate and role == "wal" else 1)
                  for role in ("data", "wal", "database")}
    volumes = {}
    for device in {str(item["device"]) for item in placements.values()}:
        estimates = dict.fromkeys(ESTIMATES, 0)
        roles = {role for role, item in placements.items() if str(item["device"]) == device}
        for role, names in (("data", ("dataBytes",)), ("database", ("databaseBytes", "indexBytes")),
                            ("wal", ("restoreWalBytes", "runtimeWalBytes"))):
            if role in roles:
                estimates.update({name: 10 for name in names})
        estimates["marginBytes"] = 10
        volumes[device] = dict(measurement=dict(device=int(device), totalBytes=1000, usedBytes=500, freeBytes=500),
                               estimates=estimates)
    value = dict(format=1, operation=operation, hostReference="fixture_host", clusterReference="fixture_cluster",
        placements=placements, volumes=volumes, measuredAtMs=1000, expiresAtMs=3000, confirmedBy="fixture-operator",
        retainedDatabasesIncluded=True, estimateMethod="expanded-database-index-wal", estimateBasis="実DBとindex/WALのfixture見積り",
        concurrency=dict(mode="serialized", reference="fixture-confirmation"))
    live = {item["path"]: deepcopy(volumes[str(item["device"])]["measurement"]) for item in placements.values()}
    arguments = dict(operation=deepcopy(operation), host_reference=value["hostReference"],
        cluster_reference=value["clusterReference"], placements=deepcopy(placements), confirmed_by=value["confirmedBy"],
        concurrency=deepcopy(value["concurrency"]), now_ms=2000, maximum_age_ms=1500, measure=lambda path: deepcopy(live[path]))
    return value, arguments, live


def verify(value, arguments):
    raw = canonical(value)
    return verify_capacity(raw, digest(raw), **arguments)


class PostgresqlCapacityTests(unittest.TestCase):
    def test_both_purposes_shared_and_separate_volumes_preserve_original(self):
        for purpose in ("NEW_GAME", "RESTORE_EMPTY"):
            for separate in (False, True):
                value, arguments, _ = fixture(purpose, separate)
                original = deepcopy(value)
                self.assertEqual(digest(canonical(value)), verify(value, arguments))
                self.assertEqual(original, value)

    def test_purpose_operation_request_reference_and_snapshot_cannot_change(self):
        for field in ("purpose", "operationId", "requestSha256", "snapshotSha256", "deploymentUuid",
                      "databaseUuid", "worldUuid", "generation"):
            value, arguments, _ = fixture("RESTORE_EMPTY")
            part = value["operation"]["target"] if field in value["operation"]["target"] else value["operation"]
            part[field] += "x"
            with self.subTest(field=field), self.assertRaises(ContractError): verify(value, arguments)
        value, arguments, _ = fixture()
        arguments["operation"]["snapshotSha256"] = "b" * 64
        with self.assertRaises(ContractError): verify(value, arguments)

    def test_stale_expired_future_or_missing_confirmation_is_rejected(self):
        for name, bad in (("measuredAtMs", 100), ("measuredAtMs", 2001), ("expiresAtMs", 2000),
                          ("confirmedBy", "other"), ("hostReference", "other"), ("clusterReference", "other"),
                          ("retainedDatabasesIncluded", False), ("estimateBasis", ""),
                          ("estimateMethod", "compressed-dump"), ("format", True)):
            value, arguments, _ = fixture()
            value[name] = bad
            with self.subTest(name=name, bad=bad), self.assertRaises(ContractError): verify(value, arguments)
        value, arguments, _ = fixture()
        del value["volumes"]
        with self.assertRaises(ContractError): verify(value, arguments)

    def test_data_or_wal_shortage_is_not_hidden_by_management_root(self):
        for role in ("data", "wal", "database"):
            for recorded in (True, False):
                value, arguments, live = fixture(separate=True)
                device = str(value["placements"][role]["device"])
                measurement = value["volumes"][device]["measurement"] if recorded else live[value["placements"][role]["path"]]
                measurement.update(freeBytes=1, usedBytes=999)
                with self.subTest(role=role, recorded=recorded), self.assertRaises(ContractError): verify(value, arguments)

    def test_shared_volume_sums_database_index_wal_and_margin(self):
        value, arguments, _ = fixture()
        measurement = value["volumes"]["1"]["measurement"]
        measurement.update(freeBytes=20, usedBytes=980)
        with self.assertRaises(ContractError): verify(value, arguments)

    def test_unknown_or_changed_placement_and_measurement_is_rejected(self):
        for mode in ("path", "device", "missing", "live-device", "live-total", "bad-measurement"):
            value, arguments, live = fixture(separate=True)
            if mode == "path": value["placements"]["wal"]["path"] = "D:/other-wal"
            if mode == "device": value["placements"]["wal"]["device"] = 3
            if mode == "missing": del value["volumes"]["2"]
            if mode == "live-device": live["C:/pg-wal"]["device"] = 3
            if mode == "live-total": live["C:/pg-wal"]["totalBytes"] = 2000
            if mode == "bad-measurement": live["C:/pg-wal"]["freeBytes"] = 1001
            with self.subTest(mode=mode), self.assertRaises(ContractError): verify(value, arguments)

    def test_concurrency_requires_independent_confirmation_and_allowance(self):
        value, arguments, _ = fixture(separate=True)
        value["concurrency"] = dict(mode="included", reference="all-shared-operations")
        with self.assertRaises(ContractError): verify(value, arguments)
        arguments["concurrency"] = deepcopy(value["concurrency"])
        with self.assertRaises(ContractError): verify(value, arguments)
        for volume in value["volumes"].values(): volume["estimates"]["concurrentBytes"] = 10
        verify(value, arguments)
        value["concurrency"] = arguments["concurrency"] = dict(mode="serialized", reference="locked")
        with self.assertRaises(ContractError): verify(value, arguments)

    def test_wrong_hash_unknown_field_or_estimate_fails_before_measurement(self):
        value, arguments, _ = fixture()
        measure = arguments["measure"] = Mock(side_effect=AssertionError("作用前に拒否する必要があります"))
        with self.assertRaises(ContractError): verify_capacity(canonical(value), "0" * 64, **arguments)
        value["dumpBytes"] = 1
        with self.assertRaises(ContractError): verify(value, arguments)
        del value["dumpBytes"]
        value["volumes"]["1"]["estimates"]["databaseBytes"] = -1
        with self.assertRaises(ContractError): verify(value, arguments)
        measure.assert_not_called()

    def test_native_measurement_uses_actual_device_and_does_not_fill_disk(self):
        with tempfile.TemporaryDirectory(prefix="pg-capacity-") as directory:
            path = Path(directory)
            result = measure_volume(path)
            self.assertEqual(path.stat().st_dev, result["device"])
            self.assertGreater(result["totalBytes"], 0)
            self.assertGreaterEqual(result["freeBytes"], 0)


if __name__ == "__main__":
    unittest.main()
