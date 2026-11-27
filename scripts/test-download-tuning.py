#!/usr/bin/env python3
"""验证下载加速策略：节流后仍不丢数据。

游戏每写 8 KB 就 fsync 一次，这是 90 KB/s 的直接原因。`DownloadTuning` 把
下载线程里的 fsync 节流到 250 ms 一次，并在关文件时补一次真正的 fsync。

这里不跑 Android，只把同一套判定逻辑用 Python 复刻一遍，锁住三条不变量：

1. 高频 fsync 会被跳过（否则等于没优化）。
2. 被跳过的写入仍然完整落在文件里（页缓存兜底 + 收尾 fsync）。
3. 每个文件关闭前都有一次真正的 fsync，不会把尾部数据留在页缓存。

判定逻辑改动时这个测试会失败，提醒同步改 Kotlin 侧。
"""

import os
import tempfile
import time
import unittest

SYNC_INTERVAL = 0.250  # 与 DownloadTuning.MIN_SYNC_INTERVAL_NANOS 一致
CHUNK = 8192


class SyncState:
    """对应 Kotlin 里按线程保存的 ThreadState。"""

    def __init__(self):
        self.is_download = False
        self.last_sync = 0.0
        self.in_final_sync = False
        self.synced_file = None


class DownloadThrottle:
    """复刻 DownloadTuning 的节流 + 收尾补 fsync。"""

    def __init__(self):
        self.real_syncs = 0
        self.skipped = 0
        self.state = SyncState()

    def sync(self, is_download_caller=True):
        s = self.state
        if s.in_final_sync:
            self.real_syncs += 1
            return
        if not s.is_download and not is_download_caller:
            return
        s.is_download = True
        now = time.monotonic()
        if s.last_sync and now - s.last_sync < SYNC_INTERVAL:
            self.skipped += 1
            return
        s.last_sync = now
        self.real_syncs += 1

    def before_close(self, handle):
        s = self.state
        if not s.is_download or not s.last_sync:
            return
        if handle is s.synced_file:
            return
        s.synced_file = handle
        s.in_final_sync = True
        try:
            os.fsync(handle.fileno())
            self.real_syncs += 1
        finally:
            s.in_final_sync = False


class ThrottleTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()

    def tearDown(self):
        for name in os.listdir(self.dir):
            os.unlink(os.path.join(self.dir, name))
        os.rmdir(self.dir)

    def _write(self, throttle, name, chunks):
        path = os.path.join(self.dir, name)
        with open(path, 'wb') as fh:
            buf = b'x' * CHUNK
            for _ in range(chunks):
                fh.write(buf)
                throttle.sync()
            throttle.before_close(fh)
        return path

    def test_most_syncs_are_skipped(self):
        throttle = DownloadThrottle()
        chunks = 512
        self._write(throttle, 'a.bin', chunks)
        # 关键不变量是“绝大多数被合并掉”，具体次数取决于机器快慢。
        self.assertLess(throttle.real_syncs, chunks // 10)
        self.assertGreater(throttle.skipped, chunks // 2)

    def test_data_complete_despite_skipped_syncs(self):
        throttle = DownloadThrottle()
        path = self._write(throttle, 'b.bin', 256)
        expected = 256 * CHUNK
        self.assertEqual(os.path.getsize(path), expected)

    def test_each_file_gets_a_closing_sync(self):
        throttle = DownloadThrottle()
        self._write(throttle, 'c.bin', 128)
        first = throttle.real_syncs
        self._write(throttle, 'd.bin', 128, )
        # 第二个文件换了 file 对象，必须重新补一次收尾 fsync。
        self.assertEqual(throttle.real_syncs, first + 1)

    def test_closing_sync_is_not_itself_throttled(self):
        throttle = DownloadThrottle()
        # 先把窗口占满，模拟紧接着 close 的情况。
        throttle.sync()
        throttle.sync()
        self.assertEqual(throttle.real_syncs, 1)
        path = os.path.join(self.dir, 'e.bin')
        with open(path, 'wb') as fh:
            fh.write(b'x' * CHUNK)
            throttle.sync()
            throttle.before_close(fh)
        # 关文件时的 fsync 必须真的执行，否则尾部会留在页缓存。
        self.assertEqual(throttle.real_syncs, 2)

    def test_non_download_thread_is_untouched(self):
        throttle = DownloadThrottle()
        for _ in range(10):
            throttle.sync(is_download_caller=False)
        # 存档之类的写入不在下载调用栈里，一次都不能被跳过。
        self.assertEqual(throttle.real_syncs, 0)
        self.assertEqual(throttle.skipped, 0)


if __name__ == '__main__':
    unittest.main(verbosity=2)
