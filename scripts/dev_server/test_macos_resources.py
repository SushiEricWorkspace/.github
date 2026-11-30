"""小数比較と6時間上限を実待機なしで確認する。"""
from io import StringIO
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from . import macos_resources as resources


class MacResourceTests(unittest.TestCase):
    def mocks(self, free, clock):
        vm = "Mach Virtual Memory Statistics: (page size of 16384 bytes)\nPages free: 393216.\nPages inactive: 0.\nPages speculative: 0."
        self.enterContext(patch.object(resources.subprocess, "check_output", return_value=vm))
        self.enterContext(patch.object(resources.shutil, "disk_usage", side_effect=[SimpleNamespace(free=n) for n in free]))
        self.enterContext(patch.object(resources.time, "monotonic", side_effect=clock))
        self.enterContext(patch("sys.stdout", new_callable=StringIO))
        return self.enterContext(patch.object(resources.time, "sleep"))

    def test_disk_one_byte_short_waits_even_if_formatted_as_threshold(self):
        sleep = self.mocks([30*2**30-1, 30*2**30], [0, 1])
        resources.require_resources()
        sleep.assert_called_once_with(180)

    def test_final_sleep_is_bounded_by_six_hour_deadline(self):
        sleep = self.mocks([0, 0], [0, 21599.5, 21600])
        with self.assertRaisesRegex(RuntimeError, "6時間"):
            resources.require_resources()
        sleep.assert_called_once_with(.5)
