#!/usr/bin/env python3
"""sbp9_account.py — 宿主证据逐文件对账（HR reviewer 试跑；静态目录/摘要账本按本试跑布局调整）。

把 root 下所有落盘文件分成五类，并逐类给出「是否被写前预留覆盖」：
  static     静态输入（bin/task-A/task-B/helper）：独立上限，不计入运行预算；
  ledger     预算账本自身（state/host-budget*.json 及其 .lock、results/host-audit.json）：
             独立上限，自引用不参与逐文件映射；
  archive    打包输出（PKG）：只记录大小，不占运行预算；
  runtime    运行期产出（control/logs/results/state/run）：必须被 ledger 的 path 覆盖；
  unaccounted runtime 中没有任何写前预留记录的路径（strict 即失败）。

输出 JSON：分类明细 + unaccounted 清单 + used==sum(ledger.got) 自检 + reserve_slack。
--strict 时以下任一成立即退出 4：静态/账本超独立上限、存在 unaccounted、
文件实际大小大于账本覆盖量（无法解释）、used != sum(got)、used > cap。
"""
import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sbp7_hostbudget as hb

STATIC_DIRS = ("bin", "src", "tools", "tools9", "cfg-src", "ctl")
ARCHIVE_DIRS = ("PKG",)


def rel(root, p):
    try:
        return os.path.relpath(p, root)
    except ValueError:
        return p


def is_ledger(relpath):
    b = os.path.basename(relpath)
    return (b.startswith("host-budget") and (b.endswith(".json") or b.endswith(".lock"))) \
        or relpath == "results/host-audit.json" \
        or (relpath.startswith("results/summary-") and relpath.endswith(".json"))


def walk(root):
    out = []
    for base, dirs, names in os.walk(root):
        for n in names:
            p = os.path.join(base, n)
            try:
                st = os.stat(p)
            except OSError:
                continue
            out.append((rel(root, p), st.st_size))
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--state", required=True)
    # 紧约束场景有独立状态文件（THB/THB2），它们的落盘同样要能逐文件对上。
    ap.add_argument("--extra-state", action="append", default=[])
    ap.add_argument("--root", required=True)
    ap.add_argument("--cap", type=int, default=4194304)
    ap.add_argument("--static-cap", type=int, default=262144)
    ap.add_argument("--ledger-cap", type=int, default=524288)
    ap.add_argument("--exclude", action="append", default=[])
    ap.add_argument("--strict", action="store_true")
    a = ap.parse_args()

    d = hb._load(a.state, a.cap)
    ledger = list(d.get("ledger", []))
    # extra-state 的账本参与逐文件覆盖与求和；它们的 used 也必须并入合计，
    # 否则「主干 used」与「全部 sum(got)」天然不等（差的就是紧约束场景那份额度）。
    used_total = int(d.get("used", 0))
    for extra in a.extra_state:
        ed = hb._load(extra, a.cap)
        ledger += ed.get("ledger", [])
        used_total += int(ed.get("used", 0))
    covered = {}
    cls_bytes = {}
    for rec in ledger:
        p = rec.get("path") or ""
        if p:
            rp = rel(a.root, p) if os.path.isabs(p) else p
            covered[rp] = covered.get(rp, 0) + int(rec.get("got", 0))
        c = rec.get("class", "misc")
        cls_bytes[c] = cls_bytes.get(c, 0) + int(rec.get("got", 0))

    files = walk(a.root)
    excl = set(a.exclude)

    def excluded(rp):
        """exclude 既可以是精确路径，也可以是目录前缀（历史轮次/冻结基线）。"""
        for e in excl:
            e = e.rstrip("/")
            if rp == e or rp.startswith(e + "/"):
                return True
        return False

    static = {"cap": a.static_cap, "files": 0, "bytes": 0, "by_dir": {}}
    ledg = {"cap": a.ledger_cap, "files": 0, "bytes": 0, "paths": []}
    archive = {"files": 0, "bytes": 0}
    runtime = {"files": 0, "bytes": 0, "ledger_files": 0, "ledger_bytes": 0,
               "unaccounted_files": 0, "unaccounted_bytes": 0,
               "unaccounted": [], "overshoot": [], "slack_bytes": 0,
               "by_dir": {}}
    for rp, size in files:
        if excluded(rp) or rp.startswith(".diagnostics") or "__pycache__" in rp.split(os.sep):
            continue
        top = rp.split(os.sep)[0]
        if top in STATIC_DIRS:
            static["files"] += 1
            static["bytes"] += size
            static["by_dir"][top] = static["by_dir"].get(top, 0) + size
            continue
        if top in ARCHIVE_DIRS:
            archive["files"] += 1
            archive["bytes"] += size
            continue
        if is_ledger(rp):
            ledg["files"] += 1
            ledg["bytes"] += size
            ledg["paths"].append(rp)
            continue
        runtime["files"] += 1
        runtime["bytes"] += size
        runtime["by_dir"][top] = runtime["by_dir"].get(top, 0) + size
        got = covered.get(rp, 0)
        if got:
            runtime["ledger_files"] += 1
            runtime["ledger_bytes"] += got
            if size <= got:
                runtime["slack_bytes"] += got - size
            else:
                runtime["overshoot"].append({"path": rp, "actual": size, "got": got})
        else:
            runtime["unaccounted_files"] += 1
            runtime["unaccounted_bytes"] += size
            runtime["unaccounted"].append({"path": rp, "bytes": size})

    used = int(d.get("used", 0))
    sum_got = sum(int(r.get("got", 0)) for r in ledger)
    out = {
        "cap": a.cap, "used": used, "used_total": used_total,
        "ledger_entries": len(ledger),
        "sum_ledger_got": sum_got, "used_eq_sum_got": used_total == sum_got,
        "used_over_cap": used_total > a.cap * (1 + len(a.extra_state)), "exhausted": bool(d.get("exhausted")),
        "denied": len(d.get("denied", [])), "truncated": len(d.get("truncated", [])),
        "static": dict(static, over_cap=static["bytes"] > a.static_cap),
        "ledger": dict(ledg, over_cap=ledg["bytes"] > a.ledger_cap),
        "archive": archive,
        "runtime": runtime,
        "by_class": cls_bytes,
        "root": a.root,
    }
    out["ok"] = (not out["static"]["over_cap"] and not out["ledger"]["over_cap"]
                 and runtime["unaccounted_files"] == 0 and not runtime["overshoot"]
                 and out["used_eq_sum_got"] and not out["used_over_cap"])
    print(json.dumps(out, ensure_ascii=False, sort_keys=True))
    if a.strict and not out["ok"]:
        return 4
    return 0


if __name__ == "__main__":
    sys.exit(main())
