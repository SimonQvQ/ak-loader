package dev.ak.ak_loader

import de.robv.android.xposed.XC_MethodHook
import de.robv.android.xposed.XposedBridge
import java.io.RandomAccessFile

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
 *     if (fd != null) {       // ← 这里
 *         fd.sync();          // 每 8 KB 一次
 *     }
 * }
 * ```
 *
 * 每写 8 KB 就 fsync 一次，等于把持续的流式写入拆成几万次同步提交。在 btrfs 上
 * 每次 fsync 都要等一次事务提交，实测就是 90 KB/s；同样的写入频率只要把 fsync
 * 节流到 250 ms 一次，速度立刻到 90 MB/s 以上（见 docs/download-acceleration.md
 * 的实测表）。
 *
 * 实现上不碰 `FileDescriptor.sync()`：那是 native 方法，在 ART 上 hook native
 * 方法要依赖 inline hook，跨版本不可靠。这里改 hook `RandomAccessFile.getFD()`——
 * 纯 Java ——在节流窗口内返回 `null`。游戏自己的 `if (fd != null)` 判断会因此跳过
 * 那一次 sync，而 getFD 的返回值在这两处只用于 sync，没有别的用途。
 */
object DownloadTuning {

    /** 两次真正的 fsync 之间至少间隔这么久。 */
    private const val MIN_SYNC_INTERVAL_NANOS = 250_000_000L

    /** 只有这些类会触发节流，其余写入保持原样。 */
    private val DOWNLOAD_CLASSES = listOf(
        "com.hypergryph.download.HGDownloadFile",
        "com.hypergryph.download.HGDownloadTask",
    )

    @Volatile private var installed = false

    /**
     * 累计被跳过的 sync 次数。装好 hook 只说明方法 hook 上了，不等于它真的在
     * 拦；这个计数在下次资源更新时能从 logcat 直接证明效果。
     */
    private val skipped = java.util.concurrent.atomic.AtomicLong()

    fun install(log: (String) -> Unit) {
        if (installed) return
        try {
            val getFd = RandomAccessFile::class.java.getMethod("getFD")
            XposedBridge.hookMethod(getFd, object : XC_MethodHook() {
                override fun afterHookedMethod(param: MethodHookParam) {
                    val state = perThread.get()
                    if (!state.isDownload && !isDownloadCaller()) return
                    state.isDownload = true

                    val raf = param.thisObject as RandomAccessFile
                    val now = System.nanoTime()
                    if (now - state.lastSync < MIN_SYNC_INTERVAL_NANOS) {
                        // 让游戏看到 null，它会跳过这次 fd.sync()。数据还在
                        // 页缓存里，下一次放行的 fsync 会一起提交。
                        state.dirty.add(raf)
                        val total = skipped.incrementAndGet()
                        // 第一次和之后每 5000 次各报一句，避免刷屏。
                        if (total == 1L || total % 5000L == 0L) {
                            log("下载加速：已跳过 $total 次 fsync")
                        }
                        param.result = null
                    } else {
                        state.lastSync = now
                        state.dirty.remove(raf)
                    }
                }
            })
            hookClose()
            installed = true
            log("下载加速已启用：fsync 间隔 ≥${MIN_SYNC_INTERVAL_NANOS / 1_000_000}ms")
        } catch (t: Throwable) {
            log("下载加速安装失败: $t")
        }
    }

    /**
     * 被跳过的最后一次 sync 必须补回来，否则文件尾部只停在页缓存，进程被杀就会
     * 留下截断的文件。`RandomAccessFile` 是无缓冲的，`close()` 直接释放 fd。
     */
    private fun hookClose() {
        val close = RandomAccessFile::class.java.getMethod("close")
        XposedBridge.hookMethod(close, object : XC_MethodHook() {
            override fun beforeHookedMethod(param: MethodHookParam) {
                val state = perThread.get()
                val raf = param.thisObject as? RandomAccessFile ?: return
                // 这个文件只要有过被拦掉的 sync，就得在关闭前补一次。
                if (!state.dirty.remove(raf)) return
                state.lastSync = System.nanoTime()
                try {
                    raf.fd.sync()
                } catch (t: Throwable) {
                    // fd 已关闭或只读时同步会抛异常，忽略即可。
                }
            }
        })
    }

    private class ThreadState {
        var isDownload = false
        var lastSync = 0L
        /** 有过被拦掉的 sync、还没补过的文件。用弱引用集合避免长期持有。 */
        val dirty = java.util.Collections.newSetFromMap(
            java.util.WeakHashMap<RandomAccessFile, Boolean>()
        )
    }

    private val perThread = ThreadLocal.withInitial { ThreadState() }

    /**
     * 栈里出现下载类才节流。用栈帧判断而不是线程名：游戏用的是匿名的
     * `ScheduledThreadPoolExecutor` 线程，没有可匹配的名字。判定结果按线程缓存，
     * 高速下载时 hook 每秒会被调用上万次，重复抓栈的开销会盖过省下的 fsync。
     */
    private fun isDownloadCaller(): Boolean {
        val stack = Thread.currentThread().stackTrace
        // 前两帧是本 hook 和 Xposed 自己的，跳过以免误判。
        for (i in 2 until stack.size) {
            val name = stack[i].className
            // 前缀匹配，内部类（HGDownloadFile$1 等）也算在内。
            if (DOWNLOAD_CLASSES.any { name.startsWith(it) }) return true
        }
        return false
    }
}
