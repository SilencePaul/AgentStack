#!/usr/bin/env python3
"""sbp7_hostcap.py — 宿主侧单次运行日志的有界写入器。

把单元输出（--pipe）从 stdin 读入，按 8KiB 块向宿主预算器预留额度后再写日志。
预算不足时停止该输出但**继续排空** stdin（避免反压把单元卡死），结束时在日志里
写一行确定原因的 LOG-TRUNCATED 记录（该记录本身从预留额度里扣，保证写得下）。
r8 起把日志路径写进账本（class=diagnostics），供逐文件对账。
"""
import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sbp7_hostbudget as hb


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--state", required=True)
    ap.add_argument("--total-cap", type=int, default=4194304)
    ap.add_argument("--run-cap", type=int, default=131072)
    ap.add_argument("--reserve", type=int, default=16384)
    ap.add_argument("--guard", type=int, default=4096)
    ap.add_argument("--log", required=True)
    ap.add_argument("--name", default="run.log")
    ap.add_argument("--class", dest="cls", default="diagnostics")
    a = ap.parse_args()

    written = dropped = 0
    fh = open(a.log, "ab", buffering=0)
    chunk = 8192
    try:
        while True:
            data = sys.stdin.buffer.read(chunk)
            if not data:
                break
            want = len(data)
            if written >= a.run_cap:
                dropped += want
                continue
            want = min(want, a.run_cap - written)
            allow = hb.reserve(a.state, a.total_cap, want, a.cls, a.name, a.reserve,
                               a.log, a.guard)
            if allow <= 0:
                dropped += len(data)
                continue
            fh.write(data[:allow])
            written += allow
            if allow < len(data):
                dropped += len(data) - allow
    except (BrokenPipeError, OSError):
        pass
    finally:
        if dropped:
            reason = ("host-run-log-cap" if written >= a.run_cap
                      else "host-budget-exceeded")
            note = ("LOG-TRUNCATED name=%s written=%d dropped=%d reason=%s\n"
                    % (a.name, written, dropped, reason))
            allow = hb.reserve(a.state, a.total_cap, len(note.encode()),
                               "terminal", a.name + "#truncated", 0, a.log, a.guard)
            if allow >= len(note.encode()):
                fh.write(note.encode())
            # 状态文件是审计的唯一依据：把这次截断与确定原因也记进去。
            hb.mark(a.state, a.total_cap, a.cls, a.name, reason)
            fh.close()
        else:
            fh.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
