"""Darwin閉包の出典・cache結束と、配置先の独立FILE照合。"""
from copy import deepcopy
import os
import subprocess
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, call, patch

from .build_inputs import canonical, digest
from .contracts import ContractError
from . import postgresql_darwin as native
from .postgresql_native import expected_native, expected_jdk, verify_approval


class DarwinApprovalTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        for name, raw in [("jdk/bin/java", b"java"), ("jdk/release", b'JAVA_VERSION="21.0.13"\n'), (native.NATIVE, b"jna")]:
            path = self.root/name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(raw)
        self.platform = dict(os="Darwin", machine="arm64", osBuild="26B131")
        self.cache = "11111111-1111-1111-1111-111111111111"
        self.image = "22222222-2222-2222-2222-222222222222"
        self.path = "/usr/lib/libSystem.B.dylib"
        for mock in [patch.object(native, "SHA256", digest(b"jna")),
                     patch.object(native, "_cache", return_value=(self.platform, self.cache, {self.path:self.image})),
                     patch.object(native, "_image", side_effect=lambda p: dict(kind="FILE", volumeId="1",
                         fileId=digest(str(p).encode())[:32], sha256=digest(p.read_bytes())))]:
            mock.start()
            self.addCleanup(mock.stop)
        self.record = dict(version=2, platform=self.platform, unapproved=[],
            images=[dict(source="bundle", path="jdk/bin/java", sha256=digest(b"java")),
                    dict(source="bundle", path=native.NATIVE, sha256=native.SHA256),
                    dict(source="darwin-cache", path=self.path, identity=dict(kind="OS_CACHE_IMAGE",
                         cacheUuid=self.cache, imageUuid=self.image, osBuild="26B131"))])
        platform, sources = expected_native(self.root, self.record)
        self.inventory = dict(platform=platform, nativeSources=sources, jdk=expected_jdk(self.root),
            codeSources=[dict(id="java-runtime", loaderId="java", origin="java-home")],
            mods=[dict(id="java", version="21", sourceIds=["java-runtime"])])

    def test_fixed_file_and_actual_os_cache_accepted(self):
        verify_approval(self.root, self.inventory, self.record)
        self.assertEqual(str(self.root/"jdk"), self.inventory["jdk"]["home"])

    def test_cache_uuid_image_uuid_build_and_path_cannot_change(self):
        changes = [lambda r:r["images"][-1]["identity"].update(cacheUuid=self.image),
                   lambda r:r["images"][-1]["identity"].update(imageUuid=self.cache),
                   lambda r:r["images"][-1]["identity"].update(osBuild="24H32"),
                   lambda r:r["images"][-1].update(path="/unapproved/image"),
                   lambda r:r["platform"].update(osBuild="24H32")]
        for change in changes:
            value = deepcopy(self.record)
            change(value)
            with self.subTest(change=change), self.assertRaises(ContractError):
                expected_native(self.root, value)

    def test_external_bundle_native_and_old_sqlite_cannot_be_approved(self):
        for name in ("foreign/sqlite.dylib", "../jdk/lib/image", "/external/jdk/lib/image"):
            value = deepcopy(self.record)
            value["images"].append(dict(source="bundle", path=name, sha256="a"*64))
            with self.subTest(path=name), self.assertRaises(ContractError):
                expected_native(self.root, value)

    def test_hash_missing_jna_duplicate_and_unknown_source_rejected(self):
        for change in [lambda r:r["images"][0].update(sha256="a"*64),
                       lambda r:r["images"].pop(1),
                       lambda r:r["images"].append(deepcopy(r["images"][0])),
                       lambda r:r["images"][-1].update(source="external")]:
            value = deepcopy(self.record)
            change(value)
            with self.subTest(change=change), self.assertRaises(ContractError):
                expected_native(self.root, value)

    def test_measured_array_cannot_replace_independent_expected(self):
        for change in [lambda i:i["nativeSources"].pop(),
                       lambda i:i["nativeSources"][0]["identity"].update(fileId="other"),
                       lambda i:i["jdk"].update(home="/external/jdk")]:
            value = deepcopy(self.inventory)
            change(value)
            with self.subTest(change=change), self.assertRaises(ContractError):
                verify_approval(self.root, value, self.record)

    def test_unclassified_probe_images_are_audit_only(self):
        self.record["unapproved"] = [dict(path="/foreign/injected.dylib", reason="出典外")]
        verify_approval(self.root, self.inventory, self.record)
        self.assertEqual(3, len(self.inventory["nativeSources"]))


class DarwinProbeShutdownTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / "bundle"
        (self.root / "launch").mkdir(parents=True)
        for name in ("server-launch.cfg", "server-remap-classpath.txt"):
            (self.root / "launch" / name).write_bytes(b"fixture")
        self.profiles = dict(server=dict(classpath=[], jvmArgs=[], mainClass="FixtureMain"))
        self.process = Mock()
        self.process.poll.return_value = None
        self.process.returncode = -9
        self.reader = Mock()
        self.reader.is_alive.return_value = False
        self.enterContext(patch("dev_server.macos_resources.require_resources"))
        self.enterContext(patch.object(native.subprocess, "run"))
        self.popen = self.enterContext(patch.object(native.subprocess, "Popen", return_value=self.process))
        self.enterContext(patch("queue.Queue", return_value=Mock(get=Mock(return_value=True))))
        self.enterContext(patch("threading.Thread", return_value=self.reader))
        cache = "11111111-1111-1111-1111-111111111111"
        read = native.regular_bytes
        snapshot = canonical(dict(cacheUuid=cache, images=[]))
        self.enterContext(patch.object(native, "regular_bytes",
            side_effect=lambda path, **kwargs: snapshot if path.name == "snapshot.json" else read(path, **kwargs)))
        self.enterContext(patch.object(native, "_cache",
            return_value=(dict(os="Darwin", machine="arm64", osBuild="26B131"), cache, {})))
        self.enterContext(patch.object(native, "expected_native"))

    def test_term_timeout_kills_and_reaps_same_probe_before_cleanup(self):
        self.process.wait.side_effect = [subprocess.TimeoutExpired("probe", 30),
                                        subprocess.TimeoutExpired("probe", 10), -9]
        with self.assertRaisesRegex(ContractError, "正常終了"):
            native.observe_closure(self.root, self.profiles)
        self.popen.assert_called_once()
        self.process.terminate.assert_called_once_with()
        self.process.kill.assert_called_once_with()
        self.assertEqual([call(timeout=30), call(timeout=10), call()], self.process.wait.call_args_list)
        self.process.stdin.close.assert_called_once_with()
        self.process.stdout.close.assert_called_once_with()
        self.reader.join.assert_called_once_with(timeout=2)

    def test_reap_failure_still_closes_pipes_and_joins_reader(self):
        self.process.wait.side_effect = [subprocess.TimeoutExpired("probe", 30),
                                        subprocess.TimeoutExpired("probe", 10), OSError("wait失敗")]
        with self.assertRaisesRegex(OSError, "wait失敗"):
            native.observe_closure(self.root, self.profiles)
        self.process.kill.assert_called_once_with()
        self.assertEqual([call(timeout=30), call(timeout=10), call()], self.process.wait.call_args_list)
        self.process.stdin.close.assert_called_once_with()
        self.process.stdout.close.assert_called_once_with()
        self.reader.join.assert_called_once_with(timeout=2)

    def test_term_wait_failure_still_closes_pipes_and_joins_reader(self):
        self.process.wait.side_effect = [subprocess.TimeoutExpired("probe", 30), OSError("term wait失敗")]
        with self.assertRaisesRegex(OSError, "term wait失敗"):
            native.observe_closure(self.root, self.profiles)
        self.process.terminate.assert_called_once_with()
        self.process.kill.assert_not_called()
        self.process.stdin.close.assert_called_once_with()
        self.process.stdout.close.assert_called_once_with()
        self.reader.join.assert_called_once_with(timeout=2)

    def test_normal_close_keeps_original_wait_and_cleanup(self):
        self.process.returncode = 0
        native.observe_closure(self.root, self.profiles)
        self.process.stdin.write.assert_called_once_with(b"close\n")
        self.process.stdin.flush.assert_called_once_with()
        self.process.wait.assert_called_once_with(timeout=30)
        self.process.terminate.assert_not_called()
        self.process.kill.assert_not_called()
        self.process.stdin.close.assert_called_once_with()
        self.process.stdout.close.assert_called_once_with()
        self.reader.join.assert_called_once_with(timeout=2)


@unittest.skipUnless(sys.platform == "darwin", "Darwin実FILE API専用")
class DarwinFileTests(unittest.TestCase):
    def test_regular_identity_symlink_hardlink_and_mode(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            path = root/"file"
            path.write_bytes(b"independent")
            image = native._image(path)
            self.assertEqual(str(path.stat().st_ino), image["fileId"])
            self.assertEqual(digest(b"independent"), image["sha256"])
            link = root/"link"
            link.symlink_to(path)
            with self.assertRaises((ContractError, OSError)): native._image(link)
            link.unlink()
            os.link(path, link)
            with self.assertRaises(ContractError): native._image(path)
            link.unlink()
            path.chmod(0o666)
            with self.assertRaises(ContractError): native._image(path)

    def test_fifo_is_rejected_without_waiting_for_writer(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary).resolve()/"fifo"
            os.mkfifo(path)
            with self.assertRaises(ContractError):
                native._image(path)

    def test_parent_replacement_after_read_does_not_authorize_held_file(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            parent = root/"original"
            parent.mkdir()
            path = parent/"native"
            path.write_bytes(b"same bytes")
            read = os.read
            replaced = False
            def replace(fd, size):
                nonlocal replaced
                raw = read(fd, size)
                if raw and not replaced:
                    replaced = True
                    parent.rename(root/"moved")
                    parent.mkdir()
                    path.write_bytes(b"same bytes")
                return raw
            with patch.object(native.os, "read", side_effect=replace), self.assertRaises(ContractError):
                native._image(path)
