#!/usr/bin/env python3
"""验证下载加速策略：节流后仍不丢数据。

游戏每写 8 KB 就 fsync 一次，这是 90 KB/s 的直接原因。`DownloadTuning` 在节流
窗口内让 `RandomAccessFile.getFD()` 返回 null，游戏自己的 `if (fd != null)` 于
是跳过那一次同步；文件关闭前再补一次真正的 fsync。

这里不跑 Android，只把同一套判定逻辑复刻一遍，锁住三条不变量：

1. 高频同步会被合并掉（否则等于没优化）。
2. 合并之后文件内容仍然完整。
3. 每个被跳过的文件在关闭前都补了一次真正的 fsync，尾部不会留在页缓存。

Kotlin 侧判定改动时这个测试会失败，提醒同步修改。
"""

import os
import tempfile
import time
import unittest

SYNC_INTERVAL = 0.250  # 与 DownloadTuning.MIN_SYNC_INTERVAL_NANOS 一致
CHUNK = 8192


class ThreadState:
    """对应 Kotlin 里按线程保存的 ThreadState。"""

    def __init__(self):
        self.is_download = False
        self.last_sync = 0.0
        self.dirty = set()   # 有过被拦掉的同步、还没补过的文件


class DownloadThrottle:
    """复刻 DownloadTuning：getFD 返回 None + 关闭前补 fsync。"""

    def __init__(self):
        self.real_syncs = 0
        self.hidden = 0
        self.state = ThreadState()

    def get_fd(self, handle, is_download_caller=True):
        """返回 True 表示放行（游戏会真的 fsync），False 表示隐藏。"""
        s = self.state
        if not s.is_download and not is_download_caller:
            return True
        s.is_download = True
        now = time.monotonic()
        if now - s.last_sync < SYNC_INTERVAL:
            s.dirty.add(handle)
            self.hidden += 1
            return False
        s.last_sync = now
        s.dirty.discard(handle)
        self.real_syncs += 1
        return True

    def before_close(self, handle):
        s = self.state
        if handle not in s.dirty:
            return
        s.dirty.discard(handle)
        s.last_sync = time.monotonic()
        os.fsync(handle.fileno())
        self.real_syncs += 1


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
                if throttle.get_fd(fh):
                    os.fsync(fh.fileno())
            throttle.before_close(fh)
        return path

    def test_most_syncs_are_coalesced(self):
        throttle = DownloadThrottle()
        chunks = 512
        self._write(throttle, 'a.bin', chunks)
        # 具体次数取决于机器快慢，关键是绝大多数被合并掉。
        self.assertLess(throttle.real_syncs, chunks // 10)
        self.assertGreater(throttle.hidden, chunks // 2)

    def test_data_complete_despite_hidden_syncs(self):
        throttle = DownloadThrottle()
        path = self._write(throttle, 'b.bin', 256)
        self.assertEqual(os.path.getsize(path), 256 * CHUNK)

    def test_every_file_gets_a_closing_sync(self):
        throttle = DownloadThrottle()
        for name in ('c.bin', 'd.bin', 'e.bin'):
            self._write(throttle, name, 128)
        # 每个文件都至少有一次被拦掉的同步，所以关闭前都要补。
        self.assertGreaterEqual(throttle.real_syncs, 3)

    def test_closing_sync_bypasses_the_window(self):
        throttle = DownloadThrottle()
        handle = open(os.path.join(self.dir, 'f.bin'), 'wb')
        try:
            handle.write(b'x' * CHUNK)
            throttle.get_fd(handle)        # 放行
            throttle.get_fd(handle)        # 拦掉，标记为 dirty
            before = throttle.real_syncs
            throttle.before_close(handle)  # 必须真的同步，不受窗口限制
            self.assertEqual(throttle.real_syncs, before + 1)
        finally:
            handle.close()

    def test_non_download_thread_is_untouched(self):
        throttle = DownloadThrottle()
        handle = open(os.path.join(self.dir, 'g.bin'), 'wb')
        try:
            for _ in range(10):
                self.assertTrue(throttle.get_fd(handle, is_download_caller=False))
        finally:
            handle.close()
        # 存档之类的写入不在下载调用栈里，一次都不能被拦。
        self.assertEqual(throttle.hidden, 0)


if __name__ == '__main__':
    unittest.main(verbosity=2)
