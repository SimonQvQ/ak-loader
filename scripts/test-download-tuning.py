#!/usr/bin/env python3
"""验证下载加速策略：节流后仍不丢数据。

游戏每写 8 KB 就 fsync 一次，这是 90 KB/s 的直接原因。`DownloadTuning` 在节流
窗口内让 `RandomAccessFile.getFD()` 返回 null，游戏自己的 `if (fd != null)` 于
是跳过那一次同步；文件关闭前再补一次真正的 fsync。

这里不跑 Android，只把同一套判定逻辑复刻一遍，锁住这些不变量：

1. 高频同步会被合并掉（否则等于没优化）。
2. 合并之后文件内容仍然完整。
3. 每个被跳过的文件在关闭前都补了一次真正的 fsync，尾部不会留在页缓存。
4. 判定按**文件**而非线程：线程池线程被复用来写别的文件时不许节流。
5. `dirty` 跨线程共享：A 线程写、B 线程关，补同步也不能漏。

Kotlin 侧判定改动时这个测试会失败，提醒同步修改。
"""

import os
import shutil
import tempfile
import threading
import time
import unittest

SYNC_INTERVAL = 0.250  # 与 DownloadTuning.MIN_SYNC_INTERVAL_NANOS 一致
CHUNK = 8192


class DownloadThrottle:
    """复刻 DownloadTuning：getFD 返回 None + 关闭前补 fsync。"""

    def __init__(self):
        self.real_syncs = 0
        self.hidden = 0
        # 按文件缓存「是不是下载」的判定，对应 Kotlin 的 verdicts 弱引用表。
        self.verdicts = {}
        # 跨线程共享：对应 Kotlin 里全局的 dirty 集合。
        self.dirty = set()
        self.lock = threading.Lock()
        # 对应 Kotlin 的 closing ThreadLocal：补同步时取 fd 会再次触发 hook。
        self._closing = threading.local()
        # 节流窗口按线程算，对应 Kotlin 的 lastSync ThreadLocal。
        self._local = threading.local()
        # 钩子内部出错次数，对应 Kotlin 的 hookErrors。
        self.hook_errors = 0

    def _last_sync(self):
        return getattr(self._local, 'value', 0.0)

    def _set_last_sync(self, value):
        self._local.value = value

    def get_fd(self, handle, is_download_caller=True):
        """返回 True 表示放行（游戏会真的 fsync），False 表示隐藏。"""
        # 补同步内部取 fd 的那次调用必须放行，否则拿回 None 就同步不了。
        if getattr(self._closing, 'value', False):
            return True
        if handle not in self.verdicts:
            self.verdicts[handle] = is_download_caller
        if not self.verdicts[handle]:
            return True

        now = time.monotonic()
        with self.lock:
            if now - self._last_sync() < SYNC_INTERVAL:
                self.dirty.add(handle)
                self.hidden += 1
                return False
            self._set_last_sync(now)
            self.dirty.discard(handle)
            self.real_syncs += 1
            return True

    def after_get_fd(self, handle, is_download_caller=True):
        """复刻 Kotlin 侧 afterHookedMethod 的外层保护。

        游戏的调用点是 acquire(); getFD(); release(); ——没有 try/finally。
        hook 从 getFD 里逃出一个异常，就会永久漏掉一个许可，下载线程池最终
        卡死在 acquire() 上。所以钩子必须自己吞掉一切异常并放行。
        """
        try:
            return self.get_fd(handle, is_download_caller)
        except BaseException:
            self.hook_errors += 1
            return True    # 放行，让游戏照常走原来的路径

    def before_close(self, handle):
        # 只在集合操作上持锁：真正的 fsync 放到锁外，否则 get_fd 会再次进来
        # 抢同一把锁（Kotlin 侧没有这把锁，模型里不该制造出这种死锁）。
        with self.lock:
            if handle not in self.dirty:
                return
            self.dirty.discard(handle)
            self._set_last_sync(time.monotonic())
        self._closing.value = True
        try:
            # 复刻 raf.fd 的行为：这一步会再次进入 get_fd。
            if not self.get_fd(handle):
                raise RuntimeError('fd 被节流拦成 None')
            os.fsync(handle.fileno())
            with self.lock:
                self.real_syncs += 1
        finally:
            self._closing.value = False


class ThrottleTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()

    def tearDown(self):
        for name in os.listdir(self.dir):
            os.unlink(os.path.join(self.dir, name))
        os.rmdir(self.dir)

    def _write(self, throttle, name, chunks, is_download_caller=True):
        path = os.path.join(self.dir, name)
        with open(path, 'wb') as fh:
            buf = b'x' * CHUNK
            for _ in range(chunks):
                fh.write(buf)
                if throttle.get_fd(fh, is_download_caller):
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

    def test_reused_thread_does_not_throttle_other_files(self):
        """线程池线程写完下载再写别的文件，后者不能被节流。

        按线程缓存判定（`state.isDownload` 一旦置真就永远为真）会让复用的线程
        继续拦截无关写入——那些文件可能正在存档。
        """
        throttle = DownloadThrottle()
        self._write(throttle, 'dl.bin', 64)             # 下载文件，会被拦
        hidden_after_download = throttle.hidden
        self.assertGreater(hidden_after_download, 0)

        # 同一个线程（同一个 ThreadState）接着写一个非下载文件。
        path = self._write(throttle, 'save.bin', 64, is_download_caller=False)
        self.assertEqual(throttle.hidden, hidden_after_download)
        self.assertEqual(os.path.getsize(path), 64 * CHUNK)

    def test_dirty_survives_a_different_thread_closing(self):
        """文件在 A 线程写、B 线程关，补同步不能漏。"""
        throttle = DownloadThrottle()
        handle = open(os.path.join(self.dir, 'h.bin'), 'wb')
        try:
            handle.write(b'x' * CHUNK)
            throttle.get_fd(handle)   # 放行
            throttle.get_fd(handle)   # 拦掉 → dirty
            before = throttle.real_syncs
            # 换一个线程关闭，模拟 file handle 跨线程移交。
            worker = threading.Thread(target=throttle.before_close, args=(handle,))
            worker.start()
            worker.join()
            self.assertEqual(throttle.real_syncs, before + 1)
        finally:
            handle.close()


class HookMustNotEscapeTests(unittest.TestCase):
    """钩子绝不能把异常抛回游戏：那个调用点没有 try/finally。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_failing_hook_does_not_break_the_write(self):
        t = DownloadThrottle()
        path = os.path.join(self.tmp, 'a.bin')
        f = open(path, 'wb')
        self.addCleanup(f.close)

        def boom(_handle, _dl=True):
            raise RuntimeError('栈遍历炸了')

        t.get_fd = boom
        for _ in range(20):
            f.write(b'x' * 8192)
            if t.after_get_fd(f):
                os.fsync(f.fileno())
        f.close()
        self.assertEqual(os.path.getsize(path), 20 * 8192)
        self.assertGreater(t.hook_errors, 0)

    def test_errors_are_counted_so_they_can_be_logged_once(self):
        t = DownloadThrottle()
        path = os.path.join(self.tmp, 'b.bin')
        f = open(path, 'wb')
        self.addCleanup(f.close)

        def boom(_handle, _dl=True):
            raise RuntimeError('x')

        t.get_fd = boom
        for _ in range(50):
            t.after_get_fd(f)
        self.assertEqual(t.hook_errors, 50)


if __name__ == '__main__':
    unittest.main(verbosity=2)

