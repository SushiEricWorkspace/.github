"""追補v2のDLI実内容と役割境界の独立検証。"""

import os
import unittest

from .contracts import ContractError
from .generated_resources import check_dli_groups, dli_inputs


class DliInputsTests(unittest.TestCase):
    def config(self, groups):
        value = (os.pathsep * 2).join(os.pathsep.join(group) for group in groups)
        return ("commonProperties\n\tfabric.classPathGroups=" + value +
                "\n\tfabric.remapClasspathFile=remap.txt\n").encode()

    def test_group_order_and_boundaries_are_preserved(self):
        groups = [["main-java", "main-kotlin"], ["dependency"]]
        self.assertEqual((groups, "remap.txt"), dli_inputs(self.config(groups)))
        self.assertEqual("remap.txt", check_dli_groups(self.config(groups), groups,
            ["main-java", "main-kotlin", "dependency"], {"main-java": "build/classes/java/main"}, "server"))

    def test_mismatched_order_group_boundary_or_entry_is_rejected(self):
        actual = [["first", "second"], ["third"]]
        for declared in ([["second", "first"], ["third"]], [["first"], ["second", "third"]],
                         [["first", "second"], ["other"]]):
            with self.subTest(declared=declared), self.assertRaisesRegex(ContractError, "一致"):
                check_dli_groups(self.config(actual), declared, ["first", "second", "third"], {}, "server")

    def test_profile_external_entry_and_server_gametest_are_rejected(self):
        groups = [["gametest"]]
        with self.assertRaisesRegex(ContractError, "classpath外"):
            check_dli_groups(self.config(groups), groups, ["main"], {}, "server")
        with self.assertRaisesRegex(ContractError, "役割外"):
            check_dli_groups(self.config(groups), groups, ["gametest"],
                             {"gametest": "build/classes/java/gametest"}, "server")
        self.assertEqual("remap.txt", check_dli_groups(self.config(groups), groups, ["gametest"],
                         {"gametest": "build/classes/java/gametest"}, "gameTest"))

    def test_duplicate_missing_and_empty_dli_inputs_are_rejected(self):
        original = self.config([["main"]])
        for raw in (original + b"\tfabric.classPathGroups=other\n",
                    b"commonProperties\n\tfabric.classPathGroups=main\n", self.config([[""], [""]])):
            with self.subTest(raw=raw), self.assertRaises(ContractError):
                dli_inputs(raw)


class RemapOrderTests(unittest.TestCase):
    def setUp(self):
        from pathlib import Path
        import tempfile
        from .build_inputs import digest
        from .runtime_bundle import Freezer
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.paths = [root / name for name in ("first.jar", "second.jar")]
        for path in self.paths:
            path.write_bytes(path.name.encode())
        self.remap = root / "remap.txt"
        self.remap.write_text(os.pathsep.join(map(str, self.paths)), encoding="utf-8")
        self.entries = [(str(path), digest(path.read_bytes())) for path in self.paths]
        self.locked = {str(path): {digest(path.read_bytes())} for path in [self.remap, *self.paths]}
        self.freezer = Freezer(root / "unused-staging")

    def test_ordered_paths_and_hashes_are_accepted(self):
        from .generated_resources import check_remap_order
        check_remap_order(self.freezer, self.remap, self.entries, self.locked)

    def test_reordered_missing_and_other_entry_are_rejected(self):
        from .generated_resources import check_remap_order
        for entries in (self.entries[::-1], self.entries[:1], [("other", self.entries[0][1]), self.entries[1]]):
            with self.subTest(entries=entries), self.assertRaisesRegex(ContractError, "順序/path"):
                check_remap_order(self.freezer, self.remap, entries, self.locked)

    def test_missing_remap_or_entry_lock_is_rejected(self):
        from .generated_resources import check_remap_order
        for path in (str(self.remap), str(self.paths[0])):
            locked = {key: value for key, value in self.locked.items() if key != path}
            with self.subTest(path=path), self.assertRaisesRegex(ContractError, "lock"):
                check_remap_order(self.freezer, self.remap, self.entries, locked)

    def test_changed_input_hash_is_rejected(self):
        from .generated_resources import check_remap_order
        from .build_inputs import digest
        self.paths[0].write_bytes(b"changed")
        with self.assertRaisesRegex(ContractError, "実hash"):
            check_remap_order(self.freezer, self.remap, self.entries, self.locked)
    def test_changed_remap_file_is_rejected(self):
        from .generated_resources import check_remap_order
        self.remap.write_bytes(b"changed")
        with self.assertRaisesRegex(ContractError, "remap file"):
            check_remap_order(self.freezer, self.remap, self.entries, self.locked)


def launch_declarations(recipe):
    """既存合成fixtureを追補v2 producerの宣言へ揃える。製品のfallbackではない。"""
    from pathlib import Path
    from .build_inputs import digest
    for profile in recipe["profiles"].values():
        path = Path(next(arg.split("=", 1)[1] for arg in profile["jvmArgs"] if arg.startswith("-Dfabric.dli.config=")))
        raw = path.read_bytes()
        groups, remap = dli_inputs(raw)
        profile["launchConfig"] = dict(originalSha256=digest(raw),
            classPathGroups=(os.pathsep * 2).join(os.pathsep.join(group) for group in groups), removedEntries=[])
        remap = Path(remap)
        sha = digest(remap.read_bytes())
        recipe["dependencyInputs"] = [entry for entry in recipe["dependencyInputs"] if entry["path"] != str(remap)]
        recipe["dependencyInputs"].append(dict(path=str(remap), sha256=sha))
        inputs = []
        for source in remap.read_text(encoding="utf-8").strip().split(os.pathsep):
            resource = next((r for r in recipe.get("generatedResources", []) if r["path"] == source), None)
            if resource is not None:
                inputs.append(dict(source="generated", **{key: resource[key] for key in ("kind", "path", "sha256")}))
            else:
                artifact = next((entry for entry in recipe["artifacts"] if entry["path"] == source), None)
                inputs.append(dict(source="artifact", coordinate=artifact["coordinate"] if artifact else "fixture:unlisted:1",
                                   path=source, sha256=digest(Path(source).read_bytes()) if Path(source).is_file()
                                   else digest(b"unlisted directory")))
        profile["remapInputs"] = inputs


class LaunchV2Tests(unittest.TestCase):
    def setUp(self):
        from copy import deepcopy
        from pathlib import Path
        import hashlib
        from . import test_postgresql_bundle as bundle_tests
        from .build_inputs import digest
        self.base = bundle_tests.PostgresqlBundleTests()
        self.base.setUp()
        self.addCleanup(self.base.doCleanups)
        self.base._generated_recipe()
        self.fixture = self.base.fixture
        recipe = self.fixture.recipe
        cache = self.fixture.root / "mutable-cache"
        intermediary = cache / "intermediary.jar"
        from zipfile import ZipFile
        tiny_bytes = b"synthetic intermediary mapping"
        with ZipFile(intermediary, "w") as archive:
            archive.writestr("mappings/mappings.tiny", tiny_bytes)
        tiny = cache / "intermediary.tiny"
        tiny.write_bytes(tiny_bytes)
        tiny_origin = dict(source="loom-intermediary-tiny", path=str(tiny), sha256=digest(tiny_bytes))
        artifact = dict(coordinate="net.fabricmc:intermediary:" + recipe["minecraftVersion"], path=str(intermediary),
                        sha256=digest(intermediary.read_bytes()))
        recipe["artifacts"].append(dict(artifact))
        download = cache / "mojang-server.jar"
        download.write_bytes(b"synthetic Mojang server")
        mojang = dict(id="server", path=str(download), sha256=digest(download.read_bytes()),
                      sha1=hashlib.sha1(download.read_bytes()).hexdigest())
        recipe["mojangDownloads"] = [mojang]
        generated = cache / "intermediary-runtime.jar"
        generated.write_bytes(b"synthetic Loom Minecraft")
        resource = dict(kind="loom-minecraft", path=str(generated), sha256=digest(generated.read_bytes()),
            generator=deepcopy(recipe["generatedResources"][0]["generator"]),
            origins=[dict(source="mojang", id="server"),
                     dict(source="artifact", **artifact, entry="mappings/mappings.tiny", entrySha256=digest(tiny_bytes)),
                     tiny_origin],
            minecraftVersion=recipe["minecraftVersion"])
        recipe["generatedResources"].append(resource)
        recipe["dependencyInputs"].extend(dict(path=entry["path"], sha256=entry["sha256"])
                                          for entry in (artifact, mojang, resource, tiny_origin))
        remap = cache / "remap.txt"
        runtime_api = next(entry for entry in recipe["artifacts"] if entry["coordinate"].startswith("net.fabricmc.fabric-api:fabric-api:"))
        original_api = cache / "original-fabric-api.jar"
        original_api.write_bytes(b"synthetic original Fabric API")
        recipe["artifacts"].append(dict(coordinate=runtime_api["coordinate"], path=str(original_api)))
        recipe["dependencyInputs"].append(dict(path=str(original_api), sha256=digest(original_api.read_bytes())))
        remap.write_text(remap.read_text(encoding="utf-8").replace(runtime_api["path"], str(original_api)) +
                         os.pathsep + str(generated), encoding="utf-8")
        launch_declarations(recipe)
        self.base.automatic_launch_inputs = False
        self.original = deepcopy(recipe)
        self.remap = remap

    def test_full_v2_recipe_and_remap_only_minecraft_are_accepted(self):
        import json
        from .generated_resources import DESCRIPTOR
        recipe = self.fixture.recipe
        self.assertNotIn(recipe["generatedResources"][-1]["path"], recipe["profiles"]["server"]["classpath"])
        recipe["profiles"]["server"]["launchConfig"]["removedEntries"] = [str(self.fixture.root / "removed-gametest")]
        recipe["profiles"]["gameTest"]["launchConfig"]["removedEntries"] = [str(self.fixture.root / "removed-extra")]
        bundle = self.fixture.freeze()
        record = json.loads((bundle / DESCRIPTOR).read_bytes())
        self.assertEqual(2, record["version"])
        self.assertEqual(1, len(record["mojangDownloads"]))
        self.assertEqual("loom-minecraft", record["resources"][-1]["kind"])
        self.assertEqual(1, len(record["profiles"]["server"]["launchConfig"]["removedEntriesSha256"]))
        self.assertEqual(1, len(record["profiles"]["gameTest"]["launchConfig"]["removedEntriesSha256"]))
        self.assertNotIn(str(self.fixture.root), (bundle / DESCRIPTOR).read_text(encoding="utf-8"))
        from .runtime_bundle import verify_bundle
        verify_bundle(bundle)

    def test_unbound_dli_remap_download_and_generated_inputs_are_rejected(self):
        from copy import deepcopy
        from pathlib import Path
        recipe = self.original
        resource = recipe["generatedResources"][-1]
        remap_file = str(self.remap)
        def remove_lock(r, path):
            r["dependencyInputs"] = [entry for entry in r["dependencyInputs"] if entry["path"] != path]
        mutations = {
            "DLI string mismatch": lambda r: r["profiles"]["server"]["launchConfig"].update(classPathGroups="other"),
            "DLI nested array": lambda r: r["profiles"]["server"]["launchConfig"].update(classPathGroups=[["other"]]),
            "missing launchConfig": lambda r: r["profiles"]["server"].pop("launchConfig"),
            "invalid original hash": lambda r: r["profiles"]["server"]["launchConfig"].update(originalSha256="bad"),
            "removed retained entry": lambda r: r["profiles"]["server"]["launchConfig"].update(removedEntries=[r["profiles"]["server"]["classpath"][0]]),
            "removed duplicates": lambda r: r["profiles"]["server"]["launchConfig"].update(removedEntries=[str(self.fixture.root / "removed")] * 2),
            "missing remapInputs": lambda r: r["profiles"]["server"].pop("remapInputs"),
            "remap order": lambda r: r["profiles"]["server"]["remapInputs"].reverse(),
            "remap missing entry": lambda r: r["profiles"]["server"]["remapInputs"].pop(0),
            "remap unknown source": lambda r: r["profiles"]["server"]["remapInputs"][0].update(source="unknown"),
            "remap artifact coordinate": lambda r: r["profiles"]["server"]["remapInputs"][0].update(coordinate="other:artifact:1"),
            "remap artifact path": lambda r: r["profiles"]["server"]["remapInputs"][0].update(path=r["loomJar"]),
            "remap artifact hash": lambda r: r["profiles"]["server"]["remapInputs"][0].update(sha256="0" * 64),
            "remap file lock missing": lambda r: remove_lock(r, remap_file),
            "remap entry lock missing": lambda r: remove_lock(r, resource["path"]),
            "generated reference kind": lambda r: r["profiles"]["server"]["remapInputs"][-1].update(kind="loom-mappings"),
            "generated reference hash": lambda r: r["profiles"]["server"]["remapInputs"][-1].update(sha256="0" * 64),
            "unknown generated": lambda r: r["profiles"]["server"]["remapInputs"][-1].update(path=str(self.fixture.root / "other.jar")),
            "unreferenced minecraft": lambda r: [p.update(remapInputs=p["remapInputs"][:-1]) for p in r["profiles"].values()],
            "unknown download": lambda r: r["generatedResources"][-1]["origins"][0].update(id="client"),
            "download missing": lambda r: r.update(mojangDownloads=[]),
            "download sha1": lambda r: r["mojangDownloads"][0].update(sha1="0" * 40),
            "download sha256": lambda r: r["mojangDownloads"][0].update(sha256="0" * 64),
            "download lock missing": lambda r: remove_lock(r, r["mojangDownloads"][0]["path"]),
            "download unknown id": lambda r: r["mojangDownloads"][0].update(id="other"),
            "duplicate download": lambda r: r["mojangDownloads"].append(deepcopy(r["mojangDownloads"][0])),
            "unused download": lambda r: r["mojangDownloads"].append(dict(r["mojangDownloads"][0], id="client")),
            "origin unknown source": lambda r: r["generatedResources"][-1]["origins"][0].update(source="other"),
            "origin artifact hash": lambda r: r["generatedResources"][-1]["origins"][1].update(sha256="0" * 64),
            "missing intermediary": lambda r: r["generatedResources"][-1]["origins"].pop(),
            "no download origin": lambda r: r["generatedResources"][-1]["origins"].pop(0),
            "new kind": lambda r: r["generatedResources"][-1].update(kind="other"),
        }
        for name, mutation in mutations.items():
            self.fixture.recipe = deepcopy(self.original)
            mutation(self.fixture.recipe)
            with self.subTest(condition=name), self.assertRaises(ContractError):
                self.fixture.freeze()

    def test_rehashed_v2_bundle_still_rejects_provenance_and_launch_changes(self):
        from copy import deepcopy
        import json
        from .build_inputs import canonical
        from .generated_resources import DESCRIPTOR
        from .runtime_bundle import verify_bundle
        bundle = self.fixture.freeze()
        original = json.loads((bundle / DESCRIPTOR).read_bytes())
        mutations = {
            "DLI group order": lambda r: r["profiles"]["server"]["launchConfig"]["classPathGroups"][0].reverse(),
            "DLI other entry": lambda r: r["profiles"]["server"]["launchConfig"].update(classPathGroups=[["files/unknown.jar"]]),
            "DLI original hash": lambda r: r["profiles"]["server"]["launchConfig"].update(originalSha256="bad"),
            "remap order": lambda r: r["profiles"]["server"]["remap"]["inputs"].reverse(),
            "remap missing": lambda r: r["profiles"]["server"]["remap"]["inputs"].pop(0),
            "remap file hash": lambda r: r["profiles"]["server"]["remap"].update(sha256="0" * 64),
            "remap unknown": lambda r: r["profiles"]["server"]["remap"]["inputs"][0].update(source="other"),
            "remap artifact hash": lambda r: r["profiles"]["server"]["remap"]["inputs"][0].update(sha256="0" * 64),
            "remap generated kind": lambda r: r["profiles"]["server"]["remap"]["inputs"][-1].update(kind="loom-mappings"),
            "download hash": lambda r: r["mojangDownloads"][0].update(sha256="0" * 64),
            "download sha1": lambda r: r["mojangDownloads"][0].update(sha1="0" * 40),
            "download id": lambda r: r["mojangDownloads"][0].update(id="client"),
            "origin id": lambda r: r["resources"][-1]["origins"][0].update(id="client"),
            "origin artifact": lambda r: r["resources"][-1]["origins"][1].update(coordinate="other:artifact:1"),
        }
        for name, mutation in mutations.items():
            record = deepcopy(original)
            mutation(record)
            (bundle / DESCRIPTOR).write_bytes(canonical(record))
            self.base.rehash(bundle)
            with self.subTest(condition=name), self.assertRaises(ContractError):
                verify_bundle(bundle)


    def test_v22_intermediary_origin_mutations_are_rejected(self):
        from copy import deepcopy
        mutations = {
            "missing artifact entry": lambda r: r["generatedResources"][-1]["origins"][1].pop("entry"),
            "wrong entry": lambda r: r["generatedResources"][-1]["origins"][1].update(entry="other.tiny"),
            "entry hash": lambda r: r["generatedResources"][-1]["origins"][1].update(entrySha256="0" * 64),
            "missing tiny": lambda r: r["generatedResources"][-1]["origins"].pop(),
            "tiny hash": lambda r: r["generatedResources"][-1]["origins"][-1].update(sha256="0" * 64),
            "tiny lock missing": lambda r: r.update(dependencyInputs=[e for e in r["dependencyInputs"]
                if e["path"] != r["generatedResources"][-1]["origins"][-1]["path"]]),
            "artifact mismatch": lambda r: r["artifacts"].remove(next(e for e in r["artifacts"]
                if e["coordinate"].startswith("net.fabricmc:intermediary:"))),
        }
        for name, mutation in mutations.items():
            self.fixture.recipe = deepcopy(self.original)
            mutation(self.fixture.recipe)
            with self.subTest(condition=name), self.assertRaises(ContractError):
                self.fixture.freeze()

    def test_v22_real_entry_missing_or_mismatched_bytes_are_rejected(self):
        from copy import deepcopy
        from pathlib import Path
        from zipfile import ZipFile
        from .build_inputs import digest
        jar = Path(self.original["generatedResources"][-1]["origins"][1]["path"])
        for mode in ("missing", "different"):
            self.fixture.recipe = deepcopy(self.original)
            with ZipFile(jar, "w") as archive:
                archive.writestr("other.tiny" if mode == "missing" else "mappings/mappings.tiny", b"other bytes")
            sha = digest(jar.read_bytes())
            self.fixture.recipe["generatedResources"][-1]["origins"][1]["sha256"] = sha
            for entry in self.fixture.recipe["artifacts"]:
                if entry["path"] == str(jar):
                    entry["sha256"] = sha
            for entry in self.fixture.recipe["dependencyInputs"]:
                if entry["path"] == str(jar):
                    entry["sha256"] = sha
            with self.subTest(mode=mode), self.assertRaisesRegex(ContractError, "entry|bytes"):
                self.fixture.freeze()

    def test_v22_rehashed_entry_and_tiny_hash_must_match(self):
        from copy import deepcopy
        import json
        from .build_inputs import canonical
        from .generated_resources import DESCRIPTOR
        from .runtime_bundle import verify_bundle
        bundle = self.fixture.freeze()
        record = json.loads((bundle / DESCRIPTOR).read_bytes())
        for source, field in ((1, "entrySha256"), (2, "sha256")):
            changed = deepcopy(record)
            changed["resources"][-1]["origins"][source][field] = "0" * 64
            (bundle / DESCRIPTOR).write_bytes(canonical(changed))
            self.base.rehash(bundle)
            with self.subTest(source=source), self.assertRaises(ContractError):
                verify_bundle(bundle)

    def test_rehashed_missing_remap_pointer_is_rejected(self):
        from .runtime_bundle import verify_bundle
        bundle = self.fixture.freeze()
        path = bundle / "launch/server-launch.cfg"
        lines = path.read_text(encoding="utf-8").splitlines()
        path.write_text(chr(10).join(line for line in lines if "fabric.remapClasspathFile=" not in line) + chr(10),
                        encoding="utf-8")
        self.base.rehash(bundle)
        with self.assertRaisesRegex(ContractError, "remap参照"):
            verify_bundle(bundle)


class RuntimeArtifactSelectionTests(unittest.TestCase):
    def test_remap_original_does_not_replace_runtime_tool(self):
        from .runtime_bundle import _artifact
        recipe = dict(artifacts=[dict(coordinate="g:m:1", path="runtime.jar"),
                                 dict(coordinate="g:m:1", path="original.jar")],
                      profiles=dict(server=dict(classpath=["runtime.jar"])))
        self.assertEqual("runtime.jar", str(_artifact(recipe, "g", "m", "1")))

    def test_two_runtime_candidates_remain_rejected(self):
        from .runtime_bundle import _artifact
        recipe = dict(artifacts=[dict(coordinate="g:m:1", path="first.jar"),
                                 dict(coordinate="g:m:1", path="second.jar")],
                      profiles=dict(server=dict(classpath=["first.jar", "second.jar"])))
        with self.assertRaisesRegex(ContractError, "一意"):
            _artifact(recipe, "g", "m", "1")
