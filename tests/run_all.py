# -*- coding: utf-8 -*-
"""一键运行 tests/ 下的全部后端自测。

用法：
    python tests/run_all.py
"""
import os
import shutil
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))


def main() -> int:
    tests = sorted(f for f in os.listdir(HERE)
                   if f.startswith("test_") and f.endswith(".py"))
    if not tests:
        print("没有找到测试文件")
        return 1
    failed = []
    for name in tests:
        print(f"\n===== {name} =====")
        result = subprocess.run([sys.executable, os.path.join(HERE, name)])
        if result.returncode != 0:
            failed.append(name)

    js_test = os.path.join(HERE, "test_starmap_renderer.js")
    node = shutil.which("node")
    if node and os.path.exists(js_test):
        print("\n===== test_starmap_renderer.js =====")
        result = subprocess.run([node, js_test])
        if result.returncode != 0:
            failed.append("test_starmap_renderer.js")
    else:
        print("\n(skip Node renderer test: node not found / test missing)")

    print("\n" + "=" * 44)
    if failed:
        print(f"FAILED: {len(failed)} -> {', '.join(failed)}")
        return 1
    print(f"ALL PASSED: {len(tests)} Python + renderer")
    return 0


if __name__ == "__main__":
    sys.exit(main())
