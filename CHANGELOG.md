# 更新记录

## 0.7.0 — 2026-11-28

- 新增资源下载加速：游戏每写 8 KB 就调用一次 `FileDescriptor.sync()`，在 btrfs 上实测只有 90 KB/s；现在把下载线程里的同步节流到 250 ms 一次，同样的写入频率可达 90 MB/s 以上。数据仍会真正 fsync 落盘，掉电窗口最多一个间隔。
- 只在 `com.hypergryph.download.HGDownloadFile` / `HGDownloadTask` 的调用栈里生效，不影响存档等要求立即落盘的写入。
- 新增「加速资源下载」开关（默认开启），可在界面关闭后恢复游戏原生行为。

## 0.6.1 — 2026-10-23

- ARM64 执行端改用固定提交的 BNM / Dobby，移除自制行内钩子。
- 通过 ART NativeBridge 在 Waydroid x64 游戏进程中加载 guest，无需改系统镜像。
- 完成一键结算、费用回填、生命保护、倍速、路线停滞、失败改胜利和对敌最终伤害倍率。
- 通过演习逐项检查、治疗 / 敌方伤害排除及全开组合；一键结算另获用户实战确认。
- 适配当前游戏 Class 布局与 20 字节 ObscuredInt，限定游戏版本为 2.7.81。
- 增加 Q32.32 特殊值与饱和处理、Dobby ADRP 夹具和主机策略测试。
- 更新 ZOOT 图标，提供 SVG、生成器、旧版与自适应 / 单色 Android 图标。
- 完整开放界面、加载链路、执行端、依赖补丁、测试与参考记录；整理格式、构建、贡献和依赖文档。

历史版本见 [GitHub Releases](https://github.com/SimonQvQ/ak-loader/releases)。早期实验报告保留在 `docs/`，其失败结论不代表当前版本。
