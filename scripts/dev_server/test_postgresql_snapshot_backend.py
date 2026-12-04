"""固定媒体backendのprofile・IPC・tool失敗/終了経路を専用fakeで確認する。"""

from contextlib import contextmanager
from copy import deepcopy
import io
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from .build_inputs import canonical, digest
from .contracts import ContractError
from .postgresql_snapshot_backend import PostgresqlSnapshotBackend
from . import test_postgresql_backend as backend_tests
from .test_postgresql_context import settings_fixture


@contextmanager
def held(*args, **kwargs):
    yield b""


class SnapshotBackendTests(unittest.TestCase):
    def setUp(self):
        backend_tests.BackendTests.setUp(self)
        b = self.backend
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        b.settings_root = self.root / "settings"
        b.settings_root.mkdir()
        b.session_source = self.root / "bundle/adapter/PostgresAllocationSession.java"
        b.java = self.root / "bundle/jdk/bin/java"
        b.classpath = [self.root / "bundle/host.jar"]
        b.host_files = {str(b.session_source.with_name("PostgresSnapshotSession.java")): "a" * 64}
        b.model_runtime = dict(gav="fixture:model:0.5.0", sha256="b" * 64)
        suffix = ".exe" if os.name == "nt" else ""
        b.tools = dict(directory=str(self.root / "tools"),
                       files={name + suffix: "c" * 64 for name in ("psql", "pg_dump", "pg_restore")})
        self.settings = settings_fixture("Windows" if os.name == "nt" else "Darwin")[1]
        self.snapshot = PostgresqlSnapshotBackend(b, self.settings, digest(canonical(self.settings)))
        self.deadline = time.monotonic() + 10
        self.runtime = dict(b.model_runtime, pgDumpVersion="18.7", pgRestoreVersion="18.7")

    def process(self, raw):
        process = SimpleNamespace(stdin=Mock(), stdout=io.BytesIO(raw), poll=Mock(return_value=None),
                                  wait=Mock(), kill=Mock(), terminate=Mock())
        def wait(**kwargs):
            process.poll.return_value = 0
            return 0
        process.wait.side_effect = wait
        return process

    def session(self, process):
        from . import postgresql_snapshot_backend as module
        self.media = self.root / "media"
        (self.media / ".snapshot-operation").mkdir(parents=True)
        plan = canonical(dict(worldFiles={}, shopFiles={}))
        (self.media / ".snapshot-operation/plan.json").write_bytes(plan)
        mocks = [patch.object(module, "credentials", held), patch.object(module, "private_file", held),
                 patch.object(module.subprocess, "Popen", return_value=process),
                 patch.object(self.snapshot, "_arguments", return_value=["fixed-java"])]
        for mock in mocks:
            mock.start()
            self.addCleanup(mock.stop)
        return self.snapshot.session(self.media, b"{}", "00000000-0000-4000-8000-000000000054",
            "a" * 64, self.runtime, deadline=self.deadline)

    def test_actual_roots_separate_all_profiles_passfiles_and_settings(self):
        manager = self.root / "management"
        generation = manager / "instances/fixture/generations/new"
        for role, field in (("maintenance", "secretRoot"), ("maintenance", "secretFile"),
                            ("maintenance", "passfile"), ("admin", "secretRoot"), ("admin", "secretFile"),
                            ("admin", "passfile"), (None, "settings_root")):
            with self.subTest(role=role, field=field):
                misplaced = generation / "config/SushiEricServerMod/player_data/vault" / field
                if role is None:
                    with patch.object(self.backend, "settings_root", misplaced), self.assertRaisesRegex(ContractError, "分離"):
                        self.snapshot.approve_roots([manager, generation])
                else:
                    profile = self.backend.profiles[role]
                    with patch.dict(profile, {field: str(misplaced)}), self.assertRaisesRegex(ContractError, "分離"):
                        self.snapshot.approve_roots([manager, generation])

    def test_approved_roots_remain_required_during_secret_hold(self):
        manager = self.root / "management"
        generation = manager / "instances/fixture/generations/new"
        self.snapshot.approve_roots([manager, generation])
        with patch.object(self.backend, "settings_root", generation / "config/settings"), self.assertRaisesRegex(ContractError, "分離"):
            self.snapshot._verify()
        self.assertIn(str(manager), self.snapshot.data_roots)
        self.assertIn(str(generation), self.snapshot.data_roots)

    def test_missing_bundle_helper_is_rejected(self):
        self.backend.host_files.clear()
        with self.assertRaisesRegex(ContractError, "helper"):
            PostgresqlSnapshotBackend(self.backend, self.settings, digest(canonical(self.settings)))

    def test_connection_secret_or_settings_hash_mismatch_is_rejected(self):
        for field in ("connection", "secretFile"):
            settings = deepcopy(self.settings)
            if field == "connection": settings[field]["database"] = "other_database"
            else: settings[field] += ".other"
            with self.subTest(field=field), self.assertRaises(ContractError):
                PostgresqlSnapshotBackend(self.backend, settings, digest(canonical(settings)))
        with self.assertRaises(ContractError):
            PostgresqlSnapshotBackend(self.backend, self.settings, "0" * 64)

    def test_parent_pg_override_rejects_before_process_or_secret(self):
        with patch.dict(os.environ, {"PGSERVICE": "injected"}), \
                patch("dev_server.postgresql_snapshot_backend.subprocess.Popen") as launch, \
                patch("dev_server.postgresql_snapshot_backend.credentials") as secret:
            with self.assertRaises(ContractError):
                with self.snapshot.session(self.root, b"{}", "00000000-0000-4000-8000-000000000054", "a" * 64, self.runtime, deadline=self.deadline): pass
            launch.assert_not_called()
            secret.assert_not_called()

    def test_invalid_operation_hash_runtime_or_expired_deadline_has_no_side_effect(self):
        cases = [("../outside", "a" * 64, self.runtime, self.deadline),
                 ("00000000-0000-4000-8000-000000000054", "bad", self.runtime, self.deadline),
                 ("00000000-0000-4000-8000-000000000054", "a" * 64, dict(self.runtime, sha256="0" * 64), self.deadline),
                 ("00000000-0000-4000-8000-000000000054", "a" * 64, self.runtime, time.monotonic()-1)]
        for operation, sha, runtime, deadline in cases:
            with self.subTest(operation=operation, sha=sha), \
                    patch("dev_server.postgresql_snapshot_backend.storage.write") as write, \
                    patch("dev_server.postgresql_snapshot_backend.subprocess.Popen") as launch:
                with self.assertRaises(ContractError):
                    with self.snapshot.session(self.root, b"{}", operation, sha, runtime, deadline=deadline): pass
                write.assert_not_called()
                launch.assert_not_called()

    def test_mutated_profile_is_not_silently_reapproved(self):
        self.backend.profiles["maintenance"]["passfile"] += ".other"
        with self.assertRaises(ContractError): self.snapshot.runtime(self.deadline)

    def test_runtime_requires_successful_pg18_tools(self):
        outputs = [SimpleNamespace(returncode=0, stdout=b"pg_dump (PostgreSQL) 18.7\n"),
                   SimpleNamespace(returncode=0, stdout=b"pg_restore (PostgreSQL) 18.7\n")]
        with patch("dev_server.postgresql_snapshot_backend.subprocess.run", side_effect=outputs):
            self.assertEqual(self.runtime, self.snapshot.runtime(self.deadline))
        with patch("dev_server.postgresql_snapshot_backend.subprocess.run",
                   return_value=SimpleNamespace(returncode=0, stdout=b"pg_dump (PostgreSQL) 17.9\n")):
            with self.assertRaises(ContractError): self.snapshot.runtime(self.deadline)

    def test_complete_same_session_then_normal_close(self):
        plan = canonical(dict(worldFiles={}, shopFiles={}))
        process = self.process(plan + b"\n" + b"{}\n{}\n")
        with self.session(process) as (_, plan_hash):
            self.assertEqual(digest(plan), plan_hash)
            self.assertEqual((b"{}", b"{}"), self.snapshot.complete("f" * 64, deadline=self.deadline))
        process.stdin.write.assert_any_call(b"complete " + b"f" * 64 + b"\n")
        process.stdin.write.assert_any_call(b"close\n")
        process.stdin.close.assert_called()
        self.assertTrue(process.stdout.closed)
        self.assertFalse(any(reader.is_alive() for reader in self.snapshot.readers))

    def test_posix_session_sets_private_child_mask(self):
        from . import postgresql_snapshot_backend as module
        plan = canonical(dict(worldFiles={}, shopFiles={}))
        process = self.process(plan + b"\n{}\n{}\n")
        session = self.session(process)
        posix = SimpleNamespace(**dict(vars(os), name="posix"))
        with patch.object(module, "os", posix), patch.object(self.snapshot, "_verify"), session:
            self.assertEqual(0o077, subprocess.Popen.call_args.kwargs["umask"])
            self.snapshot.complete("f" * 64, deadline=self.deadline)

    @unittest.skipIf(os.name == "nt", "POSIX子processの実生成権限を検証します")
    def test_helper_metadata_is_private_under_parent_umask_022(self):
        launch = subprocess.Popen
        plan = canonical(dict(worldFiles={}, shopFiles={}))
        session = self.session(self.process(b""))
        (self.media / ".snapshot-operation/plan.json").unlink()
        (self.media / ".snapshot-operation").rmdir()
        before = os.umask(0o022)
        self.addCleanup(os.umask, before)
        code = (
            "from pathlib import Path; import sys; "
            "root=Path(sys.argv[1]); plan=sys.argv[2].encode(); "
            "operation=root/'.snapshot-operation'; operation.mkdir(); "
            "(operation/'plan.json').write_bytes(plan); "
            "print(plan.decode(),flush=True); "
            "assert sys.stdin.buffer.readline().startswith(b'complete '); "
            "(root/'manifest.json').write_bytes(b'{}'); "
            "sys.stdout.buffer.write(b'{}\\n{}\\n'); sys.stdout.buffer.flush(); "
            "assert sys.stdin.buffer.readline()==b'close\\n'"
        )
        def helper(argv, **kwargs):
            return launch([sys.executable, "-B", "-c", code, str(self.media), plan.decode()], **kwargs)
        with patch("dev_server.postgresql_snapshot_backend.subprocess.Popen", side_effect=helper), session:
            self.assertEqual(0o700, (self.media / ".snapshot-operation").stat().st_mode & 0o777)
            self.assertEqual(0o600, (self.media / ".snapshot-operation/plan.json").stat().st_mode & 0o777)
            self.snapshot.complete("f" * 64, deadline=self.deadline)
            self.assertEqual(0o600, (self.media / "manifest.json").stat().st_mode & 0o777)
        self.assertEqual(0o022, os.umask(0o022))

    def test_lost_complete_response_is_not_retried(self):
        plan = canonical(dict(worldFiles={}, shopFiles={}))
        process = self.process(plan + b"\n")
        with self.assertRaises(ContractError):
            with self.session(process):
                self.snapshot.complete("a" * 64, deadline=self.deadline)
        count = process.stdin.write.call_count
        with self.assertRaises(ContractError):
            self.snapshot.complete("a" * 64, deadline=self.deadline)
        self.assertEqual(count, process.stdin.write.call_count)
        self.assertTrue(process.stdout.closed)

    def test_helper_close_timeout_kills_reaps_and_closes_pipes(self):
        plan = canonical(dict(worldFiles={}, shopFiles={}))
        process = self.process(plan + b"\n{}\n{}\n")
        process.wait.side_effect = [subprocess.TimeoutExpired("fixture", 1), subprocess.TimeoutExpired("fixture", 5), 0]
        with self.assertRaises(subprocess.TimeoutExpired):
            with self.session(process):
                self.snapshot.complete("a" * 64, deadline=self.deadline)
        process.kill.assert_called_once()
        self.assertEqual(process.wait.call_count, 3)
        process.stdin.close.assert_called()
        self.assertTrue(process.stdout.closed)
        self.assertFalse(any(reader.is_alive() for reader in self.snapshot.readers))

    def test_tool_death_is_failure_and_stderr_is_not_exposed(self):
        self.snapshot.process = self.process(b"")
        tool = self.process(b"")
        tool.poll.return_value = 3
        tool.wait.side_effect = None
        tool.wait.return_value = 3
        with patch("dev_server.postgresql_snapshot_backend.subprocess.Popen", return_value=tool) as launch:
            with self.assertRaisesRegex(ContractError, "tool"):
                self.snapshot._tool(["fixed-pg_dump"], deadline=self.deadline)
        self.assertEqual(launch.call_args.kwargs["stderr"], subprocess.DEVNULL)
        self.assertNotIn("shell", launch.call_args.kwargs)

    def test_session_death_stops_only_own_tool(self):
        self.snapshot.process = self.process(b"")
        self.snapshot.process.poll.side_effect = [None, 3]
        tool = self.process(b"")
        with patch("dev_server.postgresql_snapshot_backend.subprocess.Popen", return_value=tool):
            with self.assertRaisesRegex(ContractError, "本人"):
                self.snapshot._tool(["fixed-pg_dump"], deadline=self.deadline)
        tool.terminate.assert_called_once()

    def test_full_custom_dump_and_offline_decode_have_no_selection_options(self):
        self.media = self.root / "archive"
        self.media.mkdir()
        seen = []
        def tool(argv, **kwargs):
            seen.append(list(map(str, argv)))
            if len(seen) == 1:
                kwargs["output"].write(b"PGDMP-fixture")
                return dict(type="file", sha256=digest(b"PGDMP-fixture"), bytes=len(b"PGDMP-fixture"))
        with patch.object(self.snapshot, "_tool", side_effect=tool):
            self.snapshot.archive(self.media, deadline=self.deadline)
        self.assertIn("--format=custom", seen[0])
        self.assertIn("--dbname=" + self.settings["connection"]["database"], seen[0])
        self.assertEqual(["--no-password", "--file=-"], seen[1][1:3])
        for denied in ("--create", "--clean", "--data-only", "--schema-only", "--disable-triggers", "--table", "--use-list"):
            self.assertFalse(any(value == denied or value.startswith(denied + "=") for args in seen for value in args))
        with self.assertRaisesRegex(ContractError, "上書き"):
            self.snapshot.archive(self.media, deadline=self.deadline)

    def test_dump_hash_is_derived_from_tool_stdout(self):
        self.snapshot.process = self.process(b"")
        tool = self.process(b"PGDMP-exact-stdout")
        tool.poll.return_value = 0
        output = io.BytesIO()
        with patch("dev_server.postgresql_snapshot_backend.subprocess.Popen", return_value=tool):
            proof = self.snapshot._tool(["fixed-pg_dump"], deadline=self.deadline, output=output)
        self.assertEqual(output.getvalue(), b"PGDMP-exact-stdout")
        self.assertEqual(proof, dict(type="file", sha256=digest(b"PGDMP-exact-stdout"), bytes=len(b"PGDMP-exact-stdout")))
        self.assertTrue(tool.stdout.closed)

    def test_dump_substitution_after_tool_exit_is_rejected_and_retained(self):
        media = self.root / "substituted"
        media.mkdir()
        def tool(argv, **kwargs):
            kwargs["output"].write(b"PGDMP-original")
            return dict(type="file", sha256=digest(b"PGDMP-original"), bytes=len(b"PGDMP-original"))
        def substitute(path):
            path.write_bytes(b"PGDMP-other-db")
        with patch.object(self.snapshot, "_tool", side_effect=tool) as launched, \
                patch("dev_server.postgresql_snapshot_backend.storage.flush", side_effect=substitute):
            with self.assertRaisesRegex(ContractError, "全出力"):
                self.snapshot.archive(media, deadline=self.deadline)
        self.assertEqual(launched.call_count, 1)
        self.assertEqual((media / "database.dump").read_bytes(), b"PGDMP-other-db")

    def test_archive_decode_failure_retains_dump_and_has_no_complete(self):
        media = self.root / "partial"
        media.mkdir()
        def tool(argv, **kwargs):
            if str(argv[0]) == str(self.snapshot.dump):
                kwargs["output"].write(b"PGDMP-broken")
                return dict(type="file", sha256=digest(b"PGDMP-broken"), bytes=len(b"PGDMP-broken"))
            raise ContractError("decode failure")
        with patch.object(self.snapshot, "_tool", side_effect=tool):
            with self.assertRaises(ContractError): self.snapshot.archive(media, deadline=self.deadline)
        self.assertEqual((media / "database.dump").read_bytes(), b"PGDMP-broken")
        self.assertFalse((media / "manifest.json").exists())


if __name__ == "__main__":
    unittest.main()
