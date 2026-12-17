"""Emit build identity from the installed artifact, never infer it from a checkout."""
import hashlib
import json
import re
import sys
from pathlib import Path

def valid_identity(value):
    return (isinstance(value,dict) and set(value)=={'source_sha','build_id'}
            and isinstance(value['source_sha'],str) and re.fullmatch(r'[a-f0-9]{40,64}',value['source_sha'])
            and isinstance(value['build_id'],str) and re.fullmatch(r'[A-Za-z0-9_.-]{1,80}',value['build_id']))

def source_digest(src_root):
    """Canonical digest of the shipped Router sources: router/**.py, NUL-framed.

    It is computed from the files actually present in the release tree; any edit
    to a Router module changes the value, so a stale stamp is detectable.
    """
    root=Path(src_root)
    digest=hashlib.sha256()
    for path in sorted((root/'router').rglob('*.py')):
        if path.name=='_build_identity.py' or '__pycache__' in path.parts:
            continue
        digest.update(path.relative_to(root).as_posix().encode())
        digest.update(b'\0');digest.update(path.read_bytes());digest.update(b'\0')
    return digest.hexdigest()

def identity():
    try:from ._build_identity import SOURCE_SHA,BUILD_ID
    except ImportError:return None
    value={'source_sha':SOURCE_SHA,'build_id':BUILD_ID}
    return value if valid_identity(value) else None

def emit_version():
    value=identity()
    if value is None:return False
    print('AGENTSTACK_RUNTIME_VERSION '+json.dumps(value,sort_keys=True),file=sys.stderr,flush=True)
    return True

def startup_fields():
    """The same stamped identity the startup log and runtime report both use."""
    value=identity()
    return None if value is None else (value['build_id'],value['source_sha'])
