"""秘密slotのACL/保持とpassfileの作用前拒否。秘密は失敗出力へ含めない。"""

from contextlib import contextmanager, ExitStack
import os
from pathlib import Path, PurePosixPath
import stat
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from .build_inputs import canonical, digest
from .contracts import ContractError
from .postgresql_secrets import _mac_private, _passfile_fields, approved_inputs, approved_launch_inputs, credentials, private_file
from .test_postgresql_context import settings_fixture


class PostgresqlSecretTests(unittest.TestCase):
    def test_single_passfile_escaping_and_no_wildcard_fallback(self):
        self.assertEqual(["::1", "25432", "fixture_db", "fixture_role", " a:b\\c "],
                         _passfile_fields(b"\\:\\:1:25432:fixture_db:fixture_role: a\\:b\\\\c \n"))
        for raw in (b"", b"a:b:c:d:e", b"a:b:c:d:e\r\n", b"a:b:c:d:e\na:b:c:d:e\n",
                    b"a:b:c:d:e\\\n", b"a:b:c:d:e\\x\n", b"a:b:c:d:\xff\n"):
            with self.subTest(raw=raw), self.assertRaises((ContractError, ValueError)):
                _passfile_fields(raw)

    def test_password_is_preserved_and_no_credential_leaks_on_mismatch(self):
        _, settings = settings_fixture()
        password = b" secret:with\\spaces "
        passfile = b"127.0.0.1:25432:fixture_db:fixture_role: secret\\:with\\\\spaces \n"
        path = settings["secretRoot"] + "/passfile"
        held = []
        @contextmanager
        def read(root, slot, **kwargs):
            held.append(str(slot))
            try: yield password if str(slot).endswith("password") else passfile
            finally: held.remove(str(slot))
        with patch("dev_server.postgresql_secrets.private_file", read):
            with credentials(settings, path, data_roots=["C:/managed-fixture"]):
                self.assertEqual(2, len(held))
            self.assertFalse(held)
            for raw in (b"wrong", b"line\nbreak", b"carriage\rreturn", b"nul\0byte"):
                password = raw
                with self.assertRaises(ContractError) as failure:
                    with credentials(settings, path, data_roots=["C:/managed-fixture"]):
                        self.fail("不正認証を受け付けました")
                self.assertNotIn(raw.decode(), str(failure.exception))
                self.assertFalse(held)
            password = b" secret:with\\spaces "
            for prefix in (b"*", b"127.0.0.2", b"postgresql://127.0.0.1"):
                passfile = prefix + b":25432:fixture_db:fixture_role: secret\\:with\\\\spaces \n"
                with self.assertRaises(ContractError):
                    with credentials(settings, path, data_roots=["C:/managed-fixture"]): pass

    def test_requests_are_rejected_before_read_or_effect(self):
        descriptor, settings = settings_fixture()
        binding, connection = settings["binding"], settings["connection"]
        kwargs = dict(settings_root="C:/pg-settings", settings_path="C:/pg-settings/settings.json",
                      binding=binding, connection=connection, passfile="C:/pg-fixture/passfile",
                      requested=connection, requested_passfile="C:/pg-fixture/passfile", environment={},
                      data_roots=[descriptor["managementRoot"]])
        for change in (dict(environment={"PGPASSWORD": "never log this"}),
                       dict(requested="postgresql://localhost/db"),
                       dict(requested=dict(connection, role="other")),
                       dict(requested_passfile="C:/pg-fixture/other")):
            with patch("dev_server.postgresql_secrets.private_file") as read:
                with self.assertRaises(ContractError):
                    with approved_inputs(canonical(descriptor), **dict(kwargs, **change)):
                        self.fail("作用前拒否を迂回しました")
                read.assert_not_called()

    def test_settings_secret_and_passfile_held_together_and_failure_releases(self):
        descriptor, settings = settings_fixture()
        raw = canonical(settings)
        descriptor["postgresSettingsSha256"] = digest(raw)
        held = []
        @contextmanager
        def read(root, slot, **kwargs):
            held.append(str(slot))
            try:
                yield (raw if str(slot).endswith("settings.json") else b"p" if str(slot).endswith("password")
                       else b"127.0.0.1:25432:fixture_db:fixture_role:p\n")
            finally: held.remove(str(slot))
        with patch("dev_server.postgresql_secrets.private_file", read):
            with self.assertRaisesRegex(RuntimeError, "認証失敗fixture"):
                with approved_inputs(canonical(descriptor), settings_root="C:/pg-settings",
                    settings_path="C:/pg-settings/settings.json", binding=settings["binding"],
                    connection=settings["connection"], passfile="C:/pg-fixture/passfile",
                    requested=settings["connection"], requested_passfile="C:/pg-fixture/passfile",
                    environment={}, data_roots=[descriptor["managementRoot"]]) as accepted:
                    self.assertEqual(settings, accepted)
                    self.assertEqual(3, len(held))
                    raise RuntimeError("認証失敗fixture")
        self.assertFalse(held)

    def test_mac_owner_mode_and_extended_acl_decisions_with_fakes(self):
        info = SimpleNamespace(st_uid=10, st_mode=stat.S_IFREG | 0o600)
        with patch("os.getuid", return_value=10, create=True), patch("subprocess.run") as run:
            run.return_value = SimpleNamespace(returncode=0, stdout=b"-rw------- 1 owner group 1 date file\n")
            _mac_private(Path("/fixture/file"), info, False)
            for output in (b"-rw-------+ 1 owner group 1 date file\n", b"file\n 0: everyone allow read\n", b""):
                run.return_value.stdout = output
                with self.assertRaises(ContractError): _mac_private(Path("/fixture/file"), info, False)
            run.return_value.stdout = b"file\n"
            for uid, mode in ((11, 0o600), (10, 0o644), (10, 0o400)):
                with self.assertRaises(ContractError):
                    _mac_private(Path("/fixture/file"), SimpleNamespace(st_uid=uid, st_mode=mode), False)

    def test_launch_and_settings_cannot_use_separate_descriptor_or_slot(self):
        descriptor, settings = settings_fixture()
        manifest_raw = b"fixed runtime fixture"
        descriptor["runtimeManifestHash"] = digest(manifest_raw)
        context = {key: descriptor[key] for key in ("instanceId", "generationId", "startNonce")}
        context.update(run=str(Path(descriptor["worldRoot"]).parent),
                       controlDescriptorSha256=digest(canonical(descriptor)), postgresSettings="C:/pg/settings.json",
                       privateTmp="C:/pg-private-tmp")
        @contextmanager
        def accept(*args, **kwargs): yield settings
        with patch("dev_server.runtime_bundle.verify_bundle", return_value=dict(schemaVersion=3, artifactId=descriptor["artifactId"])), \
             patch("dev_server.runtime_bundle._validate_verified_managed_launch") as exact, \
             patch("dev_server.runtime_bundle.regular_bytes", return_value=manifest_raw), \
             patch("dev_server.postgresql_secrets.approved_inputs", accept):
            with approved_launch_inputs(Path("C:/bundle"), context, {}, canonical(descriptor),
                                        settings_path=context["postgresSettings"], data_roots=[]) as result:
                self.assertEqual(settings, result)
            exact.assert_called_once()
            for field in ("generationId", "startNonce", "controlDescriptorSha256", "run", "postgresSettings"):
                changed = dict(context, **{field: context[field] + "x"})
                with self.subTest(field=field), self.assertRaises(ContractError):
                    with approved_launch_inputs(Path("C:/bundle"), changed, {}, canonical(descriptor),
                                                settings_path=context["postgresSettings"], data_roots=[]):
                        self.fail("別起動入力を受け付けました")

    def test_mac_path_and_ancestor_swap_rejected_before_yield_and_on_exit(self):
        for target in (None, "file", "root", "sub", "ancestor", "held-parent"):
            for timing in ("read", "scope"):
                with self.subTest(target=target, timing=timing), ExitStack() as stack:
                    paths = {2: "/fixture", 3: "/fixture/vault", 4: "/fixture/vault/sub", 5: "/fixture/vault/sub/password"}
                    opened, closed, path_stats = [], [], []
                    changed = False
                    def info(fd, swapped=False):
                        return SimpleNamespace(st_dev=1, st_ino=fd + (100 if swapped else 0),
                            st_mode=(stat.S_IFREG | 0o600) if fd == 5 else (stat.S_IFDIR | 0o700),
                            st_uid=10, st_gid=10, st_nlink=1, st_size=1, st_mtime_ns=1, st_ctime_ns=1)
                    def open_file(*args, **kwargs):
                        opened.append(len(opened) + 1)
                        return opened[-1]
                    def read(*args):
                        nonlocal changed
                        changed = timing == "read"
                        return b"p"
                    def path_stat(path, **kwargs):
                        path_stats.append(str(path))
                        fd = next(fd for fd, name in paths.items() if name == str(path))
                        selected = {"file": 5, "root": 3, "sub": 4, "ancestor": 2}.get(target)
                        return info(fd, changed and fd == selected)
                    stack.enter_context(patch("dev_server.postgresql_secrets.Path", PurePosixPath))
                    stack.enter_context(patch("dev_server.postgresql_secrets.supported_os"))
                    stack.enter_context(patch("os.name", "posix"))
                    stack.enter_context(patch("sys.platform", "darwin"))
                    for flag, value in (("O_DIRECTORY", 0x100), ("O_NOFOLLOW", 0x200), ("O_NONBLOCK", 0x400)):
                        stack.enter_context(patch.object(os, flag, value, create=True))
                    stack.enter_context(patch("os.open", side_effect=open_file))
                    stack.enter_context(patch("os.fstat", side_effect=lambda fd: info(fd, changed and target == "held-parent" and fd == 3)))
                    stack.enter_context(patch("os.stat", side_effect=path_stat))
                    stack.enter_context(patch("os.read", side_effect=read))
                    stack.enter_context(patch("os.close", side_effect=closed.append))
                    acl = stack.enter_context(patch("dev_server.postgresql_secrets._mac_private"))
                    yielded = False
                    def consume():
                        nonlocal yielded, changed
                        with private_file("/fixture/vault", paths[5], data_roots=["/data"]) as raw:
                            yielded = True
                            self.assertEqual(b"p", raw)
                            self.assertEqual(set(paths.values()), set(path_stats))
                            self.assertIn(PurePosixPath("/fixture/vault"), [call.args[0] for call in acl.call_args_list])
                            changed = timing == "scope"
                    if target is None:
                        consume()
                    else:
                        with self.assertRaises(ContractError): consume()
                    self.assertEqual(target is None or timing == "scope", yielded)
                    self.assertEqual(opened[::-1], closed)


@unittest.skipUnless(os.name == "nt", "Windows ACL/handleのnative試験")
class WindowsPostgresqlSecretTests(unittest.TestCase):
    def test_unicode_sibling_is_not_the_declared_root_and_same_root_still_reads(self):
        from .windows_security import make_private
        with tempfile.TemporaryDirectory(prefix="pg-root-boundary-") as temp:
            base = Path(temp)
            roots = [base / "caf\u00e9", base / "cafe\u0301"]
            for root in roots:
                root.mkdir()
                make_private(root, directory=True)
                for name in ("settings.json", "password", "passfile"):
                    file = root / name
                    file.write_bytes(b"fixture")
                    make_private(file)
            self.assertNotEqual((roots[0].stat().st_dev, roots[0].stat().st_ino),
                                (roots[1].stat().st_dev, roots[1].stat().st_ino))
            for root, sibling in (roots, roots[::-1]):
                for name in ("settings.json", "password", "passfile"):
                    with self.subTest(root=root.name, name=name):
                        with private_file(root, root / name, data_roots=[base / "data"]) as raw:
                            self.assertEqual(b"fixture", raw)
                        with patch("dev_server.mod_control_transport._WindowsNative") as native:
                            with self.assertRaisesRegex(ContractError, "固定root外"):
                                with private_file(root, sibling / name, data_roots=[base / "data"]):
                                    self.fail("別実体の兄弟directoryを受け付けました")
                            native.assert_not_called()

    def test_inherit_only_ace_cannot_prove_private_access(self):
        import ctypes
        from . import windows_security as security
        with tempfile.TemporaryDirectory(prefix="pg-acl-") as temp:
            file = Path(temp) / "password"
            file.write_bytes(b"fixture")
            security.make_private(file)
            get_ace = security.advapi.GetAce
            def inherit_only(acl, index, pointer):
                result = get_ace(acl, index, pointer)
                ace = ctypes.cast(pointer, ctypes.POINTER(ctypes.c_void_p))[0]
                ctypes.c_ubyte.from_address(ace + 1).value |= 0x08
                return result
            with patch.object(security.advapi, "GetAce", side_effect=inherit_only):
                with self.assertRaises(PermissionError): security.require_private(path=file)

    def test_private_parent_and_file_pin_reject_replacement_and_hardlink(self):
        from .windows_security import make_private
        with tempfile.TemporaryDirectory(prefix="pg-secret-") as temp:
            base = Path(temp)
            root, data = base / "private", base / "data"
            root.mkdir()
            make_private(root, directory=True)
            file = root / "password"
            file.write_bytes(b"fixture password")
            make_private(file)
            with private_file(root, file, data_roots=[data]) as raw:
                self.assertEqual(b"fixture password", raw)
                with self.assertRaises(OSError): file.write_bytes(b"changed")
                with self.assertRaises(OSError): file.rename(root / "moved")
                with self.assertRaises(OSError): root.rename(base / "moved-root")
            os.link(file, root / "alias")
            with self.assertRaises((ContractError, OSError)):
                with private_file(root, file, data_roots=[data]): self.fail("hardlinkを受け付けました")

    def test_unprotected_parent_file_and_inside_data_rejected(self):
        from .windows_security import make_private
        with tempfile.TemporaryDirectory(prefix="pg-secret-") as temp:
            base = Path(temp)
            root = base / "private"
            root.mkdir()
            file = root / "password"
            file.write_bytes(b"fixture")
            make_private(file)
            with self.assertRaises((ContractError, OSError)):
                with private_file(root, file, data_roots=[base / "data"]): self.fail("親ACLを受け付けました")
            make_private(root, directory=True)
            with self.assertRaises(ContractError):
                with private_file(root, file, data_roots=[base]): self.fail("root内秘密を受け付けました")
            unprotected = root / "unprotected"
            unprotected.write_bytes(b"fixture")
            # make_privateは継承を使わない。新規fileは親のowner-only ACLを継承しない。
            with self.assertRaises((ContractError, OSError)):
                with private_file(root, unprotected, data_roots=[base / "data"]): self.fail("file ACLを受け付けました")


if __name__ == "__main__":
    unittest.main()
