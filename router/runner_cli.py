"""Explicit Runner administration. This module never starts Router/business loops."""
import argparse,json,os,signal,threading,logging
from pathlib import Path
from .docker_backend import DockerBackend
from .container_runner import ContainerRunner
from .runner_rpc import RunnerServer,clear_stale_socket
from .execution import TaskEnvelope

def backend_for(config):
    """The backend is selected explicitly by trusted configuration; there is no fallback."""
    kind=config.get('backend','docker')
    if kind=='docker':return DockerBackend(config,config['evidence_root'])
    if kind=='local-isolated':
        from .local_isolated_backend import LocalIsolatedBackend
        return LocalIsolatedBackend(config,config['evidence_root'])
    raise ValueError('Unknown execution backend: '+str(kind))

def check_identity(config, allow_same_identity_test=False):
    """Admit, refuse or mark the same-UID route before anything is served.

    The UID is type-checked first: ``os.getuid()=="1000"`` is False, so a rendered
    string would silently skip admission and leave the payload on the bare host.
    A refusal is an exception; there is no 'carry on without the gate' branch.
    Returns 'admitted', 'test-only' or 'different-uid'.
    """
    uid=config.get('router_uid')
    if type(uid) is not int:
        raise ValueError('runner.router_uid must be an integer (got %r); a string would skip the same-UID admission' % (uid,))
    if os.getuid()!=uid:return 'different-uid'
    test_identity=(config.get('backend')=='local-isolated'
                   and config.get('test_only_same_identity') is True
                   and allow_same_identity_test)
    if test_identity:return 'test-only'
    from .same_uid import admission, RISK_ACK
    reason=admission(config, str((config.get('sandbox_evidence') or {}).get('path') or ''))
    if reason:raise ValueError('Same-UID controlled route refused: '+reason)
    logging.warning('Same-UID controlled route: control plane is NOT isolated; '
                    'risk %s accepted by configuration', RISK_ACK)
    return 'admitted'

def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('action',choices=['serve','preflight','reconcile','import-checkpoint','events','collect','cancel'])
    parser.add_argument('--config',required=True);parser.add_argument('--envelope')
    parser.add_argument('--archive');parser.add_argument('--identity');parser.add_argument('--digest');parser.add_argument('--receipt')
    parser.add_argument('--execution');parser.add_argument('--cursor',type=int,default=0)
    parser.add_argument('--allow-same-identity-test',action='store_true')
    args=parser.parse_args()
    path=Path(args.config)
    if path.stat().st_mode & 0o022:raise ValueError('Runner configuration must not be group/world writable')
    config=json.loads(path.read_text());route=check_identity(config,args.allow_same_identity_test);backend=backend_for(config)
    if args.action=='preflight':
        if not args.envelope:parser.error('--envelope required')
        print(json.dumps(backend.preflight(TaskEnvelope.from_dict(json.loads(Path(args.envelope).read_text())))))
        return
    runner=ContainerRunner(config['state_db'],backend)
    try:
        if args.action=='import-checkpoint':
            if not all((args.archive,args.identity,args.digest,args.receipt)):parser.error('archive, identity, digest and receipt required')
            from .checkpoint_migration import import_checkpoint
            print(json.dumps({'runner_checkpoint':import_checkpoint(runner,args.archive,json.loads(Path(args.identity).read_text()),args.digest,json.loads(Path(args.receipt).read_text()))}));return
        if args.action=='reconcile':print(json.dumps(runner.reconcile()));return
        if args.action in ('events','collect','cancel'):
            if not args.execution:parser.error('--execution required')
            if args.action=='events':print(json.dumps(runner.events(args.execution,args.cursor)))
            elif args.action=='collect':print(json.dumps(runner.collect(args.execution)))
            else:print(json.dumps(runner.cancel(args.execution)))
            return
        if route=='test-only':
            logging.warning('TEST ONLY: same OS identity accepted by explicit flag for the local-isolated backend')
        runner.reconcile()
        from .runtime_identity import emit_version
        emit_version()
        stopped=threading.Event()
        def watchdog():
            while not stopped.wait(1):
                try:runner.watchdog_tick()
                except Exception:logging.exception('Runner watchdog failed; persisted execution holds remain')
        watcher=threading.Thread(target=watchdog,name='execution-watchdog',daemon=True)
        watcher.start()
        try:
            with RunnerServer(config['socket'],runner,config['router_uid']) as server:
                if server.socket_recovery:
                    logging.warning('Runner socket %s: %s; a previous owner left it behind',config['socket'],server.socket_recovery)
                # Close the socket on a stop request instead of dying inside a request:
                # the Router stops first and its cancel RPC must still be answerable.
                # shutdown() blocks until serve_forever returns, so it runs in a thread.
                def request_stop(signum,frame):
                    logging.warning('Stop signal %s received; closing the Runner socket after the current request',signum)
                    stopped.set()
                    threading.Thread(target=server.shutdown,daemon=True).start()
                for name in ('SIGTERM','SIGINT'):
                    signum=getattr(signal,name,None)
                    if signum is not None:
                        signal.signal(signum,request_stop)
                server.serve_forever(poll_interval=.5)
        finally:
            stopped.set();watcher.join()
            # A signalled server never unlinks its own path. Clear it only when the probe
            # proves it is stale, so a live listener keeps its socket.
            try:clear_stale_socket(config['socket'])
            except Exception:logging.warning('Runner socket %s kept for the next start to judge',config['socket'])

    finally:runner.close()
if __name__=='__main__':main()
