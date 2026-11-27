"""端到端演示：用本地模拟端跑完整联调脚本，并打印调度结论。

用法::

    python3 run_demo.py
"""
from __future__ import annotations

import json

from device_replay import load_profile
from transferhub.engine import HubEngine
from transferhub.sim import build_recorded_scenario


def main():
    profile = load_profile()
    bus = build_recorded_scenario(profile)
    engine = HubEngine(profile)
    for frame in bus.frames:
        engine.ingest(frame)

    print("== 等待令台账 ==")
    for row in engine.hold_book():
        print(json.dumps(row, ensure_ascii=False))

    print("\n== 转乘追踪 ==")
    for tid in engine.groups:
        print(json.dumps(engine.trace_transfer(tid), ensure_ascii=False))

    print("\n== 当前发车方案 ==")
    print(json.dumps(engine.dispatch_board_view(), ensure_ascii=False, indent=2))

    print("\n== 审计（warning/violation）==")
    for entry in engine.audits:
        if entry.level != "info":
            print(f"[{entry.level}] {entry.code}: {entry.message}")


if __name__ == "__main__":
    main()
