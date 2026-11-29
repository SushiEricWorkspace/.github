"""PG固定bundleのfreeze/verifyと新旧混入拒否。DB/JVMは起動しない。"""

from copy import deepcopy
import json
import os
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

from .build_inputs import canonical, capture_sources, digest
from .contracts import ContractError, POSTGRESQL_LAYOUT_ID, POSTGRESQL_ADAPTER, validate
from .database_adapter import _archive, host_adapter_command
from .postgresql_bundle import BUNDLE_INPUTS, SOURCE_INPUTS, verify_dependency_selection, verify_inputs
from .runtime_bundle import _files, freeze, launch_command, verify_bundle
from . import test_release_inputs


class PostgresqlBundleTests(unittest.TestCase):
    def setUp(self):
        release = test_release_inputs.ReleaseInputTests()
        release.model_version, release.core_version = "0.4.0", "0.2.0"
        release.setUp()
        self.addCleanup(release.doCleanups)
        self.release, self.fixture, self.lock = release, release.fixture, release.lock
        self.inputs = {}
        from .release_inputs import publication_inputs
        for name, selection in (("dataModel", "dataModelCoordinate"), ("host", "hostAdapterCoordinate"),
                                ("core", "combatCoreCoordinate")):
            coordinate = release.selected[selection]
            entries = [entry for entry in publication_inputs(self.lock) if entry["coordinate"] == coordinate]
            origin = entries[0]["origin"]
            self.inputs[name] = dict(coordinate=coordinate, sourceCommit=origin["sourceCommit"],
                sourceRepository=origin["sourceRepository"], repository=origin["repository"],
                publicationEvidenceSha256=origin["evidenceSha256"],
                sha256={"-runtime.zip" if entry["extension"] == "zip" else "." + entry["extension"]:
                        entry["sha256"] for entry in entries})
        mod = self.fixture.sources / "SushiEricServerMod"
        source_inputs = mod / SOURCE_INPUTS
        source_inputs.parent.mkdir()
        self.data = (json.dumps(self.inputs, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        source_inputs.write_bytes(self.data)
        for args in (("add", "."), ("commit", "-qm", "PG fixture")):
            subprocess.run(["git", "-C", str(mod), *args], check=True, capture_output=True)
        sources = capture_sources({repo: self.fixture.sources / repo for repo in
                                   ("SushiEricServerMod", "SushiEricDataModel")})["sources"]
        self.lock["sources"] = sources
        # 合成発行元はfixtureのGit commitへ揃える。信頼する正本hashだけを試験用に固定する。
        for source in sources:
            if source["record"]["repo"] == "SushiEricDataModel":
                source["record"]["commit"] = "a" * 40
        for target, value in (("INPUTS_SHA256", digest(self.data)),
                              ("MOD_COMMIT", next(s["record"]["commit"] for s in sources
                                                  if s["record"]["repo"] == "SushiEricServerMod"))):
            mock = patch("dev_server.postgresql_bundle." + target, value)
            mock.start()
            self.addCleanup(mock.stop)
        self.sources = [source["record"] for source in sources]
        release.release_recipe()
        core = next(entry["path"] for entry in self.lock["publications"] if
                    entry["coordinate"] == release.selected["combatCoreCoordinate"] and entry["extension"] == "jar")
        for profile in self.fixture.recipe["profiles"].values():
            profile["classpath"] = [*profile["classpath"], core]
            argfile = Path(next(arg[1:] for arg in profile["jvmArgs"] if arg.startswith("@")))
            argfile.write_text("-classpath\n" + json.dumps(os.pathsep.join(profile["classpath"])) + "\n", encoding="utf-8")
        # source照合とonline原本照合は既存test_release_inputsで実検証する。
        mock = patch("dev_server.runtime_bundle.verify_sources")
        mock.start()
        self.addCleanup(mock.stop)

    def rehash(self, bundle):
        manifest = json.loads((bundle / "runtime.json").read_bytes())
        manifest["files"] = [entry for entry in _files(bundle) if entry["path"] not in {"runtime.json", "COMPLETE"}]
        manifest["artifactId"] = digest(canonical({key: value for key, value in manifest.items() if key != "artifactId"}))
        (bundle / "runtime.json").write_bytes(canonical(manifest))
        (bundle / "COMPLETE").write_text(manifest["artifactId"], encoding="utf-8")

    def test_freeze_verify_without_old_helpers_and_block_execution(self):
        bundle = self.fixture.freeze()
        with patch("dev_server.release_inputs.release_original", side_effect=AssertionError("offline")):
            manifest = verify_bundle(bundle)
        self.assertEqual((3, POSTGRESQL_LAYOUT_ID, 2, POSTGRESQL_ADAPTER), tuple(
            manifest[key] for key in ("schemaVersion", "layoutId", "storageContractVersion", "databaseAdapter")))
        self.assertEqual(self.data, (bundle / BUNDLE_INPUTS).read_bytes())
        self.assertFalse((bundle / "offline-controller").exists())
        self.assertFalse((bundle / "database-proxy").exists())
        run = self.fixture.root / "unused-run"
        with self.assertRaisesRegex(ContractError, "start gate"):
            launch_command(bundle, "server", run)
        with self.assertRaisesRegex(ContractError, "限定Host"):
            host_adapter_command(bundle)
        self.assertFalse(run.exists())

    def test_fixed_origin_hash_version_and_mod_commit_mutations(self):
        for mutation in (
            lambda lock, sources: lock.update(sourceLockVersion=1),
            lambda lock, sources: lock["librarySelection"].update(mode="dev"),
            lambda lock, sources: lock["librarySelection"].update(hostAdapterCoordinate="x:y:0.3.0"),
            lambda lock, sources: lock["publications"][0].update(sha256="0" * 64),
            lambda lock, sources: lock["publications"][0]["origin"].update(sourceCommit="0" * 40),
            lambda lock, sources: lock["publications"].pop(),
            lambda lock, sources: lock.pop("postgresqlCoreModule"),
            lambda lock, sources: next(s for s in sources if s["repo"] == "SushiEricServerMod").update(commit="0" * 40),
            lambda lock, sources: next(s for s in sources if s["repo"] == "SushiEricServerMod").update(dirtyPatchSha256="0" * 64),
            lambda lock, sources: next(s for s in sources if s["repo"] == "SushiEricDataModel").update(commit="0" * 40),
        ):
            lock, sources = deepcopy(self.lock), deepcopy(self.sources)
            mutation(lock, sources)
            with self.subTest(mutation=mutation), self.assertRaises(ContractError):
                verify_inputs(self.data, lock, sources)

    def test_source_crlf_is_frozen_as_pinned_git_blob_lf(self):
        source = self.fixture.sources / "SushiEricServerMod" / SOURCE_INPUTS
        source.write_bytes(self.data.replace(b"\n", b"\r\n"))
        bundle = self.fixture.freeze()
        self.assertEqual(self.data, (bundle / BUNDLE_INPUTS).read_bytes())
        verify_bundle(bundle)

    def test_capture_keeps_mod_six_publications_and_copies_core_module(self):
        from .release_inputs import capture_release_inputs, verify_libraries
        path = self.fixture.root / "release-inputs.json"
        path.write_bytes(canonical(self.lock))
        captured = capture_release_inputs(self.lock, path, self.fixture.root / "captured")
        self.assertEqual(6, len(captured["publications"]))
        self.assertTrue(Path(captured["postgresqlCoreModule"]["path"]).is_file())
        verify_libraries(captured)

    def test_preparation_snapshots_additional_core_module(self):
        from .test_build_dev_runtime import build_dev_runtime as builder
        store = self.fixture.root / "prepared-store"
        store.mkdir()
        self.fixture.recipe_path.write_bytes(canonical(self.fixture.recipe))
        build_id = "a" * 32
        state = dict(preparedVersion=1, state="PREPARED", buildId=build_id, taskId="task", owner="owner",
            store=str(store), sourceLock=str(self.fixture.lock), sourceLockSha256=digest(self.fixture.lock.read_bytes()),
            recipe=str(self.fixture.recipe_path), recipeSha256=digest(self.fixture.recipe_path.read_bytes()),
            dataModelCoordinate=self.release.selected["dataModelCoordinate"])
        path = builder.save_prepared(store, build_id, state)
        with patch.object(builder, "verify_sources"):
            builder.load_prepared(store, build_id, "task", "owner")
            saved = json.loads(path.read_bytes())["savedFiles"]
            module = next(entry for entry in saved if entry["source"] == self.lock["postgresqlCoreModule"]["path"])
            Path(module["path"]).write_bytes(b"changed module")
            with self.assertRaisesRegex(ContractError, "snapshot"):
                builder.load_prepared(store, build_id, "task", "owner")

    def test_rehashed_bundle_rejects_changed_source_or_old_helper(self):
        bundle = self.fixture.freeze()
        from .offline_controller_bundle import DESCRIPTOR
        target = bundle / DESCRIPTOR
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"old helper")
        self.rehash(bundle)
        with self.assertRaisesRegex(ContractError, "旧C/W"):
            verify_bundle(bundle)
        target.unlink()
        (bundle / BUNDLE_INPUTS).write_bytes(self.data + b" ")
        self.rehash(bundle)
        with self.assertRaisesRegex(ContractError, "正本"):
            verify_bundle(bundle)

    def test_rehashed_bundle_rejects_old_approval_missing_host_and_source_disagreement(self):
        bundle = self.fixture.freeze()
        candidate = bundle / "launch/managed-server-candidate.json"
        candidate.write_bytes(b"old approval")
        self.rehash(bundle)
        with self.assertRaisesRegex(ContractError, "旧managed"):
            verify_bundle(bundle)
        candidate.unlink()
        host = bundle / "adapter/host.json"
        data = host.read_bytes()
        host.unlink()
        self.rehash(bundle)
        with self.assertRaisesRegex(ContractError, "固定Host"):
            verify_bundle(bundle)
        host.write_bytes(data)
        path = bundle / "inputs/source-lock.json"
        lock = json.loads(path.read_bytes())
        lock["sources"][0]["record"]["commit"] = "0" * 40
        path.write_bytes(canonical(lock))
        self.rehash(bundle)
        with self.assertRaisesRegex(ContractError, "入力記録"):
            verify_bundle(bundle)

    def test_legacy_layout_or_runtime_version_rejected_even_after_rehash(self):
        bundle = self.fixture.freeze()
        original = (bundle / "runtime.json").read_bytes()
        for changes in ({"layoutId": "sushieric-generation-v1"}, {"schemaVersion": 2},
                        {"storageContractVersion": 1}, {"databaseAdapter": "sqlite"}):
            manifest = json.loads(original)
            manifest.update(changes)
            (bundle / "runtime.json").write_bytes(canonical(manifest))
            self.rehash(bundle)
            with self.subTest(changes=changes), self.assertRaises(ContractError):
                verify_bundle(bundle)

    def test_profile_cannot_omit_fixed_core_even_after_rehash(self):
        bundle = self.fixture.freeze()
        path = bundle / "launch/profiles.json"
        descriptor = json.loads(path.read_bytes())
        core = next(entry["file"] for entry in json.loads((bundle / "inputs/dependencies.json").read_bytes())
                    if entry["coordinate"] == self.release.selected["combatCoreCoordinate"])
        descriptor["profiles"]["gameTest"]["classpath"].remove(core)
        path.write_bytes(canonical(descriptor))
        self.rehash(bundle)
        with self.assertRaisesRegex(ContractError, "起動classpath"):
            verify_bundle(bundle)

    def test_freeze_rejects_dev_recipe_and_old_managed_candidate(self):
        self.fixture.recipe_path.write_bytes(canonical(self.fixture.recipe))
        with self.assertRaisesRegex(ContractError, "旧managed候補"):
            freeze(self.fixture.recipe_path, self.fixture.lock, self.fixture.store,
                   managed_profile_path=self.fixture.root / "old-profile.json")
        self.assertFalse(self.fixture.store.exists())
        self.fixture.recipe["recipeVersion"] = 2
        with self.assertRaises(ContractError):
            self.fixture.freeze()
        self.assertFalse(self.fixture.store.exists())

    def test_extra_dev_or_old_resolved_library_rejected(self):
        for coordinate in ("io.github.sushiericworkspace:sushieric-datamodel-mod-dev:dev",
                           "io.github.sushiericworkspace:sushieric-combat-core:0.1.1",
                           "remapped.io.github.sushiericworkspace:sushieric-datamodel-abcd:0.4.0"):
            with self.subTest(coordinate=coordinate), self.assertRaisesRegex(ContractError, "解決依存"):
                verify_dependency_selection([dict(coordinate=coordinate)], self.lock["librarySelection"])

    def test_pg_distribution_documentation_is_not_accepted_by_legacy_archive(self):
        import io
        import zipfile
        publication = next(entry for entry in self.lock["publications"] if entry["extension"] == "zip")
        archive = io.BytesIO(Path(publication["path"]).read_bytes())
        names = ("host-database-adapter.md", "postgresql-run-v2.md", "vectors/", "licenses/",
                 "vectors/postgresql-run-v2.json", "vectors/PostgresConnectionProfileTest.kt",
                 "licenses/SushiEricDataModel-LICENSE.txt", "licenses/provenance.json")
        with zipfile.ZipFile(archive, "a") as output:
            for name in names:
                output.writestr(name, b"fixture")
        self.assertTrue(set(names) - {"vectors/", "licenses/"} <= _archive(archive.getvalue(), postgresql=True).keys())
        with self.assertRaisesRegex(ContractError, "未知の配布"):
            _archive(archive.getvalue())


class PostgresqlLayoutTests(unittest.TestCase):
    def test_fixed_pg_mod_cannot_use_old_runtime(self):
        from .fixtures import contract_documents
        from .postgresql_bundle import MOD_COMMIT
        value = contract_documents("smoke-v1")[0]["runtime"]
        next(s for s in value["sources"] if s["repo"] == "SushiEricServerMod")["commit"] = MOD_COMMIT
        with self.assertRaisesRegex(ContractError, "PG Mod"):
            validate("runtime", value)

    def test_layout_accepts_only_registered_single_adapter_without_external_roots(self):
        from .fixtures import contract_documents
        value = contract_documents("smoke-v1")[0]["dataLayout"]
        value.update(schemaVersion=2, layoutId=POSTGRESQL_LAYOUT_ID, databaseAdapters=[POSTGRESQL_ADAPTER])
        validate("dataLayout", value)
        for changes in ({"schemaVersion": 1}, {"layoutId": "sushieric-generation-v1"},
                        {"databaseAdapters": []}, {"databaseAdapters": [POSTGRESQL_ADAPTER] * 2},
                        {"databaseAdapters": ["sqlite"]}, {"externalRoots": ["/outside"]},
                        {"password": "dummy"}):
            with self.subTest(changes=changes), self.assertRaises(ContractError):
                validate("dataLayout", dict(value, **changes))
