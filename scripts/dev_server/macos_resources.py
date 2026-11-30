"""Mac資源gate。丸め前のGiBで比較し、3分間隔・最大6時間待つ。"""
import re
import shutil
import subprocess
import time


def require_resources():
    end = time.monotonic()+6*60*60
    while True:
        text = subprocess.check_output(["/usr/bin/vm_stat"], text=True)
        page = int(re.search(r"page size of ([0-9]+)", text).group(1))
        count = sum(int(re.search(r"Pages "+name+r":\s+([0-9]+)", text).group(1))
                    for name in ("free", "inactive", "speculative"))
        ram, disk = count*page/2**30, shutil.disk_usage("/").free/2**30
        print(f"Mac RAM={ram:.9f} GiB /= {disk:.9f} GiB", flush=True)
        if ram >= 6 and disk >= 30:
            return
        remaining = end-time.monotonic()
        if remaining <= 0:
            raise RuntimeError("Mac資源待機6時間を超過しました")
        time.sleep(min(180, remaining))
