"""実native Job/groupとpipeで、Host frame/lookup EOF・終端drainを検証する。"""

import os
from contextlib import nullcontext
from pathlib import Path
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
import uuid
from unittest.mock import patch

from .build_inputs import canonical
from .postgresql_writer_process import PostgresWriterProcess


class ProcessTests(unittest.TestCase):
    def test_binding_guard_crossing_deadline_does_not_create_process(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            if os.name == "nt":
                from .postgresql_native import NATIVE
            else:
                from .postgresql_darwin import NATIVE
            native = root / "runtime" / NATIVE
            native.parent.mkdir(parents=True)
            native.touch()
            pg = SimpleNamespace(backend=SimpleNamespace(settings_root=root / "settings"),
                                 registry=SimpleNamespace(root=root), game=dict(passfile=root / "game.pass"))
            settings = dict(binding=dict(worldRoot=str(root / "world")), shop=dict(root=str(root / "shop")))
            child = PostgresWriterProcess(pg, root, settings, str(uuid.uuid4()), created=None)
            now, created = [10], []
            def create(*args, before_create, **kwargs):
                before_create()
                created.append(True)
            def verify():
                now[0] = 21
            try:
                with patch("dev_server.postgresql_writer_process.storage.write"), \
                        patch("dev_server.postgresql_writer_process.storage.mkdir"), \
                        patch("dev_server.postgresql_writer_process.private_file", return_value=nullcontext()), \
                        patch("dev_server.postgresql_writer_process.credentials", return_value=nullcontext()), \
                        patch("dev_server.postgresql_writer_process.writer_command", return_value=[sys.executable, "-c", "pass"]), \
                        patch.object(child.process, "start", side_effect=create), \
                        patch("dev_server.postgresql_writer_process.time.monotonic", side_effect=lambda: now[0]):
                    with self.assertRaises(TimeoutError):
                        child.start(20, before_create=verify)
                self.assertEqual([], created)
                self.assertIsNone(child.process.pid)
            finally:
                child.finish(time.monotonic() + 10)

    def child(self, source):
        child = PostgresWriterProcess(None, None, None, str(uuid.uuid4()), created=None)
        child.child_input, child.output = os.pipe()
        child.input, child.child_output = os.pipe()
        os.set_blocking(child.input, False)
        os.set_blocking(child.output, False)
        with open(os.devnull, "wb") as log:
            child.process.start([sys.executable, "-X", "utf8", "-c", source], Path.cwd(), log,
                                str(uuid.uuid4()), lambda: None,
                                input_fd=child.child_input, output_fd=child.child_output)
        child.started = True
        child._close_fd("child_input")
        child._close_fd("child_output")
        self.addCleanup(lambda: child.finish(time.monotonic() + 10))
        return child

    def test_repeated_frames_preserve_unicode_and_finish_on_eof(self):
        source = """import sys,struct
while True:
 h=sys.stdin.buffer.read(4)
 if not h: break
 n=struct.unpack('!I',h)[0]
 body=sys.stdin.buffer.read(n)
 sys.stdout.buffer.write(struct.pack('!I',n)+body)
 sys.stdout.buffer.flush()
"""
        child = self.child(source)
        for text in ("日本語", "x" * 100000, "終端"):
            body = canonical(dict(text=text))
            child.send(body, time.monotonic() + 10)
            self.assertEqual(body, child.receive(time.monotonic() + 10))
        self.assertEqual(0, child.finish(time.monotonic() + 10))
        self.assertEqual(0, child.finish(time.monotonic() + 10))

    def test_lookup_unframed_response_and_exit_code(self):
        source = "import sys,json; v=json.loads(sys.stdin.buffer.read()); print(json.dumps(v)); sys.exit(4)"
        child = self.child(source)
        child.send(b'{"outcome":"CONFLICT"}', time.monotonic() + 10, framed=False)
        child._close_fd("output")
        self.assertIn(b'CONFLICT', child.receive(time.monotonic() + 10, framed=False))
        self.assertEqual(4, child.finish(time.monotonic() + 10))

    def test_finish_drains_a_pending_large_response(self):
        source = "import sys,struct; sys.stdin.buffer.read(); b=b' '*500000; sys.stdout.buffer.write(struct.pack('!I',len(b))+b); sys.stdout.buffer.flush()"
        child = self.child(source)
        self.assertEqual(0, child.finish(time.monotonic() + 10))

    def test_eof_close_error_does_not_hide_confirmed_process_exit(self):
        child = self.child("import sys; sys.stdin.buffer.read()")
        close = child._close_fd
        def lost(name):
            close(name)
            if name == "output":
                raise OSError("close後の報告失敗")
        with patch.object(child, "_close_fd", side_effect=lost):
            self.assertEqual(0, child.finish(time.monotonic() + 10))
        self.assertTrue(child.closed)
        self.assertTrue(child.cleanup_failed)

    def test_exited_process_remains_known_when_handle_cleanup_fails(self):
        child = self.child("import sys; sys.stdin.buffer.read()")
        close = child.process.close
        try:
            with patch.object(child.process, "close", side_effect=OSError("fixture handle cleanup")):
                self.assertEqual(0, child.finish(time.monotonic() + 10))
            self.assertTrue(child.closed)
            self.assertTrue(child.cleanup_failed)
        finally:
            # 上のfakeは実closeを行っていないため、試験が保持した元handleだけを回収する。
            close()
