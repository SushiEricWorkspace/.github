"""固定tool/profileと接続閉鎖の作用順序を検証する。PGの負例は専用実受入と区別する。"""

from contextlib import contextmanager
from copy import deepcopy
import os
from pathlib import Path
import subprocess
import time
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from .contracts import ContractError
from .build_inputs import digest
from .postgresql_backend import PostgresqlBackend, child_environment
from .test_postgresql_context import settings_fixture


class BackendTests(unittest.TestCase):
    def setUp(self):
        self.backend = PostgresqlBackend.__new__(PostgresqlBackend)
        self.prefix = "C:" if os.name == "nt" else ""
        profile = settings_fixture("Windows" if os.name == "nt" else "Darwin")[1]
        self.profile = {key: profile[key] for key in ("connection", "secretRoot", "secretFile")}
        self.profile["passfile"] = self.prefix + "/pg-fixture/passfile"
        admin = deepcopy(self.profile)
        admin["connection"].update(database="postgres", role="allocator")
        self.backend.profiles = dict(admin=admin, maintenance=self.profile)
        self.backend.psql = Path(self.prefix + "/approved/psql.exe")
        self.backend.settings_root = Path(self.prefix + "/approved-settings")
        self.backend.data_roots = [self.prefix + "/data"]
        self.backend.artifact_id = "a" * 64
        self.backend.owner_role, self.backend.runtime_role = "owner", "game"
        self.backend.restore_settings = None
        self.backend._verify_files = Mock()
        self.request = dict(artifactId="a" * 64, databaseName=self.profile["connection"]["database"],
            maintenanceRole=self.profile["connection"]["role"], ownerRole="owner", runtimeRole="game", purpose="NEW_GAME")

    def test_child_environment_does_not_inherit_pg_or_java_or_credentials(self):
        with patch.dict(os.environ, {"PGHOST": "injected", "GITHUB_TOKEN": "fixture-secret", "JAVA_TOOL_OPTIONS": "injected"}):
            env = child_environment(Path(self.prefix + "/approved"))
        self.assertFalse({"PGHOST", "GITHUB_TOKEN", "JAVA_TOOL_OPTIONS"} & env.keys())
        self.assertEqual(str(Path(self.prefix + "/approved")), env["PATH"].split(os.pathsep)[0])

    def test_sql_argv_is_literal_noninteractive_and_pg_environment_is_fixed(self):
        @contextmanager
        def held(*args, **kwargs): yield
        with patch("dev_server.postgresql_backend.credentials", held), \
             patch("dev_server.postgresql_backend.subprocess.run", return_value=SimpleNamespace(returncode=0, stdout=b"42\n")) as run:
            self.assertEqual("42", self.backend._sql("maintenance", "SELECT 42;", deadline=time.monotonic() + 5))
        args, kwargs = run.call_args
        self.assertIn("--no-password", args[0])
        self.assertIn("--no-psqlrc", args[0])
        self.assertIn("--dbname=" + self.profile["connection"]["database"], args[0])
        self.assertNotIn("shell", kwargs)
        self.assertGreater(kwargs["timeout"], 0)
        self.assertEqual(self.profile["passfile"], kwargs["env"]["PGPASSFILE"])
        self.assertEqual("disable", kwargs["env"]["PGSSLCERTMODE"])
        self.assertFalse({"PGHOST", "PGOPTIONS", "PGSERVICE", "PGPASSWORD"} & kwargs["env"].keys())

    def test_parent_override_rejected_before_secret_read_or_process(self):
        with patch.dict(os.environ, {"PGSERVICE": "injected"}), \
             patch("dev_server.postgresql_backend.credentials") as read, \
             patch("dev_server.postgresql_backend.subprocess.run") as run:
            with self.assertRaises(ContractError): self.backend._sql("maintenance", "SELECT 1;", deadline=time.monotonic() + 5)
            read.assert_not_called()
            run.assert_not_called()

    def test_connection_closed_before_any_acl_release_and_game_connect_never_granted(self):
        self.backend._sql = Mock()
        self.backend.create_closed(self.request, deadline=123)
        statements = [call.args[1] for call in self.backend._sql.call_args_list]
        self.assertIn("TEMPLATE template0 TABLESPACE pg_default ALLOW_CONNECTIONS false", statements[0])
        self.assertLess(statements[1].index("REVOKE ALL"), statements[1].index("ALLOW_CONNECTIONS true"))
        self.assertIn('TO "' + self.request["maintenanceRole"] + '"', statements[1])
        self.assertNotIn('TO "game"', "\n".join(statements))

    def test_mixed_db_or_role_or_unapproved_restore_is_rejected_before_sql(self):
        for name in ("databaseName", "maintenanceRole", "artifactId", "ownerRole", "runtimeRole"):
            with self.subTest(name=name), self.assertRaises(ContractError):
                self.backend.approve(dict(self.request, **{name: "other"}), metadata={}, capacity_hash="b" * 64,
                                     data_roots=[self.prefix + "/managed"], deadline=time.monotonic() + 5)
        with self.assertRaisesRegex(ContractError, "snapshot/session"):
            self.backend.approve(dict(self.request, purpose="RESTORE_EMPTY"), metadata={}, capacity_hash="b" * 64,
                                 data_roots=[self.prefix + "/managed"], deadline=time.monotonic() + 5)

    def test_required_manager_root_cannot_be_omitted_from_secret_separation(self):
        with self.assertRaisesRegex(ContractError, "分離"):
            self.backend.approve(self.request, metadata={}, capacity_hash="b" * 64,
                                 data_roots=[self.prefix + "/pg-fixture"], deadline=time.monotonic() + 5)

    def test_unrecorded_native_library_is_rejected_before_execution(self):
        with tempfile.TemporaryDirectory(prefix="pg-tool-closure-") as temp:
            root = Path(temp)
            psql = root / ("psql.exe" if os.name == "nt" else "psql")
            psql.write_bytes(b"fixture")
            psql.chmod(0o700)
            self.backend.tools = dict(directory=str(root), files={psql.name: digest(b"fixture")})
            self.backend.java = psql
            self.backend.classpath = [psql]
            self.backend.session_source = psql
            self.backend.host_files = {str(psql): digest(b"fixture")}
            PostgresqlBackend._verify_files(self.backend)
            (root / "unrecorded.dll").write_bytes(b"unrecorded")
            with self.assertRaisesRegex(ContractError, "未固定"):
                PostgresqlBackend._verify_files(self.backend)

    def test_authentication_failure_is_not_prompted_or_returned_as_secret_text(self):
        @contextmanager
        def held(*args, **kwargs): yield
        with patch("dev_server.postgresql_backend.credentials", held), \
             patch("dev_server.postgresql_backend.subprocess.run", return_value=SimpleNamespace(returncode=2, stdout=b"fixture-secret")):
            with self.assertRaises(ContractError) as failure:
                self.backend._sql("maintenance", "SELECT 1;", deadline=time.monotonic() + 5)
            self.assertNotIn("fixture-secret", str(failure.exception))


if __name__ == "__main__":
    unittest.main()
