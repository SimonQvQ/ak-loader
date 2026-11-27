package dev.ak.ak_loader

import de.robv.android.xposed.XC_MethodHook
import de.robv.android.xposed.XC_MethodHook.MethodHookParam
import de.robv.android.xposed.XposedBridge
import java.io.RandomAccessFile

/**
 * 让游戏自身的资源下载跑满带宽。
 *
 * 游戏的下载循环（`com.hypergryph.download.HGDownloadFile.request` /
 * `requestPatch`，反编译自 2.7.81 与 2.7.91，两版结构一致）是这样的：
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

    /**
     * 每个文件判定一次「是不是下载」。判定必须按文件而不是按线程：游戏的下载
     * 跑在 `ScheduledThreadPoolExecutor` 上，线程会复用，一旦按线程缓存，线程
     * 被复用来写存档时那些 fsync 也会被拦掉。这里用弱引用键，文件关掉就能回收。
     */
    private val verdicts = java.util.Collections.synchronizedMap(
        java.util.WeakHashMap<RandomAccessFile, Boolean>()
    )

    /**
     * 有过被拦掉的 sync、还没补过的文件。必须**跨线程**共享：文件可能在 A 线
     * 程写、B 线程关，按线程存会让补同步漏掉，文件尾部就停在页缓存里了。
     */
    private val dirty: MutableSet<RandomAccessFile> = java.util.Collections.newSetFromMap(
        java.util.Collections.synchronizedMap(java.util.WeakHashMap<RandomAccessFile, Boolean>())
    )

    /** 节流窗口按线程算：不同下载线程各自有节奏，共用会把彼此压得更慢。 */
    private val lastSync = ThreadLocal.withInitial { 0L }

    /**
     * hook 抛出的异常绝不能冒泡回游戏。游戏的调用点是
     * `semaphore.acquire(); …; randomAccessFile.getFD(); …; semaphore.release();`
     * ——**没有 try/finally**。只要这里逃出去一个异常，那个许可就永久漏掉，
     * 下载线程池最终会卡死在 acquire() 上，表现成「下载停住不动」。
     */
    private val hookErrors = java.util.concurrent.atomic.AtomicLong()

    @Volatile private var logger: ((String) -> Unit)? = null

    /** 只在第一次出错时报一句，避免把 logcat 刷满。 */
    private fun failed(where: String, t: Throwable) {
        if (hookErrors.incrementAndGet() != 1L) return
        try { logger?.invoke("下载加速：$where 出错（已忽略，下载照常）: $t") } catch (_: Throwable) {}
    }

    /**
     * 正在补同步的线程标记。补同步需要拿回真实的 fd，而取 fd 走的就是被 hook 的
     * `getFD()`，所以那一次调用必须绕过节流，否则拿到 null。
     */
    private val closing = ThreadLocal.withInitial { false }

    fun install(log: (String) -> Unit) {
        if (installed) return
        logger = log
        try {
            val getFd = RandomAccessFile::class.java.getMethod("getFD")
            XposedBridge.hookMethod(getFd, object : XC_MethodHook() {
                override fun afterHookedMethod(param: MethodHookParam) {
                    try {
                        throttle(param)
                    } catch (t: Throwable) {
                        failed("getFD 钩子", t)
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

    private fun throttle(param: MethodHookParam) {
        // 补同步时我们会自己调用 getFD()（见 hookClose），那次调用也会进到这个
        // hook 里。不做标记就会把 fd 换成 null，导致关闭前的那次 fsync 抛 NPE
        // 被吞掉，文件尾部留在页缓存。
        if (closing.get()) return
        val raf = param.thisObject as? RandomAccessFile ?: return
        if (!isDownloadFile(raf)) return

        val now = System.nanoTime()
        val previous = lastSync.get()
        if (now - previous < MIN_SYNC_INTERVAL_NANOS) {
            // 让游戏看到 null，它会跳过这次 fd.sync()。数据还在页缓存里，下一次
            // 放行的 fsync 会一起提交。
            dirty.add(raf)
            val total = skipped.incrementAndGet()
            // 第一次和之后每 5000 次各报一句，避免刷屏。
            if (total == 1L || total % 5000L == 0L) {
                logger?.invoke("下载加速：已跳过 $total 次 fsync")
            }
            param.setResult(null)
        } else {
            lastSync.set(now)
            dirty.remove(raf)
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
                try {
                    closeFixup(param)
                } catch (t: Throwable) {
                    failed("close 钩子", t)
                }
            }
        })
    }

    private fun closeFixup(param: MethodHookParam) {
        val raf = param.thisObject as? RandomAccessFile ?: return
        // 这个文件只要有过被拦掉的 sync，就得在关闭前补一次。
        if (!dirty.remove(raf)) return
        lastSync.set(System.nanoTime())
        closing.set(true)
        try {
            raf.fd.sync()
        } catch (t: Throwable) {
            // fd 已关闭或只读时同步会抛异常，忽略即可。
        } finally {
            closing.set(false)
        }
    }

    /** 结果按文件缓存；第一次遇到这个文件时才抓栈。 */
    private fun isDownloadFile(raf: RandomAccessFile): Boolean {
        verdicts[raf]?.let { return it }
        val isDownload = isDownloadCaller()
        verdicts[raf] = isDownload
        return isDownload
    }

    /**
     * 栈里出现下载类才算。用栈帧判断而不是线程名：游戏用的是匿名的
     * `ScheduledThreadPoolExecutor` 线程，没有可匹配的名字。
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
