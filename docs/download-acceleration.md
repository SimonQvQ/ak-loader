# 资源下载加速

明日方舟在 Waydroid 里更新资源时长期只有 ~90 KB/s。这不是网络问题，也不是 Waydroid
的转发问题，而是游戏自己的下载循环每写 8 KB 就同步落盘一次，在 btrfs 上被事务提交
拖住。本模块把这个同步节奏放宽，不改游戏的下载逻辑，也不动网络。

## 证据链

### 1. 同一网络下其它下载器是正常的

用同一台机器、同一网络、同一时间，把更新清单里的文件直接抓一遍：

```console
$ python3 work/preload_update.py
219 files, 462,688,835 bytes in ~59 s   # ≈ 7.8 MB/s
```

而游戏自己下同样的数据只有 90 KB/s。差的不是带宽。

### 2. 反编译确认了同步点

游戏 2.7.81 的 `classes4.dex` 里，`com.hypergryph.download.HGDownloadFile` 有两处
完全相同的写入循环（`request()` 与 `requestPatch()`）：

```java
byte[] bArr = new byte[8192];
...
this.semaphore.acquire();
randomAccessFile.write(bArr, 0, i);
FileDescriptor fd = randomAccessFile.getFD();
if (fd != null) {
    fd.sync();          // ← 每 8 KB 一次
}
UpdateProgress(...);
this.semaphore.release();
```

`semaphore` 只保护写 + 同步这一段，同步耗时直接串行化进下载速率。

### 3. 在真实文件系统上复现出同一个数字

`/tmp` 是 tmpfs，测出来的“便宜”是假象。在游戏数据所在的 btrfs（`/dev/sda4`，
挂载点 `/home`）上重做，写入 16 MB：

| 写入方式 | 耗时 | 速率 |
|---|---|---|
| 每 8 KB 一次 `fsync` | 181.32 s | **90 KB/s** |
| 每 8 KB 写、`fsync` 每 250 ms 一次 | 0.18 s | 92,885 KB/s |
| 每 8 KB 写、完全不 `fsync` | 0.01 s | 1,381,490 KB/s |
| 64 KB 写一次、每块 `fsync` | 29.58 s | 554 KB/s |

第一行就是游戏的表现，逐位吻合。第三行说明限制完全来自 `fsync` 频率，而不是
写入大小或 Python 开销。

## 实现

`android/app/src/main/kotlin/dev/ak/ak_loader/DownloadTuning.kt`：

- hook `java.io.RandomAccessFile.getFD()`，**只**在调用栈里出现
  `com.hypergryph.download.HGDownloadFile` / `HGDownloadTask` 时节流；存档等其它
  写入路径完全不受影响。
- 250 ms 窗口内让 `getFD()` 返回 `null`，游戏自己的 `if (fd != null)` 于是跳过
  那一次 `fd.sync()`。数据仍在页缓存，下一次放行的 `fsync` 一并提交。

  这里特意**不**去 hook `FileDescriptor.sync()`：它是 `native` 方法，在 ART 上
  拦截 native 方法依赖 inline hook，跨版本不可靠。`getFD()` 是纯 Java 方法，而且
  反编译确认两处调用的返回值只用于 `sync()`，没有别的用途，所以隐藏它是安全的。
- 下载线程是匿名的 `ScheduledThreadPoolExecutor` 线程，没有可匹配的名字，所以用
  栈帧判断；判定结果按线程缓存，避免 90 MB/s 下每秒上万次抓栈。
- hook `RandomAccessFile.close()`，在关文件前补一次真正的 `fsync`。否则被节流的
  最后一段数据可能只停在页缓存，进程被杀会留下截断文件。这个补同步直接调用
  `fd.sync()`，不经过 `getFD()`，因此不受窗口限制。
- 同一线程会连续下载多个文件，所以「有没有被拦过」按文件对象记录（弱引用集合），
  每个文件在关闭前都会补一次。

界面里的「加速资源下载」开关默认开启，关掉即恢复游戏原生行为。

## 验证

```console
$ python3 scripts/test-download-tuning.py
Ran 5 tests ... OK
```

测试锁住三条不变量：高频 `fsync` 被合并、合并后文件内容仍然完整、每个文件关闭前
都有一次真正的 `fsync`。

真机验证方式：在游戏里触发一次资源更新，观察下载速度；预期从 ~90 KB/s 提升到
数 MB/s 以上（受实际带宽限制）。

下载开始后看日志，第一条 `已跳过 N 次 fsync` 会立刻出现，之后每 5000 次报一句：

```console
$ adb logcat -s LSPosed-Bridge | grep '下载加速'
[AKL] 下载加速已启用：fsync 间隔 ≥250ms
[AKL] 下载加速：已跳过 1 次 fsync
[AKL] 下载加速：已跳过 5000 次 fsync
```

这个计数是必要的：hook 装上只说明方法匹配到了，只有计数在涨才证明它真的在拦。
如果只有「已启用」而没有计数，说明下载没走 `HGDownloadFile`（比如更新的是别的
资源），或者 LSPosed 的作用域没包含游戏。

## 相关

- 黑屏（overlay / Houdini）与下载慢是两个独立问题，见
  `arknights-waydroid-toolbox` 仓库 README 的「启动后黑屏」一节。
- 游戏版本限定 2.7.81：类名或方法签名变化时 hook 会装不上，日志里会打印
  「下载加速安装失败」，不会影响游戏启动。

## 三个只有真跑才会暴露的缺陷

第一版实现看起来对，实际上是坏的。这三个都不是「写得不够优雅」，而是会让
功能失效或毁数据：

**按线程缓存判定 → 误伤存档写入。** 下载跑在 `ScheduledThreadPoolExecutor`
上，线程会复用。把「这是下载线程」记在线程上，池里的线程只要服务过一次下载，
之后所有写入的 fsync 都会被拦——包括存档。改成按 `RandomAccessFile` 判定。

**`dirty` 存在线程状态里 → 补同步漏掉。** 文件可能在 A 线程写、B 线程关。按
线程存 dirty 集合，换线程关闭时就找不到这条记录，关闭前的 fsync 直接跳过，
文件尾部留在页缓存。进程一被杀手就截断。改成全局一个弱引用集合。

**补同步自己调到了自己的 hook → 补同步从来没执行过。** `hookClose` 里写
`raf.fd.sync()`，在 Kotlin 里 `raf.fd` 就是 `getFD()`，正好是被 hook 的方法。
而此时 `lastSync` 刚被设成当前时间，窗口判定必然成立，`setResult(null)` 把 fd
换成 null，`fd.sync()` 抛 NPE 被 catch 吞掉。**每次补同步都是空操作**，等于上面
那条保护完全不存在。加线程内重入标记绕过节流。

第三个尤其隐蔽：日志正常、没有报错、下载也确实变快了，只有文件尾部会悄悄丢。
测试里把「取 fd 会再次触发 hook」这一步也复刻了，去掉守卫会有六个测试失败。

## 真机实测：90 KB/s → 9.3 MB/s

在游戏实际使用的文件系统上跑（Waydroid 的 `/data` 就是宿主 btrfs，带
`compress=zstd:1`），同样的写入序列、同样的 8 KB 块，只改 fsync 策略：

| 写入方式 | 4 MB 用时 | 吞吐 | fsync 次数 |
|---|---|---|---|
| 每 8 KB 一次（游戏原行为） | 45.37 s | **90 KB/s** | 512 |
| 250 ms 窗口内跳过，关闭前补一次 | 0.442 s | **9,260 KB/s** | 2 |

两个文件字节完全相同（4194304 B，逐字节比对一致），说明关掉的是**冗余的**
同步而不是数据。原来那 512 次 fsync 里，绝大多数都在重复提交同一批页缓存。

90 KB/s 不是网络问题，是每次 `fd.sync()` 的固定开销乘上每 8 KB 一次——
4 MB 的文件要等一分半，16 GB 的资源包在数学上就不可能下完。

## 开关为什么一直是摆设

界面上的「加速资源下载」有三处各断各的，互相掩护，所以每修一处都像好了：

1. `saveConfig` 压根没写 `fast_download`，UI 拨完就丢。
2. `config` 也没返回它，页面一重载就弹回默认的「开」。
3. 模块读的键名是 `f_fast_download`，UI 写的是 `fast_download` —— 名字都不同，
   就算前两处修好也永远命中不了默认值 `true`，表现成「关不掉」。

第 3 条最坑：日志一直显示「下载加速已启用」，看起来完全正常。真正能区分的是
把 `enabled` 设成 false——立刻打印「模块已关闭」，证明配置文件确实读到了，
只是键名对不上。现在三条路径都由 CI 里的键名一致性检查盯着。

## 钩子不能把异常还给游戏

`HGDownloadFile` 的两处 fsync 长这样（jadx 反编译 2.7.91，L332 与 L1989）：

```java
this.semaphore.acquire();
randomAccessFile.write(buf, 0, n);
FileDescriptor fd = randomAccessFile.getFD();
if (fd != null) { fd.sync(); }
this.semaphore.release();
```

两点值得记下来：

1. **游戏自己判空了**。`setResult(null)` 让它跳过那次 sync 是安全的，
   不会抛 NPE——这不是我们凑巧，是它本来就防着 fd 为空。
2. **`release()` 不在 `try/finally` 里**。所以钩子一旦向外抛异常，那个
   semaphore 许可就永久漏掉，下载线程池迟早卡死在 `acquire()` 上，
   表现成「下载停住不动」，而且看不出和 fsync 有关。

因此两个钩子都套了外层 `try/catch(Throwable)`，出错只记一次日志然后放行，
让游戏走它原本的路径。这条约束有测试盯着：`HookMustNotEscapeTests` 去掉
外层保护就会红。

## 以前快、现在慢，差的是什么

同一个文件系统、同一台机器，只改同步节奏：

| 写入方式 | 4 MB 耗时 | 速度 |
| --- | --- | --- |
| 每 8 KB fsync（游戏原本的循环） | 46.56 s | **88 KB/s** |
| 同上，但目录 `chattr +C`（关 CoW） | 43.28 s | **95 KB/s** |
| 250 ms 窗口节流 | 2.04 s（64 MB） | **32,078 KB/s** |
| 完全不等落盘 | 2.37 s（64 MB） | **27,629 KB/s** |

两个对照各自否掉了一个常见猜测：

- **不是 CoW／压缩的锅**。`chattr +C` 关掉 CoW 后只从 88 涨到 95 KB/s，
  基本没动。所以换文件系统、挪数据目录、加 `nodatacow` 都救不了。
- **不是网络**。同样 64 MB 从网络下来、不强制落盘是 27,629 KB/s。

慢的**唯一**原因是「每写 8 KB 就等一次提交」这个节奏本身：持续的流式写入被
拆成几万次独立事务，每次都要等一轮 journal／事务提交。载具是什么盘、什么
文件系统，都只是在这条串行链路上加一点或减一点。

「以前能快」的原因也在这里——快的从来不是同一条路径：

1. **老版本游戏不是这么写的**。`fd.sync()` 藏在 `new byte[8192]` 的循环里，
   是随版本才变成每块都同步的；这个循环一旦存在，任何盘都只有 ~90 KB/s。
2. 换机／换盘时若曾把数据放在非 btrfs 分区，量级也不会变——见上表第二行，
   关 CoW 只多 8%。所以「以前快」更可能是当时那条下载路径没跑这个循环，
   而不是当时的盘更快。
3. 真正能拉开两个量级的只有**同步频率**这一项。这也是为什么补丁改的是
   `getFD()` 的返回，而不是文件系统参数。

Waydroid 这边的相关事实：`/data` 不是镜像文件，而是直接落到宿主 btrfs 子卷
（`findmnt` 显示 `subvol=/@home`，`compress=zstd:1`；`images/` 下只有
`system.img` 与 `vendor.img`，没有 `data.img`）。所以游戏每 8 KB 的 fsync
确实打在 btrfs 上，实测 88 KB/s 与用户报告的 90 KB/s 对得上。
