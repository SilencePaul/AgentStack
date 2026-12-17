#!/usr/bin/env python3
"""sbp9_egress_relay.py — 出网 netns 内的受控通道（唯一出站路径）。

职责：在独立 netns（own 于同一 user ns）里监听 veth 侧代理端口，
只放行「登记域名 + 登记端口」，并在 CONNECT 隧道内再校验 TLS ClientHello
的 SNI；裸 IP 与无 SNI 一律拒绝。

边界（必须如实披露，不夸大）：
  * 授权判定只看两处明文：CONNECT 的 authority（host:port）与 TLS ClientHello
    的 SNI；不读取加密后的 HTTP Host/:authority，也不做应用层授权。
  * 同一 IP 上换未登记域名会被拒；已登记域名之间的流量不做应用层区分。
  * ECH/DoH 等加密名称不可见：ECH 下 SNI 不是真实目标名（按 SNI 判定即失配），
    DoH 可绕过本地 DNS stub，属未覆盖行为，不能据此声称「全部拦截」。
  * CONNECT 之后的正文不解析、不落盘；日志只记域名/端口/判定/字节数。
  * 上游只用 slirp 内置 DNS（10.0.2.3）解析登记域名，不用宿主解析器。
"""
import argparse
import json
import os
import socket
import struct
import sys
import threading
import time

DEFAULT_MAX_ACTIVE_CONNS = 256  # 并发活动连接默认上限；可被 policy/CLI 覆盖
REC_MAX = 16384


def log_line(path, obj):
    try:
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(obj, ensure_ascii=False) + "\n")
    except OSError:
        pass


def dns_a(name, server, timeout=4.0):
    """向 slirp 内置 DNS 查 A 记录（受控通道内的唯一解析来源）。"""
    tid = os.getpid() & 0xFFFF
    q = struct.pack(">HHHHHH", tid, 0x0100, 1, 0, 0, 0)
    for part in name.rstrip(".").split("."):
        q += bytes([len(part)]) + part.encode("ascii")
    q += b"\x00" + struct.pack(">HH", 1, 1)
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.settimeout(timeout)
    try:
        s.sendto(q, server)
        data, _ = s.recvfrom(1500)
    finally:
        s.close()
    if len(data) < 12:
        return None
    ancount = struct.unpack(">H", data[6:8])[0]
    p = 12
    while data[p] != 0:  # skip qname
        p += data[p] + 1
    p += 5  # zero + qtype + qclass
    for _ in range(ancount):
        if data[p] & 0xC0 == 0xC0:
            p += 2
        else:
            while data[p] != 0:
                p += data[p] + 1
            p += 1
        rt, rclass, ttl, rdlen = struct.unpack(">HHIH", data[p:p + 10])
        p += 10
        if rt == 1 and rdlen == 4:
            return socket.inet_ntoa(data[p:p + 4])
        p += rdlen
    return None


def parse_sni(buf):
    """从 TLS 记录里取 SNI；不是 ClientHello 或没有 SNI 都返回 None。"""
    if len(buf) < 5 or buf[0] != 0x16 or buf[1] != 0x03:
        return None
    rec_len = int.from_bytes(buf[3:5], "big")
    hs = buf[5:5 + rec_len]
    if len(hs) < 4 or hs[0] != 1:
        return None
    p = 4 + 2 + 32
    if p + 1 > len(hs):
        return None
    sid = hs[p]
    p += 1 + sid
    if p + 2 > len(hs):
        return None
    csl = int.from_bytes(hs[p:p + 2], "big")
    p += 2 + csl
    if p + 1 > len(hs):
        return None
    cl = hs[p]                      # 压缩方法列表：长度字节 + 方法
    p += 1 + cl
    if p + 2 > len(hs):
        return None
    el = int.from_bytes(hs[p:p + 2], "big")
    p += 2
    end = min(len(hs), p + el)
    while p + 4 <= end:
        et = int.from_bytes(hs[p:p + 2], "big")
        ln = int.from_bytes(hs[p + 2:p + 4], "big")
        p += 4
        if et == 0 and p + 5 <= len(hs):
            # server_name ext: list_len(2) + type(1) + len(2) + name
            nlen = int.from_bytes(hs[p + 3:p + 5], "big")
            name = hs[p + 5:p + 5 + nlen].decode("ascii", "replace").strip().lower()
            return name or None
        p += ln
    return None


def recv_tls_record(sock, head):
    """收满一个 TLS 记录（客户端握手首包通常跨不过一条记录）。"""
    buf = head
    if len(buf) < 5:
        buf += sock.recv(5 - len(buf))
    if len(buf) < 5:
        return buf
    need = 5 + int.from_bytes(buf[3:5], "big")
    if need > REC_MAX:
        return buf
    while len(buf) < need:
        chunk = sock.recv(need - len(buf))
        if not chunk:
            break
        buf += chunk
    return buf


class Permit:
    """一次受理的凭证：release 幂等，正常/异常/拒绝/启动失败走同一条归还路径。"""

    def __init__(self, limiter):
        self.limiter = limiter
        self._released = False
        self._lock = threading.Lock()

    def release(self):
        with self._lock:
            if self._released:
                return False
            self._released = True
        with self.limiter.lock:
            self.limiter.active -= 1
        return True


class ConnLimiter:
    """并发活动连接数与累计请求预算分开计量，取额度与归还都持锁。

    - active/max_active：同一时刻正在处理的连接数（受控并发额度）。
    - total/max_total：整轮累计受理的请求数（0 表示只受并发额度约束）。
    拒绝发生在创建处理线程之前；拒绝本身不占活动额度，也不计入 total。
    """

    def __init__(self, max_active, max_total=0):
        self.lock = threading.Lock()
        self.max_active = max(1, int(max_active))
        self.max_total = max(0, int(max_total or 0))
        self.active = 0
        self.total = 0
        self.denied_active = 0
        self.denied_total = 0

    def acquire(self):
        with self.lock:
            if self.max_total and self.total >= self.max_total:
                self.denied_total += 1
                return None, "max-total-requests"
            if self.active >= self.max_active:
                self.denied_active += 1
                return None, "max-conns"
            self.active += 1
            self.total += 1
            return Permit(self), None

    def snapshot(self):
        with self.lock:
            return {"active": self.active, "total": self.total,
                    "max_active": self.max_active, "max_total": self.max_total,
                    "denied_active": self.denied_active,
                    "denied_total": self.denied_total}


class Relay:
    def __init__(self, a, pol, outdir):
        self.a = a
        self.pol = pol
        self.outdir = outdir
        self.hosts = {h.lower() for h in pol["hosts"]}
        self.ports = {int(p) for p in pol["ports"]}
        self.fixture = pol.get("fixture") is True
        self.fmap = pol.get("fixture_map") or {}
        self.dns = (pol.get("dns") or "10.0.2.3:53").split(":")
        self.log = os.path.join(outdir, "relay-log.jsonl")
        # 并发额度与累计请求预算分开：不再共用一个 conns 计数器。
        self.max_active = int(getattr(a, "max_conns", 0) or pol.get("max_conns")
                              or DEFAULT_MAX_ACTIVE_CONNS)
        self.max_total = int(getattr(a, "max_total_requests", 0)
                             or pol.get("max_total_requests") or 0)
        self.limiter = ConnLimiter(self.max_active, self.max_total)

    def decision(self, **kw):
        kw.update({"ts": int(time.time()), "pid": os.getpid()})
        log_line(self.log, kw)

    def upstream(self, host):
        if self.fixture and host in self.fmap:
            ip, port = self.fmap[host].rsplit(":", 1)
            return ip, int(port)
        ip = dns_a(host, (self.dns[0], int(self.dns[1]) if len(self.dns) > 1 else 53))
        return (ip, 443) if ip else (None, None)

    def handle(self, c, permit=None):
        """处理一条已获许可的连接；permit 由 accept 循环在创建线程前取得。"""
        try:
            self._handle(c)
        except Exception as e:  # noqa: BLE001
            self.decision(decision="deny", reason="error:" + type(e).__name__)
        finally:
            try:
                c.close()
            except OSError:
                pass
            if permit is not None:
                permit.release()

    def _handle(self, c):
        c.settimeout(self.a.idle_timeout)
        head = c.recv(4096)
        if not head:
            return
        connect_host = None
        if head.startswith(b"CONNECT "):
            line = head.split(b"\r\n", 1)[0].decode("latin-1")
            parts = line.split()
            if len(parts) < 2 or ":" not in parts[1]:
                self.decision(decision="deny", reason="bad-connect-line")
                c.sendall(b"HTTP/1.1 400 Bad Request\r\n\r\n")
                return
            host, port = parts[1].rsplit(":", 1)
            host = host.strip().lower()
            if not port.isdigit() or int(port) not in self.ports:
                self.decision(decision="deny", reason="port-not-allowed:%s" % port,
                              host=host)
                c.sendall(b"HTTP/1.1 403 Forbidden\r\n\r\n")
                return
            if host not in self.hosts:
                self.decision(decision="deny", reason="host-not-allowed", host=host)
                c.sendall(b"HTTP/1.1 403 Forbidden\r\n\r\n")
                return
            connect_host = host
            c.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            head = b""
            while len(head) < 5:
                chunk = c.recv(4096)
                if not chunk:
                    self.decision(decision="deny", reason="empty-tunnel", host=host)
                    return
                head += chunk
        if head[:1] != b"\x16":
            # 只记首 12 字节十六进制（足够分辨 HTTP 绝对 URI/垃圾包，不含头与正文）
            self.decision(decision="deny", reason="not-tls", host=connect_host,
                          head_hex=head[:12].hex())
            return
        buf = recv_tls_record(c, head)
        sni = parse_sni(buf)
        if not sni:
            self.decision(decision="deny", reason="no-sni", host=connect_host)
            return
        if sni not in self.hosts:
            self.decision(decision="deny", reason="sni-not-allowed", sni=sni,
                          host=connect_host)
            return
        if connect_host and sni != connect_host:
            self.decision(decision="deny", reason="sni-mismatch-connect",
                          sni=sni, host=connect_host)
            return
        ip, port = self.upstream(sni)
        if not ip:
            self.decision(decision="deny", reason="resolve-failed", sni=sni)
            return
        try:
            u = socket.create_connection((ip, port), timeout=self.a.connect_timeout)
        except OSError as e:
            self.decision(decision="deny", reason="upstream-failed:" + type(e).__name__,
                          sni=sni, ip=ip)
            return
        try:
            u.sendall(buf)
            self.decision(decision="allow", sni=sni, ip=ip, port=port,
                          via="connect" if connect_host else "transparent")
            self.splice(c, u, sni)
        finally:
            try:
                u.close()
            except OSError:
                pass

    def splice(self, c, u, sni=""):
        sent = recvd = 0
        cap = self.a.max_bytes

        def pump(src, dst, direction):
            nonlocal sent, recvd
            try:
                while True:
                    chunk = src.recv(65536)
                    if not chunk:
                        break
                    if direction == "up":
                        recvd += len(chunk)
                    else:
                        sent += len(chunk)
                    if recvd + sent > cap:
                        self.decision(decision="deny", reason="byte-cap", sent=sent,
                                      recvd=recvd)
                        return
                    dst.sendall(chunk)
            except OSError:
                pass
            finally:
                try:
                    dst.shutdown(socket.SHUT_WR)
                except OSError:
                    pass

        t = threading.Thread(target=pump, args=(c, u, "up"), daemon=True)
        t.start()
        pump(u, c, "down")
        t.join(timeout=5)
        # 收尾记一次总量（不记内容），用于判断「放行后是否真有数据往返」。
        self.decision(decision="close", sni=sni, sent=sent, recvd=recvd)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--listen", required=True)
    ap.add_argument("--policy", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--idle-timeout", type=int, default=30)
    ap.add_argument("--connect-timeout", type=int, default=8)
    ap.add_argument("--max-bytes", type=int, default=67108864)
    ap.add_argument("--max-conns", type=int, default=0,
                    help="并发活动连接上限（0=用 policy 的 max_conns）")
    ap.add_argument("--max-total-requests", type=int, default=0,
                    help="整轮累计请求预算（0=不限，仅用并发额度）")
    ap.add_argument("--wait-tap", type=int, default=25)
    a = ap.parse_args()
    pol = json.load(open(a.policy, encoding="utf-8"))
    os.makedirs(a.out, exist_ok=True)
    relay = Relay(a, pol, a.out)
    ip, port = a.listen.rsplit(":", 1)

    # 先落 boot（含 pid/ns），父侧据此建 veth 并挪进本 netns；地址就绪后再 bind。
    # 注意：不在这里等 tap0——slirp 由 unit 在 egress.json 之后才起，等它会死锁；
    # 上游解析/连接都在每次连接时进行，tap0 未就绪时只会 connect 失败→deny（fail-closed）。
    with open(os.path.join(a.out, "relay-boot.json"), "w", encoding="utf-8") as f:
        json.dump({"pid": os.getpid(), "ns_net": os.readlink("/proc/self/ns/net"),
                   "ns_user": os.readlink("/proc/self/ns/user"), "ts": int(time.time())},
                  f, ensure_ascii=False, indent=2)
        f.write("\n")
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    end = time.time() + a.wait_tap
    while True:
        try:
            srv.bind((ip, int(port)))
            break
        except OSError:
            if time.time() > end:
                raise
            time.sleep(0.2)
    srv.listen(32)
    with open(os.path.join(a.out, "relay-ready.json"), "w", encoding="utf-8") as f:
        json.dump({"ok": True, "pid": os.getpid(), "listen": a.listen,
                   "ns_net": os.readlink("/proc/self/ns/net"),
                   "ns_user": os.readlink("/proc/self/ns/user"),
                   "tap0": "tap0:" in open("/proc/net/dev").read(),
                   "max_active_conns": relay.max_active,
                   "max_total_requests": relay.max_total,
                   "policy_sha256": pol.get("_sha256"), "ts": int(time.time())},
                  f, ensure_ascii=False, indent=2)
        f.write("\n")
    while True:
        try:
            c, _ = srv.accept()
        except OSError:
            break
        # 受控并发额度在创建处理线程之前取得；拒绝路径不建线程、不占额度。
        permit, deny_reason = relay.limiter.acquire()
        if permit is None:
            snap = relay.limiter.snapshot()
            relay.decision(decision="deny", reason=deny_reason,
                           active=snap["active"], total=snap["total"])
            try:
                c.close()
            except OSError:
                pass
            continue
        try:
            threading.Thread(target=relay.handle, args=(c, permit), daemon=True).start()
        except RuntimeError as e:
            # 线程启动失败也必须恰好归还许可，不能泄漏。
            permit.release()
            try:
                c.close()
            except OSError:
                pass
            relay.decision(decision="deny", reason="spawn-failed:" + type(e).__name__)


if __name__ == "__main__":
    sys.exit(main())
