"""PG固定bundleのfreeze/verifyと新旧混入拒否。DB/JVMは起動しない。"""

from copy import deepcopy
import json
import os
from pathlib import Path
import shutil
import subprocess
import unittest
from unittest.mock import patch

from .build_inputs import canonical, capture_sources, digest
from .contracts import ContractError, POSTGRESQL_LAYOUT_ID, POSTGRESQL_ADAPTER, validate
from .database_adapter import _archive, host_adapter_command
from .postgresql_bundle import BUNDLE_INPUTS, MOD_OUTPUTS, SOURCE_INPUTS, verify_dependency_selection, verify_inputs
from .runtime_bundle import _files, freeze, launch_command, verify_bundle
from . import test_release_inputs


SHADOW_CLASSES = ("io/github/sushiericworkspace/sushiericdatamodel/database/host/HostAdapterCli.class",
                  "io/github/sushiericworkspace/combatcore/combat/attack/sequence/AttackRecord.class")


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
        (mod / ".git/info/exclude").write_text("/build/\n", encoding="utf-8")
        old_classes = self.fixture.classes
        self.fixture.classes = mod / "build/classes/java/main"
        shutil.copytree(old_classes, self.fixture.classes)
        for profile in self.fixture.recipe["profiles"].values():
            profile["classpath"] = [str(self.fixture.classes) if value == str(old_classes) else value
                                    for value in profile["classpath"]]
        config = self.fixture.root / "mutable-cache/launch.cfg"
        config.write_text(config.read_text(encoding="utf-8").replace(str(old_classes), str(self.fixture.classes)),
                          encoding="utf-8")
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
        source = bundle / "adapter/PostgresAllocationSession.java"
        expected = Path(__file__).with_name("PostgresAllocationSession.java").read_bytes().replace(b"\r\n", b"\n")
        self.assertEqual(expected, source.read_bytes())
        self.assertIn(dict(kind="regular", path="adapter/PostgresAllocationSession.java", size=len(expected), sha256=digest(expected)),
                      manifest["files"])
        from .offline_controller_bundle import offline_controller_command, offline_worker_command, offline_ready_command
        from .database_proxy_bundle import proxy_command
        for command in (offline_controller_command, offline_worker_command, offline_ready_command, proxy_command):
            with self.subTest(command=command.__name__), self.assertRaisesRegex(ContractError, "PGで旧"):
                command(bundle)

    def test_pg_candidate_freeze_verify_and_exact_readback(self):
        from .runtime_bundle import validate_bundle_managed_launch
        base, profile, path = self.fixture.managed_candidate()
        profile.update(version=2, storageContractVersion=2)
        profile["jvmArgs"].remove("-Dorg.sqlite.tmpdir=${privateTmp}")
        profile["jvmArgs"].append("-Dsushieric.postgresql.settings=${postgresSettings}")
        path.write_bytes(canonical(profile))
        bundle = self.fixture.freeze_managed(path)
        self.assertEqual(path.read_bytes(), (bundle / "launch/managed-postgresql-candidate.json").read_bytes())
        self.assertFalse((bundle / "launch/managed-server-candidate.json").exists())
        self.fixture.managed_additions.remove("-Dorg.sqlite.tmpdir=${privateTmp}")
        context, actual = self.fixture.independent_launch_inputs(base, bundle)
        context["postgresSettings"] = str(self.fixture.root / "external-settings/settings.json")
        # 元exportから作った入力へ、独立固定したPG settings slotだけを追加する。
        from .runtime_bundle import _managed_argfile
        import re
        expand = lambda value: re.sub(r"\$\{([^{}]+)\}", lambda m: context[m[1]], value)
        arguments = [*map(expand, profile["jvmArgs"]), "-cp",
                     os.pathsep.join(str(bundle / entry) for entry in profile["classpath"]),
                     profile["mainClass"], *profile["args"]]
        actual["auxiliaryFiles"]["java.args"] = _managed_argfile(arguments, "utf-8")
        validate_bundle_managed_launch(bundle, context, actual)
        from .postgresql_secrets import approved_launch_inputs
        from .test_postgresql_context import settings_fixture
        # exact候補の実検証後、別descriptorを拒否するまでに全体検証を繰り返さない。
        with patch("dev_server.runtime_bundle.verify_bundle", wraps=verify_bundle) as verify:
            with self.assertRaisesRegex(ContractError, "起動bundle/descriptor"):
                with approved_launch_inputs(bundle, context, actual, canonical(settings_fixture()[0])):
                    self.fail("別descriptorを受け付けました")
            verify.assert_called_once_with(bundle.absolute())
        with self.assertRaisesRegex(ContractError, "start gate"):
            launch_command(bundle, "server", Path(context["run"]))
        wrong = deepcopy(profile)
        wrong["storageContractVersion"] = 1
        (bundle / "launch/managed-postgresql-candidate.json").write_bytes(canonical(wrong))
        self.rehash(bundle)
        with self.assertRaises(ContractError): verify_bundle(bundle)

    def test_case_aliases_cannot_include_old_helpers_or_managed_candidate(self):
        bundle = self.fixture.freeze()
        names = ("adapter/OFFLINE-CONTROLLER.JSON", "adapter/OFFLINE-CONTROLLER/old.jar",
                 "adapter/PROXY.JSON", "adapter/PROXY/old.jar", "launch/MANAGED-SERVER-CANDIDATE.JSON")
        for name in names:
            target = bundle / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(b"old input")
            self.rehash(bundle)
            with self.subTest(name=name), self.assertRaisesRegex(ContractError, "旧C/W|旧managed"):
                verify_bundle(bundle)
            target.unlink()
            if name.endswith("/old.jar"):
                target.parent.rmdir()
        self.rehash(bundle)
        verify_bundle(bundle)

    def test_unlisted_jar_is_rejected_from_profile_dli_and_remap_on_freeze(self):
        jar = self.fixture.root / "sushieric-datamodel-mod-dev-old.jar"
        jar.write_bytes(b"old library")
        profiles = self.fixture.recipe["profiles"]
        original = deepcopy(profiles)
        argfiles = {Path(arg[1:]) for profile in profiles.values() for arg in profile["jvmArgs"] if arg.startswith("@")}
        argfile_raw = {path: path.read_bytes() for path in argfiles}
        config = Path(next(arg.split("=", 1)[1] for arg in profiles["server"]["jvmArgs"]
                           if arg.startswith("-Dfabric.dli.config=")))
        config_raw = config.read_bytes()
        remap = self.fixture.root / "mutable-cache/remap.txt"
        remap_raw = remap.read_bytes()
        for source in ("profile", "dli", "remap"):
            self.fixture.recipe["profiles"] = deepcopy(original)
            config.write_bytes(config_raw)
            remap.write_bytes(remap_raw)
            for path, data in argfile_raw.items():
                path.write_bytes(data)
            if source == "profile":
                for profile in self.fixture.recipe["profiles"].values():
                    profile["classpath"].insert(0, str(jar))
                    argfile = Path(next(arg[1:] for arg in profile["jvmArgs"] if arg.startswith("@")))
                    argfile.write_text("-classpath\n" + json.dumps(os.pathsep.join(profile["classpath"])) + "\n", encoding="utf-8")
            elif source == "dli":
                config.write_text(config_raw.decode("utf-8") + "\ncommonProperties\n\tfabric.classPathGroups=" + str(jar) + "\n", encoding="utf-8")
            else:
                remap.write_bytes(remap_raw + os.pathsep.encode() + str(jar).encode())
            with self.subTest(source=source), self.assertRaisesRegex(ContractError, "未監査"):
                self.fixture.freeze()

    def test_rehashed_bundle_rejects_unlisted_jar_in_profile_dli_and_remap(self):
        bundle = self.fixture.freeze()
        target = bundle / "files/extra/old.jar"
        target.parent.mkdir(parents=True)
        target.write_bytes(b"old library")
        profile_path = bundle / "launch/profiles.json"
        config = bundle / "launch/gameTest-launch.cfg"
        remap = bundle / "launch/gameTest-remap-classpath.txt"
        original = {path: path.read_bytes() for path in (profile_path, config, remap)}
        for source in ("profile", "dli", "remap"):
            for path, data in original.items():
                path.write_bytes(data)
            if source == "profile":
                launch = json.loads(profile_path.read_bytes())
                launch["profiles"]["gameTest"]["classpath"].insert(0, "files/extra/old.jar")
                profile_path.write_bytes(canonical(launch))
            elif source == "dli":
                config.write_bytes(original[config] + b"\tfabric.classPathGroups=${bundle}/files/extra/old.jar\n")
            else:
                remap.write_bytes(original[remap] + os.pathsep.encode() + b"${bundle}/files/extra/old.jar")
            self.rehash(bundle)
            with self.subTest(source=source), self.assertRaisesRegex(ContractError, "未監査"):
                verify_bundle(bundle)

    def test_swapped_core_module_and_publication_are_rejected_before_capture(self):
        from .release_inputs import capture_release_inputs, verify_libraries
        lock = deepcopy(self.lock)
        index = next(i for i, entry in enumerate(lock["publications"]) if
                     entry["coordinate"] == lock["librarySelection"]["combatCoreCoordinate"] and entry["extension"] == "jar")
        lock["publications"][index], lock["postgresqlCoreModule"] = lock["postgresqlCoreModule"], lock["publications"][index]
        path = self.fixture.root / "swapped.json"
        path.write_bytes(canonical(lock))
        destination = self.fixture.root / "rejected-capture"
        for check in (lambda: verify_libraries(lock), lambda: verify_inputs(self.data, lock, self.sources),
                      lambda: capture_release_inputs(self.lock, path, destination)):
            with self.assertRaisesRegex(ContractError, "配置"):
                check()
        self.assertFalse(destination.exists())

    def test_additional_core_module_requires_empty_classifier(self):
        from .release_inputs import verify_libraries
        lock = deepcopy(self.lock)
        lock["postgresqlCoreModule"]["classifier"] = "runtime"
        for check in (lambda: verify_libraries(lock), lambda: verify_inputs(self.data, lock, self.sources)):
            with self.assertRaisesRegex(ContractError, "Core module"):
                check()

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

    def test_unrecorded_class_directory_is_rejected_from_profile_dli_and_remap(self):
        directory = self.fixture.root / "unrecorded-old-classes"
        for name in SHADOW_CLASSES:
            path = directory / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"old library class")
        original = deepcopy(self.fixture.recipe["profiles"])
        argfiles = {Path(arg[1:]) for profile in original.values() for arg in profile["jvmArgs"] if arg.startswith("@")}
        config = self.fixture.root / "mutable-cache/launch.cfg"
        remap = self.fixture.root / "mutable-cache/remap.txt"
        saved = {path: path.read_bytes() for path in (*argfiles, config, remap)}
        for source in ("profile", "dli", "remap"):
            self.fixture.recipe["profiles"] = deepcopy(original)
            for path, data in saved.items():
                path.write_bytes(data)
            if source == "profile":
                for profile in self.fixture.recipe["profiles"].values():
                    profile["classpath"].insert(0, str(directory))
                    argfile = Path(next(arg[1:] for arg in profile["jvmArgs"] if arg.startswith("@")))
                    argfile.write_text("-classpath\n" + json.dumps(os.pathsep.join(profile["classpath"])) + "\n", encoding="utf-8")
            elif source == "dli":
                config.write_text(saved[config].decode("utf-8") + "\ncommonProperties\n\tfabric.classPathGroups=" + str(directory) + "\n", encoding="utf-8")
            else:
                remap.write_bytes(saved[remap] + os.pathsep.encode() + str(directory).encode())
            with self.subTest(source=source), self.assertRaisesRegex(ContractError, "固定Mod外の未記録directory"):
                self.fixture.freeze()

    def test_rehashed_bundle_rejects_unrecorded_class_directory_in_all_launch_inputs(self):
        bundle = self.fixture.freeze()
        entries = [dict(path=name, kind="regular", size=len(b"old library class"), sha256=digest(b"old library class"))
                   for name in sorted(SHADOW_CLASSES)]
        directory = "classes/" + digest(canonical(entries))
        for entry in entries:
            path = bundle / directory / entry["path"]
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"old library class")
        profile_path = bundle / "launch/profiles.json"
        config = bundle / "launch/gameTest-launch.cfg"
        remap = bundle / "launch/gameTest-remap-classpath.txt"
        original = {path: path.read_bytes() for path in (profile_path, config, remap)}
        for source in ("profile", "dli", "remap"):
            for path, data in original.items():
                path.write_bytes(data)
            if source == "profile":
                launch = json.loads(profile_path.read_bytes())
                launch["profiles"]["gameTest"]["classpath"].insert(0, directory)
                profile_path.write_bytes(canonical(launch))
            elif source == "dli":
                config.write_bytes(original[config] + ("\tfabric.classPathGroups=${bundle}/" + directory + "\n").encode())
            else:
                remap.write_bytes(original[remap] + (os.pathsep + "${bundle}/" + directory).encode())
            self.rehash(bundle)
            with self.subTest(source=source), self.assertRaisesRegex(ContractError, "未監査"):
                verify_bundle(bundle)

    def test_fixed_mod_source_set_outputs_remain_available(self):
        mod = self.fixture.sources / "SushiEricServerMod"
        outputs = ("build/classes/java/main", "build/classes/kotlin/main", "build/resources/main",
                   "build/classes/java/gametest", "build/classes/kotlin/gametest", "build/resources/gametest",
                   "build/classes/java/postgresFixture", "build/classes/kotlin/postgresFixture", "build/resources/postgresFixture")
        for relative in outputs:
            path = mod / relative
            path.mkdir(parents=True, exist_ok=True)
            if relative != "build/classes/java/gametest":
                (path / "output.marker").write_text(relative, encoding="utf-8")
        for role, profile in self.fixture.recipe["profiles"].items():
            allowed = [str(mod / relative) for relative in sorted(outputs)
                       if role == "gameTest" or relative.endswith("/main")]
            profile["classpath"] = list(dict.fromkeys([*profile["classpath"], *allowed]))
            argfile = self.fixture.root / (role + ".args")
            argfile.write_text("-classpath\n" + json.dumps(os.pathsep.join(profile["classpath"])) + "\n", encoding="utf-8")
            profile["jvmArgs"] = ["@" + str(argfile) if arg.startswith("@") else arg for arg in profile["jvmArgs"]]
        bundle = self.fixture.freeze()
        record = json.loads((bundle / MOD_OUTPUTS).read_bytes())
        self.assertEqual(set(outputs), {output["path"] for output in record["outputs"]})
        self.assertNotIn(str(mod), json.dumps(record))
        verify_bundle(bundle)
        test_only = next(output["directory"] for output in record["outputs"] if output["path"] == "build/classes/java/gametest")
        profile_path = bundle / "launch/profiles.json"
        launch = json.loads(profile_path.read_bytes())
        launch["profiles"]["server"]["classpath"].insert(0, test_only)
        profile_path.write_bytes(canonical(launch))
        self.rehash(bundle)
        with self.assertRaisesRegex(ContractError, "未監査"):
            verify_bundle(bundle)

    def test_mod_output_inventory_and_source_binding_are_verified(self):
        bundle = self.fixture.freeze()
        path = bundle / MOD_OUTPUTS
        original = path.read_bytes()
        for change in (lambda record: record.update(sourceCommit="0" * 40),
                       lambda record: record["outputs"][0].update(path="build/unrecorded"),
                       lambda record: record["outputs"][0].update(directory="classes/" + "0" * 64)):
            record = json.loads(original)
            change(record)
            path.write_bytes(canonical(record))
            self.rehash(bundle)
            with self.assertRaisesRegex(ContractError, "Mod出力"):
                verify_bundle(bundle)
        path.write_bytes(original)
        record = json.loads(original)
        output = record["outputs"][0]
        (bundle / output["directory"] / output["files"][0]["path"]).write_bytes(b"changed Mod output")
        self.rehash(bundle)
        with self.assertRaisesRegex(ContractError, "Mod出力のfile集合"):
            verify_bundle(bundle)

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

    def test_pg_staged_freeze_exports_without_managed_candidate(self):
        from .test_build_dev_runtime import build_dev_runtime as builder
        from .task_maven import TaskMaven
        task = self.fixture.root / "worktrees/task-pg"
        github = task / ".github"
        github.mkdir(parents=True)
        store = self.fixture.store
        store.mkdir()
        self.fixture.recipe_path.write_bytes(canonical(self.fixture.recipe))
        build_id = "b" * 32
        state = dict(preparedVersion=1, state="PREPARED", buildId=build_id, taskId=task.name, owner="owner",
            store=str(store), sourceLock=str(self.fixture.lock), sourceLockSha256=digest(self.fixture.lock.read_bytes()),
            recipe=str(self.fixture.recipe_path), recipeSha256=digest(self.fixture.recipe_path.read_bytes()),
            dataModelCoordinate=self.release.selected["dataModelCoordinate"], repos=[".github"])
        builder.save_prepared(store, build_id, state)
        TaskMaven(self.fixture.root).start(task.name, build_id, "owner", self.fixture.lock)
        argv = ["build-dev-runtime.py", "freeze", "--task-root", str(task), "--owner", "owner",
                "--store", str(store), "--prepared-id", build_id]
        exported = []
        def export(command, **kwargs):
            self.assertNotIn("--managed-profile", command)
            exported.append(freeze(self.fixture.recipe_path, self.fixture.lock, store))
        with patch.object(builder, "__file__", str(github / "scripts/build-dev-runtime.py")), \
                patch.object(subprocess, "run", side_effect=export), \
                patch.object(builder, "registered_task", return_value={".github": {}}), \
                patch.object(builder, "verify_sources"), \
                patch.object(builder, "recorded_exporter", return_value=github / "scripts/export-dev-runtime.py"), \
                patch.object(builder.TaskMaven, "succeed", return_value={"artifactId": "pg-bundle"}), \
                patch.object(builder.sys, "argv", argv):
            from .test_managed_profile import fixture as managed_fixture
            candidate = self.fixture.root / "managed.json"
            candidate.write_bytes(canonical(managed_fixture()[0]))
            with patch.object(builder.sys, "argv", [*argv, "--managed-profile", str(candidate)]):
                with self.assertRaisesRegex(ContractError, "旧managed候補"):
                    builder.main()
            self.assertFalse((store / ".prepared" / build_id / "consumed").exists())
            self.assertFalse(exported)
            builder.main()
        self.assertEqual(1, len(exported))
        self.assertEqual(3, verify_bundle(exported[0])["schemaVersion"])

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
        from .test_managed_profile import fixture
        profile_path = self.fixture.root / "old-profile.json"
        profile_path.write_bytes(canonical(fixture()[0]))
        with self.assertRaisesRegex(ContractError, "PG/旧profile"):
            freeze(self.fixture.recipe_path, self.fixture.lock, self.fixture.store,
                   managed_profile_path=profile_path)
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
