#!/usr/bin/env python3
"""sbp7_hostwrite.py — 宿主证据的唯一写入口（检查先于写入）。

r8 在 r7 基础上只补一件事：把最终落盘路径写进预算账本（--path），
这样 sbp8_account.py 能把每个运行期文件与其写前预留逐条对上。
其余语义保持：
1. 先向宿主预算器 reserve 要写的字节，拿到额度才写；
2. 额度为 0 时不写正文，只记一条 DENIED（名字与原因进状态文件），退出码 3；
3. 被截断时正文只写允许的字节，并在尾部追加一条确定原因的 HOST-EVIDENCE-TRUNCATED；
   该提示本身按 terminal 类预留额度扣减，保证「为什么没写全」一定写得下。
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
    ap.add_argument("--class", dest="cls", default="terminal")
    ap.add_argument("--name", required=True)
    ap.add_argument("--path", required=True)
    ap.add_argument("--append", action="store_true")
    ap.add_argument("--reserve", type=int, default=0)
    ap.add_argument("--guard", type=int, default=4096)
    a = ap.parse_args()

    data = sys.stdin.buffer.read()
    if not data:
        return 0
    allow = hb.reserve(a.state, a.total_cap, len(data), a.cls, a.name, a.reserve,
                       a.path, a.guard)
    mode = "ab" if a.append else "wb"
    os.makedirs(os.path.dirname(a.path), exist_ok=True)
    if allow <= 0:
        note = ("HOST-EVIDENCE-DENIED name=%s want=%d reason=host-budget-exceeded\n"
                % (a.name, len(data)))
        if hb.reserve(a.state, a.total_cap, len(note), "terminal",
                      a.name + "#denied", 0, a.path, a.guard) >= len(note):
            with open(a.path, mode) as f:
                f.write(note.encode())
        sys.stderr.write(note)
        return 3
    note = ""
    if allow < len(data):
        note = ("HOST-EVIDENCE-TRUNCATED name=%s want=%d wrote=%d reason=host-budget-exceeded\n"
                % (a.name, len(data), allow))
        if hb.reserve(a.state, a.total_cap, len(note), "terminal",
                      a.name + "#truncated", 0, a.path, a.guard) < len(note):
            note = ""
    with open(a.path, mode) as f:
        f.write(data[:allow])
        if note:
            f.write(note.encode())
    return 0


if __name__ == "__main__":
    sys.exit(main())
