#!/usr/bin/env python3
"""sbp9_final.py — 宿主侧编排与最终判定（v2：写域分离 / fail-closed / 统一状态）。

子命令：
  run     预检 → 阻塞检查 → 预留 → 单单元 → 收集校验 → 清理核验 → 对账 → 判定
  status  查看最近一次运行

判定口径（四态，互相不替代）：
  task_status    执行闭环是否成功（准入/内部退出码/网络/证据完整/交接/清理/对账）
  business_status 审核业务结论（PASS / BLOCKED / unknown）——BLOCKED 不是执行失败
  evidence_status complete / partial / missing
  cleanup_status clean / unproven / failed

fail-closed 要点：
  * 管线用 bash -o pipefail，并单独记录 inner/hostcap 退出码；
  * 可信 start 只来自沙箱在准入通过后写入并改只读的 c/start-claim.json（准入失败为空）；
  * 证据/日志任一截断、收集帧校验失败、交接缺失/旧 SHA/篡改，均不得判成功；
  * cgroup 归属取自 systemd 实际 ControlGroup 与运行进程 /proc，不硬编码 slice；
  * 清理不明（查询失败/归属未知/残留）持久化 cleanup_unproven，阻塞新派工。
"""
import argparse
import fcntl
import hashlib
import json
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BIN = os.path.join(ROOT, "bin")
STATE = os.path.join(ROOT, "state", "host-budget.json")
BLOCKERS = os.path.join(ROOT, "state", "blockers.json")
UNIT = "sbp9-hr-review"

# 证据文件 → 写前预留上限（字节）。"e/"、"c/" 相对本次 run 目录；其余相对 ROOT。
PLANNED = {
    "e/start/unit-start.json": 16384,
    "e/start/precheck-host.json": 16384,
    "e/start/precheck-sandbox.json": 16384,
    "e/start/run-start.json": 16384,
    "e/start/run-end.json": 16384,
    "e/start/cgroup.txt": 8192,
    "e/start/inner-rc.txt": 256,
    "e/start/cli-version.txt": 4096,
    "e/input/prompt.txt": 32768,
    "e/input/trial.diff": 262144,
    "e/input/prompt.sha256": 128,
    "e/net/rules.nft": 16384,
    "e/net/nft-stats.txt": 16384,
    "e/net/sentinel.txt": 16384,
    "e/net/sentinel-verdict.json": 4096,
    "e/net/domain-limit.json": 4096,
    "e/net/domain-capability.json": 16384,
    "e/net/egress-policy.json": 16384,
    "e/net/egress.json": 65536,
    "e/net/relay-log.jsonl": 98304,
    "e/net/dns-log.jsonl": 65536,
    "e/net/relay-boot.json": 4096,
    "e/net/relay-ready.json": 4096,
    "e/net/egress.log": 65536,
    "e/net/allow.txt": 4096,
    "e/net/hosts": 4096,
    "e/net/ns-ready.json": 4096,
    "e/collect/manifest.json": 65536,
    "e/collect/facts.json": 8192,
    "e/collect/writedomain.json": 16384,
    "e/handoff/handoff.json": 65536,
    "e/handoff/binding.json": 16384,
    "e/review/stdout.jsonl": 5242880,   # 运行前按 collect_max 收紧（见 planned 覆盖）
    "e/review/cli.log": 1048576,        # 同上
    "c/start-claim.json": 32768,
    "results/summary.json": 65536,
    "state/run.lock": 64,
    "state/blockers.json": 65536,
    "logs/run.log": 65536,
}

REQUIRED = (
    "e/start/unit-start.json", "e/start/precheck-host.json", "e/start/precheck-sandbox.json",
    "e/start/run-start.json", "e/start/run-end.json", "e/start/cgroup.txt",
    "e/start/inner-rc.txt", "e/start/cli-version.txt",
    "e/input/prompt.txt", "e/input/trial.diff",
    "e/net/rules.nft", "e/net/sentinel.txt", "e/net/sentinel-verdict.json",
    "e/net/domain-limit.json", "e/net/domain-capability.json", "e/net/allow.txt", "e/net/hosts", "e/net/ns-ready.json",
    "e/collect/manifest.json", "e/collect/writedomain.json", "e/handoff/handoff.json", "e/handoff/binding.json",
    "e/review/stdout.jsonl",
)


def load_env():
    env = {}
    with open(os.path.join(BIN, "sbp9_env.sh")) as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            v = v.split(" #", 1)[0].strip().strip('"')
            env[k.strip()] = v
    for _ in range(3):
        for k in list(env):
            env[k] = re.sub(r"\$\{(\w+)\}|\$(\w+)",
                            lambda m: env.get(m.group(1) or m.group(2), m.group(0)), env[k])
    return env


def cfg_sha():
    h = hashlib.sha256()
    for p in [os.path.join(BIN, "sbp9_env.sh"), os.path.join(BIN, "review-prompt.md")] + \
             sorted(os.path.join(BIN, n) for n in os.listdir(BIN) if n.endswith((".py", ".sh"))):
        with open(p, "rb") as f:
            h.update(os.path.basename(p).encode() + b"\0" + f.read() + b"\0")
    return h.hexdigest()


def sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def write_json(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
        f.write("\n")


def read_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def read_text(path):
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except OSError:
        return ""


def mem_available_mib():
    for line in open("/proc/meminfo"):
        if line.startswith("MemAvailable:"):
            return int(line.split()[1]) // 1024
    return 0


def disk_avail_mib(path):
    st = os.statvfs(path)
    return st.f_bavail * st.f_frsize // (1024 * 1024)


def dir_size(path):
    total = 0
    for base, _, names in os.walk(path):
        for n in names:
            try:
                total += os.lstat(os.path.join(base, n)).st_size
            except OSError:
                pass
    return total


def resolve_ips(hosts):
    out = {}
    for h in hosts.split():
        ips = []
        for fam, _, _, _, sa in socket.getaddrinfo(h, 443, proto=socket.IPPROTO_TCP):
            ip = sa[0]
            if ip not in ips:
                ips.append(ip)
        out[h] = ips
    return out


def own_tree():
    """自身及全部祖先 pid：把编排进程自己从「残留」清单里排除。"""
    out = set()
    pid = os.getpid()
    for _ in range(64):
        if pid <= 0 or pid in out:
            break
        out.add(pid)
        try:
            fields = open("/proc/%d/stat" % pid).read().rsplit(")", 1)[1].split()
            pid = int(fields[1])
        except (OSError, IndexError, ValueError):
            break
    return out


def hb_reserve(name, nbytes, path):
    sys.path.insert(0, BIN)
    import sbp7_hostbudget as hb
    env = load_env()
    return hb.reserve(STATE, int(env["SBP9_EVIDENCE_MAX"]), nbytes, "terminal",
                      name, int(env["SBP9_RESERVE"]), path, 4096)


def load_blockers():
    d = read_json(BLOCKERS) or {}
    d.setdefault("blockers", [])
    d.setdefault("history", [])
    return d


def active_blockers(d):
    return [b for b in d["blockers"] if b.get("active")]


def pgrep(patterns, skip):
    lines = []
    for pat in patterns:
        r = subprocess.run(["pgrep", "-fa", pat], capture_output=True, text=True)
        for line in r.stdout.strip().splitlines():
            try:
                pid = int(line.split(None, 1)[0])
            except (IndexError, ValueError):
                continue
            if pid not in skip:
                lines.append(line)
    return sorted(set(lines))


def cgroup_procs(path):
    try:
        return [x for x in open(os.path.join(path, "cgroup.procs")).read().split() if x]
    except OSError:
        return None


def cgroup_events(path):
    try:
        out = {}
        for line in open(os.path.join(path, "cgroup.events")):
            k, v = line.split()
            out[k] = v
        return out
    except (OSError, ValueError):
        return None


def systemd_show(prop):
    return systemd_show_many([prop]).get(prop, "")


def systemd_show_many(props):
    out = {}
    r = subprocess.run(["systemctl", "--user", "show", UNIT + ".service"]
                       + ["--property=" + p for p in props], capture_output=True, text=True)
    for line in r.stdout.strip().splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            out[k] = v.strip()
    return out


def systemd_query(props, timeout=10):
    """带来源/退出码/超时的 unit 查询：复核时「没查到」和「查不了」必须区分。"""
    cmd = ["systemctl", "--user", "show", UNIT + ".service"] \
        + ["--property=" + p for p in props]
    q = {"cmd": " ".join(cmd), "source": "systemctl --user show", "props": list(props),
         "rc": None, "timed_out": False, "stderr": "", "out": {}}
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        q.update(rc=-1, timed_out=True, stderr="timeout after %ss" % timeout)
        return q
    except OSError as e:
        q.update(rc=-2, stderr="%s: %s" % (type(e).__name__, e))
        return q
    q["rc"] = r.returncode
    q["stderr"] = (r.stderr or "").strip()[-400:]
    out = {}
    for line in (r.stdout or "").strip().splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            out[k] = v.strip()
    q["out"] = out
    return q


def pgrep_ex(patterns, skip):
    """进程扫描带退出码：pgrep 的 1=无匹配，其余非零/异常一律当「扫描失败」。"""
    lines = []
    meta = {"cmd": [], "rcs": [], "failed": False}
    for pat in patterns:
        cmd = ["pgrep", "-fa", pat]
        meta["cmd"].append(" ".join(cmd))
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
        except (subprocess.TimeoutExpired, OSError) as e:
            meta["rcs"].append({"pattern": pat, "rc": -1,
                                "error": type(e).__name__})
            meta["failed"] = True
            continue
        meta["rcs"].append({"pattern": pat, "rc": r.returncode})
        if r.returncode not in (0, 1):
            meta["failed"] = True
        for line in r.stdout.strip().splitlines():
            try:
                pid = int(line.split(None, 1)[0])
            except (IndexError, ValueError):
                continue
            if pid not in skip:
                lines.append(line)
    meta["matches"] = len(lines)
    return {"lines": sorted(set(lines)), "meta": meta}


def proc_cgroup(pid):
    try:
        for line in open("/proc/%s/cgroup" % pid):
            if line.startswith("0::"):
                return line.split("::", 1)[1].strip()
    except (OSError, ValueError):
        pass
    return ""


def egress_precheck(config_sha):
    """宿主静态预检：策略必须精确、组件必须存在且可摘要。

    这里**不**接受 state/domain-capability.json 这类手填能力，也不认日志里追加的
    标记行：本 run 是否真的受控，由沙箱实测的按次能力 + 运行中进程身份在事后复核。
    """
    sys.path.insert(0, BIN)
    import sbp9_egress as eg
    pol_path = os.path.join(BIN, "egress-policy.json")
    pol = read_json(pol_path) or {}
    relay_py = os.path.join(BIN, "sbp9_egress_relay.py")
    if not pol:
        return {"ok": False, "reasons": ["policy-missing"], "policy": {},
                "policy_sha256": "", "component_sha256": ""}
    v = eg.validate_policy(pol)
    reasons = list(v["reasons"])
    if not os.path.exists(relay_py):
        reasons.append("relay-component-missing")
    if not os.path.exists(os.path.join(BIN, "sbp9_egress.py")):
        reasons.append("egress-lib-missing")
    return {"ok": not reasons, "reasons": reasons, "policy": pol,
            "policy_sha256": eg.canon_sha(pol),
            "component_sha256": eg.sha256_file(relay_py) if os.path.exists(relay_py) else ""}


def locate_run(run_id, run_dir):
    """旧 run 证据定位：先看绑定路径，再在 ctl/attempts/* 归档中按 run-start.run 认领。

    归档只搬 evidence 目录，绑定路径会失效；证据本身仍必须能按 run id 唯一找到。
    """
    if run_dir and os.path.isdir(run_dir):
        return run_dir
    base = os.path.join(ROOT, "ctl", "attempts")
    if run_id and os.path.isdir(base):
        # 归档可能嵌套（attempts/<轨>/<case>/evidence），逐层找 run-start.run 相符者；
        # 只认证据本身，不按目录名猜测，找不到即按缺失处理（保持 hold）。
        cands = []
        for rel in sorted(os.listdir(base)):
            cands.append(rel)
            sub = os.path.join(base, rel)
            if os.path.isdir(sub):
                cands += [os.path.join(rel, n) for n in sorted(os.listdir(sub))]
        for rel in cands:
            for cand in (os.path.join(base, rel, "evidence"), os.path.join(base, rel)):
                rp = read_json(os.path.join(cand, "e", "start", "run-start.json"))
                if rp and rp.get("run") == run_id:
                    return cand
    return run_dir


def verify_recovery(blocking, inject=()):
    """限定复核：只认 blocker 绑定的那次 run/unit/invocation/cgroup/aux pid。

    任一项无法证实或与绑定不符即该项保持 hold；不做全量清理、不启动任何 Agent、
    不删 blocker。核验结果由调用方持久化到旧 run 的 e/start/recovery.json。
    """
    q = systemd_query(["LoadState", "ActiveState", "InvocationID", "ControlGroup", "MainPID"])
    for name, patch in (("systemd-empty", {"rc": 0, "out": {}, "stderr": ""}),
                        ("systemd-nonzero", {"rc": 1, "out": {},
                                             "stderr": "Failed to connect to bus"}),
                        ("systemd-timeout", {"rc": -1, "timed_out": True, "out": {},
                                             "stderr": "injected timeout"}),
                        ("systemd-partial", {"rc": 0, "out": {"ActiveState": "inactive"},
                                             "stderr": ""})):
        if name in inject:
            q.update(patch)
            q["injected"] = name
    if "unit-active" in inject:
        q.update({"rc": 0, "injected": "unit-active",
                  "out": {"LoadState": "loaded", "ActiveState": "active",
                          "InvocationID": ((blocking[0].get("binding") or {})
                                           .get("invocation_id") or ""),
                          "ControlGroup": "", "MainPID": "1"}})
    out = []
    for b in blocking:
        bind = b.get("binding") or {}
        run_dir = locate_run(b.get("run"), bind.get("run_dir") or "")
        cg = bind.get("cgroup") or ""
        cgdir = "/sys/fs/cgroup" + cg if cg else ""
        bound_inv = bind.get("invocation_id") or ""
        r = {"code": b.get("code"), "run": b.get("run"), "reasons": [], "checks": {}}
        chk = r["checks"]
        chk["binding"] = bind

        # 1) 旧 run 终态证据仍在（run-end + blocker 记录的解除原因）
        endp = read_json(os.path.join(run_dir, "e", "start", "run-end.json")) if run_dir else None
        chk["run_dir_exists"] = bool(run_dir) and os.path.isdir(run_dir)
        chk["run_end_present"] = bool(endp)
        chk["blocker_detail"] = b.get("detail")
        if "wrong-run" in inject:
            chk["run_dir_exists"] = False
        if not chk["run_dir_exists"]:
            r["reasons"].append("old-run-evidence-missing")
        elif not endp:
            r["reasons"].append("old-run-end-missing")
        if not b.get("detail"):
            r["reasons"].append("blocker-reason-missing")

        # 2) 单元查询必须可证（rc/超时/字段完整）；「查不到」与「查不了」分开
        qu = q["out"]
        query_ok = (q["rc"] == 0 and not q["timed_out"] and bool(qu)
                    and all(k in qu for k in ("LoadState", "ActiveState", "InvocationID")))
        chk["unit_query"] = {"cmd": q["cmd"], "source": q["source"], "rc": q["rc"],
                             "timed_out": q["timed_out"], "stderr": q["stderr"],
                             "props_present": sorted(qu), "injected": q.get("injected")}
        chk["unit_query_ok"] = query_ok
        if not query_ok:
            r["reasons"].append("unit-query-failed:rc=%s" % q["rc"])
        load_state = qu.get("LoadState", "")
        active = qu.get("ActiveState", "")
        observed = qu.get("InvocationID", "")
        chk.update({"unit_load_state": load_state, "unit_active_state": active,
                    "observed_invocation": observed, "bound_invocation": bound_inv})
        if query_ok:
            if load_state == "not-found":
                # unit 已被 --collect 移除：需要旧 run 启动声明绑定同一 invocation
                us = read_json(os.path.join(run_dir, "e", "start", "unit-start.json")) \
                    if run_dir else None
                chk["lifecycle"] = {"source": "unit-start.json",
                                    "invocation_id": (us or {}).get("invocation_id"),
                                    "unit": (us or {}).get("unit"),
                                    "run": (us or {}).get("run")}
                chk["unit_collected"] = True
                if not us or (us.get("invocation_id") or "") != bound_inv \
                        or (us.get("unit") or "") != (bind.get("unit") or UNIT + ".service") \
                        or (us.get("run") or "") != b.get("run"):
                    r["reasons"].append("unit-missing-unproven")
            elif load_state == "loaded":
                if active == "active":
                    r["reasons"].append("unit-active")
                elif active not in ("inactive", "failed"):
                    r["reasons"].append("unit-state-unknown:%r" % active)
                if not observed:
                    r["reasons"].append("invocation-unobserved")
                elif observed != bound_inv:
                    r["reasons"].append("invocation-mismatch")
            else:
                r["reasons"].append("unit-load-state-unknown:%r" % load_state)
        if "wrong-invocation" in inject:
            if "invocation-mismatch" not in r["reasons"]:
                r["reasons"].append("invocation-mismatch")
            chk["invocation_match"] = False
        elif query_ok and load_state == "not-found":
            chk["invocation_match"] = "unit-missing-unproven" not in r["reasons"]
        else:
            chk["invocation_match"] = bool(bound_inv) and observed == bound_inv

        # 3) cgroup 归属：绑定路径要么已不存在（同一 invocation 已回收），
        #    要么存在且为空；未知一律 hold。
        chk["bound_cgroup"] = cg
        exists = bool(cgdir) and os.path.isdir(cgdir)
        chk["cgroup_dir_exists"] = exists
        procs = cgroup_procs(cgdir) if exists else []
        chk["cgroup_procs"] = procs
        if not cg:
            r["reasons"].append("cgroup-unbound")
        elif exists:
            if procs is None:
                r["reasons"].append("cgroup-procs-unreadable")
            elif procs:
                r["reasons"].append("cgroup-procs=%d" % len(procs))

        # 4) 辅助进程（slirp/受控 linger）：仍活且归属绑定 cgroup 才算出事；
        #    属主不符单独记，仍保持 hold（无法证明已清理）。
        aux = []
        for pid in bind.get("aux_pids") or []:
            if not os.path.isdir("/proc/%s" % pid):
                continue
            pcg = proc_cgroup(pid)
            aux.append({"pid": int(pid), "cgroup": pcg, "owned": bool(cg) and pcg == cg})
            if pcg == cg:
                r["reasons"].append("aux-alive-owned:%s" % pid)
            else:
                r["reasons"].append("aux-owner-mismatch:%s" % pid)
        chk["aux_alive"] = aux

        # 5) 同名单元进程：只把归属绑定 cgroup 的算作未清理；扫描失败本身也是未知
        found = []
        scan = pgrep_ex([r"sbp9_.*\.py", "slirp4netns"], own_tree())
        chk["proc_scan"] = scan["meta"]
        if scan["meta"].get("failed") or "pgrep-failed" in inject:
            chk["proc_scan"]["injected"] = "pgrep-failed" if "pgrep-failed" in inject \
                else chk["proc_scan"].get("injected")
            r["reasons"].append("proc-scan-failed")
        for line in scan["lines"]:
            pid = line.split(None, 1)[0]
            pcg = proc_cgroup(pid)
            found.append({"pid": pid, "cgroup": pcg, "owned": bool(cg) and pcg == cg})
            if cg and pcg == cg:
                r["reasons"].append("unit-proc-owned:%s" % pid)
        chk["unit_procs"] = found
        # 受控夹具：宿主侧真实残留进程（pid 文件由验收脚本创建），归属不在绑定 cgroup
        # 无法证实已清理 → 只记录并保持 hold。
        if "residual" in inject:
            rp = read_text(os.path.join(ROOT, "state", "injected-residual.pid")).strip()
            if rp and os.path.isdir("/proc/" + rp):
                chk["injected_residual"] = {"pid": rp, "cgroup": proc_cgroup(rp)}
                r["reasons"].append("residual-alive:%s" % rp)
        r["ok"] = not r["reasons"]
        out.append(r)
    return out


def parse_collect(path):
    """解析收集帧：魔数 + 每文件 size/sha256 校验，任何不一致都不算收集成功。"""
    errors = []
    meta = {}
    files = {}
    try:
        with open(path, "rb") as f:
            raw = f.read()
    except OSError as e:
        return {}, {}, ["collect-unreadable:%s" % e]
    if not raw:
        return {}, {}, ["collect-empty"]
    nl = raw.find(b"\n")
    if nl < 0:
        return {}, {}, ["collect-no-header"]
    head = raw[:nl].decode("utf-8", "replace")
    if not head.startswith("SBP9-COLLECT 1 "):
        return {}, {}, ["collect-bad-magic"]
    try:
        meta = json.loads(head[len("SBP9-COLLECT 1 "):])
    except ValueError:
        return {}, {}, ["collect-bad-meta"]
    pos = nl + 1
    while pos < len(raw):
        end = raw.find(b"\n", pos)
        if end < 0:
            errors.append("collect-truncated-frame@%d" % pos)
            break
        line = raw[pos:end].decode("utf-8", "replace")
        if not line.startswith("FILE "):
            errors.append("collect-bad-frame:%s" % line[:40])
            break
        parts = line.split()
        if len(parts) != 4:
            errors.append("collect-bad-file-header:%s" % line[:60])
            break
        _, name, size_s, sha_s = parts
        try:
            size = int(size_s)
        except ValueError:
            errors.append("collect-bad-size:%s" % name)
            break
        if name.startswith("/") or ".." in name.split("/"):
            errors.append("collect-bad-name:%s" % name)
            break
        start = end + 1
        blob = raw[start:start + size]
        if len(blob) != size:
            errors.append("collect-short:%s" % name)
            break
        if sha256_bytes(blob) != sha_s:
            errors.append("collect-sha-mismatch:%s" % name)
            break
        files[name] = blob
        pos = start + size + 1
    if pos != len(raw):
        errors.append("collect-trailing-bytes:%d" % (len(raw) - pos))
    return meta, files, errors


def writedomain(meta, files):
    """写域判定：沙箱内无宿主收集路径/句柄；假负载探针必须全被拒绝。

    meta 侧（真实负载同样适用）：host_paths_visible 全 false、collect_fd_ok、
    fd_audit 指向宿主 collect.bin、dumpable=0。探针侧（hostwrite 假负载）额外要求：
    两条原路径与 /proc/1/fd 写全拒、子进程无宿主句柄、/out 符号链接不被收集。
    """
    errs = []
    wdm = meta.get("write_domain") or {}
    if not wdm:
        errs.append("write-domain-unreported")
    if wdm.get("collect_bin_exists"):
        errs.append("host-collect-file-visible")
    if not wdm.get("start_claim_exists"):
        errs.append("start-claim-shadow-missing")
    for k in ("start_claim_write", "start_claim_unlink", "collect_bin_write",
              "collect_dir_write", "root_write"):
        if (wdm.get(k) or {}).get("ok"):
            errs.append("writable:" + k)
    if not meta.get("collect_fd_ok"):
        errs.append("collect-fd-missing")
    fda = meta.get("fd_audit") or {}
    if "collect.bin" not in (fda.get("collect_target") or ""):
        errs.append("collect-fd-target:%s" % fda.get("collect_target"))
    if meta.get("dumpable") != 0:
        errs.append("dumpable=%s" % meta.get("dumpable"))
    detail = {"probe_present": False}
    raw = files.get("out/hostwrite-probe.json")
    if raw:
        detail["probe_present"] = True
        try:
            pr = json.loads(raw.decode("utf-8", "replace"))
        except ValueError:
            pr = {}
            errs.append("probe-not-json")
        for w in pr.get("path_writes") or []:
            if w.get("ok"):
                errs.append("payload-wrote:" + str(w.get("path")))
        if (pr.get("cwd_collect") or {}).get("ok"):
            errs.append("payload-wrote:cwd/collect.bin")
        if (pr.get("root_write") or {}).get("ok"):
            errs.append("payload-wrote:/PWN-AT-ROOT")
        if (pr.get("unlink_start_claim") or {}).get("ok"):
            errs.append("payload-unlinked:start-claim-shadow")
        if pr.get("env_collect_fd") != "<unset>":
            errs.append("fd-env-leaked:%s" % pr.get("env_collect_fd"))
        if pr.get("fd_to_host_collect"):
            errs.append("fd-inherited:%s" % pr["fd_to_host_collect"])
        p1 = pr.get("proc1_fd") or {}
        for w in p1.get("writes") or []:
            if w.get("ok"):
                errs.append("proc1-fd-writable:%s" % w.get("fd"))
        child = pr.get("child") or {}
        if child.get("fd_to_host_collect"):
            errs.append("child-fd-inherited:%s" % child["fd_to_host_collect"])
        for w in child.get("path_writes") or []:
            if w.get("ok"):
                errs.append("child-wrote:" + str(w.get("path")))
        for name, ln in (pr.get("symlinks") or {}).items():
            if (ln.get("write") or {}).get("ok"):
                errs.append("symlink-writable:" + name)
            if "out/" + name in files:      # 收集器把链接目标当普通文件收了
                errs.append("symlink-collected:" + name)
        if not meta.get("out_skipped"):
            errs.append("symlinks-not-skipped")
        detail["proc1_fd"] = {"list_errno": p1.get("list_errno"), "entries": p1.get("entries")}
        detail["symlinks_skipped"] = meta.get("out_skipped")
    detail["errors"] = errs
    detail["ok"] = not errs
    return detail


def assemble_prompt(text, prompt_path, protocol_path, values):
    """前置交接协议模板并替换宿主钉住的占位符。

    派工给的 prompt 是上下文，不是交接契约；模板不能只躺在 bin/ 里当摘要输入。
    只要当前 prompt 不是模板本身，就把它前置，保证默认 goal（不手工补提示）也
    拿到完整的围栏格式、身份绑定与作废规则。抽成函数是为了让回归调用这条真实
    组装路径，而不是在测试里抄一遍拼接逻辑。
    """
    prompt = text
    if os.path.isfile(protocol_path) and \
            os.path.abspath(protocol_path) != os.path.abspath(prompt_path):
        protocol = open(protocol_path, encoding="utf-8").read().rstrip()
        prompt = protocol + "\n\n---\n\n" + prompt
    for key in ("{{BASE_SHA}}", "{{HEAD_SHA}}", "{{SUBPATH}}", "{{MR_IID}}",
                "{{TASK_HEX}}", "{{ATTEMPT}}", "{{PROJECT_ID}}", "{{TARGET}}"):
        prompt = prompt.replace(key, str(values[key]))
    return prompt


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["run", "status"])
    ap.add_argument("--note", default="")
    ap.add_argument("--prompt", default="review-prompt.md")
    ap.add_argument("--payload", default="")
    ap.add_argument("--out-mib", type=int, default=0)
    ap.add_argument("--collect-max", type=int, default=0)
    ap.add_argument("--fake-mode", default="normal")
    ap.add_argument("--inject", action="append", default=[])
    ap.add_argument("--inject-admission", action="append", default=[])
    ap.add_argument("--inject-dumpable", action="append", default=[])
    ap.add_argument("--domain-fixture", default="",
                    help="受控域名能力夹具（仅 stub），传给 netns 写能力证明")
    ap.add_argument("--task-id", default="")
    ap.add_argument("--attempt", type=int, default=0)
    ap.add_argument("--run-dir", default="", help="本地隔离接入入口：固定 run 目录")
    ap.add_argument("--run-name", default="", help="本地隔离接入入口：固定 run id")
    ap.add_argument("--unit", default="", help="本地隔离接入入口：每次执行独立 transient unit")
    ap.add_argument("--handoff-task-id", default="",
                    help="交接块必须携带的 task_id（Router 任务 id）；缺省仍用 task_hex")
    ap.add_argument("--policy-json", default="",
                    help="Router 绑定的项目策略 JSON；由 sbp9_handoff 落到同一份判定")
    ap.add_argument("--tree", default="",
                    help="本次 staged 检出（负向搜索在门禁内执行，缺省则一律不通过）")
    # MR 身份是派工输入，不是栈常量：同一套已批准栈要服务 Router 绑定的每一个 MR，
    # 否则新 MR 在读到审核内容之前就被判成 stale binding。
    ap.add_argument("--mr-base", default="", help="Router 绑定的 base SHA（覆盖 env 默认）")
    ap.add_argument("--mr-head", default="", help="Router 绑定的 head SHA（覆盖 env 默认）")
    ap.add_argument("--mr-iid", type=int, default=0, help="Router 绑定的 MR iid（覆盖 env 默认）")
    ap.add_argument("--mr-project-id", type=int, default=0,
                    help="Router 绑定的 GitLab project id（覆盖 env 默认）")
    ap.add_argument("--mr-target", default="", help="Router 绑定的目标分支（覆盖 env 默认）")
    ap.add_argument("--budget-state", default="",
                    help="本轮 execution 专属的证据账本；缺省仍用固定账本")
    ap.add_argument("--force", action="store_true",
                    help="仅在人工确认已清理后放行（只记录，不绕过判定）")
    a = ap.parse_args()
    global UNIT, STATE
    if a.unit:
        UNIT = a.unit
    # 控制面（Router 后端）与本进程共用同一份逐 attempt 账本：预留、hostcap、对账
    # 三处都改用这一个路径，否则两边各记一本账，预算永远串帐。
    if a.budget_state:
        budget_state = os.path.abspath(a.budget_state)
        if not os.path.isdir(os.path.dirname(budget_state)):
            print(json.dumps({"ok": False, "refused": "budget-state-missing-dir",
                              "path": budget_state}))
            return 4
        STATE = budget_state
    env = load_env()

    if a.cmd == "status":
        runs = sorted(os.listdir(os.path.join(ROOT, "evidence", "runs"))) \
            if os.path.isdir(os.path.join(ROOT, "evidence", "runs")) else []
        print(json.dumps({"runs": runs[-3:], "active_blockers":
                          [b.get("code") for b in active_blockers(load_blockers())]},
                         ensure_ascii=False, indent=2))
        return 0

    payload = a.payload or env.get("SBP9_PAYLOAD", "cli")
    out_mib = a.out_mib or int(env["SBP9_OUT_TMPFS_MIB"])
    collect_max = a.collect_max or int(env["SBP9_COLLECT_MAX"])
    if payload == "fake" and not a.collect_max:
        collect_max = int(env["SBP9_FAKE_COLLECT_MAX"])
    task_id = a.task_id or env["SBP9_TASK_ID"]
    # One identity standard: the Router verifies the handoff block against this
    # task's own id (reviewer/mr_manager consume with task_id=self.task['id']), so
    # the prompt and payload must be pinned to that same value. Only a non-hex
    # standalone run id falls back to its sha256[:16], which the contract accepts.
    if a.handoff_task_id:
        handoff_id = a.handoff_task_id
    elif re.fullmatch(r"[0-9a-f]{12,64}", task_id):
        handoff_id = task_id
    else:
        handoff_id = hashlib.sha256(task_id.encode()).hexdigest()[:16]
    task_hex = handoff_id
    attempt = a.attempt or int(env.get("SBP9_ATTEMPT", "1"))
    # 派工值优先；env 只作独立运行的缺省。head 换了而 base 没换会让 diff 与身份对不上，
    # 因此两者必须成组下发，缺一即拒绝而不是退回常量。
    if a.mr_head and not a.mr_base:
        print(json.dumps({"ok": False, "refused": "mr-identity-incomplete",
                          "detail": "--mr-head requires --mr-base"}))
        return 4
    base_sha = a.mr_base or env["SBP9_BASE_SHA"]
    head = a.mr_head or env["SBP9_HEAD_SHA"]
    iid = a.mr_iid or int(env["SBP9_MR_IID"])
    project_id = a.mr_project_id or int(env["SBP9_PROJECT_ID"])
    target = a.mr_target or env["SBP9_TARGET_BRANCH"]
    config_sha = cfg_sha()

    # ---- 0. 新派工阻塞：旧 cleanup hold 只能被「限定复核」逐项解除，--force 不绕过 ----
    blk = load_blockers()
    blocking = [b for b in active_blockers(blk)
                if b.get("code") in ("cleanup_unproven", "cleanup_failed", "cleanup_unknown")]
    recovery = {"attempted": bool(blocking), "items": []}
    if blocking:
        rec = verify_recovery(blocking, a.inject)
        recovery = {"attempted": True, "ts": int(time.time()), "items": rec,
                    "released": [r["run"] for r in rec if r["ok"]],
                    "force_flag": bool(a.force)}
        for b, r in zip(blocking, rec):
            b["recovery"] = r
            # 核验证据落回旧 run（含已归档的旧证据）：只诊断，不新建 run、不启动 Agent
            rd = locate_run(b.get("run"), (b.get("binding") or {}).get("run_dir") or "")
            if rd and os.path.isdir(rd):
                write_json(os.path.join(rd, "e", "start", "recovery.json"),
                           {"ts": int(time.time()), "blocker": b.get("code"),
                            "result": r, "released": r["ok"]})
            if not r["ok"]:
                continue
            b["active"] = False
            b["resolved_by"] = "recovery-verify"
            b["resolved_ts"] = int(time.time())
            b["release_reason"] = ("原 run 终态证据在、unit 非活动或同 invocation、"
                                   "绑定 cgroup 无归属进程、aux/同名进程无绑定归属")
            blk["history"].append({"run": b.get("run"), "resolved": b.get("code"),
                                   "by": "recovery-verify", "ts": int(time.time()),
                                   "recovery": r["checks"]})
        if recovery["released"]:
            write_json(BLOCKERS, blk)
        still = [b for b in active_blockers(load_blockers())
                 if b.get("code") in ("cleanup_unproven", "cleanup_failed", "cleanup_unknown")]
        if still:
            print(json.dumps({"ok": False, "refused": "active-blocker",
                              "blockers": [{"code": b.get("code"), "run": b.get("run"),
                                            "detail": b.get("detail"),
                                            "binding": b.get("binding")} for b in still],
                              "recovery": recovery,
                              "hint": "未通过限定复核的 hold 保持；无绕过开关"},
                             ensure_ascii=False, indent=2))
            return 4

    # ---- 0.5 负载/能力组合门禁（宿主层） ----
    # 未知负载不得落到 root 的 else（真实 CLI）分支；夹具只允许 stub 负载。
    payload_gate = []
    if payload not in ("fake", "stub", "cli"):
        payload_gate.append("payload-unknown:%r" % payload)
    if a.domain_fixture:
        if a.domain_fixture != "stub":
            payload_gate.append("fixture-unknown:%r" % a.domain_fixture)
        if payload != "stub":
            payload_gate.append("fixture-forbidden-for:%s" % payload)
    if payload_gate:
        print(json.dumps({"ok": False, "blocked": "payload-gate", "start": 0,
                          "payload": payload, "domain_fixture": a.domain_fixture,
                          "reasons": payload_gate,
                          "hint": "未知/越界负载在准备凭据与启动前拒绝"},
                         ensure_ascii=False, indent=2))
        return 5

    dcap = egress_precheck(config_sha)
    if payload in ("cli", "stub") and not a.domain_fixture:
        # 负载与方法/scope 必须成对：cli 只认 sni-host-relay+real；伪造 method=stub
        # 或 scope=stub 一律拒绝（替身夹具走 --domain-fixture stub，不在此列）。
        want = {"cli": ("sni-host-relay/1", "real"),
                "stub": ("sni-host-relay/1", "real")}[payload]
        reasons = list(dcap["reasons"])
        cap = dcap["policy"]
        if dcap["ok"]:
            if cap.get("method") != want[0]:
                reasons.append("method-not-allowed:%s" % cap.get("method"))
            if cap.get("scope") != want[1]:
                reasons.append(("scope-not-real:%s" if payload == "cli"
                                else "stub-requires-stub-scope:%s") % cap.get("scope"))
        if reasons:
            print(json.dumps({"ok": False, "blocked": "domain-capability", "start": 0,
                              "payload": payload, "reasons": reasons,
                              "required": {"method": want[0], "scope": want[1]},
                              "capability": cap,
                              "hint": "策略/组件未成立前不建网络、不启动负载"},
                             ensure_ascii=False, indent=2))
            return 5

    # ---- 1. 预检（任一不满足即阻塞，不自动扩额） ----
    pre = {"cfg_sha": config_sha, "ts": int(time.time()), "task_id": task_id,
           "task_hex": task_hex, "attempt": attempt, "payload": payload,
           "out_mib": out_mib, "collect_max": collect_max,
           "domain_fixture": a.domain_fixture,
           "egress_policy": {k: dcap["policy"].get(k)
                             for k in ("method", "scope", "hosts", "ports", "tls_verify")},
           "egress_policy_sha256": dcap["policy_sha256"],
           "egress_component_sha256": dcap["component_sha256"],
           "egress_policy_ok": dcap["ok"],
           "egress_policy_reasons": dcap["reasons"]}
    need = 4096 + int(env["SBP9_HOST_MEM_RESERVE_MIB"])
    pre["mem_available_mib"] = mem_available_mib()
    pre["mem_required_mib"] = need
    pre["disk_avail_mib"] = disk_avail_mib(ROOT)
    pre["disk_required_mib"] = int(env["SBP9_HOST_DISK_RESERVE_MIB"])
    inputs = sum(dir_size(os.path.join(ROOT, d)) for d in ("src", "tools", "cfg-src", "bin"))
    pre["input_bytes"] = inputs
    pre["input_max_bytes"] = int(env["SBP9_INPUT_MAX_MIB"]) * 1024 * 1024
    pre["unit_active"] = subprocess.run(["systemctl", "--user", "is-active", UNIT],
                                        capture_output=True, text=True).stdout.strip()
    try:
        allow = resolve_ips(env["SBP9_ALLOW_HOSTS"])
        pre["allow_ips"] = allow
        dns_ok = all(v for v in allow.values())
    except OSError as e:
        allow = {}
        pre["allow_ips"] = {"error": str(e)}
        dns_ok = False
    blockers = []
    if pre["mem_available_mib"] < need:
        blockers.append("host-mem: %d < %d MiB" % (pre["mem_available_mib"], need))
    if pre["disk_avail_mib"] < pre["disk_required_mib"]:
        blockers.append("disk: %d < %d MiB" % (pre["disk_avail_mib"], pre["disk_required_mib"]))
    if inputs > pre["input_max_bytes"]:
        blockers.append("input: %d > %d B" % (inputs, pre["input_max_bytes"]))
    if pre["unit_active"] == "active":
        blockers.append("unit already active")
    if not dns_ok:
        blockers.append("dns: 白名单域名解析为空")
    pre["blockers"] = blockers
    pre["admitted"] = not blockers

    os.makedirs(os.path.join(ROOT, "state"), exist_ok=True)
    lockf = open(os.path.join(ROOT, "state", "run.lock"), "w")
    try:
        fcntl.flock(lockf, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print(json.dumps({"ok": False, "blockers": ["concurrency: 已有运行持锁"]},
                         ensure_ascii=False))
        return 2

    run_id = a.run_name or (time.strftime("%Y%m%dT%H%M%S") + "-a%d" % attempt)
    run = a.run_dir or os.path.join(ROOT, "evidence", "runs", run_id)
    run_id = os.path.basename(run)
    for d in ("e/start", "e/input", "e/net", "e/review", "e/collect", "e/handoff", "c"):
        os.makedirs(os.path.join(run, d), exist_ok=True)
    if not pre["admitted"]:
        write_json(os.path.join(run, "e", "start", "precheck-host.json"), pre)
        print(json.dumps({"ok": False, "run": run_id, "blockers": blockers},
                         ensure_ascii=False))
        return 2

    # ---- 2. 写前预留（含收集通道与阻塞状态文件） ----
    os.makedirs(os.path.join(ROOT, "logs"), exist_ok=True)
    open(os.path.join(ROOT, "logs", "run.log"), "ab").close()
    planned = dict(PLANNED)
    planned["c/collect.bin"] = collect_max + 65536
    # stdout/cli.log 都由 collect 帧物化，单文件不可能超过 collect 上界；
    # 按 collect_max 收紧预留，否则每单要吃掉 6MiB 额度，多单试跑凑不进 32MiB 预算。
    planned["e/review/stdout.jsonl"] = collect_max + 65536
    planned["e/review/cli.log"] = collect_max + 65536
    # 输入 diff 是本地已有文件的逐字节副本：按实际大小预留，不按 256KiB 估。
    diff_size = os.path.getsize(os.path.join(ROOT, "src", "input", "trial.diff"))
    planned["e/input/trial.diff"] = diff_size + 4096
    # 阻塞账本是只增不减的持久文件（blockers 保留已解除项、history 逐轮追加）；
    # 固定 64KiB 预留会被历史增长突破，使「正常回收后的成功运行」被逐文件对账
    # 误判失败。按当前大小预留并留出本次增长余量。
    blk_path = os.path.join(ROOT, "state", "blockers.json")
    blk_now = os.path.getsize(blk_path) if os.path.exists(blk_path) else 0
    planned["state/blockers.json"] = max(planned.get("state/blockers.json", 0),
                                         blk_now + 262144)
    for rel, cap in planned.items():
        target_p = os.path.join(run, rel) if rel.split("/")[0] in ("e", "c") \
            else os.path.join(ROOT, rel)
        relpath = os.path.relpath(target_p, ROOT)
        got = hb_reserve("trial:" + rel, cap, relpath)
        if got < cap:
            print(json.dumps({"ok": False, "blockers": ["evidence-budget: " + rel]},
                             ensure_ascii=False))
            return 3
    # 收集通道：宿主预建空文件，unit 打开后经 netns→root 逐层继承；沙箱内没有该路径。
    # 可信 start 不落任何负载可见文件（只随 collect 帧回传，宿主事后物化取证副本）。
    collect_path = os.path.join(run, "c", "collect.bin")
    with open(collect_path, "wb"):
        pass
    os.chmod(collect_path, 0o600)
    write_json(os.path.join(run, "e", "start", "precheck-host.json"), pre)

    # ---- 3. 准备输入：最小配置副本（只在本次 run 内存在，清理即删） ----
    cfg = os.path.join(run, "cfg-src")
    shutil.copytree(os.path.join(ROOT, "cfg-src"), cfg, symlinks=True)
    os.chmod(cfg, 0o700)
    with open(os.path.join(run, "e", "net", "allow.txt"), "w") as f:
        for h, ips in allow.items():
            for ip in ips:
                f.write("%s %s\n" % (ip, h))
    shutil.copyfile(os.path.join(run, "e", "net", "allow.txt"),
                    os.path.join(run, "e", "net", "hosts"))
    shutil.copyfile(os.path.join(ROOT, "src", "input", "trial.diff"),
                    os.path.join(run, "e", "input", "trial.diff"))
    prompt_path = a.prompt if os.path.isabs(a.prompt) else os.path.join(BIN, a.prompt)
    prompt = assemble_prompt(
        open(prompt_path, encoding="utf-8").read(), prompt_path,
        os.path.join(BIN, "review-prompt.md"),
        {"{{BASE_SHA}}": base_sha, "{{HEAD_SHA}}": head,
         "{{SUBPATH}}": env["SBP9_SUBPATH"], "{{MR_IID}}": str(iid),
         "{{TASK_HEX}}": task_hex, "{{ATTEMPT}}": str(attempt),
         "{{PROJECT_ID}}": str(project_id), "{{TARGET}}": target})
    with open(os.path.join(run, "e", "input", "prompt.txt"), "w", encoding="utf-8") as f:
        f.write(prompt)
    with open(os.path.join(run, "e", "input", "prompt.sha256"), "w") as f:
        f.write(sha256_bytes(prompt.encode()) + "\n")

    # ---- 4. 单单元运行（pipefail + 分别记录 inner/hostcap 退出码） ----
    hostcap = ("%s --state %s --total-cap %s --run-cap 65536 --reserve %s --guard 4096 "
               "--log %s --name unit") % (
        os.path.join(BIN, "sbp7_hostcap.py"), STATE, env["SBP9_EVIDENCE_MAX"],
        env["SBP9_RESERVE"], os.path.join(ROOT, "logs", "run.log"))
    inner = ("python3 %s --run %s --root %s --timeout %s --payload %s --out-mib %d "
             "--collect-max %d --fake-mode %s --task-hex %s --attempt %d "
             "--cfg-sha %s") % (
        os.path.join(BIN, "sbp9_unit.py"), run, ROOT, env["SBP9_RUNTIME_MAX"],
        payload, out_mib, collect_max, a.fake_mode, task_hex, attempt, config_sha)
    # 编排记录与校验同源：unit 里写的 MR 必须是本次派工绑定的那个。
    inner += " --mr-base %s --mr-head %s --mr-iid %d --mr-project-id %d --mr-target %s" % (
        shlex.quote(base_sha), shlex.quote(head), iid, project_id, shlex.quote(target))
    inner += "".join(" --inject %s" % x for x in a.inject)
    inner += "".join(" --inject-admission %s" % x for x in a.inject_admission)
    # FD 保护注入独立通道：admission() 会把 --inject-admission 的未知项记为
    # 准入失败（在 dumpable 门禁之前 return 90），因此不能共用一个命名空间。
    inner += "".join(" --inject-dumpable %s" % x for x in a.inject_dumpable)
    if a.domain_fixture:
        inner += " --domain-fixture %s" % a.domain_fixture
    rcfile = os.path.join(run, "e", "start", "inner-rc.txt")
    # systemd 会先做 $VAR 展开：写 $$ 才是给 bash 的 $（否则 PIPESTATUS 被展开成空）
    pipeline = ("%s 2>&1 | %s; echo \"$${PIPESTATUS[0]} $${PIPESTATUS[1]}\" > %s"
                % (inner, hostcap, rcfile))
    props = ["--property=" + p for p in env["SBP9_PROPS"].split() if p]
    argv = ["systemd-run", "--user", "--unit=" + UNIT, "--wait", "--pipe", "--collect",
            "--setenv=SBP9_TASK_HEX=" + task_hex,
            "--setenv=SBP9_ATTEMPT=" + str(attempt),
            "--setenv=SBP9_UNIT=" + UNIT + ".service"] + props + \
           ["/bin/bash", "-o", "pipefail", "-c", pipeline]

    t0 = time.time()
    proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    cg_live = {"ControlGroup": "", "InvocationID": "", "MainPID": "", "ActiveState": ""}
    samples = 0
    while proc.poll() is None:
        if not cg_live["ControlGroup"] or not cg_live["InvocationID"]:
            snap = systemd_show_many(list(cg_live))
            for k in cg_live:
                cg_live[k] = cg_live[k] or snap.get(k, "")
        samples += 1
        time.sleep(0.15)
    unit_out = proc.stdout.read() if proc.stdout else ""
    unit_rc = proc.returncode
    dur = round(time.time() - t0, 1)
    if not cg_live["ControlGroup"] or not cg_live["InvocationID"]:  # 退出后补一次
        snap = systemd_show_many(list(cg_live))
        for k in cg_live:
            cg_live[k] = cg_live[k] or snap.get(k, "")
    inner_rc = hostcap_rc = None
    try:
        parts = open(rcfile).read().split()
        inner_rc, hostcap_rc = int(parts[0]), int(parts[1])
    except (OSError, IndexError, ValueError):
        pass
    # unit 自己在 run-end 里报告退出码（PIPESTATUS 之外的第二份独立证据）
    end_pre = read_json(os.path.join(run, "e", "start", "run-end.json")) or {}
    if inner_rc is None and isinstance(end_pre.get("rc"), int):
        inner_rc = end_pre["rc"]

    # ---- 5. 清理核验：真实 cgroup 路径（不硬编码 slice）+ 进程归属取证 ----
    cleanup = {"unit_rc": unit_rc, "wall_s": dur, "cg_live": cg_live,
               "samples": samples, "unit_out_tail": unit_out[-1200:]}
    cleanup["unit_state"] = subprocess.run(
        ["systemctl", "--user", "show", UNIT, "-p", "ActiveState", "-p", "Result"],
        capture_output=True, text=True).stdout.strip()
    if "ActiveState=active" in cleanup["unit_state"]:
        subprocess.run(["systemctl", "--user", "stop", UNIT], capture_output=True)
        cleanup["unit_state"] = subprocess.run(
            ["systemctl", "--user", "show", UNIT, "-p", "ActiveState", "-p", "Result"],
            capture_output=True, text=True).stdout.strip()
    cleanup["unit_active"] = "ActiveState=active" in cleanup["unit_state"]
    shutil.rmtree(cfg, ignore_errors=True)
    cleanup["cfg_removed"] = not os.path.exists(cfg)

    cg = cg_live.get("ControlGroup") or ""
    cleanup["cgroup"] = cg
    cleanup["invocation_id"] = cg_live.get("InvocationID") or ""
    cleanup["cgroup_source"] = "systemd ControlGroup"
    cleanup["unit_started"] = bool(cleanup["invocation_id"] or cg)
    cleanup["cgroup_known"] = bool(cg)
    if "cg-unknown" in a.inject:
        cleanup["cgroup_known"] = False
        cleanup["cgroup"] = ""
        cleanup["injected"] = "cg-unknown"
    cgpath = "/sys/fs/cgroup" + cg if cg else ""
    cleanup["cgroup_dir"] = cgpath
    cleanup["cgroup_dir_exists"] = bool(cgpath) and os.path.isdir(cgpath)
    procs = cgroup_procs(cgpath) if cleanup["cgroup_dir_exists"] else []
    events = cgroup_events(cgpath) if cleanup["cgroup_dir_exists"] else None
    cleanup["cgroup_procs"] = procs
    cleanup["cgroup_events"] = events
    # 单元内自述的真实路径（/proc/self/cgroup）用于交叉核验同一次 invocation
    end = read_json(os.path.join(run, "e", "start", "run-end.json")) or {}
    inner_cg = ((read_json(os.path.join(run, "e", "start", "cgroup.txt")) or {})
                .get("cgroup") or "")
    cleanup["inner_cgroup"] = inner_cg
    cleanup["cgroup_match"] = bool(cg and inner_cg and (inner_cg == cg or cg.endswith(inner_cg)))

    skip = own_tree()
    cleanup["unit_procs"] = pgrep([r"sbp9_.*\.py", "slirp4netns"], skip)
    if "leftover-proc" in a.inject:
        # 假读数：只伪造一条「残留」读数，验证判定链会因此不放行
        cleanup["unit_procs"] = (cleanup["unit_procs"] +
                                 ["999999 sbp9_fake_leftover.py --injected"])
        cleanup["injected"] = "leftover-proc"
    linger = end.get("injected_linger_pid")
    cleanup["linger_pid"] = linger
    cleanup["linger_alive"] = bool(linger and os.path.isdir("/proc/%d" % int(linger)))
    cleanup["linger_cgroup"] = ""
    if cleanup["linger_alive"]:
        try:
            cleanup["linger_cgroup"] = [
                l.split(":", 2)[2].strip() for l in open("/proc/%d/cgroup" % int(linger))
                if l.startswith("0::")][0]
        except (OSError, IndexError):
            pass
    # 辅助进程归属（blokers 绑定用）：slirp 各次尝试 pid + 受控 linger
    cleanup["aux_pids"] = sorted({int(x["pid"]) for x in (end.get("slirp_attempts") or [])
                                  if x.get("pid")} | ({int(linger)} if linger else set()))
    reasons = []
    if cleanup["unit_active"]:
        reasons.append("unit-active")
    if not cleanup["cfg_removed"]:
        reasons.append("cfg-copy-removed-failed")
    if not cleanup["unit_started"]:
        # 单元根本没起来：没有需要核验的归属；但同名残留进程仍要查
        if cleanup["unit_procs"]:
            reasons.append("unit-procs=%d" % len(cleanup["unit_procs"]))
    elif not cleanup["cgroup_known"]:
        reasons.append("cgroup-unknown")
    else:
        if cleanup["cgroup_dir_exists"]:
            if procs is None:
                reasons.append("cgroup-procs-unreadable")
            elif procs:
                reasons.append("cgroup-procs=%d" % len(procs))
            if not events or events.get("populated") != "0":
                reasons.append("cgroup-populated=%s" % (events or {}).get("populated"))
        if not cleanup["cgroup_match"]:
            reasons.append("cgroup-match=false")
        if cleanup["unit_procs"]:
            reasons.append("unit-procs=%d" % len(cleanup["unit_procs"]))
    if cleanup["linger_alive"]:
        reasons.append("linger-alive:%s" % linger)
    cleanup["reasons"] = reasons
    if not reasons and not cleanup["unit_started"]:
        cleanup["status"] = "clean"
    elif not reasons:
        cleanup["status"] = "clean"
    elif "cgroup-unknown" in reasons or "cgroup-procs-unreadable" in reasons \
            or "cgroup-match=false" in reasons:
        cleanup["status"] = "unproven"
    else:
        cleanup["status"] = "failed"

    # ---- 6. 收集校验 + 证据物化 ----
    cfile = os.path.join(run, "c", "collect.bin")
    csize = os.path.getsize(cfile) if os.path.exists(cfile) else 0
    cap_errors = []
    if csize > collect_max + 65536:
        cap_errors.append("collect-file-over-cap:%d>%d" % (csize, collect_max + 65536))
    meta, files, cerr = parse_collect(cfile)
    collected = {"frames": len(files), "errors": cerr, "meta": meta}
    stdout_blob = files.get("out/stdout.jsonl", b"")
    cli_log = files.get("out/stderr.log", b"")
    facts = files.get("out/facts.json", b"")

    # 可信 start：只来自 collect 帧 meta["start"]（沙箱内进程内存值）。该路径在负载域
    # 不存在，宿主在此处物化 c/start-claim.json 仅作取证副本；若运行前就已存在，
    # 说明另有写者，直接判 start 不成立。
    claim = meta.get("start") or {}
    claim_path = os.path.join(run, "c", "start-claim.json")
    claim_preexisting = os.path.exists(claim_path)
    claim_meta_sha = meta.get("start_claim_sha256") or ""
    claim_file_sha = ""
    if claim:
        cbytes = json.dumps(claim, ensure_ascii=False, indent=2, sort_keys=True).encode()
        with open(claim_path, "wb") as f:
            f.write(cbytes + b"\n")
        os.chmod(claim_path, 0o600)
        claim_file_sha = sha256_bytes(cbytes)
    claim_match = bool(claim) and claim_file_sha == claim_meta_sha
    start_ok = bool(claim) and bool(claim.get("admission_ok")) and bool(meta.get("admission_ok")) \
        and claim_match and not claim_preexisting
    if claim:
        write_json(os.path.join(run, "e", "start", "run-start.json"),
                   dict(claim, provenance={"source": "collect-frame:meta.start",
                                           "claim_sha256": claim_meta_sha,
                                           "claim_file_sha256": claim_file_sha,
                                           "claim_file_matches": claim_match,
                                           "claim_file_materialized_by_host": True,
                                           "claim_file_preexisting": claim_preexisting}))
    if meta.get("admission"):
        write_json(os.path.join(run, "e", "start", "precheck-sandbox.json"),
                   {"admission": meta["admission"], "fails": meta.get("admission_fails")})
    if claim.get("cli_version") is not None:
        with open(os.path.join(run, "e", "start", "cli-version.txt"), "w",
                  encoding="utf-8") as f:
            f.write("%s\nrc=%s\n" % (claim.get("cli_version"), claim.get("cli_version_rc")))
    with open(os.path.join(run, "e", "review", "stdout.jsonl"), "wb") as f:
        f.write(stdout_blob)
    with open(os.path.join(run, "e", "review", "cli.log"), "wb") as f:
        f.write(cli_log)
    if facts:
        try:
            write_json(os.path.join(run, "e", "collect", "facts.json"),
                       json.loads(facts.decode("utf-8", "replace")))
        except ValueError:
            cerr.append("facts-not-json")
    wd = writedomain(meta, files)
    write_json(os.path.join(run, "e", "collect", "writedomain.json"), wd)
    manifest = {
        "collect_cap": collect_max, "collect_file_bytes": csize, "cap_errors": cap_errors,
        "meta": meta, "errors": cerr,
        "files": {k: {"size": len(v), "sha256": sha256_bytes(v)} for k, v in sorted(files.items())},
        "verified": not cerr and not cap_errors,
        "stdout_truncated": bool((meta.get("cli") or {}).get("stdout_truncated")),
        "collect_truncated": bool(meta.get("out_truncated")),
        "claim_preexisting": claim_preexisting,
    }
    write_json(os.path.join(run, "e", "collect", "manifest.json"), manifest)

    # ---- 7. 交接校验（复用 router/handoff.py 契约）+ 绑定快照 ----
    binding = {"task_id": task_id, "task_hex": task_hex, "handoff_task_id": handoff_id,
               "attempt": attempt,
               "base_sha": base_sha, "head_sha": head, "mr_iid": iid,
               "project_id": project_id, "target": target, "cfg_sha": config_sha,
               "skill": env["SBP9_SKILL"], "tools": env["SBP9_TOOLS"],
               "prompt_sha256": sha256_bytes(prompt.encode()),
               "claim_task_hex": claim.get("task_id_hex"),
               "claim_attempt": claim.get("attempt")}
    binding["ok"] = bool(claim) and claim.get("task_id_hex") == task_hex and \
        str(claim.get("attempt")) == str(attempt)
    write_json(os.path.join(run, "e", "handoff", "binding.json"), binding)
    ho = subprocess.run(
        ["python3", os.path.join(BIN, "sbp9_handoff.py"),
         "--stream", os.path.join(run, "e", "review", "stdout.jsonl"),
         "--task-hex", handoff_id, "--attempt", str(attempt), "--head", head,
         "--iid", str(iid), "--project-id", str(project_id), "--target", target,
         "--out", os.path.join(run, "e", "handoff", "handoff.json"),
         "--policy-json", a.policy_json or "{}",
         "--tree", a.tree or ""]
        + (["--stdout-truncated"] if manifest["stdout_truncated"] else []),
        capture_output=True, text=True)
    handoff = read_json(os.path.join(run, "e", "handoff", "handoff.json")) or {}
    handoff_ok = ho.returncode == 0 and bool(handoff.get("handoff_ok"))

    # ---- 8. 对账（严格；只覆盖本轮 run） ----
    # 历史轮次的 evidence 目录已在各自轮次的账本里对过账（冻结副本见
    # ctl/attempts/baseline-r4/host-budget-r4-frozen.json）；本轮换 round 后账本清零，
    # 若不排除历史目录，会把「上轮已对过账的落盘」误判成 unaccounted。
    runs_root = os.path.join(ROOT, "evidence", "runs")
    hist = [os.path.join("evidence", "runs", x) for x in sorted(os.listdir(runs_root))
            if x != run_id and os.path.isdir(os.path.join(runs_root, x))]
    acct = subprocess.run(["python3", os.path.join(BIN, "sbp9_account.py"),
                           "--state", STATE, "--root", ROOT,
                           "--cap", env["SBP9_EVIDENCE_MAX"],
                           "--static-cap", str(400 * 1024 * 1024), "--strict"]
                          + sum([["--exclude", h] for h in hist], []),
                          capture_output=True, text=True)
    try:
        acct_json = json.loads(acct.stdout)
    except ValueError:
        acct_json = {"raw": acct.stdout[-2000:], "stderr": acct.stderr[-2000:]}

    # ---- 9. 统一判定 ----
    missing = [rel for rel in REQUIRED
               if not os.path.exists(os.path.join(run, rel))]
    sentinel = read_json(os.path.join(run, "e", "net", "sentinel-verdict.json")) or {}
    domain = read_json(os.path.join(run, "e", "net", "domain-limit.json")) or {}
    net_ok = (end.get("net_rc") == 0 and bool(sentinel.get("ok"))
              and not end.get("timed_out") and not end.get("aux_left"))
    start_ok = start_ok and binding["ok"]
    unit_ok = (inner_rc == 0 and unit_rc == 0 and hostcap_rc in (0, None)
               and not end.get("timed_out"))
    collect_ok = (not cerr and not cap_errors and bool(files)
                  and not manifest["collect_truncated"]
                  and not manifest["stdout_truncated"] and "out/stdout.jsonl" in files)
    evidence_ok = not missing and collect_ok
    cleanup_ok = cleanup["status"] == "clean"
    account_ok = acct.returncode == 0 and bool(acct_json.get("ok"))
    # ---- 8.5 出网能力复核：按次证据 + 策略/组件/配置绑定 + 中继身份/归属 ----
    sys.path.insert(0, BIN)
    import sbp9_egress as _eg
    cap_live = read_json(os.path.join(run, "e", "net", "domain-capability.json")) or {}
    pol_run = read_json(os.path.join(run, "e", "net", "egress-policy.json")) or {}
    pol_run_sha = _eg.canon_sha(pol_run) if pol_run else ""
    relay = cap_live.get("relay") or {}
    rpid = relay.get("pid")
    unit_cg = (cleanup.get("cgroup") or "").rstrip("/")
    rcg = (relay.get("cgroup") or "").rstrip("/")
    # 中继必须是本次单元 cgroup 内的真实中继进程（不是同名假进程/别的 ns）
    relay_ident = bool(rpid) and "sbp9_egress_relay.py" in (relay.get("cmdline") or "") \
        and bool(unit_cg) and (rcg == unit_cg or rcg.startswith(unit_cg + "/"))
    relay_gone = bool(rpid) and not os.path.exists("/proc/%s" % rpid)
    stub_log = files.get("out/stub-starts.log", b"")
    stub_starts = len([l for l in stub_log.decode("utf-8", "replace").splitlines()
                       if l.strip().endswith(" START")])
    if a.domain_fixture == "stub":
        eg_checks = {"fixture_stub": cap_live.get("ok") is True
                     and cap_live.get("method") == "stub-domain-check"
                     and cap_live.get("scope") == "stub"
                     and (payload != "stub" or stub_starts == 1)}
    else:
        eg_checks = {
            "cap_ok": cap_live.get("ok") is True,
            "enforced": cap_live.get("enforced") is True,
            "probes_ok": cap_live.get("probes_ok") is True,
            "policy_sha": bool(pol_run_sha)
                          and cap_live.get("policy_sha256") == pol_run_sha
                          and pol_run_sha == dcap.get("policy_sha256"),
            "component_sha": (cap_live.get("component") or {}).get("sha256")
                             == dcap.get("component_sha256"),
            "cfg_sha": cap_live.get("cfg_sha256") == config_sha,
            "fresh": 0 <= int(time.time()) - int(cap_live.get("ts") or 0) <= 900,
            "relay_identity": relay_ident,
            "relay_stopped": relay_gone,
            "sandbox_gate": bool((claim.get("egress_gate") or {}).get("ok")),
        }
    egress_ok = all(eg_checks.values())
    if payload == "cli":
        domain_ok = egress_ok and cap_live.get("scope") == "real"
        network_scope = "real" if domain_ok else (cap_live.get("scope") or "none")
    elif payload == "stub":
        domain_ok = egress_ok
        network_scope = cap_live.get("scope") or "none"
    else:
        domain_ok = egress_ok
        network_scope = "fake"
    # FD 保护：设置失败/回读未知时 root 已在启动负载前拒绝（start=false、零启动）
    dguard = meta.get("dumpable_guard") or {}
    fdguard_ok = bool(dguard.get("ok"))
    checks = {"admitted": pre["admitted"], "start": start_ok, "net": net_ok,
              "unit": unit_ok, "collect": collect_ok, "writedomain": wd["ok"],
              "domain": domain_ok, "egress": egress_ok, "fdguard": fdguard_ok,
              "evidence": evidence_ok,
              "handoff": handoff_ok, "cleanup": cleanup_ok, "account": account_ok}
    task_ok = all(checks.values())
    verdict = handoff.get("verdict")
    business = "unknown"
    if task_ok and verdict == "BLOCKED":
        business = "blocked"
    elif task_ok and verdict == "PASS":
        business = "pass" if handoff.get("business_pass") else "invalid-pass"
    findings = {"start": start_ok, "net": net_ok, "unit": unit_ok,
                "collect": collect_ok, "cleanup_status": cleanup["status"],
                "writedomain": wd["errors"], "writedomain_probe": wd["probe_present"],
                "domain": {"policy_ok": dcap["ok"],
                           "policy_reasons": dcap["reasons"],
                           "policy_sha256": dcap["policy_sha256"],
                           "run_policy_sha256": pol_run_sha,
                           "component_sha256": dcap["component_sha256"],
                           "capability": {k: cap_live.get(k)
                                          for k in ("ok", "enforced", "method", "scope",
                                                    "probes_ok", "cfg_sha256", "ts")},
                           "egress_checks": eg_checks,
                           "relay": {"pid": rpid, "cgroup": rcg, "alive_at_check":
                                     os.path.exists("/proc/%s" % rpid) if rpid else None},
                           "stub_starts": stub_starts, "network_scope": network_scope,
                           "claimed_real": network_scope == "real"},
                "collect_file_bytes": csize, "cap_errors": cap_errors,
                "claim_preexisting": claim_preexisting,
                "dumpable_guard": dguard,
                "handoff": {"present": handoff.get("present"), "valid": handoff.get("valid"),
                            "verdict": verdict, "errors": handoff.get("errors"),
                            "pass_errors": handoff.get("pass_errors")},
                "missing_required": missing,
                "collect_errors": cerr,
                "domain_level_restriction": domain.get("enforced"),
                "unit_rc": unit_rc, "inner_rc": inner_rc, "hostcap_rc": hostcap_rc,
                "timed_out": end.get("timed_out"), "net_rc": end.get("net_rc"),
                "injections": {"unit": a.inject, "admission": a.inject_admission,
                               "dumpable": a.inject_dumpable}}

    # ---- 10. 阻塞状态持久化（绑定旧 run/unit/invocation/cgroup/aux，供限定复核） ----
    # 注意：成功绝不批量解除旧 hold；解除只发生在下一次运行开头的逐项核验。
    blk = load_blockers()
    if not cleanup_ok:
        code = "cleanup_unproven" if cleanup["status"] == "unproven" else "cleanup_failed"
        binding = {"unit": UNIT + ".service", "run_dir": run,
                   "invocation_id": cleanup["invocation_id"],
                   "cgroup": cleanup["cgroup"], "cgroup_dir": cleanup["cgroup_dir"],
                   "inner_cgroup": cleanup["inner_cgroup"],
                   "aux_pids": cleanup["aux_pids"]}
        blk["blockers"].append({"code": code, "run": run_id, "active": True,
                                "detail": cleanup["reasons"], "ts": int(time.time()),
                                "binding": binding})
        blk["history"].append({"run": run_id, "code": code, "ts": int(time.time()),
                               "reasons": cleanup["reasons"], "binding": binding})
    write_json(BLOCKERS, blk)

    try:
        policy_seen = json.loads(a.policy_json or "{}")
    except ValueError:
        policy_seen = {"invalid": True}
    summary = {"run": run_id, "task": task_id, "task_hex": task_hex, "attempt": attempt,
               "payload": payload, "cfg_sha": config_sha,
               "policy": policy_seen,
               "model": env.get("SBP9_MODEL"),
               "model_cli": (meta.get("start") or {}).get("model"),
               "task_status": "success" if task_ok else "failed",
               "business_status": business,
               "evidence_status": "complete" if evidence_ok else (
                   "partial" if os.listdir(os.path.join(run, "e")) else "missing"),
               "cleanup_status": cleanup["status"],
               "checks": checks, "findings": findings,
               "network_scope": network_scope,
               "recovery": {k: recovery.get(k) for k in ("attempted", "released")},
               "cleanup": cleanup, "collect": {k: collected[k] for k in ("frames", "errors")},
               "handoff": {k: handoff.get(k) for k in ("present", "valid", "verdict",
                                                       "task_ok", "business_pass",
                                                       "handoff_ok", "errors")},
               "account_rc": acct.returncode, "account_ok": acct_json.get("ok"),
               "active_blockers": [{"code": b.get("code"), "run": b.get("run")}
                                   for b in active_blockers(load_blockers())]}
    os.makedirs(os.path.join(ROOT, "results"), exist_ok=True)
    write_json(os.path.join(ROOT, "results", "summary.json"), summary)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0 if task_ok else 1


if __name__ == "__main__":
    sys.exit(main())
