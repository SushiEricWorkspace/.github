"""固定libpqとData公開Hostだけを呼ぶ割当backend。任意SQL/CLIの公開入口は作らない。"""

from contextlib import contextmanager, suppress
from copy import deepcopy
import json
import os
from pathlib import Path
import subprocess
import time
from queue import Queue, Empty
from threading import Thread

from .build_inputs import canonical, digest, regular_bytes
from .contracts import absolute_path
from .local_ipc import plain_path, require_private
from .postgresql_context import approve_settings, fields, identifier, require, require_outside, validate_connection, validate_libpq_request
from .postgresql_secrets import credentials, private_file
from . import storage


MAIN = "io.github.sushiericworkspace.sushiericdatamodel.database.host.PostgresNewGameCli"


def child_environment(binary):
    """OS起動に必要な項目だけを継承し、PATHも固定toolとOS directoryへ限定する。"""
    allowed = {"SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "TEMP", "TMP", "TMPDIR", "USERPROFILE",
               "APPDATA", "LOCALAPPDATA", "HOMEDRIVE", "HOMEPATH", "LANG", "LC_ALL"}
    env = {key: value for key, value in os.environ.items() if key.upper() in allowed}
    system = Path(os.environ["SystemRoot"]) / "System32" if os.name == "nt" else Path("/usr/bin")
    env["PATH"] = str(binary) + os.pathsep + str(system)
    return env


def runtime_grants(role):
    """固定Data schemaの通常writer権限。CONNECTとowner所属は含めない。"""
    return f'''GRANT USAGE ON SCHEMA public TO "{role}";
              GRANT SELECT ON ALL TABLES IN SCHEMA public TO "{role}";
              GRANT UPDATE ON database_identity TO "{role}";
              GRANT SELECT,INSERT,UPDATE ON money_accounts,transactions,shop_stocks TO "{role}";
              GRANT INSERT ON players,transaction_players,money_entries,shop_products,shop_trades,stock_changes,trade_deliveries TO "{role}";
              GRANT INSERT,DELETE ON account_reservations,stock_reservations TO "{role}";
              GRANT INSERT,UPDATE,DELETE ON placed_blocks TO "{role}";
              GRANT USAGE,SELECT ON ALL SEQUENCES IN SCHEMA public TO "{role}";'''


class PostgresqlBackend:
    """constructorの設定は運用者の独立承認。要求から接続・tool・秘密slotを変更しない。"""

    def __init__(self, *, artifact_id, tools, profiles, java, classpath, host_files, settings_root,
                 data_roots, connection_reference, owner_role, runtime_role, model_runtime,
                 restore_settings=None, session_source=None):
        self.artifact_id, self.tools = artifact_id, deepcopy(tools)
        self.profiles, self.host_files = deepcopy(profiles), deepcopy(host_files)
        self.java, self.classpath = Path(java), [Path(p) for p in classpath]
        self.settings_root, self.data_roots = Path(settings_root), list(data_roots)
        self.connection_reference = connection_reference
        self.owner_role, self.runtime_role = owner_role, runtime_role
        self.model_runtime = deepcopy(model_runtime)
        identifier(owner_role)
        identifier(runtime_role)
        self.restore_settings = deepcopy(restore_settings)
        self.session_source = Path(session_source) if session_source is not None else Path(__file__).with_name("PostgresAllocationSession.java")
        if session_source is None:
            self.host_files[str(self.session_source)] = digest(regular_bytes(self.session_source))
        identifier(connection_reference)
        fields(profiles, {"admin", "maintenance"})
        for profile in profiles.values():
            fields(profile, {"connection", "secretRoot", "secretFile", "passfile"})
            validate_connection(profile["connection"])
            for name in ("secretRoot", "secretFile", "passfile"):
                absolute_path(profile[name])
        require(profiles["admin"]["connection"]["database"] != profiles["maintenance"]["connection"]["database"],
                "管理接続と未使用targetを分離してください")
        for name in ("host", "port", "sslMode"):
            require(profiles["admin"]["connection"][name] == profiles["maintenance"]["connection"][name],
                    "承認済みcluster endpointが一致しません")
        require_outside(self.settings_root, self.data_roots)
        plain_path(self.settings_root)
        require_private(self.settings_root, directory=True)
        self._verify_files()

    @classmethod
    def from_bundle(cls, bundle, **settings):
        """通常の受付はS1の全bundle検証から固定Java/正式Hostだけを選択する。"""
        from .runtime_bundle import verify_bundle
        from .database_adapter import verify_host_adapter
        bundle = Path(bundle).absolute()
        runtime = verify_bundle(bundle)
        require(runtime["schemaVersion"] == 3, "PG固定bundleが必要です")
        adapter = verify_host_adapter(bundle)
        java = bundle / "jdk/bin" / ("java.exe" if os.name == "nt" else "java")
        source = bundle / "adapter/PostgresAllocationSession.java"
        classpath = [bundle / name for name in adapter["classpath"]]
        selected = {str(java), str(source), *map(str, classpath)}
        selected.add(str(bundle / "adapter/PostgresRuntimeCli.java"))
        selected.add(str(bundle / "adapter/PostgresSnapshotSession.java"))
        hashes = {str(bundle / entry["path"]): entry["sha256"] for entry in runtime["files"]
                  if str(bundle / entry["path"]) in selected}
        return cls(artifact_id=runtime["artifactId"], java=java, classpath=classpath, host_files=hashes,
                   model_runtime=dict(gav=runtime["dataModelCoordinate"], sha256=hashes[str(bundle / adapter["dataModelJar"])]),
                   session_source=source, data_roots=[bundle, *settings.pop("data_roots")], **settings)

    def _verify_files(self):
        fields(self.tools, {"directory", "files"})
        directory = Path(self.tools["directory"])
        plain_path(directory)
        native = {p.name for p in directory.iterdir() if p.is_file() and
                  (p.suffix.lower() in {".exe", ".dll", ".dylib"} or os.name != "nt" and os.access(p, os.X_OK))}
        require(native <= self.tools["files"].keys(), "未固定のnative tool/libraryが混入しています")
        for name, sha in self.tools["files"].items():
            require(Path(name).name == name, "tool名が不正です")
            require(digest(regular_bytes(directory / name)) == sha, "固定libpq toolのhashが一致しません")
        suffix = ".exe" if os.name == "nt" else ""
        require("psql" + suffix in self.tools["files"], "固定psqlが必要です")
        self.psql = directory / ("psql" + suffix)
        for name, sha in self.host_files.items():
            plain_path(Path(name))
            require(digest(regular_bytes(Path(name))) == sha, "固定Java/Host入力のhashが一致しません")
        require(str(self.java) in self.host_files and all(str(p) in self.host_files for p in self.classpath),
                "固定Java/Host classpathの全hashが必要です")
        require(str(self.session_source) in self.host_files, "固定allocation session sourceが必要です")

    def approve(self, request, *, metadata, capacity_hash, data_roots, deadline):
        self._verify_files()
        roots = [*self.data_roots, *data_roots]
        require_outside(self.settings_root, roots)
        for profile in self.profiles.values():
            require_outside(profile["secretRoot"], roots)
            if "sslRootCert" in profile["connection"]:
                cert = Path(profile["connection"]["sslRootCert"])
                plain_path(cert)
                require(cert.is_file() and cert.resolve(strict=True) == cert, "承認CAはcanonicalな通常fileが必要です")
        require(request["artifactId"] == self.artifact_id, "割当artifactが独立承認と一致しません")
        connection = self.profiles["maintenance"]["connection"]
        require(connection["database"] == request["databaseName"] and connection["role"] == request["maintenanceRole"],
                "割当DB/maintenance roleが独立承認と一致しません")
        require(request["ownerRole"] == self.owner_role and request["runtimeRole"] == self.runtime_role,
                "割当owner/game roleが独立承認と一致しません")
        require(self.profiles["admin"]["connection"]["role"] not in
                {request[name] for name in ("ownerRole", "maintenanceRole", "runtimeRole")}, "管理roleを分離してください")
        for profile in self.profiles.values():
            validate_libpq_request(profile["connection"], profile["connection"], passfile=profile["passfile"],
                                   requested_passfile=profile["passfile"], environment=dict(os.environ))
        if request["purpose"] == "RESTORE_EMPTY":
            require(self.restore_settings is not None, "承認済みsnapshot/session設定なしのRESTORE_EMPTYは未対応です")
            settings = self.restore_settings
            target = settings["target"]
            for lookup in (target, settings["failed"]):
                raw = canonical(lookup)
                approve_settings(raw, digest(raw), binding=lookup["binding"], connection=lookup["connection"], data_roots=roots)
            require(settings["snapshotSha256"] == request["snapshotSha256"] and settings["ownerRole"] == request["ownerRole"]
                    and all(settings["runtime"][key] == value for key, value in self.model_runtime.items())
                    and target["binding"]["connectionReference"] == self.connection_reference
                    and target["allocationOperationId"] == request["operationId"]
                    and target["allocationRequestSha256"] == metadata["requestSha256"]
                    and target["capacityConfirmationSha256"] == capacity_hash
                    and target["secretRoot"] == self.profiles["maintenance"]["secretRoot"]
                    and target["secretFile"] == self.profiles["maintenance"]["secretFile"]
                    and target["connection"] == self.profiles["maintenance"]["connection"]
                    and all(target["binding"][key] == value for key, value in request["target"].items())
                    and target["binding"]["worldRoot"] == request["worldRoot"]
                    and target["binding"]["ownershipDirectory"] == request["ownershipDirectory"],
                    "RESTORE_EMPTYの独立承認とtarget/snapshotが一致しません")
        require(time.monotonic() < deadline, "割当期限を超過しました")

    def _environment(self, profile):
        connection = profile["connection"]
        env = child_environment(self.psql.parent)
        # libpqのhome既定cert/CRL/service設定を継承しない。空文字は既定値へ戻るため使わない。
        absent = self.settings_root / "libpq-no-default-files"
        require(not absent.exists(), "libpq既定fileの無効化slotが使用されています")
        env.update(PGPASSFILE=profile["passfile"], PGSSLMODE=connection["sslMode"], PGCLIENTENCODING="UTF8",
            PGCONNECT_TIMEOUT=connection["connectTimeoutSeconds"], PGGSSENCMODE="disable",
            PGREQUIREAUTH="password,md5,scram-sha-256", PGSSLCERTMODE="disable",
            PGSSLCERT=str(absent / "client.crt"), PGSSLKEY=str(absent / "client.key"),
            PGSSLROOTCERT=connection.get("sslRootCert", str(absent / "root.crt")),
            PGSSLCRL=str(absent / "root.crl"), PGSSLCRLDIR=str(absent / "crls"))
        return env

    def _sql(self, role, statement, *, deadline):
        self._verify_files()
        profile = self.profiles[role]
        connection = profile["connection"]
        validate_libpq_request(connection, connection, passfile=profile["passfile"],
                               requested_passfile=profile["passfile"], environment=dict(os.environ))
        arguments = [str(self.psql), "--no-psqlrc", "--no-password", "--quiet", "--tuples-only", "--no-align",
            "--set=ON_ERROR_STOP=1", "--host=" + connection["host"], "--port=" + connection["port"],
            "--username=" + connection["role"], "--dbname=" + connection["database"]]
        timeout = deadline - time.monotonic()
        require(timeout > 0, "PG操作期限を超過しました")
        prefix = "SET statement_timeout=" + str(max(1, int(timeout * 1000))) + ";\n"
        with credentials(profile, profile["passfile"], data_roots=self.data_roots):
            result = subprocess.run(arguments, input=(prefix + statement).encode(), stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, env=self._environment(profile), timeout=timeout,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
        require(result.returncode == 0, "固定PG操作が失敗しました。targetと元要求を保持してください")
        require(len(result.stdout) <= 1048576, "PG観測値が上限を超えています")
        return result.stdout.strip().decode("utf-8")

    def verify_placement(self, placements, *, deadline):
        observed = json.loads(self._sql("admin", "SELECT json_build_object('data',current_setting('data_directory'),"
            "'cluster',(SELECT system_identifier::text FROM pg_control_system()));", deadline=deadline))
        self.cluster_identity = observed["cluster"]
        data = Path(observed["data"]).resolve(strict=True)
        actual = dict(data=data, wal=(data / "pg_wal").resolve(strict=True), database=(data / "base").resolve(strict=True))
        require(all(Path(placements[role]["path"]) == path for role, path in actual.items()),
                "PG観測のdata/WAL/既定DB配置が容量確認と一致しません")

    def before_create(self, request, *, deadline):
        db, owner, maintenance, runtime = (request[name] for name in ("databaseName", "ownerRole", "maintenanceRole", "runtimeRole"))
        query = f"""SELECT json_build_object('absent',NOT EXISTS(SELECT 1 FROM pg_database WHERE datname='{db}'),
          'adminSafe',EXISTS(SELECT 1 FROM pg_roles WHERE rolname=session_user AND rolcreatedb AND NOT rolsuper
             AND NOT rolcreaterole AND NOT rolreplication AND NOT rolbypassrls)
             AND has_tablespace_privilege(session_user,'pg_default','CREATE') AND pg_has_role(session_user,'{owner}','SET'),
          'ownerSafe',EXISTS(SELECT 1 FROM pg_roles WHERE rolname='{owner}' AND NOT rolcanlogin AND NOT rolsuper
             AND NOT rolcreatedb AND NOT rolcreaterole AND NOT rolreplication AND NOT rolbypassrls),
          'maintenanceSafe',EXISTS(SELECT 1 FROM pg_roles WHERE rolname='{maintenance}' AND rolcanlogin AND NOT rolsuper
             AND NOT rolcreatedb AND NOT rolcreaterole AND NOT rolreplication AND NOT rolbypassrls)
             AND pg_has_role('{maintenance}','{owner}','SET'),
          'runtimeSafe',EXISTS(SELECT 1 FROM pg_roles WHERE rolname='{runtime}' AND rolcanlogin AND NOT rolsuper
             AND NOT rolcreatedb AND NOT rolcreaterole AND NOT rolreplication AND NOT rolbypassrls)
             AND NOT pg_has_role('{runtime}','{owner}','MEMBER') AND NOT pg_has_role('{runtime}','{maintenance}','MEMBER')
             AND NOT EXISTS(SELECT 1 FROM pg_roles WHERE pg_has_role('{runtime}',oid,'MEMBER')
                AND (rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls)),
          'runtimeIsolated',NOT EXISTS(SELECT 1 FROM pg_database WHERE datallowconn
             AND has_database_privilege('{runtime}',oid,'CONNECT')));"""
        observed = json.loads(self._sql("admin", query, deadline=deadline))
        require(all(observed.get(name) is True for name in ("absent", "adminSafe", "ownerSafe", "maintenanceSafe", "runtimeSafe", "runtimeIsolated")),
                "未使用target・限定role・他DBアクセス遮断の確認に失敗しました")
        return observed

    def create_closed(self, request, *, deadline):
        db, owner, maintenance = (request[name] for name in ("databaseName", "ownerRole", "maintenanceRole"))
        self._sql("admin", f'CREATE DATABASE "{db}" OWNER "{owner}" TEMPLATE template0 TABLESPACE pg_default ALLOW_CONNECTIONS false;', deadline=deadline)
        self._sql("admin", f'SET ROLE "{owner}"; REVOKE ALL ON DATABASE "{db}" FROM PUBLIC; GRANT CONNECT ON DATABASE "{db}" TO "{maintenance}"; '
                  f'ALTER DATABASE "{db}" ALLOW_CONNECTIONS true;', deadline=deadline)
        self._sql("maintenance", f'SET ROLE "{owner}"; REVOKE ALL ON SCHEMA public FROM PUBLIC; '
                  'ALTER DEFAULT PRIVILEGES REVOKE ALL ON FUNCTIONS FROM PUBLIC;', deadline=deadline)

    def observe(self, request, *, deadline, connected=False):
        db, runtime = request["databaseName"], request["runtimeRole"]
        value = self._sql("admin", f"""SELECT json_build_object('oid',oid,'name',datname,'owner',pg_get_userbyid(datdba),
            'tablespace',dattablespace,'runtimeConnect',has_database_privilege('{runtime}',oid,'CONNECT'),
            'cluster',(SELECT system_identifier::text FROM pg_control_system()))
            FROM pg_database WHERE datname='{db}' AND dattablespace=(SELECT oid FROM pg_tablespace WHERE spcname='pg_default');""", deadline=deadline)
        observed = json.loads(value)
        require(observed["name"] == db and observed["owner"] == request["ownerRole"] and type(observed["runtimeConnect"]) is bool
                and (connected is None or observed["runtimeConnect"] is connected)
                and observed["cluster"] == self.cluster_identity,
                "割当DBの所有者・接続遮断が一致しません")
        return observed

    def runtime_host(self, mode, settings, *, deadline, shop=None):
        """bundleへ固定した公開Dataの観測だけを実行する。設定は独立承認から渡す。"""
        import uuid
        self._verify_files()
        source = self.session_source.with_name("PostgresRuntimeCli.java")
        require(str(source) in self.host_files, "S4の公開Data観測sourceがbundleにありません")
        require(mode in ("lookup", "probe", "status"), "未知のData観測です")
        path = self.settings_root / ("runtime-" + uuid.uuid4().hex + ".json")
        storage.write(path, canonical(settings))
        extra = []
        if os.name == "nt":
            from .postgresql_native import NATIVE, SHA256
            native = source.parent.parent / NATIVE
            require(digest(regular_bytes(native)) == SHA256, "Data観測の固定JNA nativeが一致しません")
            private_tmp = self.settings_root / ("tmp-" + uuid.uuid4().hex)
            storage.mkdir(private_tmp)
            extra = ["-Djna.boot.library.path=" + str(native.parent), "-Djna.nosys=true",
                     "-Djna.noclasspath=true", "-Djava.io.tmpdir=" + str(private_tmp)]
        arguments = [str(self.java), *extra, "-cp", os.pathsep.join(map(str, self.classpath)), "--source", "21", str(source), mode, str(path)]
        if shop is not None:
            require(mode == "lookup", "shop指定はbinding観測専用です")
            arguments.append(str(shop))
        timeout = deadline - time.monotonic()
        require(timeout > 0, "Data観測期限を超過しました")
        with private_file(self.settings_root, path, data_roots=self.data_roots):
            result = subprocess.run(arguments, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=timeout,
                env=child_environment(self.java.parent), creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
        require(result.returncode == 0 and 0 < len(result.stdout) <= 65536, "Data観測又はworld所有lockの取得に失敗しました")
        return json.loads(result.stdout)

    def runtime_connect(self, request, enabled, *, expected_database, deadline):
        """元DBをtx内で再照合し、別OIDへのACL変更はrollbackする。"""
        require(type(enabled) is bool, "CONNECT状態が不正です")
        db, owner, role = (request[name] for name in ("databaseName", "ownerRole", "runtimeRole"))
        expected = expected_database
        require(all(type(expected[k]) is str and 0 < len(expected[k]) <= 10
                    and expected[k][0] != "0" and expected[k].isascii() and expected[k].isdecimal()
                    and int(expected[k]) <= 4294967295 for k in ("oid", "tablespace"))
                and expected["name"] == db and expected["owner"] == owner
                and type(expected["cluster"]) is str and expected["cluster"].isascii()
                and expected["cluster"].isdecimal(), "元DBの生成識別が不正です")
        before = self.observe(request, deadline=deadline, connected=None)
        require(all(before[k] == expected[k] for k in ("oid", "name", "owner", "tablespace", "cluster")),
                "CONNECT操作前に元DBが変更されました")
        statement = f'GRANT CONNECT ON DATABASE "{db}" TO "{role}";' if enabled else f'REVOKE CONNECT ON DATABASE "{db}" FROM "{role}";'
        check = f"""DO $pg_target$ BEGIN
          IF NOT EXISTS(SELECT 1 FROM pg_database WHERE oid={expected['oid']} AND datname='{db}'
            AND datdba=(SELECT oid FROM pg_roles WHERE rolname='{owner}') AND dattablespace={expected['tablespace']})
            OR (SELECT system_identifier::text FROM pg_control_system()) <> '{expected['cluster']}'
          THEN RAISE EXCEPTION 'PG target changed'; END IF;
        END; $pg_target$;"""
        self._sql("admin", "BEGIN; " + check + f' SET LOCAL ROLE "{owner}"; ' + statement +
                  " RESET ROLE; " + check + " COMMIT;", deadline=deadline)
        result = self.observe(request, deadline=deadline, connected=enabled)
        require(all(result[k] == expected[k] for k in ("oid", "name", "owner", "tablespace", "cluster")),
                "CONNECT操作後に元DBが変更されました")
        return result

    def close_database(self, request, *, expected_database, deadline, revoke=True, require_closed=True):
        """異常終了した旧DBのruntime/maintenance CONNECTを閉門し、残存backend/2PC 0件を確認する。"""
        db, owner, maintenance, runtime = (request[name] for name in ("databaseName", "ownerRole", "maintenanceRole", "runtimeRole"))
        expected = expected_database
        require(all(type(expected[k]) is str and 0 < len(expected[k]) <= 10
                    and expected[k][0] != "0" and expected[k].isascii() and expected[k].isdecimal()
                    and int(expected[k]) <= 4294967295 for k in ("oid", "tablespace"))
                and expected["name"] == db and expected["owner"] == owner
                and type(expected["cluster"]) is str and expected["cluster"].isascii()
                and expected["cluster"].isdecimal(), "元DBの生成識別が不正です")
        query = f"""SELECT json_build_object('oid',oid::text,'name',datname,'owner',pg_get_userbyid(datdba),
            'tablespace',dattablespace::text,'runtimeConnect',has_database_privilege('{runtime}',oid,'CONNECT'),
            'maintenanceConnect',has_database_privilege('{maintenance}',oid,'CONNECT'),
            'backends',(SELECT count(*) FROM pg_stat_activity WHERE datid={expected['oid']} AND pid<>pg_backend_pid()),
            'prepared',(SELECT count(*) FROM pg_prepared_xacts WHERE database='{db}'),
            'cluster',(SELECT system_identifier::text FROM pg_control_system()))
            FROM pg_database WHERE oid={expected['oid']} AND datname='{db}' AND dattablespace=(SELECT oid FROM pg_tablespace WHERE spcname='pg_default');"""
        observed = json.loads(self._sql("admin", query, deadline=deadline))
        require(all(str(observed[k]) == expected[k] for k in ("oid", "name", "owner", "tablespace", "cluster"))
                and type(observed["runtimeConnect"]) is bool and type(observed["maintenanceConnect"]) is bool
                and type(observed["backends"]) is int and type(observed.get("prepared", 0)) is int,
                "閉門対象の元DBが一致しません")
        if revoke and (observed["runtimeConnect"] or observed["maintenanceConnect"]):
            check = f"""DO $pg_target$ BEGIN
              IF NOT EXISTS(SELECT 1 FROM pg_database WHERE oid={expected['oid']} AND datname='{db}'
                AND datdba=(SELECT oid FROM pg_roles WHERE rolname='{owner}') AND dattablespace={expected['tablespace']})
                OR (SELECT system_identifier::text FROM pg_control_system()) <> '{expected['cluster']}'
              THEN RAISE EXCEPTION 'PG target changed'; END IF;
            END; $pg_target$;"""
            sql_revoke = (f'REVOKE CONNECT ON DATABASE "{db}" FROM "{runtime}"; '
                          f'REVOKE CONNECT ON DATABASE "{db}" FROM "{maintenance}";')
            self._sql("admin", "BEGIN; " + check + f' SET LOCAL ROLE "{owner}"; ' + sql_revoke +
                      " RESET ROLE; " + check + " COMMIT;", deadline=deadline)
            observed = json.loads(self._sql("admin", query, deadline=deadline))
            require(all(str(observed[k]) == expected[k] for k in ("oid", "name", "owner", "tablespace", "cluster"))
                    and type(observed["runtimeConnect"]) is bool and type(observed["maintenanceConnect"]) is bool
                    and type(observed["backends"]) is int and type(observed.get("prepared", 0)) is int,
                    "閉門後に元DBが変更されました")
        if require_closed:
            require(observed["runtimeConnect"] is False and observed["maintenanceConnect"] is False,
                    "旧DBのCONNECT閉門を確認できません")
        require(observed["backends"] == 0 and observed.get("prepared", 0) == 0,
                "旧DBに残存backendまたは未解決2PCトランザクションがあります")
        return observed

    def _host(self, settings, command, *, operation, phase, deadline):
        self._verify_files()
        path = self.settings_root / (operation + "-" + phase + ".json")
        storage.write(path, canonical(settings))
        timeout = deadline - time.monotonic()
        require(timeout > 0, "Data公開Hostの期限を超過しました")
        with private_file(self.settings_root, path, data_roots=self.data_roots):
            result = subprocess.run([str(self.java), "-cp", os.pathsep.join(map(str, self.classpath)), MAIN,
                    "--settings", str(path)], input=canonical(dict(version=1, command=command)),
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=timeout,
                env=child_environment(self.java.parent),
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
        require(result.returncode == 0 and len(result.stdout) <= 1048576, "Data公開Hostが成功しませんでした")
        return json.loads(result.stdout)

    @contextmanager
    def initialize(self, request, metadata, capacity_hash, journal, *, deadline):
        if request["purpose"] == "RESTORE_EMPTY":
            with self._restore(request, metadata, capacity_hash, deadline=deadline) as receipt:
                yield dict(purpose="RESTORE_EMPTY", receipt=receipt)
            return
        profile = self.profiles["maintenance"]
        settings = dict(format=1, connectionReference=self.connection_reference, **request["target"],
            worldRoot=request["worldRoot"], ownershipDirectory=request["ownershipDirectory"], operationId=request["operationId"],
            requestSha256=metadata["requestSha256"], capacityConfirmationSha256=capacity_hash, ownerRole=request["ownerRole"],
            connection=profile["connection"], secretRoot=profile["secretRoot"], secretFile=profile["secretFile"])
        response = self._host(settings, {"type": "prepare"}, operation=request["operationId"], phase="prepare", deadline=deadline)
        require(response["outcome"] == "ALLOCATED", "NEW_GAME prepare receiptがありません")
        prepared = response["receipt"]
        storage.write(journal / "prepared.json", canonical(prepared))
        owner, maintenance, runtime, db = (request[name] for name in ("ownerRole", "maintenanceRole", "runtimeRole", "databaseName"))
        # 初期化actorをruntime相当へ縮小する。ゲームroleのCONNECTは開けない。
        self._sql("maintenance", f'SET ROLE "{owner}";' + "\n".join(runtime_grants(role) for role in (maintenance, runtime)), deadline=deadline)
        self._sql("admin", f'REVOKE "{owner}" FROM "{maintenance}";', deadline=deadline)
        initialized = self._host(settings, dict(type="initialize", receipt=prepared), operation=request["operationId"],
                                 phase="initialize", deadline=deadline)
        require(initialized["outcome"] == "INITIALIZED", "NEW_GAME initializeが未確定です")
        self._sql("admin", f'SET ROLE "{owner}"; REVOKE CONNECT ON DATABASE "{db}" FROM "{maintenance}";', deadline=deadline)
        yield dict(purpose="NEW_GAME", prepare=prepared, status=initialized["status"])

    def check_session(self, request):
        """receiptの受渡し時点で同じRestore processが終了していないことを確認する。"""
        if request["purpose"] == "RESTORE_EMPTY":
            require(self._restore_process.poll() is None, "RestoreHostのsessionは既に終了しています")

    @contextmanager
    def _restore(self, request, metadata, capacity_hash, *, deadline):
        settings = self.restore_settings
        target = settings["target"]
        require(target["allocationOperationId"] == request["operationId"]
                and target["allocationRequestSha256"] == metadata["requestSha256"]
                and target["capacityConfirmationSha256"] == capacity_hash,
                "RESTORE_EMPTYの元要求/容量確認が一致しません")
        path = self.settings_root / (request["operationId"] + "-restore.json")
        storage.write(path, canonical(settings))
        source = self.session_source
        command = [str(self.java), "-cp", os.pathsep.join(map(str, self.classpath)), "--source", "21", str(source), str(path)]
        env = child_environment(self.java.parent)
        with private_file(self.settings_root, path, data_roots=self.data_roots):
            process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                env=env, creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
            self._restore_process = process
            self._adopted = None
            self._adopt_attempted = False
            result = Queue()
            def read():
                try: result.put(process.stdout.readline(1048578))
                except (OSError, ValueError): result.put(b"")
            reader = Thread(target=read, daemon=True)
            reader.start()
            try:
                try: raw = result.get(timeout=max(0, deadline - time.monotonic()))
                except Empty: raise TimeoutError("RestoreHostの受付期限を超過しました") from None
                require(0 < len(raw) <= 1048576 and raw.endswith(b"\n"), "RestoreHostの受付は未確定です")
                receipt = json.loads(raw)
                require(type(receipt) is dict and "error" not in receipt, "RestoreHostが受付を拒否しました")
                self._restore_receipt_hash = digest(raw[:-1])
                require(receipt["purpose"] == "RESTORE_EMPTY" and receipt["snapshotSha256"] == request["snapshotSha256"]
                        and receipt["operationId"] == request["operationId"]
                        and receipt["requestSha256"] == metadata["requestSha256"]
                        and receipt["capacityConfirmationSha256"] == capacity_hash
                        and receipt["binding"] == target["binding"], "RestoreHostのreceiptが一致しません")
                self.check_session(request)
                yield receipt
                process.stdin.write(b"close\n")
                process.stdin.flush()
                require(process.wait(timeout=max(.001, deadline - time.monotonic())) == 0, "RestoreHostの正常closeを確認できません")
            finally:
                if process.poll() is None:
                    try:
                        process.stdin.write(b"close\n")
                        process.stdin.flush()
                        process.wait(timeout=5)
                    except (OSError, subprocess.TimeoutExpired):
                        process.kill()
                process.wait()
                with suppress(OSError): process.stdin.close()
                process.stdout.close()
                reader.join(timeout=1)
                if hasattr(self, "_adopt_reader"): self._adopt_reader.join(timeout=1)

    def adopt(self, evidence, *, deadline=None):
        """限定媒体callerの完了証拠だけを、保持中の同一sessionへ一度渡す。"""
        if deadline is None:
            raise NotImplementedError("媒体完了と同一sessionの期限を指定しないadoptは未対応です")
        self._verify_files()
        require(time.monotonic() < deadline, "adopt期限を超過しました")
        process = self._restore_process
        require(process.poll() is None and not self._adopt_attempted, "終了済み又はadopt試行済みのsessionです")
        fields(evidence, {"receiptSha256", "archiveSha256", "wholeDatabase", "contents", "permissions",
                          "pgRestoreVersion", "toolResultSha256"})
        require(evidence["receiptSha256"] == self._restore_receipt_hash
                and all(evidence[k] == "COMPLETE" for k in ("wholeDatabase", "contents", "permissions"))
                and evidence["pgRestoreVersion"] == self.restore_settings["runtime"]["pgRestoreVersion"],
                "実完了の同じRestore証拠が必要です")
        from .mod_control_wire import _hash
        for k in ("receiptSha256", "archiveSha256", "toolResultSha256"): _hash(evidence[k])
        command = b"adopt " + canonical(evidence) + b"\n"
        require(len(command) <= 65536, "adopt証拠が上限を超えています")
        self._adopt_attempted = True
        process.stdin.write(command)
        process.stdin.flush()
        result = Queue()
        reader = Thread(target=lambda: result.put(process.stdout.readline(1048578)), daemon=True)
        self._adopt_reader = reader
        reader.start()
        try:
            try: raw = result.get(timeout=max(.001, deadline - time.monotonic()))
            except Empty: raise TimeoutError("adopt応答は未確定です") from None
            require(0 < len(raw) <= 1048576 and raw.endswith(b"\n"), "adopt応答は未確定です")
            state = json.loads(raw)
            require(type(state) is dict and "error" not in state,
                    "adoptを拒否しました (RESTORE_ACL)" if type(state) is dict and state.get("error") == "RESTORE_ACL"
                    else "adoptが成功しませんでした")
            require(state["binding"] == self.restore_settings["target"]["binding"]
                    and state["phase"]["type"] == "game_saved"
                    and state["phase"]["adoption"]["preparationSha256"] == self._restore_receipt_hash,
                    "adopt正常記録と元target/receiptが一致しません")
            require(process.poll() is None and time.monotonic() < deadline, "adopt保持sessionの終了又は期限超過です")
            self._adopted = dict(status=dict(sha256=digest(raw[:-1]), state=state), evidence=deepcopy(evidence))
            return deepcopy(self._adopted)
        finally:
            # 期限時も再送せず、外側の_restoreが本人processを閉じて原本を保持する。
            reader.join(timeout=0)
