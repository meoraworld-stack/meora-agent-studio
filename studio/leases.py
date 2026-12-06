#!/usr/bin/env python3
"""Leases on shared resources for parallel agent sessions.

Several agents (and humans) work in one studio at the same time. Some things must have one user at
a time: a test device, a port, a signing identity, a GPU, an editor instance. A lease is a named claim
on one such resource.

  python3 studio/leases.py start "Night run"          register this session (owner process = the caller's parent)
  python3 studio/leases.py claim device:test-phone    take a resource; refused while another live session holds it
  python3 studio/leases.py release device:test-phone  give it back (the owner finds its own token)
  python3 studio/leases.py reclaim device:test-phone  take over a resource whose owner process is gone
  python3 studio/leases.py hold port:8080 --wait 30 -- npm test   claim, run a command, always release
  python3 studio/leases.py status                     who is working, who holds what
  python3 studio/leases.py end                        finish the session; its leases are dropped
  python3 studio/leases.py --selftest

Rules the code holds:
  * read -> check -> write happens under one fcntl.flock and the file is replaced atomically, so two
    sessions never both get the same resource;
  * only the owner releases a lease: the token is issued at claim and is new for every lease, so a session
    that came back after a crash cannot release somebody else's lease;
  * a lease of a session whose process died is not freed silently: `status` marks it "gone" and anyone may
    run `reclaim`, which says so out loud;
  * every refusal has five parts (what / why / how to fix / instead / already ruled out).

State lives in $STUDIO_STATE_DIR (default ~/.local/state/agent-studio): state.json and state.lock.
The session is named by --session or $STUDIO_SESSION. Allowed resource names come from the
"leases.resources" list of studio.json when a config exists; without one any name is accepted.
"""
import argparse
import contextlib
import fcntl
import json
import os
import secrets
import signal
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import config  # noqa: E402

WORKING, GONE, ENDED = 'working', 'gone (process died without end)', 'ended'


class Refusal(Exception):
    def __init__(self, what, why, how, instead, rejected, code=1):
        super().__init__(f'{what}\nWhy: {why}\nHow to fix: {how}\nInstead: {instead}\nAlready ruled out: {rejected}')
        self.code = code


def now():
    return datetime.now().astimezone().replace(microsecond=0)


def hhmm(value):
    t = datetime.fromisoformat(value)
    return f'{t:%H:%M}' if t.date() == now().date() else f'{t:%d.%m %H:%M}'


def state_dir():
    return Path(os.environ.get('STUDIO_STATE_DIR') or Path.home() / '.local' / 'state' / 'agent-studio')


@contextlib.contextmanager
def locked():
    state_dir().mkdir(parents=True, exist_ok=True)
    with open(state_dir() / 'state.lock', 'a') as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield


def load():
    path = state_dir() / 'state.json'
    if not path.exists():
        return {'sessions': [], 'leases': []}
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except ValueError:
        raise Refusal(f'The state file is unreadable: {path}',
                      'it records who works and who holds what; without it nobody knows the owners of the resources',
                      f'keep it for inspection: cp {path} {path}.broken - and show it to the lead',
                      'do not take shared resources until it is repaired',
                      'starting from an empty state: the leases of live sessions would vanish silently', code=4)


def save(state):
    fd, tmp = tempfile.mkstemp(dir=state_dir(), prefix='.state-', suffix='.json')
    with os.fdopen(fd, 'w', encoding='utf-8') as f:
        json.dump(state, f, indent=1)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, state_dir() / 'state.json')


def alive(pid):
    if not pid:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def status_of(s):
    if s.get('ended'):
        return ENDED
    return WORKING if alive(s.get('pid')) else GONE


def allowed_resources():
    path = config.find()
    if not path or not path.is_file():
        return None
    return (json.loads(path.read_text(encoding='utf-8')).get('leases') or {}).get('resources')


def check_name(resource):
    names = allowed_resources()
    if names is not None and resource not in names:
        raise Refusal(f'Unknown resource: {resource}',
                      'resource names are listed in studio.json so a typo cannot create a second, private lock',
                      'use one of: ' + ', '.join(names), 'add the new name to "leases.resources" if it is real',
                      'claiming under a made-up name: two sessions would each hold "their own" device')


def find_session(state, name):
    mine = [s for s in state['sessions'] if s['name'] == name and not s.get('ended')]
    if not mine:
        raise Refusal(f'No live session named "{name}".',
                      'a lease belongs to a session, and the session says who is working',
                      f'python3 studio/leases.py start "{name}"', 'pass the right name with --session or STUDIO_SESSION',
                      'claiming without a session: nobody could tell whose the lease is')
    return mine[0]


def op_start(state, name, pid):
    for s in state['sessions']:
        if s['name'] == name and not s.get('ended'):
            if alive(s['pid']) and s['pid'] != pid:
                raise Refusal(f'A live session "{name}" already exists (process {s["pid"]}).',
                              'two sessions with one name would share leases by accident',
                              'pick another name', 'continue in the existing session', 'ending the other one from here')
            s['pid'] = pid  # the same session came back after the old process left: it keeps its leases
            return s
    s = {'name': name, 'pid': pid, 'started': now().isoformat()}
    state['sessions'].append(s)
    return s


def op_claim(state, name, resource):
    check_name(resource)
    s = find_session(state, name)
    held = next((l for l in state['leases'] if l['key'] == resource), None)
    if held and held['session'] == name:
        return held, True
    if held:
        owner = next((x for x in state['sessions'] if x['name'] == held['session'] and not x.get('ended')), None)
        st = status_of(owner) if owner else 'no session record'
        after = f'; the owner is gone - take it over with: reclaim {resource}' if st == GONE else ''
        raise Refusal(f'Resource busy: {resource} is held by "{held["session"]}" since {hhmm(held["since"])} (status: {st}).',
                      'a resource goes to one session, and only its owner gives it back, with the token',
                      f'wait until "{held["session"]}" runs release {resource}, then claim again',
                      'work on another part of the task' + after,
                      'using the resource around the lease: two sessions would flash one device or fight over one port')
    lease = {'key': resource, 'session': name, 'token': secrets.token_urlsafe(9), 'since': now().isoformat()}
    state['leases'].append(lease)
    return lease, False


def op_release(state, name, resource, token=None):
    held = [l for l in state['leases'] if l['key'] == resource]
    if not held:
        return None
    lease = held[0]
    mine = lease['session'] == name if token is None else secrets.compare_digest(lease['token'], token)
    if not mine:
        raise Refusal(f'{resource} is not held by "{name}" but by "{lease["session"]}".',
                      'only the owner gives a lease back: the token is issued at claim and is new for every lease',
                      f'the owner runs release {resource}; from elsewhere: release {resource} --token <token from claim>',
                      f'if the owner died without end: reclaim {resource}',
                      'removing a foreign lease: its session would keep working with a resource that is already free')
    state['leases'].remove(lease)
    return lease


def op_reclaim(state, name, resource):
    find_session(state, name)
    held = [l for l in state['leases'] if l['key'] == resource]
    if not held:
        return None
    owner = next((x for x in state['sessions'] if x['name'] == held[0]['session'] and not x.get('ended')), None)
    if owner and status_of(owner) == WORKING:
        raise Refusal(f'{resource} is held by "{held[0]["session"]}", and that session is working.',
                      'a live owner may still be using the resource', f'wait for its release {resource}',
                      'ask the owner to finish', 'reclaiming a live lease')
    state['leases'].remove(held[0])
    return held[0]


def op_end(state, name):
    s = find_session(state, name)
    freed = [l for l in state['leases'] if l['session'] == name]
    state['leases'] = [l for l in state['leases'] if l['session'] != name]
    s['ended'] = now().isoformat()
    return freed


def apply(fn, *a, **kw):
    with locked():
        state = load()
        result = fn(state, *a, **kw)
        save(state)
        return result


def table(state):
    rows = []
    for s in state['sessions']:
        if not s.get('ended'):
            rows.append(f'session  {s["name"]:<24} {status_of(s):<34} since {hhmm(s["started"])}')
    for l in state['leases']:
        rows.append(f'lease    {l["key"]:<24} held by "{l["session"]}" since {hhmm(l["since"])}')
    done = sum(1 for s in state['sessions'] if s.get('ended'))
    rows.append(f'finished sessions: {done}')
    return '\n'.join(rows)


def hold(name, resource, cmd, wait_min=60, poll=2.0, say_every=30.0):
    """Claim, run cmd, always release. Waits for a busy resource, saying who holds it."""
    deadline, said, lease = time.time() + wait_min * 60, 0.0, None
    while lease is None:
        try:
            lease, again = apply(op_claim, name, resource)
        except Refusal as r:
            if time.time() >= deadline:
                raise
            if time.time() - said >= say_every:
                print(str(r).splitlines()[0], file=sys.stderr)
                said = time.time()
            time.sleep(poll)
    token = None if again else lease['token']  # a lease the session already held is not ours to drop
    child = []

    def stop(signum, frame):
        for p in child:
            p.terminate()

    old = [signal.signal(sig, stop) for sig in (signal.SIGTERM, signal.SIGHUP)]
    try:
        p = subprocess.Popen(cmd)
        child.append(p)
        return p.wait()
    finally:
        for sig, h in zip((signal.SIGTERM, signal.SIGHUP), old):
            signal.signal(sig, h)
        if token:
            apply(op_release, name, resource, token)


def selftest():
    res = []

    def check(label, ok):
        res.append(ok)
        print('ok  ' if ok else 'FAIL', label)

    def refused(fn, *a, **kw):
        try:
            fn(*a, **kw)
        except Refusal as r:
            return r
        return None

    with tempfile.TemporaryDirectory() as tmp:
        os.environ['STUDIO_STATE_DIR'] = tmp
        os.environ['STUDIO_CONFIG'] = str(config.REPO / 'studio.example.json')
        me = os.getpid()
        apply(op_start, 'alpha', me)
        apply(op_start, 'beta', me)
        lease, again = apply(op_claim, 'alpha', 'device:test-phone')
        check('a free resource is granted', not again and lease['session'] == 'alpha')
        check('claiming it again by the owner is idempotent', apply(op_claim, 'alpha', 'device:test-phone')[1])
        r = refused(apply, op_claim, 'beta', 'device:test-phone')
        check('another session is refused, with five parts and the owner named',
              r and '"alpha"' in str(r) and all(w in str(r) for w in ('\nWhy: ', '\nHow to fix: ', '\nInstead: ', '\nAlready ruled out: ')))
        check('an unknown resource name is refused', refused(apply, op_claim, 'alpha', 'device:typo') is not None)
        check('a session that was never started is refused', refused(apply, op_claim, 'ghost', 'port:8080') is not None)
        check('a wrong token does not release', refused(apply, op_release, 'beta', 'device:test-phone', 'nope') is not None)
        check('a non-owner without a token does not release', refused(apply, op_release, 'beta', 'device:test-phone') is not None)
        check('reclaim of a live owner is refused', refused(apply, op_reclaim, 'beta', 'device:test-phone') is not None)
        check('the right token releases from anywhere', apply(op_release, 'beta', 'device:test-phone', lease['token']) is not None)
        check('after release another session gets it', not apply(op_claim, 'beta', 'device:test-phone')[1])
        # a crashed owner: its process is gone
        dead = subprocess.Popen([sys.executable, '-c', 'pass'])
        dead.wait()
        apply(op_start, 'crashed', dead.pid)
        apply(op_claim, 'crashed', 'port:8080')
        st = load()
        check('a session whose process died is marked gone', status_of(next(s for s in st['sessions'] if s['name'] == 'crashed')) == GONE)
        r = refused(apply, op_claim, 'alpha', 'port:8080')
        check('the refusal for a gone owner points to reclaim', r and 'reclaim' in str(r))
        check('reclaim frees the lease of a gone owner', apply(op_reclaim, 'alpha', 'port:8080')['session'] == 'crashed')
        check('a session may come back with the same name after its process left',
              apply(op_start, 'crashed', me)['pid'] == me)
        # hold: runs the command under the lease and releases afterwards, even when the command fails
        code = hold('alpha', 'gpu', [sys.executable, '-c', 'import sys; sys.exit(7)'])
        check('hold returns the command exit code', code == 7)
        check('hold released the lease after the command', not any(l['key'] == 'gpu' for l in load()['leases']))
        apply(op_claim, 'beta', 'signing')
        r = refused(hold, 'alpha', 'signing', [sys.executable, '-c', 'pass'], 0.0, 0.01)
        check('hold on a busy resource gives up after the wait and refuses', r is not None)
        probe = 'import sys; sys.exit(0 if sys.argv[1:] == ["--", "x"] else 5)'
        code = main(['--session', 'alpha', 'hold', 'gpu', '--wait', '0.01', '--', sys.executable, '-c', probe, '--', 'x'])
        check('hold from the command line: --wait is an option, the command keeps its own --', code == 0)
        check('end drops the leases of the session',
              sorted(l['key'] for l in apply(op_end, 'beta')) == ['device:test-phone', 'signing'])
        check('after end nothing of "beta" is held', not any(l['session'] == 'beta' for l in load()['leases']))
        check('status table lists live sessions and leases', 'alpha' in table(load()))
        # two processes race for one resource: exactly one wins
        script = ('import sys; sys.path.insert(0, %r); import leases\n'
                  'try:\n    leases.apply(leases.op_claim, sys.argv[1], "gpu")\nexcept leases.Refusal:\n    sys.exit(9)\n'
                  % os.path.dirname(os.path.abspath(__file__)))
        apply(op_start, 'p1', me)
        apply(op_start, 'p2', me)
        procs = [subprocess.Popen([sys.executable, '-c', script, n], env=os.environ.copy()) for n in ('p1', 'p2')]
        codes = sorted(p.wait() for p in procs)
        check('two racing processes: exactly one gets the resource', codes == [0, 9])
    return all(res)


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ['--selftest']:
        return 0 if selftest() else 1
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument('--session', default=os.environ.get('STUDIO_SESSION'))
    sub = ap.add_subparsers(dest='cmd', required=True)
    p = sub.add_parser('start')
    p.add_argument('name')
    p.add_argument('--pid', type=int, default=os.getppid())
    for name in ('claim', 'reclaim'):
        sub.add_parser(name).add_argument('resource')
    p = sub.add_parser('release')
    p.add_argument('resource')
    p.add_argument('--token')
    p = sub.add_parser('hold')
    p.add_argument('resource')
    p.add_argument('--wait', type=float, default=60, help='minutes to wait for a busy resource')
    p.epilog = 'the command goes after --: hold port:8080 --wait 30 -- npm test'
    sub.add_parser('status')
    sub.add_parser('end')
    # the command of hold is everything after the first -- (cut here: argparse.REMAINDER differs between versions
    # and must not eat --wait or the command's own --)
    tail = None
    if 'hold' in argv and '--' in argv[argv.index('hold'):]:
        cut = argv.index('--', argv.index('hold'))
        argv, tail = argv[:cut], argv[cut + 1:]
    a = ap.parse_args(argv)
    name = a.session if a.cmd != 'start' else a.name
    try:
        if a.cmd == 'status':
            print(table(load()))
        elif a.cmd == 'start':
            apply(op_start, a.name, a.pid)
            print(f'session "{a.name}" started; export STUDIO_SESSION="{a.name}"')
        elif not name:
            raise Refusal('No session name.', 'a lease belongs to a session', 'pass --session NAME or export STUDIO_SESSION',
                          'python3 studio/leases.py start NAME first', 'guessing the session from the terminal')
        elif a.cmd == 'claim':
            lease, again = apply(op_claim, name, a.resource)
            print(f'{a.resource}: {"already yours" if again else "granted"}; token {lease["token"]}')
        elif a.cmd == 'release':
            gone = apply(op_release, name, a.resource, a.token)
            print(f'{a.resource}: released' if gone else f'{a.resource}: was not held')
        elif a.cmd == 'reclaim':
            gone = apply(op_reclaim, name, a.resource)
            print(f'{a.resource}: taken from "{gone["session"]}"' if gone else f'{a.resource}: was not held')
        elif a.cmd == 'end':
            freed = apply(op_end, name)
            print(f'session "{name}" ended; leases dropped: {", ".join(l["key"] for l in freed) or "none"}')
        elif a.cmd == 'hold':
            cmd = tail
            if not cmd:
                print('hold needs a command after --', file=sys.stderr)
                return 2
            return hold(name, a.resource, cmd, a.wait)
    except Refusal as r:
        print(r, file=sys.stderr)
        return r.code
    return 0


if __name__ == '__main__':
    sys.exit(main())
