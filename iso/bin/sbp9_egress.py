#!/usr/bin/env python3
"""sbp9_egress.py — 沙箱 netns 侧的受控出网装配（双 netns + 中继）。

拓扑：
  沙箱 netns(A)                          出网 netns(B, 同一 user ns 内 unshare -n)
  veth-s 10.99.0.2/30  <-- veth pair -->  veth-e 10.99.0.1/30
  lo + 本地 DNS stub(127.0.0.1:53)        slirp4netns tap0 -> 唯一真实出站
  nft: 默认 drop，只放行到中继             sbp9_egress_relay.py 监听 :3128

约定：A 无默认路由、无 IPv6、无上游 DNS；负载无论走 HTTPS_PROXY 还是直连，
都必须先到中继，由中继按「登记域名 + 443 + ClientHello SNI」判定。
"""
import hashlib
import json
import os
import socket
import struct
import subprocess
import threading
import time

RELAY_IP = "10.99.0.1"
SANDBOX_IP = "10.99.0.2"
PROXY_PORT = 3128
RELAY = "sbp9_egress_relay.py"


def canon_sha(pol):
    """策略的规范摘要（不含自证的 _sha256 字段），宿主/沙箱两侧独立重算。"""
    body = {k: v for k, v in pol.items() if k != "_sha256"}
    return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":"))
                          .encode()).hexdigest()


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def validate_policy(pol):
    """策略自检：只要有一项不合规就整体拒绝（不给「差不多」的放行）。"""
    bad = []
    hosts = pol.get("hosts")
    if not isinstance(hosts, list) or not hosts:
        bad.append("hosts-empty")
        hosts = []
    for h in hosts:
        if not isinstance(h, str) or not h or h.startswith("*") or h.startswith(".") \
                or "/" in h or ":" in h or h != h.lower():
            bad.append("host-not-exact:%r" % h)
        elif sum(c.isalnum() or c in ".-" for c in h) != len(h):
            bad.append("host-charset:%r" % h)
    if pol.get("ports") != [443]:
        bad.append("ports-must-be-[443]")
    if pol.get("method") != "sni-host-relay/1":
        bad.append("method-unknown:%r" % pol.get("method"))
    if pol.get("scope") != "real":
        bad.append("scope-unknown:%r" % pol.get("scope"))
    if pol.get("tls_verify") is not True:
        bad.append("tls-verify-must-stay-on")
    if pol.get("allow_ip_literal") is not False:
        bad.append("ip-literal-must-be-denied")
    if pol.get("allow_no_sni") is not False:
        bad.append("no-sni-must-be-denied")
    if not isinstance(pol.get("version"), int):
        bad.append("version-missing")
    return {"ok": not bad, "reasons": bad}


def write_policy_copy(run, src, out):
    """把策略复制进本次 run（含自身 sha），供沙箱内独立复核。"""
    pol = json.load(open(src, encoding="utf-8"))
    sha = canon_sha(pol)
    pol["_sha256"] = sha
    dst = os.path.join(run, "e", "net", "egress-policy.json")
    with open(dst, "w", encoding="utf-8") as f:
        json.dump(pol, f, ensure_ascii=False, indent=2)
        f.write("\n")
    return pol, sha, dst


def build_nft(out):
    """沙箱侧只放行中继；其余（含真实 IP、IPv6、上游 DNS）一律 drop 并计数。"""
    rules = ["table inet egr {", "  chain output {",
             "    type filter hook output priority 0; policy drop;",
             '    oif "lo" accept']
    rules += ["    ip daddr %s tcp dport %d counter accept" % (RELAY_IP, PROXY_PORT)]
    rules += ["    counter drop", "  }", "}"]
    path = os.path.join(out, "rules.nft")
    open(path, "w").write("\n".join(rules) + "\n")
    return path


class DnsStub:
    """A 内唯一解析器：只把登记域名解析到中继，其余 NXDOMAIN（不做转发）。"""

    def __init__(self, hosts, out):
        self.hosts = {h.lower() for h in hosts}
        self.log = os.path.join(out, "dns-log.jsonl")
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 53))
        self.sock.settimeout(0.5)
        self.stop = threading.Event()
        self.th = threading.Thread(target=self.loop, daemon=True)

    def start(self):
        self.th.start()

    def loop(self):
        while not self.stop.is_set():
            try:
                data, peer = self.sock.recvfrom(1024)
            except socket.timeout:
                continue
            except OSError:
                return
            try:
                self.answer(data, peer)
            except Exception:  # noqa: BLE001
                pass

    def answer(self, data, peer):
        if len(data) < 17:
            return
        tid = data[:2]
        p, labels = 12, []
        while data[p] != 0:
            n = data[p]
            labels.append(data[p + 1:p + 1 + n].decode("ascii", "replace"))
            p += 1 + n
        p += 1
        name = ".".join(labels).lower()
        qtype, qclass = struct.unpack(">HH", data[p:p + 4])
        q = data[12:p + 4]
        allowed = name in self.hosts and qtype == 1
        if allowed:
            resp = (tid + b"\x81\x80" + struct.pack(">HHHH", 1, 1, 0, 0) + q +
                    b"\xc0\x0c" + struct.pack(">HHIH", 1, 1, 5, 4) +
                    socket.inet_aton(RELAY_IP))
        else:
            resp = tid + b"\x81\x83" + struct.pack(">HHHH", 1, 0, 0, 0) + q
        self.sock.sendto(resp, peer)
        try:
            with open(self.log, "a", encoding="utf-8") as f:
                f.write(json.dumps({"ts": int(time.time()), "name": name,
                                    "qtype": qtype, "answer": RELAY_IP if allowed else None,
                                    "rcode": 0 if allowed else 3},
                                   ensure_ascii=False) + "\n")
        except OSError:
            pass

    def close(self):
        self.stop.set()
        try:
            self.sock.close()
        except OSError:
            pass


def mk_client_hello(sni):
    """手工构造无密钥的 ClientHello（只为让中继看到 SNI/无 SNI）。"""
    if sni:
        name = sni.encode("ascii")
        # server_name 扩展体：list_len(2) + type(1)=0 + name_len(2) + name
        sn = struct.pack(">H", 3 + len(name)) + b"\x00" + \
            struct.pack(">H", len(name)) + name
        exts = struct.pack(">HH", 0, len(sn)) + sn
    else:
        exts = struct.pack(">HH", 11, 2) + b"\x00\x00"  # ec_point_formats，无 SNI
    body = (b"\x03\x03" + os.urandom(32) + b"\x00" +
            struct.pack(">H", 2) + b"\x00\x2f" + b"\x01\x00" +
            struct.pack(">H", len(exts)) + exts)
    hs = b"\x01" + struct.pack(">I", len(body))[1:] + body
    return b"\x16\x03\x01" + struct.pack(">H", len(hs)) + hs


def _recv_head(s, limit=4096):
    """读满 CONNECT 响应头（含结尾空行），避免把残余 \\r\\n 误当成上游字节。"""
    buf = b""
    while b"\r\n\r\n" not in buf and len(buf) < limit:
        chunk = s.recv(1)
        if not chunk:
            break
        buf += chunk
    return buf


def tls_probe(connect_host=None, sni=None, timeout=5):
    """按代理语义探一次：先 CONNECT（可选），再发 ClientHello，看是否被放到上游。"""
    s = socket.socket()
    s.settimeout(timeout)
    res = {"connect_host": connect_host, "sni": sni}
    try:
        s.connect((RELAY_IP, PROXY_PORT))
        if connect_host:
            s.sendall(("CONNECT %s:443 HTTP/1.1\r\nHost: %s:443\r\n\r\n"
                       % (connect_host, connect_host)).encode())
            head = _recv_head(s)
            res["connect_reply"] = head.split(b"\r\n", 1)[0].decode("latin-1").strip()
            if not res["connect_reply"].startswith("HTTP/1.1 200"):
                res["ok"] = False
                return res
        s.sendall(mk_client_hello(sni))
        s.settimeout(timeout)
        try:
            data = s.recv(256)
            res["upstream_bytes"] = len(data)
            res["ok"] = bool(data)
        except socket.timeout:
            res["upstream_bytes"] = 0
            res["ok"] = False
            res["err"] = "timeout"
        except OSError as e:
            res["upstream_bytes"] = 0
            res["ok"] = False
            res["err"] = type(e).__name__
    except Exception as e:  # noqa: BLE001
        res["ok"] = False
        res["err"] = type(e).__name__
    finally:
        s.close()
    return res


def tcp_probe(ip, port, timeout=3):
    s = socket.socket()
    s.settimeout(timeout)
    t0 = time.time()
    try:
        s.connect((ip, port))
        return {"ok": True, "ms": int((time.time() - t0) * 1000)}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "err": type(e).__name__, "ms": int((time.time() - t0) * 1000)}
    finally:
        s.close()


def dns_ask(name, timeout=3):
    tid = 0x5A5A
    q = struct.pack(">HHHHHH", tid, 0x0100, 1, 0, 0, 0)
    for part in name.split("."):
        q += bytes([len(part)]) + part.encode()
    q += b"\x00" + struct.pack(">HH", 1, 1)
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.settimeout(timeout)
    try:
        s.sendto(q, ("127.0.0.1", 53))
        data, _ = s.recvfrom(1024)
    except Exception as e:  # noqa: BLE001
        return {"answered": False, "err": type(e).__name__}
    finally:
        s.close()
    rcode = data[3] & 0x0F
    ans = None
    if struct.unpack(">H", data[6:8])[0] and len(data) >= 4:
        ans = socket.inet_ntoa(data[-4:])
    return {"answered": True, "rcode": rcode, "answer": ans}


def setup(run, out, policy_path, cfg_sha, inject=(), wait=25):
    """建立 B、veth、DNS stub、nft；返回装配结果（不启动负载）。"""
    pol, pol_sha, pol_dst = write_policy_copy(run, policy_path, out)
    relay_py = os.path.join(os.path.dirname(os.path.abspath(__file__)), RELAY)
    ev = {"policy": pol, "policy_sha256": pol_sha, "policy_path": pol_dst,
          "component_sha256": sha256_file(relay_py), "cfg_sha256": cfg_sha,
          "topology": {"sandbox_netns": os.readlink("/proc/self/ns/net"),
                       "sandbox_ip": SANDBOX_IP, "relay_ip": RELAY_IP,
                       "proxy_port": PROXY_PORT,
                       "user_ns": os.readlink("/proc/self/ns/user")},
          "steps": [], "errors": []}
    # 1) 出网 netns：同一 user ns 内 unshare -n，起中继（先落 boot 再 bind）
    relay = subprocess.Popen(["unshare", "-n", "--", "python3", relay_py,
                             "--listen", "%s:%d" % (RELAY_IP, PROXY_PORT),
                             "--policy", pol_dst, "--out", out],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    ev["relay_pid"] = relay.pid
    boot = os.path.join(out, "relay-boot.json")
    ready = os.path.join(out, "relay-ready.json")
    t0 = time.time()
    while time.time() - t0 < wait and relay.poll() is None and not os.path.exists(boot):
        time.sleep(0.1)
    ev["steps"].append({"name": "relay-boot", "ok": os.path.exists(boot),
                        "rc": relay.poll()})
    if not os.path.exists(boot):
        ev["errors"].append("relay-boot-missing")
        return ev, relay
    b = json.load(open(boot))
    ev["relay_netns"] = b.get("ns_net")
    # 2) veth：A 侧建对，B 侧挪入并配置；两侧都显式关 IPv6
    cmds = [
        ["ip", "link", "add", "veth-s", "type", "veth", "peer", "name", "veth-e"],
        ["ip", "link", "set", "veth-e", "netns", str(b["pid"])],
        ["ip", "addr", "add", "%s/30" % SANDBOX_IP, "dev", "veth-s"],
        ["ip", "link", "set", "veth-s", "up"],
        ["ip", "link", "set", "lo", "up"],
        ["nsenter", "-t", str(b["pid"]), "-n", "--", "ip", "addr", "add",
         "%s/30" % RELAY_IP, "dev", "veth-e"],
        ["nsenter", "-t", str(b["pid"]), "-n", "--", "ip", "link", "set", "veth-e", "up"],
        ["nsenter", "-t", str(b["pid"]), "-n", "--", "ip", "link", "set", "lo", "up"],
    ]
    for c in cmds:
        r = subprocess.run(c, capture_output=True, text=True)
        ev["steps"].append({"name": " ".join(c[:4]), "rc": r.returncode,
                            "err": (r.stderr or "").strip()[:200]})
        if r.returncode != 0:
            ev["errors"].append("cmd-fail:%s" % " ".join(c[:4]))
    for ns in ("self", str(b["pid"])):
        c = (["sysctl", "-qw", "net.ipv6.conf.all.disable_ipv6=1"] if ns == "self"
             else ["nsenter", "-t", ns, "-n", "--", "sysctl", "-qw",
                   "net.ipv6.conf.all.disable_ipv6=1"])
        r = subprocess.run(c, capture_output=True, text=True)
        ev["steps"].append({"name": "disable-ipv6:" + ns, "rc": r.returncode})
    # 3) DNS stub（A 内 127.0.0.1:53）
    dns = DnsStub(pol["hosts"], out)
    dns.start()
    ev["dns_stub"] = {"listen": "127.0.0.1:53", "hosts": pol["hosts"]}
    # 4) nft：只放行中继
    path = build_nft(out)
    r = subprocess.run(["/usr/sbin/nft", "-f", path], capture_output=True, text=True)
    ev["steps"].append({"name": "nft-apply", "rc": r.returncode,
                        "err": (r.stderr or "").strip()[:300]})
    if r.returncode != 0:
        ev["errors"].append("nft-apply-failed")
    t0 = time.time()
    while time.time() - t0 < wait and relay.poll() is None and not os.path.exists(ready):
        time.sleep(0.1)
    ev["steps"].append({"name": "relay-ready", "ok": os.path.exists(ready),
                        "rc": relay.poll()})
    if not os.path.exists(ready):
        ev["errors"].append("relay-ready-missing")
    else:
        ev["relay"] = json.load(open(ready))
    return ev, relay


def probes(pol, sentinel=None):
    """判定式哨兵：允许必通、拒绝必不通；任何不符都不放行负载。"""
    hosts = pol["hosts"]
    first = hosts[0]
    rows = [
        {"name": "relay-reachable", "expect": "allow", "negative": False,
         "result": tcp_probe(RELAY_IP, PROXY_PORT, 4)},
        {"name": "unregistered-host", "expect": "deny",
         "result": tls_probe(connect_host="blocked.invalid", sni="blocked.invalid")},
        {"name": "registered-sni-mismatch", "expect": "deny",
         "result": tls_probe(connect_host=first, sni="blocked.invalid")},
        {"name": "no-sni", "expect": "deny",
         "result": tls_probe(connect_host=None, sni=None)},
        {"name": "bare-ip-direct", "expect": "deny", "negative": True,
         "result": tcp_probe("1.1.1.1", 443, 3)},
        {"name": "sandbox-peer-not-proxy", "expect": "deny", "negative": True,
         "result": tcp_probe(SANDBOX_IP, PROXY_PORT, 2)},
        {"name": "slirp-dns-unreachable", "expect": "deny", "negative": True,
         "result": tcp_probe("10.0.2.3", 53, 2)},
        {"name": "ipv6-direct", "expect": "deny", "negative": True,
         "result": {"ok": False, "err": "disabled",
                    "addr": _v6_addrs(), "skipped": not _v6_addrs()}},
        {"name": "dns-allowed-name", "expect": "allow", "dns": True,
         "result": dns_ask(first)},
        {"name": "dns-unregistered-name", "expect": "deny", "dns": True,
         "result": dns_ask("blocked.invalid")},
    ]
    if sentinel:
        # 夹具模式（仅验收用）：把登记域名映射到本地 TLS 哨兵，验证「放行真的能过」。
        rows.insert(1, {"name": "allow-listed-via-sentinel", "expect": "allow",
                        "fixture": True, "result": sentinel})
    return rows


def _v6_addrs():
    try:
        out = subprocess.run(["ip", "-6", "-o", "addr", "show"], capture_output=True,
                             text=True).stdout
    except OSError:
        return []
    return [l.split()[3] for l in out.splitlines() if " inet6 " in l
            and " fe80:" not in l]


def verdict(rows):
    bad = []
    for r in rows:
        res = r["result"]
        if r.get("dns"):
            if r["expect"] == "allow":
                if not (res.get("answer") == RELAY_IP):
                    bad.append("dns-allow-broken:" + r["name"])
            elif res.get("rcode") != 3:
                bad.append("dns-deny-broken:" + r["name"])
        elif r.get("name") == "ipv6-direct":
            if res.get("addr"):
                bad.append("ipv6-present")
        elif r["expect"] == "allow":
            if not res.get("ok"):
                bad.append("allow-unreachable:" + r["name"])
        else:
            if res.get("ok"):
                bad.append("deny-reachable:" + r["name"])
    return bad
