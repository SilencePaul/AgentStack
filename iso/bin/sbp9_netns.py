#!/usr/bin/env python3
"""sbp9_netns.py — 沙箱 netns 内的出站装配与判定（v3：SNI/Host 中继）。

v2 只做 IP:443 白名单，同 IP 换域名即可绕过；v3 改为：
  沙箱 netns 只连到出网 netns 的中继（veth，无默认路由、无上游 DNS、无 IPv6），
  中继按「登记域名 + 443 + ClientHello SNI」判定后才连上游。
判定式哨兵任一不符即写 verdict 并且不启动负载；能力文件按次产出，
宿主侧再用策略/组件/配置摘要与运行中进程身份复核，不接受手填。
"""
import argparse
import hashlib
import json
import os
import subprocess
import sys
import time

BIN = os.path.dirname(os.path.abspath(__file__))
NFT = "/usr/sbin/nft"
sys.path.insert(0, BIN)
import sbp9_egress as egress  # noqa: E402


def write(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
        f.write("\n")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--run", required=True)
    ap.add_argument("--root", required=True)
    ap.add_argument("--policy", required=True)
    ap.add_argument("--cfg-sha", default="")
    ap.add_argument("--wait", type=int, default=20)
    ap.add_argument("--cli-timeout", type=int, default=540)
    ap.add_argument("--payload", default="cli")
    ap.add_argument("--out-mib", type=int, default=16)
    ap.add_argument("--collect-max", type=int, default=4194304)
    ap.add_argument("--fake-mode", default="normal")
    ap.add_argument("--domain-fixture", default="")
    ap.add_argument("--inject", action="append", default=[])
    ap.add_argument("--inject-admission", action="append", default=[])
    ap.add_argument("--inject-dumpable", action="append", default=[])
    a = ap.parse_args()

    out = os.path.join(a.run, "e", "net")
    os.makedirs(out, exist_ok=True)
    # 负载/夹具组合门禁：未知负载、cli+fixture、未知夹具一律先拒。
    gate = []
    if a.payload not in ("fake", "stub", "cli"):
        gate.append("payload-unknown:%r" % a.payload)
    if a.domain_fixture:
        if a.domain_fixture != "stub":
            gate.append("fixture-unknown:%r" % a.domain_fixture)
        if a.payload != "stub":
            gate.append("fixture-forbidden-for:%s" % a.payload)
    if gate:
        write(os.path.join(out, "payload-gate.json"),
              {"ok": False, "reasons": gate, "payload": a.payload,
               "domain_fixture": a.domain_fixture, "source": "sbp9_netns"})
        return 45
    # 收集句柄经 unit 继承；只把号码继续交给 root。
    cfd = -1
    try:
        cfd = int(os.environ.get("SBP9_COLLECT_FD", "-1"))
        if cfd < 3 or os.fstat(cfd).st_size < 0:
            cfd = -1
    except (ValueError, OSError):
        cfd = -1
    write(os.path.join(out, "ns-ready.json"), {
        "pid": os.getpid(), "ts": int(time.time()), "collect_fd_ok": cfd >= 0,
        "ns": {"user": os.readlink("/proc/self/ns/user"),
               "net": os.readlink("/proc/self/ns/net")}})

    relay = None
    ev = {}
    try:
        if a.domain_fixture == "stub":
            # 替身路径：不建中继、不给任何出站；能力仅代表「门禁链路成立」。
            path = egress.build_nft(out)
            r = subprocess.run([NFT, "-f", path], capture_output=True, text=True)
            if r.returncode != 0:
                write(os.path.join(out, "sentinel.txt"), {"nft_rc": r.returncode,
                                                          "err": r.stderr[:500]})
                return 43
            cap = {"ok": True, "enforced": True, "method": "stub-domain-check",
                   "scope": "stub", "fixture": True, "cfg_sha256": a.cfg_sha,
                   "ts": int(time.time()), "probes_ok": True,
                   "basis": "受控替身：只证明门禁链路，不建中继、不发起真实连接"}
            write(os.path.join(out, "domain-capability.json"), cap)
            # The required-evidence list demands this file on every run; the real
            # path writes it beside the verdict and the stub path did not, so a
            # completed stub lifecycle was scored evidence=partial even though the
            # gate chain it exercises had fully run. The row list is empty on
            # purpose: a stub makes no probe, and the verdict says so.
            write(os.path.join(out, "sentinel.txt"),
                  {"rows": [], "fails": [], "fixture": "stub",
                   "basis": "替身路径：无出站流量，逐条探针不适用"})
            write(os.path.join(out, "sentinel-verdict.json"),
                  {"ok": True, "fails": [], "fixture": "stub"})
            write(os.path.join(out, "domain-limit.json"),
                  {"enforced": True, "method": "stub-domain-check", "scope": "stub",
                   "basis": "替身路径：无出站，仅验证门禁链"})
        else:
            ev, relay = egress.setup(a.run, out, a.policy, a.cfg_sha, a.inject, a.wait)
            write(os.path.join(out, "egress.json"), ev)
            if ev["errors"]:
                write(os.path.join(out, "sentinel-verdict.json"),
                      {"ok": False, "fails": ev["errors"], "stage": "setup"})
                write(os.path.join(out, "domain-capability.json"),
                      {"ok": False, "enforced": False, "method": "sni-host-relay/1",
                       "reasons": ev["errors"], "ts": int(time.time()),
                       "cfg_sha256": a.cfg_sha})
                return 46
            # 中继就绪后才由 unit 起 slirp（unit 读 egress.json 的 relay pid）
            pol = ev["policy"]
            rows = egress.probes(pol)
            inject_dead = "egress-relay-down" in a.inject
            if inject_dead:
                try:
                    relay.kill()
                    relay.wait(timeout=5)
                except (OSError, subprocess.TimeoutExpired):
                    pass
                rows = [r for r in rows if r["name"] != "relay-reachable"] + [
                    {"name": "relay-reachable", "expect": "allow",
                     "result": egress.tcp_probe(egress.RELAY_IP, egress.PROXY_PORT, 3)}]
            bad = egress.verdict(rows)
            write(os.path.join(out, "sentinel.txt"),
                  {"rows": rows, "fails": bad, "fixture": pol.get("fixture", False)})
            write(os.path.join(out, "sentinel-verdict.json"),
                  {"ok": not bad, "fails": bad})
            relay_alive = relay.poll() is None
            nft = subprocess.run([NFT, "list", "table", "inet", "egr"],
                                 capture_output=True, text=True)
            open(os.path.join(out, "nft-stats.txt"), "w").write(nft.stdout[:8192])
            cap = {
                "ok": not bad and relay_alive and not ev["errors"],
                "enforced": True, "method": "sni-host-relay/1", "scope": "real",
                "policy_sha256": ev["policy_sha256"],
                "policy_file": "e/net/egress-policy.json",
                "component": {"name": egress.RELAY,
                              "sha256": ev["component_sha256"]},
                "cfg_sha256": a.cfg_sha,
                "relay": {"pid": ev.get("relay_pid"), "alive": relay_alive,
                          "listen": "%s:%d" % (egress.RELAY_IP, egress.PROXY_PORT),
                          "ns_net": ev.get("relay_netns"),
                          "cmdline_sha256": ev.get("relay_cmdline_sha256")},
                "netns": {"sandbox": ev["topology"]["sandbox_netns"],
                          "egress": ev.get("relay_netns"),
                          "sandbox_ip": egress.SANDBOX_IP,
                          "relay_ip": egress.RELAY_IP},
                "probes": [{"name": r["name"], "expect": r["expect"],
                            "ok": bool(r["result"].get("ok")),
                            "dns": bool(r.get("dns"))} for r in rows],
                "probes_ok": not bad,
                "injected": [x for x in a.inject if x.startswith("egress-")],
                "ts": int(time.time()),
            }
            # 中继身份取证：pid/cmdline/cgroup 由本层读 /proc 记下，宿主复核
            if cap["relay"]["pid"]:
                try:
                    pid = int(cap["relay"]["pid"])
                    cap["relay"]["cmdline"] = open("/proc/%d/cmdline" % pid, "rb") \
                        .read().replace(b"\0", b" ").decode("utf-8", "replace")[:400]
                    cap["relay"]["cgroup"] = [l.split(":", 2)[2].strip()
                                              for l in open("/proc/%d/cgroup" % pid)
                                              if l.startswith("0::")][0]
                    cap["relay"]["exe"] = os.readlink("/proc/%d/exe" % pid)
                    if cap["relay"]["cmdline"]:
                        cap["relay"]["cmdline_sha256"] = hashlib.sha256(
                            cap["relay"]["cmdline"].encode()).hexdigest()
                except (OSError, IndexError, ValueError):
                    cap["relay"]["cmdline"] = ""
                    cap["relay"]["cgroup"] = ""
            # 门禁自证夹具（只由宿主 ctl 注入）：篡改本 run 的证据，验证校验器真的会拦下。
            # 真实运行不带这些注入；带注入的运行只用于证明「不是自报即通过」。
            if "egress-policy-tamper" in a.inject:
                pp = os.path.join(out, "egress-policy.json")
                p2 = json.load(open(pp, encoding="utf-8"))
                p2.setdefault("hosts", []).append("evil.example")
                with open(pp, "w", encoding="utf-8") as f:
                    json.dump(p2, f, ensure_ascii=False, indent=2)
                    f.write("\n")
            if "egress-stale" in a.inject:
                cap["ts"] = int(time.time()) - 3600
            if "egress-component-swap" in a.inject:
                cap["component"]["sha256"] = "0" * 64
            write(os.path.join(out, "domain-capability.json"), cap)
            write(os.path.join(out, "domain-limit.json"),
                  {"enforced": bool(cap["ok"]), "method": "sni-host-relay/1",
                   "scope": "real",
                   "basis": "沙箱 netns 只连中继；中继按登记域名+443+ClientHello SNI 判定",
                   "limits": ["只看 TLS 首包 SNI，不做应用层授权；ECH/DoH 名称不可见",
                              "CONNECT 之后正文不解析，仅透传",
                              "未登记域名在 CONNECT 目标或 SNI 处被拒（两条都查）"],
                   "sentinel": "见 sentinel.txt/relay-log.jsonl 的逐条判定"})
            if not cap["ok"]:
                return 46
    except Exception as e:  # noqa: BLE001
        import traceback
        write(os.path.join(out, "sentinel-verdict.json"),
              {"ok": False, "fails": ["egress-setup-error:" + type(e).__name__],
               "trace": traceback.format_exc()[-2000:]})
        if relay is not None:
            try:
                relay.kill()
            except OSError:
                pass
        return 46

    child = subprocess.Popen(["unshare", "-Urpm", "--fork", "--mount-proc",
                              sys.executable, os.path.join(BIN, "sbp9_root.py"),
                              "--run", a.run, "--root", a.root,
                              "--cli-timeout", str(a.cli_timeout),
                              "--payload", a.payload, "--out-mib", str(a.out_mib),
                              "--collect-max", str(a.collect_max),
                              "--fake-mode", a.fake_mode, "--cfg-sha", a.cfg_sha,
                              "--domain-fixture", a.domain_fixture,
                              "--component-sha", str((ev or {}).get("component_sha256") or "")]
                             + sum([["--inject-admission", x] for x in a.inject_admission], [])
                             + sum([["--inject-dumpable", x] for x in a.inject_dumpable], []),
                             pass_fds=((cfd,) if cfd >= 0 else ()))
    if cfd >= 0:
        try:
            os.close(cfd)
        except OSError:
            pass
    try:
        rc = child.wait(timeout=a.cli_timeout + 45)
    except subprocess.TimeoutExpired:
        child.kill()
        rc = 124
    # 负载结束即撤掉出网通道（中继先死，沙箱侧自然只剩 drop）
    if relay is not None and relay.poll() is None:
        relay.terminate()
        try:
            relay.wait(timeout=5)
        except subprocess.TimeoutExpired:
            relay.kill()
    stats = subprocess.run([NFT, "list", "table", "inet", "egr"], capture_output=True,
                           text=True)
    open(os.path.join(out, "nft-stats.txt"), "w").write(stats.stdout[:8192])
    return rc


if __name__ == "__main__":
    sys.exit(main())
