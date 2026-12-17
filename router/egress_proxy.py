"""Small CONNECT-only egress broker. Exact host/port/IP routes come from operator config.
No credentials or Docker sockets are exposed to task containers. Plain HTTP is unsupported.
"""
import argparse,ipaddress,json,select,socket,socketserver,time,threading,hashlib
from .execution import host_name

class Proxy(socketserver.ThreadingTCPServer):
    allow_reuse_address=True
    daemon_threads=True
    def __init__(self,address,routes):
        for host,route in routes.items():
            if host_name(host)!=host or not route.get('addresses') or not route.get('ports'):
                raise ValueError('Explicit canonical host, addresses and ports required')
            if any(type(p) is not int or not 1<=p<=65535 for p in route['ports']):raise ValueError('Invalid port')
            for value in route['addresses']:
                ip=ipaddress.ip_address(value)
                if ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_unspecified:raise ValueError('Forbidden route')
        self.routes=routes;self.slots=threading.BoundedSemaphore(64)
        self.policy_digest=hashlib.sha256(json.dumps(routes,sort_keys=True,separators=(',',':')).encode()).hexdigest()
        super().__init__(address,Handler)
    def process_request(self,request,client_address):
        if not self.slots.acquire(blocking=False):self.shutdown_request(request);return
        try:super().process_request(request,client_address)
        except BaseException:self.slots.release();raise
    def process_request_thread(self,request,client_address):
        try:super().process_request_thread(request,client_address)
        finally:self.slots.release()
class Handler(socketserver.StreamRequestHandler):
    def handle(self):
        self.connection.settimeout(10)
        first=self.rfile.readline(4097)
        if len(first)>4096:return
        parts=first.decode('ascii','replace').strip().split()
        count=0
        while True:
            line=self.rfile.readline(4097);count+=len(line)
            if count>16384:return
            if line in (b'\r\n',b'\n',b''):break
        if len(parts)!=3 or parts[0]!='CONNECT':return self.deny()
        try:host,port=parts[1].rsplit(':',1);port=int(port)
        except ValueError:return self.deny()
        route=self.server.routes.get(host.lower())
        if not route or port not in route['ports']:return self.deny()
        # Pinned endpoints prevent DNS rebinding, arbitrary private destinations and metadata access.
        ips=route.get('addresses',[])
        if not ips:return self.deny()
        for value in ips:
            ip=ipaddress.ip_address(value)
            if ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_unspecified:return self.deny()
        try:
            with socket.create_connection((ips[0],port),timeout=5) as remote:
                self.wfile.write(b'HTTP/1.1 200 Connection Established\r\n\r\n');self.wfile.flush()
                deadline=time.monotonic()+1800
                while time.monotonic()<deadline:
                    ready,_,_=select.select([self.connection,remote],[],[],30)
                    if not ready:continue
                    for source in ready:
                        data=source.recv(65536)
                        if not data:return
                        (remote if source is self.connection else self.connection).sendall(data)
        except OSError:return
    def deny(self):
        self.wfile.write(('HTTP/1.1 403 Forbidden\r\nX-AgentStack-Policy: '+self.server.policy_digest+'\r\nContent-Length: 0\r\nConnection: close\r\n\r\n').encode())
def main():
    parser=argparse.ArgumentParser();parser.add_argument('--routes',required=True);parser.add_argument('--listen',default='0.0.0.0');parser.add_argument('--port',type=int,default=3128)
    args=parser.parse_args()
    with open(args.routes) as stream:routes=json.load(stream)
    with Proxy((args.listen,args.port),routes) as proxy:proxy.serve_forever()
if __name__=='__main__':main()
