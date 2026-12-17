#!/usr/bin/env python3
"""sbp9_unit.py — 单元内编排（宿主 netns，受限 cgroup）。

职责：记录 run-start 与 cgroup 实测 → 起 netns 控制器（unshare -Urn）→ 起
slirp4netns（唯一出站辅助进程，和主进程同单元同配额）→ 等待人工负载 →
收尾时杀掉辅助进程并记录 run-end。主负载未结束前不释放任何槽位。
"""
import argparse
import re
import json
import os
import signal
import subprocess
import sys
import time

BIN = os.path.dirname(os.path.abspath(__file__))


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


def cgroup_snapshot():
    out = {}
    try:
        rel = [l.split(":", 2)[2] for l in open("/proc/self/cgroup") if l.startswith("0::")][0].strip()
        out["cgroup"] = rel
        base = "/sys/fs/cgroup" + rel
        for k in ("memory.max", "memory.swap.max", "pids.max", "cpu.max", "memory.peak"):
            p = os.path.join(base, k)
            if os.path.exists(p):
                out[k] = open(p).read().strip()
    except Exception as e:  # noqa: BLE001
        out["error"] = str(e)
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--run", required=True)
    ap.add_argument("--root", required=True)
    ap.add_argument("--timeout", type=int, default=600)
    ap.add_argument("--payload", default="cli")
    ap.add_argument("--out-mib", type=int, default=16)
    ap.add_argument("--collect-max", type=int, default=4194304)
    ap.add_argument("--fake-mode", default="normal")
    ap.add_argument("--domain-fixture", default="")
    ap.add_argument("--cfg-sha", default="")
    ap.add_argument("--task-hex", default="")
    ap.add_argument("--attempt", type=int, default=1)
    # 派工身份：编排记录必须写 Router 绑定的 MR，而不是栈里烘死的常量。
    ap.add_argument("--mr-base", default="")
    ap.add_argument("--mr-head", default="")
    ap.add_argument("--mr-iid", type=int, default=0)
    ap.add_argument("--mr-project-id", type=int, default=0)
    ap.add_argument("--mr-target", default="")
    ap.add_argument("--inject", action="append", default=[])
    ap.add_argument("--inject-admission", action="append", default=[])
    ap.add_argument("--inject-dumpable", action="append", default=[])
    a = ap.parse_args()

    run = a.run
    t0 = time.time()
    env = {}
    with open(os.path.join(BIN, "sbp9_env.sh")) as f:
        for line in f:
            line = line.strip()
            if "=" in line and not line.startswith("#"):
                k, v = line.split("=", 1)
                env[k.strip()] = v.split(" #", 1)[0].strip().strip('"')
    for _ in range(3):
        for k in list(env):
            env[k] = re.sub(r"\$\{(\w+)\}|\$(\w+)",
                            lambda m: env.get(m.group(1) or m.group(2), m.group(0)), env[k])

    start = {
        "task": env.get("SBP9_TASK_ID"),
        "task_hex": a.task_hex,
        "attempt": a.attempt,
        "run": os.path.basename(run),
        "ts": int(t0),
        "unit": os.environ.get("SBP9_UNIT", "sbp9-hr-review.service"),
        "invocation_id": os.environ.get("INVOCATION_ID", ""),
        "pid": os.getpid(),
        "role": env.get("SBP9_ROLE"),
        "skill": env.get("SBP9_SKILL"),
        "tools": env.get("SBP9_TOOLS"),
        "repo": env.get("SBP9_REPO"),
        "project_id": a.mr_project_id or env.get("SBP9_PROJECT_ID"),
        "subpath": env.get("SBP9_SUBPATH"),
        "base_sha": a.mr_base or env.get("SBP9_BASE_SHA"),
        "head_sha": a.mr_head or env.get("SBP9_HEAD_SHA"),
        "mr_iid": a.mr_iid or env.get("SBP9_MR_IID"),
        "target": a.mr_target or env.get("SBP9_TARGET_BRANCH"),
        "payload": a.payload,
        "fake_mode": a.fake_mode,
        "limits": {"cpu_quota": env["SBP9_CPU_QUOTA"], "mem_max": env["SBP9_MEM_MAX"],
                   "mem_swap": env["SBP9_MEM_SWAP"], "tasks_max": env["SBP9_TASKS_MAX"],
                   "runtime_max_s": env["SBP9_RUNTIME_MAX"], "tmpfs_mib": env["SBP9_TMP_TMPFS_MIB"],
                   "out_mib": a.out_mib, "collect_max": a.collect_max},
        "allow_hosts": env["SBP9_ALLOW_HOSTS"],
    }
    cg = cgroup_snapshot()
    write(os.path.join(run, "e", "start", "cgroup.txt"), json.dumps(cg, ensure_ascii=False, indent=2))
    start["cgroup"] = cg
    # 这是「单元已启动」的编排记录，不是可信 start：可信 start 只存在于沙箱内进程内存，
    # 随 collect 帧回传；宿主事后从帧物化 c/start-claim.json 仅作取证副本。
    write(os.path.join(run, "e", "start", "unit-start.json"), json.dumps(start, ensure_ascii=False, indent=2))

    allow_ips = []
    for line in open(os.path.join(run, "e", "net", "allow.txt")):
        parts = line.split()
        if parts:
            allow_ips.append(parts[0])
    allow_ips = sorted(set(allow_ips))

    # 收集句柄：host 侧唯一打开者，经 netns → root 逐层 pass_fds 继承。
    # 沙箱内不存在该文件路径；unit 交出句柄后立即关闭自己的副本。
    # 受控夹具 fd-missing：不打开也不透传，验证「无收集通道 → 不启动负载、不算成功」。
    collect_path = os.path.join(run, "c", "collect.bin")
    os.makedirs(os.path.dirname(collect_path), exist_ok=True)
    fd_missing = "fd-missing" in a.inject
    cfd = -1
    if not fd_missing:
        cfd = os.open(collect_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        os.set_inheritable(cfd, True)
    net_env = dict(os.environ)
    if cfd >= 0:
        net_env["SBP9_COLLECT_FD"] = str(cfd)
    else:
        net_env.pop("SBP9_COLLECT_FD", None)

    netlog = open(os.path.join(run, "e", "net", "egress.log"), "ab", buffering=0)
    try:
        net = subprocess.Popen(
            ["unshare", "-Urn", "--", sys.executable, os.path.join(BIN, "sbp9_netns.py"),
             "--run", run, "--root", a.root,
             "--policy", os.path.join(BIN, "egress-policy.json"),
             "--cfg-sha", a.cfg_sha,
             "--wait", env["SBP9_EGRESS_WAIT_S"],
             "--cli-timeout", env["SBP9_CLI_TIMEOUT"],
             "--payload", a.payload, "--out-mib", str(a.out_mib),
             "--collect-max", str(a.collect_max), "--fake-mode", a.fake_mode,
             "--domain-fixture", a.domain_fixture]
            + sum([["--inject", x] for x in a.inject], [])
            + sum([["--inject-admission", x] for x in a.inject_admission], [])
            + sum([["--inject-dumpable", x] for x in a.inject_dumpable], []),
            stdout=netlog, stderr=netlog,
            pass_fds=((cfd,) if cfd >= 0 else ()), env=net_env)
    finally:
        if cfd >= 0:
            os.close(cfd)
    slirp = None
    attempts = []
    egress_pid = None
    try:
        # 先等子进程写完 ns-ready（ns 全部建立）再动手；出网 netns 的中继 pid 由
        # egress.json 给出，slirp 只挂到出网 netns 上（沙箱 netns 侧永不直连）。
        ready = os.path.join(run, "e", "net", "ns-ready.json")
        egress_p = os.path.join(run, "e", "net", "egress.json")
        t_ready = time.time()
        while (time.time() - t_ready < a.timeout / 2 and net.poll() is None
               and not os.path.exists(ready)):
            time.sleep(0.1)
        t_eg = time.time()
        while (time.time() - t_eg < min(15, a.timeout / 10) and net.poll() is None
               and not os.path.exists(egress_p)):
            time.sleep(0.1)
        if os.path.exists(egress_p):
            try:
                egress_pid = json.load(open(egress_p)).get("relay_pid")
            except (OSError, ValueError):
                egress_pid = None
        if not egress_pid:
            attempts.append({"try": 0, "skipped": "no-egress-netns(fixture)"})
        for i in range(5):
            if net.poll() is not None or not egress_pid:
                break
            p = subprocess.Popen(["slirp4netns", "-c", str(egress_pid), "tap0",
                                  "--disable-host-loopback"],
                                 stdout=netlog, stderr=netlog)
            time.sleep(1.2)
            if p.poll() is None:
                slirp = p
                attempts.append({"try": i + 1, "pid": p.pid, "alive": True,
                                 "netns_pid": egress_pid})
                break
            attempts.append({"try": i + 1, "rc": p.returncode, "alive": False,
                             "netns_pid": egress_pid})
            time.sleep(0.5)
        rc = None
        deadline = t0 + a.timeout - 8
        while time.time() < deadline:
            if net.poll() is not None:
                rc = net.returncode
                break
            time.sleep(0.3)
        timed_out = rc is None
        if timed_out:
            try:
                os.kill(net.pid, signal.SIGTERM)
            except OSError:
                pass
            time.sleep(2)
        net_rc = net.wait(timeout=15)
    finally:
        for p in (slirp,):
            if p and p.poll() is None:
                p.terminate()
                try:
                    p.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    p.kill()
                    p.wait(timeout=5)
        netlog.close()

    end = {"ts": int(time.time()), "wall_s": round(time.time() - t0, 1),
           "net_rc": net_rc, "timed_out": timed_out, "slirp_attempts": attempts,
           "egress_pid": egress_pid,
           "slirp_rc": None if slirp is None else slirp.returncode,
           "aux_left": [p.pid for p in (slirp,) if p and p.poll() is None]}
    claim_path = os.path.join(run, "c", "start-claim.json")
    try:
        claim = json.load(open(claim_path, encoding="utf-8"))
        end["start_claim"] = {"admission_ok": bool(claim.get("admission_ok")),
                              "task_hex": claim.get("task_id_hex"),
                              "attempt": claim.get("attempt"),
                              "cli_version": claim.get("cli_version"),
                              "cli_version_rc": claim.get("cli_version_rc")}
    except (OSError, ValueError):
        end["start_claim"] = None
    # 注入（受控夹具）：后台残留 / inner 失败，用于证明宿主判定不靠"进程组信号已发"
    if "bg-linger" in a.inject:
        # netlog 已在上面关闭；残留进程不借用它，避免把夹具自身弄崩
        linger = subprocess.Popen(["sleep", "180"], stdout=subprocess.DEVNULL,
                                  stderr=subprocess.DEVNULL)
        end["injected_linger_pid"] = linger.pid
    rc = 0 if (net_rc == 0 and not timed_out) else 1
    if "inner-fail" in a.inject and rc == 0:
        end["injected"] = "inner-fail"
        rc = 9
    end["rc"] = rc
    write(os.path.join(run, "e", "start", "run-end.json"), json.dumps(end, ensure_ascii=False, indent=2))
    return rc


if __name__ == "__main__":
    sys.exit(main())
