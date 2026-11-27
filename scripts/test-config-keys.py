#!/usr/bin/env python3
"""Flutter 与原生两侧的配置键必须对得上。

这类失配不会报错：UI 把值发过去，原生 `call.argument(...)` 读不到就用默认值，
开关看起来能拨、实际毫无作用。只能靠比对源码发现。

注意比较的是**线上键名**（如 delayMs），不是 prefs 里的存储名（delay_ms）——
两者本来就不一样，别拿存储名去比。
"""
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MAIN_ACTIVITY = ROOT / "android/app/src/main/kotlin/dev/ak/ak_loader/MainActivity.kt"
XPOSED_ENTRY = ROOT / "android/app/src/main/kotlin/dev/ak/ak_loader/XposedEntry.kt"

def dart_keys():
    text = (ROOT / "lib/main.dart").read_text()
    # 值可能是裸变量，也可能是 (_delaySec * 1000).round() 这样的表达式，
    # 所以只认键名，不限定右侧形态。
    sent = set(re.findall(r"^\s*'(\w+)':", text, re.M))
    read = set(re.findall(r"cfg\?\[\'([^\']+)\'\]", text))
    return sent, read

def kotlin_blocks():
    text = MAIN_ACTIVITY.read_text()
    config = text.split('"config" ->', 1)[1].split('"saveConfig" ->', 1)[0]
    save = text.split('"saveConfig" ->', 1)[1].split('"launch" ->', 1)[0]
    returned = set(re.findall(r'"([^"]+)" to prefs\.', config))
    accepted = set(re.findall(r'call\.argument<[^>]+>\("([^"]+)"\)', save))
    return returned, accepted

def stored_keys():
    """prefs 里真正存下来的键，以及模块侧真正读的键。"""
    main = MAIN_ACTIVITY.read_text()
    save = main.split('"saveConfig" ->', 1)[1].split('"launch" ->', 1)[0]
    written = set(re.findall(r'\.put[A-Za-z]+\("([^"]+)"', save))

    entry = XPOSED_ENTRY.read_text()
    read = set(re.findall(r'(?:flag|num)\("([^"]+)"', entry))
    return written, read


def main():
    dart_sent, dart_read = dart_keys()
    kt_returned, kt_accepted = kotlin_blocks()

    problems = []
    for k in sorted(dart_sent - kt_accepted):
        problems.append(f"Dart 发送 '{k}'，但 saveConfig 没有接收")
    for k in sorted(kt_accepted - dart_sent):
        problems.append(f"saveConfig 接收 '{k}'，但 Dart 没有发送")
    for k in sorted(kt_returned - dart_read):
        problems.append(f"config 返回 '{k}'，但 Dart 没有读取")
    for k in sorted(dart_read - kt_returned):
        problems.append(f"Dart 读取 '{k}'，但 config 没有返回")

    written, entry_read = stored_keys()
    for k in sorted(entry_read - written):
        problems.append(f"模块读取 '{k}'，但 saveConfig 从不写入（开关永远无效）")

    for p in problems:
        print(f"FAIL: {p}")
    if problems:
        return 1
    print(f"OK: 发送/接收 {len(dart_sent)} 键、返回/读取 {len(dart_read)} 键、"
          f"写入/模块读取 {len(written)} 键，全部一致")
    return 0

if __name__ == "__main__":
    sys.exit(main())
