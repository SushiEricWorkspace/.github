"""M配列を使わない固定native閉包の承認と、混入/実体違いの拒否。"""

from copy import deepcopy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from .build_inputs import canonical, digest
from .contracts import ContractError
from . import postgresql_native as native


class NativeApprovalTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        record = dict(version=2, unapproved=[], platform=dict(os="Windows", machine="AMD64", osBuild="fixture"),
            images=[dict(source="bundle", path="jdk/bin/java.exe", sha256=digest(b"fixed Java")),
                    dict(source="bundle", path=native.NATIVE, sha256=native.SHA256)])
        for name, data in (("jdk/bin/java.exe", b"fixed Java"), (native.NATIVE, b"fixed native")):
            target = self.root / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        mock_hash = patch("dev_server.postgresql_native.SHA256", digest(b"fixed native"))
        mock_hash.start()
        self.addCleanup(mock_hash.stop)
        (self.root / "jdk/release").write_bytes(('JAVA_VERSION="21.0.12"' + chr(10)).encode())
        record["images"][1]["sha256"] = native.SHA256
        self.closure = record
        def image(path):
            sha = native.SHA256 if str(path).endswith("jnidispatch.dll") else digest(b"fixed Java")
            return dict(kind="FILE", volumeId="volume", fileId=digest(str(path).encode())[:32], sha256=sha)
        mock = patch("dev_server.postgresql_native._image", side_effect=image)
        mock.start()
        self.addCleanup(mock.stop)
        platform, sources = native.expected_native(self.root, self.closure)
        self.inventory = dict(platform=platform, nativeSources=sources, jdk=native.expected_jdk(self.root),
            codeSources=[dict(id="java-runtime", loaderId="java", origin="java-home")],
            mods=[dict(id="java", version="21", sourceIds=["java-runtime"])])

    def test_external_jdk_version_hash_and_reserved_java_shapes_are_rejected(self):
        mutations = (
            lambda i: i["jdk"].update(home="c:/external/jdk"),
            lambda i: i["jdk"].update(version="21"),
            lambda i: i["jdk"].update(javaSha256="0" * 64),
            lambda i: i["jdk"].update(releaseSha256="0" * 64),
            lambda i: i["codeSources"][0].update(origin="bundle:jdk/"),
            lambda i: i["codeSources"][0].update(loaderId="fabric-knot-target"),
            lambda i: i["mods"][0].update(version="22"),
            lambda i: i["mods"][0].update(sourceIds=[]),
            lambda i: i["mods"].append(dict(id="other", version="1", sourceIds=["java-runtime"])),
            lambda i: i["codeSources"].append(dict(id="other", loaderId="java", origin="java-home")),
        )
        for mutation in mutations:
            value = deepcopy(self.inventory)
            mutation(value)
            with self.subTest(mutation=mutation), self.assertRaises(ContractError):
                native.verify_approval(self.root, value, self.closure)

    def test_full_java_and_jna_set_is_accepted(self):
        native.verify_approval(self.root, self.inventory, self.closure)
        self.assertEqual(2, len(self.inventory["nativeSources"]))

    def test_old_sqlite_source_missing_jna_and_measured_identity_changes_are_rejected(self):
        for mode in ("sqlite", "missing", "identity", "origin", "hash"):
            value = deepcopy(self.inventory)
            if mode == "sqlite":
                value["nativeSources"].append(dict(id="2" * 64,
                    origin="external-private-tmp/unapproved-native",
                    identity=dict(kind="FILE", volumeId="other", fileId="other", sha256="2" * 64)))
            elif mode == "missing":
                value["nativeSources"] = [item for item in value["nativeSources"]
                                         if item["identity"]["sha256"] != native.SHA256]
            elif mode == "identity": value["nativeSources"][0]["identity"]["fileId"] = "other"
            elif mode == "origin": value["nativeSources"][0]["origin"] += "-other"
            else: value["nativeSources"][0]["identity"]["sha256"] = "2" * 64
            with self.subTest(mode=mode), self.assertRaises(ContractError):
                native.verify_approval(self.root, value, self.closure)

    def test_changed_frozen_image_bytes_are_rejected_before_approval(self):
        with patch("dev_server.postgresql_native._image", return_value=dict(
                kind="FILE", volumeId="volume", fileId="file", sha256="f" * 64)):
            with self.assertRaisesRegex(ContractError, "native bytes"):
                native.verify_approval(self.root, self.inventory, self.closure)

    def test_external_image_cannot_be_declared_as_os_closure(self):
        record = deepcopy(self.closure)
        record["images"].append(dict(source="os", path="c:/program files/vendor/old-native.dll", sha256="2" * 64,
                                     identity=dict(kind="FILE", volumeId="1", fileId="2" * 32, sha256="2" * 64)))
        with patch("dev_server.postgresql_native._system_directory", return_value=Path("c:/windows/system32")):
            with self.assertRaisesRegex(ContractError, "出典不明"):
                native.verify_approval(self.root, self.inventory, record)

    def test_unknown_bundle_source_is_rejected(self):
        record = deepcopy(self.closure)
        record["images"].append(dict(source="bundle", path="foreign/sqlite.dll", sha256="2" * 64))
        self.closure = record
        with self.assertRaisesRegex(ContractError, "bundle出典"):
            native.verify_approval(self.root, self.inventory, self.closure)


    def _sxs_fixture(self):
        from pathlib import PureWindowsPath
        self.assembly_dir = "amd64_microsoft.windows.common-controls_6595b64144ccf1df_6.0.26100.9818_none_3e071914e3359bdd"
        self.sxs_path = "d:/system-root/winsxs/" + self.assembly_dir + "/arbitrary-image.bin"
        self.manifest_path = "d:/system-root/winsxs/manifests/" + self.assembly_dir + ".manifest"
        self.manifest_raw = (b'<assembly xmlns="urn:schemas-microsoft-com:asm.v1">'
            b'<assemblyIdentity processorArchitecture="amd64" name="Microsoft.Windows.Common-Controls" '
            b'publicKeyToken="6595b64144ccf1df" version="6.0.26100.9818"/></assembly>')
        self.sxs_identity = dict(kind="FILE", volumeId="123", fileId="a" * 32, sha256=digest(b"OS SxS file"))
        fallback_image = native._image.side_effect
        fallback_read = native.regular_bytes

        def image(path):
            if native._key(path) == self.sxs_path:
                return deepcopy(self.sxs_identity)
            if native._key(path) == self.manifest_path:
                return dict(kind="FILE", volumeId="123", fileId="b" * 32, sha256=digest(self.manifest_raw))
            return fallback_image(path)

        def read(path):
            if native._key(path) == self.manifest_path:
                return self.manifest_raw
            return fallback_read(path)

        for name, kwargs in (("_windows_directory", dict(return_value=PureWindowsPath("d:/system-root"))),
                             ("_image", dict(side_effect=image)), ("regular_bytes", dict(side_effect=read))):
            mock = patch("dev_server.postgresql_native." + name, **kwargs)
            mock.start()
            self.addCleanup(mock.stop)
        entry = native._closure_image(Path("c:/bundle"), Path("d:/system-root/system32"), self.sxs_path)
        self.closure["images"].append(entry)
        platform, sources = native.expected_native(self.root, self.closure)
        self.inventory = dict(platform=platform, nativeSources=sources, jdk=native.expected_jdk(self.root),
            codeSources=[dict(id="java-runtime", loaderId="java", origin="java-home")],
            mods=[dict(id="java", version="21", sourceIds=["java-runtime"])])
        return entry

    def test_sxs_individual_file_and_manifest_are_accepted(self):
        entry = self._sxs_fixture()
        self.assertEqual("windows-sxs", entry["source"])
        self.assertEqual(self.sxs_identity, entry["identity"])
        self.assertEqual(dict(arch="amd64", name="microsoft.windows.common-controls",
                              publicKeyToken="6595b64144ccf1df", version="6.0.26100.9818"), entry["assembly"])
        self.assertEqual(dict(path=self.manifest_path, sha256=digest(self.manifest_raw)), entry["manifest"])
        native.verify_approval(self.root, self.inventory, self.closure)
        self.assertEqual(3, len(self.inventory["nativeSources"]))

    def test_sxs_missing_manifest_is_rejected(self):
        self._sxs_fixture()
        with patch("dev_server.postgresql_native.regular_bytes", side_effect=FileNotFoundError()):
            with self.assertRaisesRegex(ContractError, "manifest"):
                native._sxs_image(self.sxs_path)

    def test_sxs_outside_windows_or_assembly_child_is_rejected(self):
        self._sxs_fixture()
        for path in ("c:/windows/winsxs/" + self.assembly_dir + "/arbitrary-image.bin",
                     "d:/system-root-other/winsxs/" + self.assembly_dir + "/arbitrary-image.bin",
                     "d:/system-root/winsxs/" + self.assembly_dir,
                     "d:/system-root/winsxs/" + self.assembly_dir + "/nested/arbitrary-image.bin",
                     "d:/system-root/winsxs/../winsxs/" + self.assembly_dir + "/arbitrary-image.bin"):
            with self.subTest(path=path), self.assertRaises(ContractError):
                native._sxs_image(path)

    def test_sxs_manifest_identity_must_match_directory(self):
        self._sxs_fixture()
        original = self.manifest_raw
        for old, new in ((b"amd64", b"x86"), (b"Microsoft.Windows.Common-Controls", b"Other.Assembly"),
                         (b"6595b64144ccf1df", b"0000000000000000"), (b"6.0.26100.9818", b"6.0.26100.9999")):
            self.manifest_raw = original.replace(old, new)
            with self.subTest(identity=old), self.assertRaisesRegex(ContractError, "identity"):
                native._sxs_image(self.sxs_path)
        self.manifest_raw = original

    def test_sxs_record_identity_manifest_hash_and_file_cannot_change(self):
        self._sxs_fixture()
        mutations = (
            lambda e: e["assembly"].update(arch="x86"),
            lambda e: e["assembly"].update(name="other"),
            lambda e: e["assembly"].update(publicKeyToken="0" * 16),
            lambda e: e["assembly"].update(version="6.0.26100.9999"),
            lambda e: e["manifest"].update(path="d:/system-root/winsxs/manifests/other.manifest"),
            lambda e: e["manifest"].update(sha256="0" * 64),
            lambda e: e.update(sha256="0" * 64),
            lambda e: e["identity"].update(sha256="0" * 64),
            lambda e: e["identity"].update(fileId="0" * 32),
            lambda e: e["identity"].update(volumeId="456"),
        )
        for mutation in mutations:
            closure = deepcopy(self.closure)
            mutation(closure["images"][-1])
            with self.subTest(mutation=mutation), self.assertRaisesRegex(ContractError, "SxS"):
                native.verify_approval(self.root, self.inventory, closure)
        for field, value in (("fileId", "0" * 32), ("sha256", "0" * 64)):
            original = deepcopy(self.sxs_identity)
            self.sxs_identity[field] = value
            with self.subTest(actual=field), self.assertRaisesRegex(ContractError, "SxS"):
                native.verify_approval(self.root, self.inventory, self.closure)
            self.sxs_identity = original

    def test_sxs_actual_manifest_change_requires_reapproval(self):
        self._sxs_fixture()
        self.manifest_raw += b" "
        with self.assertRaisesRegex(ContractError, "SxS"):
            native.verify_approval(self.root, self.inventory, self.closure)

    def test_sxs_cannot_be_recorded_as_system32(self):
        entry = self._sxs_fixture()
        os_entry = {key: value for key, value in entry.items() if key not in ("assembly", "manifest")}
        os_entry["source"] = "os"
        closure = deepcopy(self.closure)
        closure["images"][-1] = os_entry
        with patch("dev_server.postgresql_native._system_directory", return_value=Path("d:/system-root/system32")):
            with self.assertRaisesRegex(ContractError, "出典不明"):
                native.verify_approval(self.root, self.inventory, closure)




    def test_unknown_probe_modules_are_recorded_but_never_approved(self):
        from pathlib import PureWindowsPath
        unknown = "d:/data/windhawk/injected.dll"
        with patch.object(native, "_program_data_directory", return_value=PureWindowsPath("d:/data")), \
             patch.object(native, "_windows_directory", return_value=PureWindowsPath("d:/os")):
            images, rejected = native._observed_images(self.root, Path("d:/os/system32"),
                [native._key(self.root / "jdk/bin/java.exe"), unknown, "d:/data/other/image.dll"])
        self.assertEqual(1, len(images))
        self.assertEqual([unknown, "d:/data/other/image.dll"], [e["path"] for e in rejected])
        closure = deepcopy(self.closure)
        closure["unapproved"] = rejected
        native.verify_approval(self.root, self.inventory, closure)

    def test_defender_known_folder_boundary_and_record_integrity(self):
        from pathlib import PureWindowsPath
        path = "d:/known-data/microsoft/windows defender/platform/4.18.1-0/arbitrary.bin"
        identity = dict(kind="FILE", volumeId="123", fileId="f" * 32, sha256="e" * 64)
        original = native._image.side_effect
        def image(file, *, unique_root=None):
            if native._key(file) == path:
                self.assertEqual("d:/known-data", native._key(unique_root))
                return deepcopy(identity)
            return original(file)
        with patch.object(native, "_program_data_directory", return_value=PureWindowsPath("d:/known-data")), \
             patch.object(native, "_image", side_effect=image):
            entry = native._defender_image(path)
            self.assertEqual("windows-defender", entry["source"])
            closure = deepcopy(self.closure)
            closure["images"].append(entry)
            platform, sources = native.expected_native(self.root, closure)
            inventory = dict(self.inventory, platform=platform, nativeSources=sources)
            native.verify_approval(self.root, inventory, closure)
            for change in (
                lambda e: e.update(sha256="0" * 64),
                lambda e: e["identity"].update(sha256="0" * 64),
                lambda e: e["identity"].update(fileId="0" * 32),
                lambda e: e["identity"].update(volumeId="other"),
            ):
                changed = deepcopy(closure);change(changed["images"][-1])
                with self.subTest(change=change), self.assertRaises(ContractError):
                    native.verify_approval(self.root, inventory, changed)
            for wrong in (
                path.replace("known-data", "other-data"),
                path.replace("windows defender", "other-product"),
                path.replace("/arbitrary.bin", "/nested/arbitrary.bin"),
                path.replace("/4.18.1-0/arbitrary.bin", "/arbitrary.bin"),
                path.replace("/platform/", "/platform/../platform/"),
                path + ":hidden-stream",
                path.replace("arbitrary.bin", "nul"),
                path.replace("arbitrary.bin", "trailing."),
            ):
                with self.subTest(path=wrong), self.assertRaises(ContractError):
                    native._defender_image(wrong)

    def test_darwin_unknown_machine_is_rejected(self):
        closure = deepcopy(self.closure)
        closure["platform"]["os"] = "Darwin"
        with self.assertRaisesRegex(ContractError, "OS"):
            native.verify_approval(self.root, self.inventory, closure)


class NativeProvenanceTests(unittest.TestCase):
    def test_external_injected_image_cannot_become_an_expected_source(self):
        with patch("dev_server.postgresql_native._image") as read, \
             patch.object(native, "_windows_directory", return_value=Path("c:/windows")), \
             patch.object(native, "_program_data_directory", return_value=Path("c:/programdata")):
            for path in ("c:/program files/vendor/injected.dll", "c:/temp/unapproved/native.dll",
                         "c:/bundle/foreign/native.dll"):
                with self.subTest(path=path), self.assertRaises(ContractError):
                    native._closure_image(Path("c:/bundle"), Path("c:/windows/system32"), path)
            read.assert_not_called()

    def test_jdk_jna_and_os_closure_images_are_explicitly_distinguished(self):
        with patch("dev_server.postgresql_native._image", return_value=dict(sha256="1" * 64)):
            for path, source in (("c:/bundle/jdk/bin/java.exe", "bundle"),
                                 ("c:/bundle/" + native.NATIVE, "bundle"),
                                 ("c:/windows/system32/kernel32.dll", "os")):
                with self.subTest(path=path):
                    record = native._closure_image(Path("c:/bundle"), Path("c:/windows/system32"), path)
                    self.assertEqual(source, record["source"])

    def test_jna_name_without_fixed_file_hash_does_not_authorize_native(self):
        with self.assertRaises(ContractError):
            native.require_jna(dict(nativeSources=[dict(id="jna", origin="unapproved",
                identity=dict(kind="FILE", sha256="8" * 64))]))


if __name__ == "__main__":
    unittest.main()
