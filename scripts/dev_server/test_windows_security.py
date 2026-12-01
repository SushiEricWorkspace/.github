"""新規管理資源の所有者を、昇格時の既定所有者へ残さない。"""
import os
import ctypes
from pathlib import Path
import tempfile
import unittest

from .local_ipc import require_private
from .windows_security import make_private


@unittest.skipUnless(os.name == "nt", "Windows本人所有者・DACLのnative試験")
class WindowsSecurityTests(unittest.TestCase):
    def test_owner_with_modify_without_write_owner_can_make_new_resource_private(self):
        from . import windows_security as security
        with tempfile.TemporaryDirectory(prefix="modify-owner-native-") as temporary:
            directory = Path(temporary) / "backup"
            directory.mkdir()
            descriptor = security.w.LPVOID()
            sid = security.current_sid()
            sddl = f"O:{sid}D:P(A;OICI;0x1301bf;;;{sid})(A;OICI;GR;;;WD)"
            security._check(security.advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW(
                sddl, 1, ctypes.byref(descriptor), None))
            try:
                security._check(security.advapi.SetFileSecurityW(str(directory), 4 | 0x80000000, descriptor))
            finally:
                security.kernel.LocalFree(descriptor)
            with self.assertRaises(PermissionError): require_private(directory, directory=True)
            make_private(directory, directory=True)
            require_private(directory, directory=True)
            file = directory / "record.json"
            file.write_bytes(b"{}")
            make_private(file)
            require_private(file)

    def test_new_directory_and_file_have_process_user_as_owner(self):
        with tempfile.TemporaryDirectory(prefix="owner-native-") as temporary:
            directory = Path(temporary) / "private"
            directory.mkdir()
            make_private(directory, directory=True)
            require_private(directory, directory=True)
            file = directory / "record.json"
            file.write_text("{}", encoding="utf-8")
            make_private(file)
            require_private(file)


if __name__ == "__main__":
    unittest.main()
