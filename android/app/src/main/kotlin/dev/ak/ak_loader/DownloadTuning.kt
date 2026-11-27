package dev.ak.ak_loader

import de.robv.android.xposed.XC_MethodHook
import de.robv.android.xposed.XposedBridge
import java.io.FileDescriptor

/**
 * 让游戏自身的资源下载跑满带宽。
 *
 * 游戏的下载循环（`com.hypergryph.download.HGDownloadFile.request` /
 * `requestPatch`，反编译自 2.7.81）是这样的：
 *
 * ```java
 * byte[] buf = new byte[8192];
 * while ((n = in.read(buf)) != -1) {
 *     raf.write(buf, 0, n);
 *     FileDescriptor fd = raf.getFD();
 *     if (fd != null) fd.sync();      // 每 8 KB 一次
 * }
 * ```
 *
 * 每写 8 KB 就 fsync 一次，等于把持续的流式写入拆成几万次同步提交。在 btrfs 上
 * 每次 fsync 都要等一次事务提交，实测就是 90 KB/s；同样的写入频率只要把 fsync
 * 节流到 250 ms 一次，速度立刻到 90 MB/s 以上（见 docs/download-acceleration.md
 * 的实测表）。
 *
 * 这里不替换游戏的读写逻辑，只让 `FileDescriptor.sync()` 在下载线程里少调几次：
 * 仍然是真正的 fsync，落盘语义不变，只是不再每 8 KB 提交一次。
 */
object DownloadTuning {

    /** 两次 fsync 之间的最小间隔；这段时间内的调用直接跳过。 */
    private const val MIN_SYNC_INTERVAL_NANOS = 250_000_000L

    /** 只有这些类里的 fsync 会被节流，其余调用一律走原逻辑。 */
    private val DOWNLOAD_CLASSES = listOf(
        "com.hypergryph.download.HGDownloadFile",
        "com.hypergryph.download.HGDownloadTask",
    )

    @Volatile private var installed = false

    fun install(log: (String) -> Unit) {
        if (installed) return
        try {
            // 下载结束时补一次真正的 fsync。节流的最后一个间隔里写入的字节
            // 否则只会停在页缓存，进程被杀就可能留下截断的文件。
            hookClose()
            val sync = FileDescriptor::class.java.getMethod("sync")
            XposedBridge.hookMethod(sync, object : XC_MethodHook() {
                override fun beforeHookedMethod(param: MethodHookParam) {
                    val state = perThread.get()
                    // 收尾 fsync 是唯一必须放行的调用。
                    if (state.inFinalSync) return
                    // 高频路径：判定过一次就不再看栈。真实的下载线程在整个下载
                    // 期间都是同一个池线程，重复抓栈在 90 MB/s 下是每秒上万次，
                    // 开销会盖过省下来的 fsync。
                    if (!state.isDownload && !isDownloadCaller()) return
                    state.isDownload = true
                    val now = System.nanoTime()
                    val last = state.lastSync
                    if (last != 0L && now - last < MIN_SYNC_INTERVAL_NANOS) {
                        // 跳过这次 fsync：数据还在页缓存里，下一次真正的 fsync 会
                        // 把它一起提交，掉电窗口最多一个间隔。
                        param.setResult(null)
                    } else {
                        state.lastSync = now
                    }
                }
            })
            installed = true
            log("下载加速已启用：fsync 间隔 ≥${MIN_SYNC_INTERVAL_NANOS / 1_000_000}ms")
        } catch (t: Throwable) {
            log("下载加速安装失败: $t")
        }
    }

    /**
     * `RandomAccessFile` 是无缓冲的，`close()` 直接释放 fd，不会替我们补 fsync。
     * 在关文件的时刻同步一次，保证被节流掉的最后一段数据也落盘。
     */
    private fun hookClose() {
        val close = java.io.RandomAccessFile::class.java
            .getMethod("close")
        XposedBridge.hookMethod(close, object : XC_MethodHook() {
            override fun beforeHookedMethod(param: MethodHookParam) {
                val state = perThread.get()
                if (!state.isDownload || state.lastSync == 0L) return
                // 同一线程会连续下载多个文件；换了文件就重新允许补一次 fsync。
                val file = param.thisObject
                if (file === state.syncedFile) return
                state.syncedFile = file
                try {
                    // 这次 fsync 是收尾用的，必须真的执行：上面的 sync hook 会
                    // 拦住它，所以先置标志让那次调用走原逻辑。
                    state.inFinalSync = true
                    (param.thisObject as java.io.RandomAccessFile).fd.sync()
                } catch (t: Throwable) {
                    // fd 已经关掉或文件只读时同步会抛异常，忽略即可。
                } finally {
                    state.inFinalSync = false
                }
            }
        })
    }

    private class ThreadState {
        var syncedFile: Any? = null
        var inFinalSync = false
        var isDownload = false
        var lastSync = 0L
    }

    private val perThread = ThreadLocal.withInitial { ThreadState() }

    /**
     * 栈里出现下载类才节流。用栈帧判断而不是线程名，因为游戏用的是匿名的
     * `ScheduledThreadPoolExecutor` 线程，没有可匹配的名字。
     */
    private fun isDownloadCaller(): Boolean {
        val stack = Thread.currentThread().stackTrace
        // 前几帧是本 hook 和 Xposed 自己的，跳过以免误判。
        for (i in 2 until stack.size) {
            val name = stack[i].className
            // 前缀匹配，内部类（HGDownloadFile$1 等）也算在内。
            if (DOWNLOAD_CLASSES.any { name.startsWith(it) }) return true
        }
        return false
    }
}
