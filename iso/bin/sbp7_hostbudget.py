#!/usr/bin/env python3
"""sbp7_hostbudget.py — 宿主侧证据预算（单次运行 + 整轮），写前预留（r8 对账口径）。

r8 与 r7 的三处差别：
1) 账本改追加式 ledger：每次 reserve 记一条 {name,class,want,got,reserve,path,t}，
   used 恒等于 sum(ledger.got)（r7 的 files 同名覆盖会让 used 与文件对账差一截）；
   files 仍保留「同名最新一条」供单场景查询，但不再用于整轮求和。
2) exhausted 是持久状态：剩余额度 <= guard 时置位；置位后只允许 terminal/cleanup
   两类继续使用 guard 内额度（最小错误/清理/结论记录），其余一律拒绝并记
   reason=exhausted。耗尽后不会因为后续 reserve 又「变回」未耗尽。
3) init --reset 需要 --new-round TOKEN：同一状态文件已用过一轮（ledger 非空或
   已有 round）时必须换新 TOKEN 才允许清零，防止重跑任务靠重置伪造额度。
"""
import argparse
import fcntl
import json
import os
import sys
import time


def now():
    return time.strftime("%Y-%m-%dT%H:%M:%S")


GUARD_CLASSES = ("terminal", "cleanup")


def _load(path, total_cap):
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
    except (OSError, ValueError):
        d = {}
    d.setdefault("total_cap", total_cap)
    d.setdefault("used", 0)
    d.setdefault("files", {})
    d.setdefault("ledger", [])
    d.setdefault("denied", [])
    d.setdefault("truncated", [])
    d.setdefault("exhausted", False)
    d.setdefault("guard", 4096)
    d.setdefault("round", "")
    d.setdefault("created", now())
    return d


def _locked(path, fn):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    lf = path + ".lock"
    fd = os.open(lf, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        return fn()
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def reserve(path, total_cap, want, cls, name, reserve=0, fpath="", guard=4096):
    """返回允许写入的字节数（可能小于 want，0 表示拒绝）。

    fpath 是最终落盘路径（相对 $Q 或绝对），写进 ledger 供 sbp8_account.py 逐文件
    对账；没有落盘路径的预留（filler 等）记 fpath=""。
    """
    # 在闭包外完成类型转换：否则 fn() 里的 want = int(want) 会把它变成局部变量。
    want = int(want)
    reserve = int(reserve)
    guard = int(guard)

    def fn():
        d = _load(path, total_cap)
        d["guard"] = guard
        # 已耗尽：只有 terminal/cleanup 能继续用 guard 区，其余直接拒绝。
        if d["exhausted"] and cls not in GUARD_CLASSES:
            rec = {"name": name, "class": cls, "want": want, "got": 0,
                   "reason": "exhausted", "t": now(), "path": fpath}
            d["denied"].append(rec)
            d["ledger"].append(dict(rec, reserve=int(reserve)))
            with open(path, "w", encoding="utf-8") as f:
                json.dump(d, f, ensure_ascii=False, indent=1, sort_keys=True)
            return 0
        left = max(0, d["total_cap"] - d["used"] - int(reserve))
        allow = max(0, min(want, left))
        d["used"] += allow
        rec = {"name": name, "class": cls, "want": want, "got": allow,
               "reserve": int(reserve), "t": now(), "path": fpath}
        d["ledger"].append(rec)
        d["files"][name] = {k: rec[k] for k in ("class", "want", "got", "t", "path")}
        if allow < want:
            bad = dict(rec, reason="host-budget-exceeded")
            (d["truncated"] if allow else d["denied"]).append(bad)
        # 常规区（cap - reserve）用尽：置 exhausted，此后非 guard 类不再放行；
        # terminal/cleanup 仍可使用 reserve 保留区（最小错误/清理/结论记录）。
        if d["total_cap"] - d["used"] - int(reserve) <= 0:
            d["exhausted"] = True
        with open(path, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False, indent=1, sort_keys=True)
        return allow
    return _locked(path, fn)


def mark(path, total_cap, cls, name, reason):
    """记录一次「不靠预算也能发生」的截断（不扣额度，只留确定原因）。"""
    def fn():
        d = _load(path, total_cap)
        d.setdefault("truncated", []).append({
            "name": name, "class": cls, "want": 0, "got": 0,
            "reason": reason, "t": now()})
        with open(path, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False, indent=1, sort_keys=True)
    _locked(path, fn)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=("init", "reserve", "status", "mark"))
    ap.add_argument("--state", required=True)
    ap.add_argument("--total-cap", type=int, default=4194304)
    ap.add_argument("--want", type=int, default=0)
    ap.add_argument("--class", dest="cls", default="misc")
    ap.add_argument("--name", default="")
    ap.add_argument("--path-out", dest="path_out", default="")
    ap.add_argument("--reserve", type=int, default=0)
    ap.add_argument("--guard", type=int, default=4096)
    ap.add_argument("--reason", default="")
    ap.add_argument("--reset", action="store_true")
    ap.add_argument("--new-round", default="")
    a = ap.parse_args()

    if a.cmd == "init":
        def fn():
            old = None
            if os.path.exists(a.state):
                try:
                    with open(a.state, encoding="utf-8") as f:
                        old = json.load(f)
                except (OSError, ValueError):
                    old = None
            if a.reset and old:
                used_round = bool(old.get("ledger")) or bool(old.get("round"))
                if used_round:
                    # 已用过一轮：必须显式给一个不同的 round token 才能清零。
                    if not a.new_round or a.new_round == old.get("round"):
                        sys.stderr.write(
                            "reset-refused:round-in-use round=%r new-round=%r used=%s\n"
                            % (old.get("round"), a.new_round, old.get("used")))
                        return 3
            if not a.reset and os.path.exists(a.state):
                return 0          # 非 reset：保留已用额度，绝不能重写清零
            d = {"total_cap": a.total_cap, "used": 0, "files": {}, "ledger": [],
                 "denied": [], "truncated": [], "exhausted": False,
                 "guard": a.guard, "round": a.new_round or "",
                 "created": now()}
            with open(a.state, "w", encoding="utf-8") as f:
                json.dump(d, f, indent=1, sort_keys=True)
            return 0
        rc = _locked(a.state, fn)
        if rc:
            sys.stderr.write("HOSTBUDGET init-refused state=%s\n" % a.state)
            return rc
        print("HOSTBUDGET init state=%s cap=%d round=%s" % (a.state, a.total_cap, a.new_round))
        return 0
    if a.cmd == "reserve":
        allow = reserve(a.state, a.total_cap, a.want, a.cls, a.name, a.reserve,
                        a.path_out, a.guard)
        print(allow)
        return 0 if allow > 0 else 3
    if a.cmd == "mark":
        mark(a.state, a.total_cap, a.cls, a.name, a.reason or "unspecified")
        print("HOSTBUDGET mark name=%s reason=%s" % (a.name, a.reason or "unspecified"))
        return 0
    d = _load(a.state, a.total_cap)
    print(json.dumps({k: d[k] for k in ("total_cap", "used", "denied", "truncated",
                                       "exhausted", "round")}, ensure_ascii=False))
    print("files=%d ledger=%d" % (len(d["files"]), len(d["ledger"])))
    return 0


if __name__ == "__main__":
    sys.exit(main())
