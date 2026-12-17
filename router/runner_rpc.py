"""Bounded local RPC. Socket permissions + Linux peer UID are the trust boundary."""
import json
import os
from pathlib import Path
import select
import socket
import socketserver
import stat
import struct
import threading
import time
from .execution import PolicyError,TaskEnvelope

MAX_REQUEST=1024*1024
MAX_RESPONSE=34*1024*1024
# How long one blocking wait may ignore the stop flag before looking again.
WATCH_INTERVAL=0.2

class StopRequested(RuntimeError):
    """A stop was requested while a call was still waiting on the Runner.

    Transport waits are the one place a single-threaded service can sit for tens of
    seconds without ever reading its own stop flag: PEP 475 resumes the interrupted
    syscall after the handler returns, so a 45s read keeps the Router alive past the
    unit's TimeoutStopSec and the close-out below never runs. Raising out of the wait
    hands control to the close-out inside the window instead of after it.
    """

_STOP=threading.Event()

def request_stop():
    """Make every interruptible wait give up so the close-out can start."""
    _STOP.set()

def stopping():
    return _STOP.is_set()

class RunnerClient:
    def __init__(self,path):
        if not path or not str(path).startswith('/'):raise PolicyError('Absolute Runner socket required')
        self.path=str(path)
    def call(self,method,_timeout=45,_interruptible=True,**data):
        # The caller may shorten the socket wait so a bounded cancel never returns
        # after its own deadline has already passed. A close-out call passes
        # _interruptible=False: it is the thing that must not be skipped.
        raw=json.dumps({'method':method,**data}).encode()+b'\n'
        if len(raw)>MAX_REQUEST:raise PolicyError('Runner request too large')
        budget=max(0.1,min(45.0,float(_timeout)))
        deadline=time.monotonic()+budget
        with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as sock:
            sock.settimeout(budget);sock.connect(self.path);sock.sendall(raw)
            response=self._readline(sock,deadline,_interruptible,method)
        value=json.loads(response)
        if 'error' in value:raise PolicyError(value['error'])
        return value['result']
    @staticmethod
    def _readline(sock,deadline,interruptible,method):
        """Read one reply line without ever ignoring a stop request for long."""
        received=b''
        while True:
            if interruptible and _STOP.is_set() and threading.current_thread() is threading.main_thread():
                raise StopRequested('stop requested while waiting for the Runner: '+method)
            left=deadline-time.monotonic()
            if left<=0:raise socket.timeout('Runner call timed out: '+method)
            ready,_,_=select.select([sock],[],[],min(left,WATCH_INTERVAL))
            if not ready:continue
            chunk=sock.recv(65536)
            if not chunk:break
            received+=chunk
            if len(received)>MAX_RESPONSE:raise PolicyError('Runner response too large')
            if b'\n' in received:break
        return received.split(b'\n',1)[0]

def clear_stale_socket(path):
    """Existence is not ownership. Probe the peer before reusing the path.

    A stopped Runner leaves its socket file behind, and a socket file that no one
    listens on refuses connections. A refused path is evidence the owner is gone and
    can be cleared; an accepted connection means another Runner is serving and must not
    be displaced; anything that is not a socket was never ours to delete.
    """
    target=Path(path)
    if not target.exists():return None
    if not stat.S_ISSOCK(target.lstat().st_mode):
        raise PolicyError('Runner socket path exists and is not a socket: %s' % path)
    probe=socket.socket(socket.AF_UNIX,socket.SOCK_STREAM);probe.settimeout(2)
    try:
        probe.connect(str(path));listening=True
    except (ConnectionRefusedError,FileNotFoundError):
        listening=False
    finally:
        probe.close()
    if listening:raise PolicyError('Another Runner is already listening on %s' % path)
    target.unlink()
    return 'stale-socket-cleared'

class RunnerServer(socketserver.UnixStreamServer):
    def __init__(self,path,runner,router_uid):
        self.runner=runner;self.router_uid=router_uid
        self.socket_recovery=clear_stale_socket(path)
        super().__init__(str(path),Handler)
        os.chmod(path,0o660)

class Handler(socketserver.StreamRequestHandler):
    def handle(self):
        try:
            self.connection.settimeout(45)
            if not hasattr(socket,'SO_PEERCRED'):raise PolicyError('Linux peer credentials required')
            _,uid,_=struct.unpack('3i',self.connection.getsockopt(socket.SOL_SOCKET,socket.SO_PEERCRED,12))
            if uid!=self.server.router_uid:raise PolicyError('Caller is not the configured Router UID')
            raw=self.rfile.readline(MAX_REQUEST+1)
            if len(raw)>MAX_REQUEST:raise PolicyError('Request too large')
            data=json.loads(raw);method=data.pop('method');runner=self.server.runner
            if method=='start':result=runner.start(TaskEnvelope.from_dict(data['envelope']),data['prompt'])
            elif method=='prepare':result=runner.prepare(data['project_id'],data['task_id'],data['attempt'],data['head'],data['target'],data.get('checkpoint'))
            elif method=='diagnostic':
                if set(data)!={'project_id'}:raise PolicyError('Diagnostic RPC accepts only registered project identity')
                result=runner.diagnostic(data['project_id'])
            elif method=='operation':result=runner.operation(data['execution_id'],data['action'])
            elif method=='artifact':result=runner.artifact(data['execution_id'],data['name'],data.get('offset',0))
            elif method=='events':result=runner.events(data['execution_id'],data.get('cursor',0))
            elif method=='collect':result=runner.collect(data['execution_id'])
            elif method=='cancel':result=runner.cancel(data['execution_id'],deadline=data.get('deadline'))
            elif method=='reconcile':result=runner.reconcile()
            else:raise PolicyError('Unsupported Runner operation')
            reply={'result':result}
        except Exception as exc:reply={'error':str(exc)[:500]}
        self.wfile.write(json.dumps(reply).encode()+b'\n')
