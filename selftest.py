#!/usr/bin/env python3
"""Run every self-check of the studio tools. One command, no network, no setup:

    python3 selftest.py

Needs Python 3.8+ and git. Exit code 0 only if every module passes.
"""
import os
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
MODULES = [
    ('leases', ['studio/leases.py', '--selftest']),
    ('git_rules (real git, local remotes)', ['studio/git_rules.py', '--selftest']),
    ('guard_git (PreToolUse hook)', ['studio/guard_git.py', '--selftest']),
    ('guard_handoff (session hand-off hook)', ['studio/guard_handoff.py', '--selftest']),
    ('council', ['studio/council.py', '--selftest']),
    ('council check on the example folder', ['studio/council.py', 'check', 'examples/council/run']),
    ('grok_launch', ['studio/grok_launch.py', '--selftest']),
]


def main():
    failed = []
    for name, args in MODULES:
        t = time.time()
        p = subprocess.run([sys.executable, *args], cwd=HERE, capture_output=True, text=True,
                           env=dict(os.environ, PYTHONDONTWRITEBYTECODE='1'))
        lines = [l for l in p.stdout.splitlines() if l.strip()]
        n_ok = sum(1 for l in lines if l.startswith('ok'))
        status = 'PASS' if p.returncode == 0 else 'FAIL'
        print(f'{status}  {name}: {n_ok} checks, {time.time() - t:.1f}s')
        if p.returncode != 0:
            failed.append(name)
            print('\n'.join('      ' + l for l in (p.stdout + p.stderr).splitlines()[-15:]))
    print('\nall self-checks passed' if not failed else '\nfailed: ' + ', '.join(failed))
    return 1 if failed else 0


if __name__ == '__main__':
    sys.exit(main())
