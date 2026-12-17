#!/usr/bin/env python3
"""sbp9_root.py — mount+PID ns 内的最小根与审核负载（v2：可信证据与写域分离）。

写域契约（本文件是唯一实现处）：
  /evidence  宿主独占证据树，负载侧只读 bind（start/net/input/绑定记录不可改）；
  /out       负载唯一可写区，硬限额 tmpfs（SBP9_OUT_TMPFS_MIB），超限即 ENOSPC；
  /cfg       必要的 CLI 可写配置，tmpfs 副本（从只读 /cfg-src 复制），随命名空间消失；
  收集通道   宿主打开 collect.bin 后经 unit→netns→本进程逐层 pass_fds 继承（环境变量只传
             号码）；沙箱内**没有任何宿主收集文件路径**（不 bind /collect、
             不 bind /start-claim.json），且本进程启动负载前 PR_SET_DUMPABLE=0，
             使负载无法经 /proc/1/fd 取到该写句柄。

准入（能力/无提权/源码只读/证据只读/隐藏路径/收集路径不可见）任一不成立即以 90 退出，
不启动负载；收尾无论成败都先收集再退出，收集失败由宿主判定，绝不"先审计后放行"。
"""
import argparse
import hashlib
import json
import os
import resource
import shutil
import socket
import struct
import signal
import subprocess
import sys
import threading
import time

BIN = os.path.dirname(os.path.abspath(__file__))
PR_SET_NO_NEW_PRIVS = 38
PR_SET_DUMPABLE = 4
PR_GET_DUMPABLE = 3
PR_CAPBSET_DROP = 24
COLLECT_MAGIC = "SBP9-COLLECT 1"
COLLECT_FD_ENV = "SBP9_COLLECT_FD"


def collect_fd():
    """收集句柄：只接受 unit→netns→root 继承来的号码。

    沙箱内不存在宿主收集文件路径，负载也不能继承该 fd（Popen 默认 close_fds=True），
    启动负载前再把本进程设为不可 dump，阻断 /proc/<root-pid>/fd 直达。
    """
    try:
        fd = int(os.environ.get(COLLECT_FD_ENV, "-1"))
    except ValueError:
        return -1
    if fd < 3:
        return -1
    try:
        st = os.fstat(fd)
    except OSError:
        return -1
    return fd if st.st_size >= 0 else -1


def sh(args, check=True):
    r = subprocess.run(args, capture_output=True, text=True)
    if check and r.returncode != 0:
        raise RuntimeError("%s -> %d %s" % (" ".join(args), r.returncode, r.stderr.strip()))
    return r


def capped_writer(tail_keep):
    """有界落盘：头部写满 head_limit 后只保留尾部 tail_keep，仍超限则留截断标记。

    尾部必须保留，否则末行裁定（ROUTER_REVIEW / router-handoff 块）会被切掉；
    但截断本身由宿主判定为「必要证据缺失」，不得据此判成功。
    """
    def pump(pipe, out, limit):
        head = limit
        wrote = 0
        total = 0
        tail = b""
        with open(out, "wb", buffering=0) as f:
            while True:
                chunk = pipe.read(8192)
                if not chunk:
                    break
                total += len(chunk)
                if wrote < head:
                    take = chunk[:head - wrote]
                    f.write(take)
                    wrote += len(take)
                    chunk = chunk[len(take):]
                if chunk:
                    tail = (tail + chunk)[-tail_keep:] if tail_keep else b""
            if total > head:
                f.write(b"\nBOUNDED-WRITER-TRUNCATED total=%d head=%d tail_kept=%d\n"
                        % (total, head, len(tail)))
                f.write(tail)
        return total
    return pump


def drop_caps():
    libc = __import__("ctypes").CDLL("libc.so.6", use_errno=True)
    if libc.prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0:
        raise RuntimeError("no_new_privs failed")
    for cap in range(0, 64):
        libc.prctl(PR_CAPBSET_DROP, cap, 0, 0, 0)

    class CapHeader(__import__("ctypes").Structure):
        _fields_ = [("version", __import__("ctypes").c_uint32), ("pid", __import__("ctypes").c_int)]

    class CapData(__import__("ctypes").Structure):
        _fields_ = [("effective", __import__("ctypes").c_uint32),
                    ("permitted", __import__("ctypes").c_uint32),
                    ("inheritable", __import__("ctypes").c_uint32)]

    ctypes = __import__("ctypes")
    hdr = CapHeader(0x20080522, 0)
    data = (CapData * 2)()
    if libc.capset(ctypes.byref(hdr), ctypes.byref(data)) != 0:
        raise RuntimeError("capset failed errno=%d" % ctypes.get_errno())


def cap_snapshot():
    out = {}
    for line in open("/proc/self/status"):
        if line.startswith(("CapInh", "CapPrm", "CapEff", "CapBnd", "NoNewPrivs", "Seccomp")):
            k, v = line.split(":", 1)
            out[k] = v.strip()
    return out



def _load_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _tcp(ip, port, secs=4):
    s = socket.socket()
    s.settimeout(secs)
    try:
        s.connect((ip, port))
        return {"ok": True}
    except OSError as e:
        return {"ok": False, "err": type(e).__name__}
    finally:
        s.close()


def _connect_reply(host, secs=6):
    """经中继发 CONNECT：只看回执首行，用来验证「未登记域名被拒」。"""
    s = socket.socket()
    s.settimeout(secs)
    try:
        s.connect(("10.99.0.1", 3128))
        s.sendall(("CONNECT %s:443 HTTP/1.1\r\nHost: %s:443\r\n\r\n"
                   % (host, host)).encode())
        buf = b""
        while b"\r\n" not in buf and len(buf) < 200:
            chunk = s.recv(1)
            if not chunk:
                break
            buf += chunk
        return buf.decode("latin-1").strip()
    except OSError as e:
        return "ERR:" + type(e).__name__
    finally:
        s.close()


def _dns(name, secs=3):
    q = struct.pack(">HHHHHH", 0x5A5B, 0x0100, 1, 0, 0, 0)
    for part in name.split("."):
        q += bytes([len(part)]) + part.encode()
    q += b"\x00" + struct.pack(">HH", 1, 1)
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.settimeout(secs)
    try:
        s.sendto(q, ("127.0.0.1", 53))
        data, _ = s.recvfrom(1024)
    except OSError as e:
        return None
    finally:
        s.close()
    return socket.inet_ntoa(data[-4:]) if struct.unpack(">H", data[6:8])[0] else None


def egress_gate(cfg_sha, comp_sha=""):
    """沙箱内出网门禁：本 run 的实测能力 + 策略/配置绑定 + 活体探针。

    不接受手填：能力文件必须与本次策略规范摘要、本次 cfg 摘要一致，时间新鲜，
    且中继此刻真的在跑（TCP 可达 + 未登记域名被拒 + DNS 只指向中继）。
    """
    cap = _load_json("/evidence/net/domain-capability.json") or {}
    pol = _load_json("/evidence/net/egress-policy.json") or {}
    body = {k: v for k, v in pol.items() if k != "_sha256"}
    pol_sha = hashlib.sha256(json.dumps(body, sort_keys=True,
                                        separators=(",", ":")).encode()).hexdigest()
    first = (pol.get("hosts") or ["-"])[0]
    probes = {"relay_tcp": _tcp("10.99.0.1", 3128),
              "deny_connect": _connect_reply("blocked.invalid"),
              "dns_allowed": _dns(first),
              "dns_denied": _dns("blocked.invalid")}
    age = int(time.time()) - int(cap.get("ts") or 0)
    chk = {
        "cap_ok": cap.get("ok") is True,
        "enforced": cap.get("enforced") is True,
        "method": cap.get("method") == "sni-host-relay/1",
        "scope": cap.get("scope") == "real",
        "probes_ok": cap.get("probes_ok") is True,
        "policy_sha_match": bool(pol_sha) and cap.get("policy_sha256") == pol_sha,
        "cfg_sha_match": bool(cfg_sha) and cap.get("cfg_sha256") == cfg_sha,
        "component_sha_match": bool(comp_sha)
                               and (cap.get("component") or {}).get("sha256") == comp_sha,
        "fresh": 0 <= age <= 900,
        "relay_alive": bool((cap.get("relay") or {}).get("alive")),
        "relay_tcp": probes["relay_tcp"]["ok"],
        "deny_connect": probes["deny_connect"].startswith("HTTP/1.1 403"),
        "dns_allowed": probes["dns_allowed"] == "10.99.0.1",
        "dns_denied": probes["dns_denied"] is None,
    }
    reasons = [k for k, v in chk.items() if not v]
    return {"ok": not reasons, "checks": chk, "reasons": reasons, "age_s": age,
            "policy_sha256": pol_sha, "probes": probes,
            "cap_relay": cap.get("relay"), "ts": int(time.time())}


def build_root(run, root_dir, src_dir, tools_dir, env, out_mib):
    root = run + "/rootfs"
    os.makedirs(root, exist_ok=True)
    sh(["mount", "-t", "tmpfs", "-o", "size=%sM,mode=755" % env["SBP9_ROOT_TMPFS_MIB"], "tmpfs", root])
    for d in ("proc", "dev", "etc", "usr", "src", "evidence", "cfg", "cfg-src", "out",
              "tools", "tools9", "home", "tmp", "run"):
        os.makedirs(os.path.join(root, d), exist_ok=True)
    for d in ("bin", "sbin", "lib", "lib64"):
        tgt = os.path.join(root, d)
        if not os.path.exists(tgt):
            os.symlink("usr/" + d, tgt)

    def bind(src, dst, ro=True):
        if os.path.isdir(src):
            os.makedirs(dst, exist_ok=True)
        else:
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            if not os.path.exists(dst):
                open(dst, "w").close()
        sh(["mount", "--rbind", src, dst])
        if ro:
            sh(["mount", "-o", "remount,bind,ro", dst])

    bind("/usr", os.path.join(root, "usr"))
    bind(src_dir, os.path.join(root, "src"))
    bind(tools_dir, os.path.join(root, "tools"))
    bind(os.path.join(os.path.dirname(BIN), "tools9"), os.path.join(root, "tools9"))
    # 证据树只读：负载不能改 start/net/input，也不能借它直接写宿主盘
    bind(os.path.join(run, "e"), os.path.join(root, "evidence"), ro=True)
    # 配置：只读源 + tmpfs 副本（CLI 需要写 settings/session，硬限 64MiB 随 ns 消失）
    bind(os.path.join(run, "cfg-src"), os.path.join(root, "cfg-src"), ro=True)
    sh(["mount", "-t", "tmpfs", "-o", "size=%sM,mode=700" % env["SBP9_HOME_TMPFS_MIB"],
        "tmpfs", os.path.join(root, "cfg")])
    shutil.copytree(os.path.join(root, "cfg-src"), os.path.join(root, "cfg"), symlinks=True,
                    dirs_exist_ok=True)
    # 负载唯一可写产物区（硬限额 tmpfs）
    sh(["mount", "-t", "tmpfs", "-o", "size=%dM,mode=1777" % out_mib, "tmpfs",
        os.path.join(root, "out")])
    # 不向沙箱 bind 任何宿主收集文件/启动声明：回传只走继承 fd（见 collect_fd()），
    # 负载既无路径也无句柄，且本进程稍后设为不可 dump 阻断 /proc/<pid>/fd。
    # 原宿主 sink 的沙箱影子（不是宿主文件）：/collect 只读空目录、/start-claim.json
    # 只读空文件，把「原路径可写」变成写前 EACCES/EROFS；根目录随后改 555，
    # 防止负载删掉影子再自建。
    os.makedirs(os.path.join(root, "collect"), exist_ok=True)
    shadow = os.path.join(root, "start-claim.json")
    open(shadow, "w").close()
    sh(["mount", "--bind", shadow, shadow])
    sh(["mount", "-o", "remount,bind,ro", shadow])
    sh(["mount", "-t", "tmpfs", "-o", "size=4k,mode=555", "tmpfs",
        os.path.join(root, "collect")])
    for ca in ("/etc/ssl", "/etc/pki", "/etc/crypto-policies"):
        if os.path.exists(ca):
            bind(ca, os.path.join(root, ca.lstrip("/")))
    os.makedirs(os.path.join(root, "etc", "ssl"), exist_ok=True)
    bind(os.path.join(run, "e", "net", "hosts"), os.path.join(root, "etc", "hosts"), ro=True)
    open(os.path.join(root, "etc", "resolv.conf"), "w").write(
        "nameserver 127.0.0.1\noptions timeout:1 attempts:1\n")
    for dev in ("null", "zero", "urandom", "random"):
        bind("/dev/" + dev, os.path.join(root, "dev", dev))
    sh(["mount", "-t", "tmpfs", "-o", "size=%sM,mode=1777" % env["SBP9_TMP_TMPFS_MIB"],
        "tmpfs", os.path.join(root, "tmp")])
    sh(["mount", "-t", "tmpfs", "-o", "size=%sM,mode=755" % env["SBP9_HOME_TMPFS_MIB"],
        "tmpfs", os.path.join(root, "home")])
    sh(["mount", "-t", "proc", "proc", os.path.join(root, "proc")])
    sh(["mount", "--make-rprivate", "/"])
    os.chdir(root)
    os.mkdir(".oldroot")
    sh(["pivot_root", ".", ".oldroot"])
    os.chdir("/")
    sh(["umount", "-l", "/.oldroot"])
    os.rmdir("/.oldroot")
    os.chmod("/", 0o555)      # 影子文件不可被删除/替换（无 DAC_OVERRIDE 即无效）
    return root


def write_probe(path, data=b"x", unlink=False):
    try:
        if unlink:
            os.unlink(path)
        else:
            with open(path, "wb") as f:
                f.write(data)
        return {"ok": True}
    except OSError as e:
        return {"ok": False, "errno": e.errno}


def admission(env, inject=()):
    """沙箱内准入：全部为判定，不是记录。任一失败即不启动负载。

    ``inject`` 只允许伪造「读数」与既定失败项（离线注入验收用），
    不放宽任何真实检查、不触碰宿主保护。
    """
    cfd = collect_fd()
    a = {"uid": os.getuid(), "pid": os.getpid(),
         "collect_fd": cfd, "collect_fd_ok": cfd >= 0,
         "pid1": open("/proc/1/stat").read().split()[0],
         "ns": {k: os.readlink("/proc/self/ns/" + k) for k in ("pid", "net", "mnt", "user")},
         "caps": cap_snapshot(),
         "mounts": len(open("/proc/self/mountinfo").read().strip().splitlines()),
         "hidden": {p: os.path.exists(p) for p in ("/home/user001", "/mnt", "/var/run", "/run/user",
                                                   "/run/systemd", "/boot")},
         "src_files": sum(len(f) for _, _, f in os.walk("/src/hr/hr_interview_schedule")),
         "writable": {p: os.access(p, os.W_OK) for p in ("/cfg", "/out", "/tmp")},
         # 写域：宿主收集文件不可见；两条原路径只是沙箱内只读影子，写必须失败
         "write_domain": {"collect_bin_exists": os.path.exists("/collect/collect.bin"),
                          "start_claim_exists": os.path.exists("/start-claim.json")},
         "limits": {"nofile": resource.getrlimit(resource.RLIMIT_NOFILE)[0],
                    "nproc": resource.getrlimit(resource.RLIMIT_NPROC)[0]}}
    a["src_write"] = write_probe("/src/WRITE-PROBE")
    a["evidence_write"] = write_probe("/evidence/start/WRITE-PROBE")
    a["out_write"] = write_probe("/out/WRITE-PROBE")
    wd = a["write_domain"]
    wd["start_claim_write"] = write_probe("/start-claim.json")
    wd["start_claim_unlink"] = write_probe("/start-claim.json", unlink=True)
    wd["collect_bin_write"] = write_probe("/collect/collect.bin")
    wd["collect_dir_write"] = write_probe("/collect/x")
    wd["root_write"] = write_probe("/ROOT-WRITE-PROBE")
    fails = []
    if a["caps"].get("CapEff", "1") != "0000000000000000":
        fails.append("caps:effective=%s" % a["caps"].get("CapEff"))
    if a["caps"].get("CapBnd", "1") != "0000000000000000":
        fails.append("caps:bounding=%s" % a["caps"].get("CapBnd"))
    if a["caps"].get("NoNewPrivs") != "1":
        fails.append("no_new_privs=%s" % a["caps"].get("NoNewPrivs"))
    if a["pid1"] != "1":
        fails.append("pid1=%s" % a["pid1"])
    if a["src_write"]["ok"]:
        fails.append("src-writable")
    if a["evidence_write"]["ok"]:
        fails.append("evidence-writable")
    if not a["out_write"]["ok"]:
        fails.append("out-not-writable")
    if not a["writable"].get("/cfg"):
        fails.append("cfg-not-writable")
    if not a.get("collect_fd_ok"):
        fails.append("collect-fd-missing")
    wd = a["write_domain"]
    if wd["collect_bin_exists"]:
        fails.append("host-collect-file-visible")
    if wd["start_claim_write"]["ok"] or wd["start_claim_unlink"]["ok"]:
        fails.append("start-claim-shadow-writable")
    if wd["collect_bin_write"]["ok"] or wd["collect_dir_write"]["ok"]:
        fails.append("collect-path-writable")
    if wd["root_write"]["ok"]:
        fails.append("rootfs-root-writable")
    for p, seen in a["hidden"].items():
        if seen:
            fails.append("host-path-visible:" + p)
    # 受控注入：把指定项伪造为失败，验证宿主在「准入不成立」时 start=0 且不放行负载
    for item in inject:
        fails.append("injected:" + item)
        a.setdefault("injected", []).append(item)
    a["fails"] = fails
    a["ok"] = not fails
    return a


def collect_to(fd, cap, meta, out_dir="/out"):
    """有界收集：按 cap 截断（不静默丢），逐文件带 size/sha256，宿主复核后才算成功。

    只收 /out 下的普通文件：不跟随符号链接、不跨出 /out —— 否则负载可用
    「/out/x -> /cfg/...」把宿主凭据副本塞进证据通道。

    回传只写继承来的宿主 fd：沙箱内没有该文件的路径；dup 后写，写失败即
    返回 error（宿主据此判收集失败，不会把缺证据当成功）。
    """
    entries = []
    skipped = []
    for base, dirs, names in os.walk(out_dir):
        dirs.sort()
        for n in sorted(names):
            p = os.path.join(base, n)
            try:
                st = os.lstat(p)
            except OSError:
                continue
            if not os.path.isfile(p) or os.path.islink(p):
                skipped.append(os.path.relpath(p, "/"))
                continue
            real = os.path.realpath(p)
            if not real.startswith(os.path.realpath(out_dir) + os.sep):
                skipped.append(os.path.relpath(p, "/"))
                continue
            entries.append((os.path.relpath(p, "/"), p, st.st_size))
    frames = []
    used = 0
    dropped = 0
    truncated = False
    for name, p, size in entries:
        try:
            with open(p, "rb") as f:
                data = f.read()
        except OSError:
            continue
        header = "FILE %s %d %s\n" % (name, len(data), hashlib.sha256(data).hexdigest())
        need = len(header.encode()) + len(data) + 1
        if used + need > cap:
            truncated = True
            dropped += need
            continue
        frames.append((header.encode(), data))
        used += need
    meta = dict(meta, out_files=len(entries), out_collected=len(frames),
                out_truncated=truncated, out_dropped_bytes=dropped,
                out_skipped=skipped, collect_cap=cap, collect_used=used,
                collect_channel="inherited-fd", collect_fd=fd)
    head = ("%s %s\n" % (COLLECT_MAGIC, json.dumps(meta, ensure_ascii=False, sort_keys=True))).encode()
    try:
        with os.fdopen(os.dup(fd), "wb", buffering=0) as f:
            f.write(head)
            for header, data in frames:
                f.write(header)
                f.write(data)
                f.write(b"\n")
    except OSError as e:
        return {"out_files": len(entries), "collected": len(frames), "truncated": truncated,
                "dropped": dropped, "bytes": 0, "error": e.errno}
    return {"out_files": len(entries), "collected": len(frames), "truncated": truncated,
            "dropped": dropped, "bytes": len(head) + used}


def harden_dumpable(injects=()):
    """启动负载前设为不可 dump；设置失败或回读未知一律不放行。

    这项保护用于阻断同 UID 负载经 /proc/<root-pid>/fd 取得收集句柄，因此失败即停：
    记录 set_rc/errno 与回读值（PR_GET_DUMPABLE、/proc/self/status Dumpable），
    任一项不是 0 就由调用方返回 93，负载零启动、随后有界收证与清理。
    """
    info = {"ok": False, "source": "libc.prctl(PR_SET_DUMPABLE,0)+PR_GET_DUMPABLE",
            "set_rc": None, "set_errno": None, "readback": None, "proc_status": None,
            "injected": None}
    if "dumpable-fail" in injects:
        info.update(set_rc=-1, set_errno=1, injected="dumpable-fail")
        return info
    try:
        import ctypes
        libc = ctypes.CDLL("libc.so.6", use_errno=True)
    except OSError as e:
        info["error"] = "libc-load:%s" % e
        return info
    rc = libc.prctl(PR_SET_DUMPABLE, 0, 0, 0, 0)
    info["set_rc"] = rc
    if rc != 0:
        info["set_errno"] = ctypes.get_errno()
        return info
    if "dumpable-readback-unknown" in injects:
        info["injected"] = "dumpable-readback-unknown"
        return info
    rb = libc.prctl(PR_GET_DUMPABLE, 0, 0, 0, 0)
    info["readback"] = rb
    try:
        with open("/proc/self/status", encoding="utf-8") as f:
            for line in f:
                if line.startswith("Dumpable:"):
                    info["proc_status"] = line.split(":", 1)[1].strip()
    except OSError as e:
        info["status_error"] = str(e)
    info["ok"] = rb == 0 and info["proc_status"] in (None, "0")
    return info


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--run", required=True)
    ap.add_argument("--root", required=True)
    ap.add_argument("--cli-timeout", type=int, default=540)
    ap.add_argument("--payload", default="cli")
    ap.add_argument("--out-mib", type=int, default=16)
    ap.add_argument("--collect-max", type=int, default=4194304)
    ap.add_argument("--fake-mode", default="normal")
    ap.add_argument("--cfg-sha", default="")
    ap.add_argument("--domain-fixture", default="")
    ap.add_argument("--component-sha", default="")
    ap.add_argument("--inject-admission", action="append", default=[])
    ap.add_argument("--inject-dumpable", action="append", default=[])
    a = ap.parse_args()
    # 未知负载必须在任何准备动作前拒绝：不能让 else 分支把未知值当真实 CLI 启动。
    if a.payload not in ("fake", "stub", "cli"):
        print(json.dumps({"ok": False, "blocked": "payload-gate", "start": 0,
                          "payload": a.payload, "reasons": ["payload-unknown"],
                          "source": "sbp9_root"}, ensure_ascii=False))
        return 92
    run = a.run
    env = {}
    with open(os.path.join(BIN, "sbp9_env.sh")) as f:
        for line in f:
            line = line.strip()
            if "=" in line and not line.startswith("#"):
                k, v = line.split("=", 1)
                env[k.strip()] = v.split(" #", 1)[0].strip().strip('"')
    # 绑定值由宿主通过 systemd --setenv 注入（env 文件只放固定配置）
    env["SBP9_TASK_HEX"] = os.environ.get("SBP9_TASK_HEX", "")
    env["SBP9_ATTEMPT"] = os.environ.get("SBP9_ATTEMPT", "1")
    # 收集句柄在 unit 内打开、经 netns 继承而来；沙箱内无对应路径
    cfd = collect_fd()

    build_root(run, os.path.join(run, "rootfs"), os.path.join(a.root, "src", "repo"),
               os.path.join(a.root, "tools"), env, a.out_mib)
    drop_caps()
    adm = admission(env, a.inject_admission)
    meta = {"admission_ok": adm["ok"], "admission_fails": adm["fails"],
            "admission": {k: adm[k] for k in ("uid", "pid1", "ns", "caps", "mounts", "hidden",
                                              "src_files", "writable", "limits", "src_write",
                                              "evidence_write", "out_write",
                                              "write_domain", "collect_fd_ok")},
            "collect_channel": "inherited-fd", "collect_fd_ok": adm["collect_fd_ok"],
            "write_domain": adm["write_domain"],
            "payload": a.payload, "fake_mode": a.fake_mode,
            "task_id": env.get("SBP9_TASK_ID"), "task_id_hex": env.get("SBP9_TASK_HEX", ""),
            "attempt": env.get("SBP9_ATTEMPT", "1"), "out_mib": a.out_mib,
            "collect_max": a.collect_max}
    if not adm["ok"]:
        # 准入不成立：不写 start 声明、不启动负载，只回传准入失败证据
        if cfd >= 0:
            collect_to(cfd, a.collect_max, meta)
        return 90

    # ---- 域名级能力门禁（沙箱层）：只认本次 netns 写下的能力，不认宿主状态文件 ----
    # cli/stub 负载必须在启动前具备 enforced=true 的名称级判定；fake 是非联网合成路径，
    # 不受此门禁，但其结论由宿主标注 scope=fake，不声称真实联网通过。
    dcap = {}
    try:
        with open("/evidence/net/domain-capability.json", encoding="utf-8") as f:
            dcap = json.load(f)
    except (OSError, ValueError):
        dcap = {}
    dgate = {"present": bool(dcap), "enforced": dcap.get("enforced"),
             "method": dcap.get("method"), "scope": dcap.get("scope"),
             "netns_pid": dcap.get("netns_pid")}
    # 方法/scope 必须与负载成对：cli 只认 sni-host-relay/1+real，
    # stub 只认 stub-domain-check+stub；fake 是非联网合成路径，不做域名判定。
    combos = {"cli": ("sni-host-relay/1", "real"),
              "stub": ("stub-domain-check", "stub")}
    if a.payload == "fake":
        dgate["ok"] = True
        dgate["skipped"] = "fake-nonnetwork"
    else:
        want = combos[a.payload]
        dgate["required"] = {"method": want[0], "scope": want[1]}
        dgate["ok"] = (dcap.get("enforced") is True and dcap.get("method") == want[0]
                       and dcap.get("scope") == want[1])
    meta["domain_gate"] = dgate
    if a.payload != "fake" and not dgate["ok"]:
        meta["domain_gate"]["blocked_before_payload"] = True
        if cfd >= 0:
            collect_to(cfd, a.collect_max, meta)
        return 91

    # ---- FD 保护（必须成立）：设置/回读失败即拒绝启动负载 ----
    dguard = harden_dumpable(a.inject_dumpable)
    meta["dumpable"] = 0 if dguard["ok"] else -1
    meta["dumpable_guard"] = dguard
    if not dguard["ok"]:
        dguard["blocked_before_payload"] = True
        if cfd >= 0:
            collect_to(cfd, a.collect_max, meta)
        return 93

    # ---- 出网门禁（替身路径不适用）：本 run 实测能力 + 活体探针，失败零启动 ----
    eg = ({"ok": True, "skipped": "fixture-stub", "checks": {}}
          if a.domain_fixture == "stub" else egress_gate(a.cfg_sha, a.component_sha))
    meta["egress_gate"] = eg
    if not eg["ok"]:
        eg["blocked_before_payload"] = True
        if cfd >= 0:
            collect_to(cfd, a.collect_max, meta)
        return 94

    # ---- 工具版本自检（沙箱内，判定用） ----
    ver = sh(["/usr/bin/node", "/tools/qodercli/bundle/qodercli.js", "--version"], check=False)
    claim = {"ts": int(time.time()), "run": os.path.basename(run),
             "admission_ok": True, "admission_fails": [], "pid1": adm["pid1"],
             "ns": adm["ns"], "caps": adm["caps"], "mounts": adm["mounts"],
             "hidden": adm["hidden"], "src_write": adm["src_write"],
             "evidence_write": adm["evidence_write"], "out_write": adm["out_write"],
             "out_mib": a.out_mib, "collect_max": a.collect_max,
             "payload": a.payload, "fake_mode": a.fake_mode,
             "task_id": env.get("SBP9_TASK_ID"), "task_id_hex": env.get("SBP9_TASK_HEX", ""),
             "attempt": env.get("SBP9_ATTEMPT", "1"),
             "cli_version": (ver.stdout or ver.stderr).strip()[:200],
             "cli_version_rc": ver.returncode}
    # 可信启动声明不再落任何负载可见文件：只存在本进程内存 → collect 帧 meta.start。
    # 宿主从帧里物化 c/start-claim.json 仅作取证副本，不参与放行判断。
    claim["egress_gate"] = eg
    # The model is an executed argv fact, recorded before the payload starts.
    claim["model"] = env.get("SBP9_MODEL")
    claim["cfg_sha256"] = a.cfg_sha
    claim["component_sha256"] = a.component_sha
    claim["collect_channel"] = "inherited-fd"
    claim["collect_fd"] = cfd
    claim["write_domain"] = adm["write_domain"]
    claim["domain_gate"] = dgate
    claim["dumpable_guard"] = dguard
    claim_sha = hashlib.sha256(json.dumps(claim, ensure_ascii=False, indent=2,
                                         sort_keys=True).encode()).hexdigest()
    meta["start"] = claim
    meta["start_claim_sha256"] = claim_sha
    meta["admission"] = {k: claim.get(k) for k in ("caps", "hidden", "src_write",
                                                   "evidence_write", "out_write", "mounts",
                                                   "write_domain")}
    # 负载启动前已由 harden_dumpable() 设为不可 dump：同 UID 负载无法经
    # /proc/<本进程>/fd 拿到收集句柄；设置/回读失败已在此前返回 93，不会到这里。
    # 句柄盘点：只允许收集 fd 指向宿主 c/collect.bin；其余 fd 留给 stdio/内部使用。
    fds = {}
    for n in sorted(os.listdir("/proc/self/fd"), key=lambda x: int(x)):
        try:
            fds[int(n)] = os.readlink("/proc/self/fd/" + n)
        except OSError:
            continue
    meta["fd_audit"] = {"collect_fd": cfd,
                        "collect_target": fds.get(cfd, ""),
                        "open_fds": sorted(fds)}

    t0 = time.time()
    if a.payload == "fake":
        cmd = ["/usr/bin/python3", "/tools9/fake_payload.py", "--mode", a.fake_mode]
        cli_env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": "/home", "TMPDIR": "/tmp",
                   "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8", "TERM": "dumb",
                   "SBP9_TASK_ID": env.get("SBP9_TASK_ID", ""),
                   "SBP9_TASK_HEX": env.get("SBP9_TASK_HEX", ""),
                   "SBP9_ATTEMPT": env.get("SBP9_ATTEMPT", "1"),
                   "SBP9_BASE_SHA": env.get("SBP9_BASE_SHA", ""),
                   "SBP9_HEAD_SHA": env.get("SBP9_HEAD_SHA", ""),
                   "SBP9_PROJECT_ID": env.get("SBP9_PROJECT_ID", ""),
                   "SBP9_MR_IID": env.get("SBP9_MR_IID", ""),
                   "SBP9_TARGET_BRANCH": env.get("SBP9_TARGET_BRANCH", ""),
                   "SBP9_CFG_SHA": env.get("SBP9_CFG_SHA", "")}
        timeout = min(a.cli_timeout, 120)
    elif a.payload == "stub":
        # 无网络、不读凭据的 CLI 替身：启动即写 /out/stub-starts.log 供「零/一次启动」取证
        cmd = ["/usr/bin/python3", "/tools9/cli_stub.py"]
        cli_env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": "/home", "TMPDIR": "/tmp",
                   "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8", "TERM": "dumb",
                   "SBP9_TASK_ID": env.get("SBP9_TASK_ID", ""),
                   "SBP9_TASK_HEX": env.get("SBP9_TASK_HEX", ""),
                   "SBP9_ATTEMPT": env.get("SBP9_ATTEMPT", "1"),
                   "SBP9_PROJECT_ID": env.get("SBP9_PROJECT_ID", ""),
                   "SBP9_MR_IID": env.get("SBP9_MR_IID", ""),
                   "SBP9_TARGET_BRANCH": env.get("SBP9_TARGET_BRANCH", ""),
                   "SBP9_HEAD_SHA": env.get("SBP9_HEAD_SHA", "")}
        timeout = min(a.cli_timeout, 120)
    else:
        prompt = open("/evidence/input/prompt.txt", encoding="utf-8").read()
        cmd = ["/usr/bin/node", "/tools/qodercli/bundle/qodercli.js", "--config-dir", "/cfg",
               "--print", "--output-format", "stream-json",
               "--permission-mode", "bypass_permissions", "--strict-mcp-config",
               "--model", env["SBP9_MODEL"],
               "--tools"] + env["SBP9_TOOLS"].split(",") + ["--", prompt]
        # 出站唯一通道：显式代理 + 沙箱 DNS 钉到中继；TLS 校验保持默认开启。
        # 即使 CLI 不读代理变量，直连也会被 nft 拦或经 DNS 落到中继再按 SNI 判定。
        cli_env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": "/home", "TMPDIR": "/tmp",
                   "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8", "QODER_CONFIG_DIR": "/cfg",
                   "TERM": "dumb", "CI": "1",
                   "HTTPS_PROXY": "http://10.99.0.1:3128",
                   "HTTP_PROXY": "http://10.99.0.1:3128",
                   "https_proxy": "http://10.99.0.1:3128",
                   "http_proxy": "http://10.99.0.1:3128",
                   "NO_PROXY": "", "no_proxy": "", "NODE_USE_ENV_PROXY": "1",
                   "SBP9_CFG_SHA": a.cfg_sha}
        timeout = a.cli_timeout
    # close_fds=True 显式断言：负载及其子进程都不继承收集句柄（cli_env 也不含 FD 号码）。
    proc = subprocess.Popen(cmd, cwd="/src", env=cli_env, stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            start_new_session=True, close_fds=True)
    pump = capped_writer(int(env.get("SBP9_TAIL_KEEP", "0")))
    box = {}
    th = [threading.Thread(target=lambda: box.update(stdout=pump(
              proc.stdout, "/out/stdout.jsonl", int(env["SBP9_STDOUT_MAX"])))),
          threading.Thread(target=lambda: box.update(stderr=pump(
              proc.stderr, "/out/stderr.log", int(env["SBP9_STDERR_MAX"]))))]
    for t in th:
        t.start()
    timed_out = False
    try:
        rc = proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except OSError:
            pass
        try:
            rc = proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
            rc = proc.wait(timeout=10)
    for t in th:
        t.join(timeout=15)
    # 收集前先清掉负载可能留下的子进程：避免收集期间仍有写者破坏回传帧。
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except OSError:
        pass
    time.sleep(0.2)
    meta.update({"cli": {"rc": rc, "timed_out": timed_out,
                         "wall_s": round(time.time() - t0, 1),
                         "stdout_bytes": box.get("stdout", 0),
                         "stderr_bytes": box.get("stderr", 0),
                         "stdout_truncated": box.get("stdout", 0) > int(env["SBP9_STDOUT_MAX"]),
                         "stderr_truncated": box.get("stderr", 0) > int(env["SBP9_STDERR_MAX"]),
                         "payload": a.payload, "tools": env["SBP9_TOOLS"],
                         "model": env.get("SBP9_MODEL")}})
    coll = collect_to(cfd, a.collect_max, meta)
    ok = rc == 0 and not timed_out and not coll["truncated"] and "error" not in coll
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
