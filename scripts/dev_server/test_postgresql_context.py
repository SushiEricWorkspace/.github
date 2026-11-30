"""固定Mod/DataのPG参照・起動承認と作用前拒否。DB/JVMは起動しない。"""

from copy import deepcopy
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from .build_inputs import canonical, digest
from .contracts import ContractError
from .mod_control_wire import decode_descriptor, correlate_grant, correlate_grant_v2, correlate_grant_v3, correlate_binding_v3
from .postgresql_context import approve_context, require_same_world, require_outside, validate_binding, validate_connection, validate_libpq_request
from .runtime_bundle import validate_managed_launch
from .test_managed_profile import fixture, observed


def vectors():
    raw = Path(__file__).with_name("mod-control-vectors-v3-pg.json").read_bytes().replace(b"\r\n", b"\n")
    if digest(raw) != "586c97feac6ea9fb84b46b7ac9f5cdba85c24afa70f26e0bacfb05702d90db3e":
        raise AssertionError("固定Mod#631 vectorが変更されています")
    return json.loads(raw)


def settings_fixture(system="Windows"):
    context = vectors()["contexts"][system]
    descriptor = json.loads(context["descriptorJson"])
    base = "C:/pg-fixture" if system == "Windows" else "/pg-fixture"
    connection = dict(host="127.0.0.1", port="25432", database="fixture_db", role="fixture_role",
                      sslMode="disable", connectTimeoutSeconds="2", socketTimeoutSeconds="5")
    settings = dict(format=1, binding=deepcopy(descriptor["database"]),
                    shop=dict(root=descriptor["shopDirectory"], identity="fixture-shop"),
                    allocationOperationId="00000000-0000-0000-0000-000000000031",
                    allocationRequestSha256="a" * 64, capacityConfirmationSha256="b" * 64,
                    connection=connection, secretRoot=base, secretFile=base + "/password")
    return descriptor, settings


def approval(descriptor, settings, **kwargs):
    raw = canonical(settings)
    descriptor = deepcopy(descriptor)
    descriptor["postgresSettingsSha256"] = digest(raw)
    return approve_context(canonical(descriptor), raw, binding=kwargs.get("binding", settings["binding"]),
                           connection=kwargs.get("connection", settings["connection"]),
                           data_roots=[descriptor["managementRoot"]])


def pg_profile(system="Windows"):
    profile, context, _ = fixture(system)
    profile.update(version=2, storageContractVersion=2)
    profile["jvmArgs"].remove("-Dorg.sqlite.tmpdir=${privateTmp}")
    profile["jvmArgs"].append("-Dsushieric.postgresql.settings=${postgresSettings}")
    context["postgresSettings"] = "C:/pg-fixture/settings.json" if system == "Windows" else "/pg-fixture/settings.json"
    return profile, context, observed(profile, context)


class PostgresqlContextTests(unittest.TestCase):
    def test_secret_file_containment_does_not_grant_access_to_unicode_sibling(self):
        for system, base in (("Windows", "C:/vault"), ("Darwin", "/vault")):
            descriptor, settings = settings_fixture(system)
            roots = [base + "/caf\u00e9", base + "/cafe\u0301"]
            for root, sibling in (roots, roots[::-1]):
                settings.update(secretRoot=root, secretFile=root + "/password")
                self.assertEqual(settings, approval(descriptor, settings))
                settings["secretFile"] = sibling + "/password"
                with self.subTest(system=system, root=root), self.assertRaisesRegex(ContractError, "固定root外"):
                    approval(descriptor, settings)

    def test_case_and_unicode_aliases_cannot_bypass_root_or_world_separation(self):
        for base, alias in (("/managed-fixture", "/MANAGED-FIXTURE"), ("/café", "/cafe\u0301")):
            for secret, data in ((alias + "/secrets", base), (alias, base + "/snapshots"), (alias, base)):
                with self.subTest(secret=secret, data=data), self.assertRaises(ContractError):
                    require_outside(secret, [data])
            require_outside(alias + "-other/secrets", [base])
            for owner in (alias + "/world/lock", alias, alias + "/world"):
                binding = deepcopy(settings_fixture("Darwin")[1]["binding"])
                binding.update(worldRoot=base + "/world", ownershipDirectory=owner)
                with self.subTest(owner=owner), self.assertRaises(ContractError):
                    validate_binding(binding)

    def test_darwin_approval_rejects_case_and_unicode_root_ownership_aliases(self):
        for base, alias in (("/managed-fixture", "/MANAGED-FIXTURE"), ("/café", "/cafe\u0301")):
            descriptor, settings = settings_fixture("Darwin")
            old = descriptor["managementRoot"]
            descriptor["managementRoot"] = base
            descriptor["endpoint"]["address"] = descriptor["endpoint"]["address"].replace(old, base)
            for field in ("worldRoot", "shopDirectory"):
                descriptor[field] = descriptor[field].replace(old, base)
            descriptor["database"]["worldRoot"] = descriptor["worldRoot"]
            descriptor["database"]["ownershipDirectory"] = base + "/ownership"
            settings["binding"] = deepcopy(descriptor["database"])
            settings["shop"]["root"] = descriptor["shopDirectory"]
            settings.update(secretRoot=alias + "/secrets", secretFile=alias + "/secrets/password")
            with self.subTest(base=base), self.assertRaises(ContractError):
                approval(descriptor, settings)
            for directory in ("snapshots", "instances"):
                changed = deepcopy(descriptor)
                changed["database"]["ownershipDirectory"] = alias + "/" + directory + "/owner"
                with self.subTest(base=base, directory=directory), self.assertRaises(ContractError):
                    decode_descriptor(canonical(changed))

    @patch("dev_server.postgresql_native.require_jna")
    def test_fixed_mod_descriptor_and_pre_grant_both_platforms(self, _jna):
        value = vectors()
        for session in value["sessions"]:
            source = value["contexts"][session["contextId"]]
            context = {key: source[key] for key in ("descriptorJson", "owner", "management", "expectedEvidence")}
            pair = session["pairs"][0]
            hello, grant = (bytes.fromhex(pair[side]["frameHex"]) for side in ("request", "response"))
            self.assertEqual(2, decode_descriptor(context["descriptorJson"].encode())["version"])
            self.assertEqual("GRANT", correlate_grant_v3(hello, grant, context)["phase"])
            with self.assertRaises(ValueError):
                correlate_grant_v2(hello, grant, context)
            with self.assertRaisesRegex(ValueError, "wire3"):
                correlate_grant(hello, grant, context["descriptorJson"].encode())
            wrong = deepcopy(context)
            wrong["expectedEvidence"]["nativeSources"][0]["id"] = "sqlite"
            with self.assertRaises(ValueError):
                correlate_grant_v3(hello, grant, wrong)
            bound = next(pair for pair in session["pairs"] if pair["name"] == "BOUND")
            with self.assertRaises(ValueError):
                correlate_binding_v3(bytes.fromhex(bound["request"]["frameHex"]), context)

            settings = json.loads(source["postgresSettingsJson"])
            self.assertEqual(settings, approve_context(source["descriptorJson"].encode(),
                source["postgresSettingsJson"].encode(), binding=settings["binding"], connection=settings["connection"],
                data_roots=[json.loads(source["descriptorJson"])["managementRoot"]]))
            profile = json.loads(source["profileJson"])
            _, ctx, _ = pg_profile(session["contextId"])
            validate_managed_launch(profile, ctx, observed(profile, ctx))

    def test_settings_hash_and_independent_binding(self):
        for system in ("Windows", "Darwin"):
            descriptor, settings = settings_fixture(system)
            self.assertEqual(settings, approval(descriptor, settings))
            for field in settings["binding"]:
                different = deepcopy(settings["binding"])
                different[field] += "x"
                with self.subTest(field=field), self.assertRaises(ContractError):
                    approval(descriptor, settings, binding=different)
            with self.assertRaises(ContractError):
                approve_context(canonical(descriptor), canonical(settings), binding=settings["binding"],
                                connection=settings["connection"], data_roots=[descriptor["managementRoot"]])
            different = dict(settings["connection"], database="other_db")
            with self.assertRaises(ContractError):
                approval(descriptor, settings, connection=different)

    def test_world_boundary_persists_across_generation_and_database(self):
        descriptor, settings = settings_fixture()
        previous = settings["binding"]
        current = deepcopy(previous)
        current.update(generation="00000000-0000-0000-0000-000000000099",
                       databaseUuid="00000000-0000-0000-0000-000000000098")
        require_same_world(previous, current)
        for field in ("worldUuid", "ownershipDirectory", "ownershipIdentity"):
            changed = dict(current, **{field: current[field].replace("001", "002") if field == "worldUuid"
                                       else current[field] + "x"})
            with self.subTest(field=field), self.assertRaises(ContractError):
                require_same_world(previous, changed)
        for path in (descriptor["worldRoot"], descriptor["managementRoot"] + "/snapshots/owner",
                     descriptor["managementRoot"] + "/instances/slot-a/owner"):
            changed = deepcopy(descriptor)
            changed["database"]["ownershipDirectory"] = path
            with self.subTest(path=path), self.assertRaises(ContractError):
                decode_descriptor(canonical(changed))

    def test_root_separation_unknown_fields_and_wrong_generation(self):
        descriptor, settings = settings_fixture()
        for mode in ("root", "parent", "file", "unknown", "shop", "generation", "uri"):
            changed = deepcopy(settings)
            if mode == "root": changed["secretRoot"] = descriptor["managementRoot"]
            if mode == "parent": changed["secretRoot"] = "C:/"
            if mode == "file": changed["secretFile"] = "C:/other/password"
            if mode == "unknown": changed["password"] = "never echo this"
            if mode == "shop": changed["shop"]["root"] += "other"
            if mode == "generation": changed["binding"]["generation"] = "00000000-0000-0000-0000-000000000099"
            if mode == "uri": changed["connection"] = "postgresql://localhost/db"
            with self.subTest(mode=mode), self.assertRaises(ContractError):
                approval(descriptor, changed)

    def test_connection_injection_and_unknown_properties(self):
        _, settings = settings_fixture()
        good = settings["connection"]
        cases = [("host", value) for value in ("localhost", "192.0.2.1", "127.0.0.1,::1", "%31%32%37.0.0.1",
                                               "postgresql://127.0.0.1/db", "host=127.0.0.1")]
        cases += [(name, value) for name in ("database", "role") for value in
                  ("other%5fdb", "postgresql://localhost/db", "dbname=other", "fixture_db?user=other", "")]
        cases += [(name, value) for name in ("port", "connectTimeoutSeconds", "socketTimeoutSeconds")
                  for value in ("0", "-1", "01", "1,2", "2147483647")]
        cases += [(name, "unexpected") for name in ("url", "jdbcUrl", "options", "password", "passfile", "sslmode", "service")]
        cases += [("sslMode", "invented"), ("sslMode", "verify-full")]
        for name, value in cases:
            with self.subTest(name=name, value=value), self.assertRaises(ContractError):
                validate_connection(dict(good, **{name: value}))
        for host in ("127.0.0.1", "::1"):
            validate_connection(dict(good, host=host))
        validate_connection(dict(good, sslMode="verify-full", sslRootCert="C:/ca/root.crt"))

    def test_libpq_request_is_literal_and_parent_overrides_rejected(self):
        _, settings = settings_fixture()
        connection = settings["connection"]
        path = settings["secretRoot"] + "/passfile"
        validate = lambda **kw: validate_libpq_request(connection, kw.get("requested", connection),
            passfile=path, requested_passfile=kw.get("requested_passfile", path), environment=kw.get("environment", {}))
        validate()
        for key in ("PGHOST", "PGHOSTADDR", "PGPORT", "PGDATABASE", "PGUSER", "PGPASSFILE", "PGPASSWORD",
                    "PGSERVICE", "PGSERVICEFILE", "PGOPTIONS", "PGSSLMODE", "PGSSLROOTCERT", "PGUNKNOWN", "pgHost"):
            with self.subTest(key=key), self.assertRaises(ContractError):
                validate(environment={key: "injected"})
        for name in ("database", "role"):
            with self.subTest(name=name), self.assertRaises(ContractError):
                validate(requested=dict(connection, **{name: "other"}))
        for request in ("postgresql://127.0.0.1/db", "host=127.0.0.1 dbname=db"):
            with self.assertRaises(ContractError): validate(requested=request)
        with self.assertRaises(ContractError): validate(requested_passfile="C:/pg-fixture/other-passfile")

    def test_pg_profile_exact_launch_and_legacy_reuse_rejected(self):
        for system in ("Windows", "Darwin"):
            profile, context, actual = pg_profile(system)
            validate_managed_launch(profile, context, actual)
            for mode in ("sqlite", "env", "missing", "version", "property", "context"):
                wrong, ctx = deepcopy(profile), deepcopy(context)
                if mode == "sqlite": wrong["jvmArgs"].append("-Dorg.sqlite.lib.path=/old")
                if mode == "env": wrong["environment"]["PGHOST"] = "other"
                if mode == "missing": wrong["jvmArgs"].pop()
                if mode == "version": wrong["version"] = 1
                if mode == "property": wrong["jvmArgs"][-1] = "-Dsushieric.postgresql.settings=/other"
                if mode == "context": del ctx["postgresSettings"]
                with self.subTest(system=system, mode=mode), self.assertRaises(ContractError):
                    validate_managed_launch(wrong, ctx, actual)


if __name__ == "__main__":
    unittest.main()
