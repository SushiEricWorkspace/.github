"""旧Cの段階解放に依存しない通常起動と所有資源の終端を確認する。"""
import json
import os
import sys
import time
import unittest
from unittest.mock import patch

from .database_proxy_pipe import ProxyPipe
from . import test_runtime_control as runtime_fixture


class PipeCleanupTests(unittest.TestCase):


    def test_close_failure_does_not_skip_other_owned_endpoints_or_retry_fd(self):
        pipe = ProxyPipe()
        names = ('child_input', 'child_output', 'input', 'output')
        descriptors = [getattr(pipe, name) for name in names]
        closed = []
        close = os.close

        def fail_after_close(fd):
            close(fd)
            closed.append(fd)
            if len(closed) == 1:
                raise OSError('終了後のcleanup報告失敗')

        with patch('dev_server.database_proxy_pipe.os.close', side_effect=fail_after_close):
            with self.assertRaises(OSError):
                pipe.close_after_exit()
            self.assertEqual(set(descriptors), set(closed))
            self.assertTrue(all(getattr(pipe, name) is None for name in names))
            pipe.close_after_exit()
            self.assertEqual(len(descriptors), len(closed))


@unittest.skipUnless(os.name == 'nt' or sys.platform == 'darwin', '対象OSのprivate rootを使う試験')
class CommonStartStopTests(unittest.TestCase):
    def setUp(self):
        self.case = runtime_fixture.RuntimeControlTests('test_prepare_start_stop_replay_restart_and_no_snapshot_clean')
        self.addCleanup(self.case.doCleanups)
        self.case.setUp()
        self.case.prepare()

    def test_completed_legacy_packet_does_not_replace_common_start(self):
        case = self.case
        with case.registry.transaction() as connection:
            connection.execute('INSERT INTO runtime_operations VALUES(?,?,?,?,?,?)',
                ('legacy-open', 'a' * 64, 'offline-open', 'persistent-01', 'COMPLETED',
                 json.dumps({'termination': {'generationId': case.token['expectedGeneration']}})))
        case.start()
        self.assertTrue(case.stop()['jvmAndChildrenExited'])

    def test_retired_start_command_is_rejected_before_process_creation(self):
        case = self.case
        before = case.state()
        case.assert_code('NOT_IMPLEMENTED', lambda: case.registry.execute('offline-start', {}, operation_id='retired-start'))
        self.assertEqual(before, case.state())
        self.assertEqual([], case.adapter.created)

    def test_owned_m_cleanup_failure_after_exit_does_not_block_next_start(self):
        case = self.case
        case.start()
        process = case.adapter.created[-1]
        close = process.close

        def fail_after_close():
            close()
            raise OSError('終了済みMのcleanup報告失敗')

        with patch.object(process, 'close', side_effect=fail_after_close) as cleanup:
            result = case.stop()
        cleanup.assert_called_once()
        self.assertTrue(process.closed)
        self.assertTrue(result['jvmAndChildrenExited'])
        self.assertEqual('LEASED_STOPPED', case.state()['state'])
        case.start('start-after-cleanup')
        case.stop('stop-after-cleanup')

    def test_legacy_handle_packet_cannot_accept_pending_stop_join(self):
        case = self.case
        case.start()
        result = dict(case.stop(), stopOperationId='stop-01', gameHandleReleaseOperationId='old-release')
        with case.registry.transaction() as connection:
            connection.execute("UPDATE instances SET pending=1,runtime_proof=? WHERE id='persistent-01'", (json.dumps(result),))
            connection.execute("UPDATE runtime_operations SET response=? WHERE id='stop-01'", (json.dumps(result),))
        row = case.state()
        case.assert_code('CONTROL_UNKNOWN', lambda: case.registry.runtime._join_direct_stop(
            row, dict(case.token, timeoutSeconds=2), 'pending-join', 'a' * 64,
            dict(run=result['runId'], stop_operation='stop-01', error=None), time.monotonic() + 0.1))
        with case.registry.transaction(read_only=True) as connection:
            self.assertIsNone(connection.execute("SELECT 1 FROM runtime_operations WHERE id='pending-join'").fetchone())
