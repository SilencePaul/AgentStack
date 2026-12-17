"""Budgeted write path for the backend's own control-plane evidence.

Everything the isolated backend writes outside the payload -- prompt, envelope,
registry, summary, cleanup record and the orchestrator log -- is host evidence and
must be reserved against the same per-round budget the payload already uses
(state/host-budget.json), BEFORE the bytes exist, with the cleanup reserve held
back. There is no post-hoc accounting: a reservation that does not cover the whole
payload refuses the write (PolicyError) and leaves nothing behind. Rewrites are
charged again, because the previous version's bytes were already spent.
"""
import os
import re
import sys
from pathlib import Path

from .execution import PolicyError


def _env_values(env_file):
    values = {}
    try:
        text = Path(env_file).read_text(encoding='utf-8', errors='replace')
    except OSError:
        return values
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith('SBP9_') or '=' not in line:
            continue
        key, _, rest = line.partition('=')
        values[key.strip()] = rest.split('#', 1)[0].strip().strip('"')
    return values


class HostEvidenceBudget:
    """One locked claim per write, against the stack's own ledger module."""

    def __init__(self, iso_root):
        self.iso_root = Path(iso_root)
        self.state = self.iso_root / 'state' / 'host-budget.json'
        self.default_state = self.state
        env = _env_values(self.iso_root / 'bin' / 'sbp9_env.sh')
        try:
            self.cap = int(env.get('SBP9_EVIDENCE_MAX') or 0)
            self.reserve = int(env.get('SBP9_RESERVE') or 0)
        except ValueError:
            raise ValueError('sbp9_env.sh carries a non-numeric budget value')
        if self.cap <= 0:
            raise ValueError('SBP9_EVIDENCE_MAX is missing from sbp9_env.sh')
        bin_dir = str((self.iso_root / 'bin').resolve())
        if bin_dir not in sys.path:
            sys.path.insert(0, bin_dir)
        import sbp7_hostbudget as hostbudget
        self._hb = hostbudget

    def bind_round(self, name):
        """Point this budget at its own per-attempt ledger.

        Each attempt starts a fresh account with the same cap; earlier ledgers are
        kept as they are, so no round ever resets or erases an older one.
        """
        if not name:
            raise ValueError('A budget round name is required')
        directory = self.iso_root / 'state' / 'budget'
        directory.mkdir(parents=True, exist_ok=True)
        self.state = directory / (re.sub(r'[^A-Za-z0-9._-]', '', str(name)) + '.json')
        return self.state

    def bind_state(self, path):
        """Point this budget at one explicit ledger file.

        The Router owns the ledger location (one file per attempt, keyed by task
        and attempt) and hands the same path to the stack, so both sides reserve
        against one account instead of two.
        """
        path = Path(path)
        if not path.is_absolute():
            raise ValueError('budget ledger path must be absolute')
        self.state = path
        return self.state

    def claim(self, name, nbytes, path, cls='runtime', reserve=None):
        """Reserve bytes and return how many were granted.

        The round's cleanup reserve is held back from every ordinary claim; only
        the terminal marker lines pass reserve=0, so the reason a write was cut
        short is always recorded in the region kept for exactly that purpose.
        """
        held = self.reserve if reserve is None else int(reserve)
        allow = self._hb.reserve(str(self.state), self.cap, int(nbytes), cls, name,
                                 held, str(path), 4096)
        return int(allow)

    def write(self, path, data, name, *, mode=0o600):
        """Reserve the exact size, then replace the file atomically."""
        path = Path(path)
        data = bytes(data)
        allow = self.claim(name, len(data), path)
        if allow < len(data):
            raise PolicyError('Host evidence budget refused %s: want=%d got=%d'
                              % (name, len(data), allow))
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + '.tmp')
        tmp.write_bytes(data)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
        return len(data)

    def append(self, path, chunk, name, *, mode=0o600):
        """Reserve one materialised chunk, then append it.

        A partial allowance writes only what was reserved plus the terminal
        truncation marker (charged against the held-back reserve), so the file
        never grows past its ledger coverage and the cut is always explained.
        """
        path = Path(path)
        chunk = bytes(chunk)
        allow = self.claim(name, len(chunk), path)
        path.parent.mkdir(parents=True, exist_ok=True)
        if allow <= 0:
            note = ('HOST-EVIDENCE-DENIED name=%s want=%d reason=host-budget-exceeded\n'
                    % (name, len(chunk))).encode()
            if self.claim(name + '#denied', len(note), path, 'terminal', reserve=0) >= len(note):
                with open(path, 'ab') as stream:
                    stream.write(note)
            os.chmod(path, mode)
            return False
        with open(path, 'ab') as stream:
            stream.write(chunk[:allow])
        os.chmod(path, mode)
        if allow < len(chunk):
            note = ('HOST-EVIDENCE-TRUNCATED name=%s want=%d wrote=%d\n'
                    % (name, len(chunk), allow)).encode()
            allowance = self.claim(name + '#truncated', len(note), path, 'terminal',
                                   reserve=0)
            if allowance >= len(note):
                with open(path, 'ab') as stream:
                    stream.write(note)
            return False
        return True
