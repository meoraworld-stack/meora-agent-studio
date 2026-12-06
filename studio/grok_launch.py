#!/usr/bin/env python3
"""Launch Grok (Grok Build CLI) as a working participant of the studio: pinned model, no inherited baggage.

  python3 studio/grok_launch.py [--ask] [--] [grok args...]   open Grok with the studio model and settings;
                     the mode is bypassPermissions (the studio's agents run unattended behind the git hooks),
                     --ask or your own --permission-mode keeps Grok's permission prompts
  python3 studio/grok_launch.py --print [grok args...]        show the command, do not run it
  python3 studio/grok_launch.py --check                       where grok is, which model, which environment
  python3 studio/grok_launch.py --inspect                     live check: `grok inspect --json` against the deny lists
  python3 studio/grok_launch.py --selftest

Why a launcher instead of a bare `grok`: when Grok starts it can pick up another agent's world from the same
machine - Claude's agents, hooks, MCP servers and rules in ~/.claude, and every MCP server or plugin you
installed for other work. A studio that keeps work accounts and personal projects apart cannot leave that to
luck. The launcher pins the model and switches the compatibility layer off for everything except skills;
`--inspect` then asks Grok what it really loaded and fails if a denied MCP server, plugin or global
instruction file is live.

Model, deny lists and the project's own instruction files come from studio.json ("grok" section).
"""
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import config  # noqa: E402

DEFAULT_MODEL = 'grok-4.7'
ENV = {
    'GROK_CLAUDE_AGENTS_ENABLED': 'false',
    'GROK_CLAUDE_HOOKS_ENABLED': 'false',
    'GROK_CLAUDE_MCPS_ENABLED': 'false',
    'GROK_CLAUDE_RULES_ENABLED': 'false',
}


def settings(data=None):
    """The "grok" section of studio.json with defaults; works with no config at all."""
    if data is None:
        path = config.find()
        data = json.loads(path.read_text(encoding='utf-8')) if path and path.is_file() else {}
    g = dict(data.get('grok') or {})
    g.setdefault('model', DEFAULT_MODEL)
    g.setdefault('reasoning_effort', 'high')
    g.setdefault('deny_mcp_servers', [])
    g.setdefault('deny_mcp_prefixes', [])
    return g


def grok_bin():
    return shutil.which('grok') or shutil.which(
        'grok', path='/opt/homebrew/bin:/usr/local/bin:' + os.path.expanduser('~/.local/bin'))


def env_for(base=None):
    out = dict(base if base is not None else os.environ)
    out.update(ENV)
    return out


def argv_for(extra, model=DEFAULT_MODEL, bypass=True):
    cmd = ['grok', '--model', model]
    has_mode = any(a == '--permission-mode' or a.startswith('--permission-mode=') or a == '--yolo' for a in extra)
    if bypass and not has_mode:
        cmd += ['--permission-mode', 'bypassPermissions']
    cmd.extend(extra)
    return cmd


def inspect_rows(data, g, home=None, cwd=None):
    """Read `grok inspect --json` output into (mark, text) rows; the mark is ok, FAIL or note."""
    home = str(home if home is not None else Path.home())
    rows = []
    names = [str(m.get('name') if isinstance(m, dict) else m) for m in (data.get('mcpServers') or [])]
    deny = {n.casefold() for n in g['deny_mcp_servers']}
    pre = tuple(p.casefold() for p in g['deny_mcp_prefixes'])
    bad = [n for n in names if n.casefold() in deny or (pre and n.casefold().startswith(pre))]
    rows.append(('FAIL', 'denied MCP servers are live: ' + ', '.join(bad)) if bad else ('ok', 'no denied MCP server is connected'))
    live = []
    for h in data.get('hooks') or []:
        src = str((h.get('source') or {}).get('path') or '')
        if not h.get('disabled') and (src == home + '/.claude' or src.startswith(home + '/.claude/')):
            live.append(f"{h.get('event')} from {src}")
    rows.append(('FAIL', 'hooks from ~/.claude are enabled: ' + '; '.join(live)) if live else ('ok', 'no enabled hooks from ~/.claude'))
    on = [str(p.get('name')) for p in data.get('plugins') or []
          if p.get('enabled') and str(p.get('name')) in (g.get('deny_plugins') or [])]
    rows.append(('FAIL', 'denied plugins are enabled: ' + ', '.join(on)) if on else ('ok', 'no denied plugin is enabled'))
    instr = data.get('projectInstructions') or []
    glob = [i for i in instr if str(i.get('path')) == home + '/.claude/CLAUDE.md' and not i.get('disabled')]
    rows.append(('FAIL', 'the global ~/.claude/CLAUDE.md is loaded') if glob else ('ok', 'the global ~/.claude/CLAUDE.md is not loaded'))
    paths = {str(i.get('path')) for i in instr if not i.get('disabled')}
    want = [str(Path(cwd or os.getcwd()) / f) for f in g.get('required_instructions', ['AGENTS.md'])]
    for w in want:
        rows.append(('ok', f'{os.path.basename(w)} of the project is in the instructions') if w in paths
                    else ('FAIL', f'{w} is not in projectInstructions'))
    return rows


def inspect_main():
    path = grok_bin()
    if not path:
        print('FAIL no grok executable: install Grok Build')
        return 1
    try:
        r = subprocess.run([path, 'inspect', '--json'], capture_output=True, text=True, timeout=60, env=env_for())
        data = json.loads(r.stdout)
    except Exception as e:
        print(f'FAIL `grok inspect --json` could not be parsed: {type(e).__name__}')
        return 1
    rows = inspect_rows(data, settings())
    for mark, text in rows:
        print(mark, text)
    return 0 if all(m != 'FAIL' for m, _ in rows) else 1


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ['--selftest']:
        return 0 if selftest() else 1
    if argv[:1] == ['--inspect']:
        return inspect_main()
    bypass = True
    if argv[:1] == ['--ask']:
        bypass, argv = False, argv[1:]
    model = settings()['model']
    if argv[:1] == ['--check']:
        path = grok_bin()
        if not path:
            print('no grok in PATH', file=sys.stderr)
            return 1
        print(f'grok: {path}\nmodel: {model}\nbypass_permissions: {bypass}')
        for k, v in ENV.items():
            print(f'{k}={v}')
        return 0
    if argv[:1] == ['--print']:
        print(' '.join(argv_for(argv[1:], model, bypass)))
        return 0
    if argv[:1] == ['--']:
        argv = argv[1:]
    path = grok_bin()
    if not path:
        print('no grok in PATH - install Grok Build and retry', file=sys.stderr)
        return 1
    os.execve(path, argv_for(argv, model, bypass), env_for())
    return 1


def selftest():
    checks = []
    checks.append(('the model comes first in argv', argv_for(['--yolo'])[:3] == ['grok', '--model', DEFAULT_MODEL]))
    checks.append(('bypassPermissions is the default mode',
                   argv_for([]) == ['grok', '--model', DEFAULT_MODEL, '--permission-mode', 'bypassPermissions']))
    checks.append(('--ask turns bypassPermissions off', argv_for([], bypass=False) == ['grok', '--model', DEFAULT_MODEL]))
    checks.append(('an explicit permission mode is not overridden',
                   argv_for(['--permission-mode', 'plan']).count('--permission-mode') == 1))
    e = env_for({'PATH': '/bin', 'GROK_CLAUDE_AGENTS_ENABLED': 'true'})
    checks.append(('Claude compatibility is off even if the environment turned it on',
                   all(e[k] == 'false' for k in ENV)))
    checks.append(("other environment variables are kept", e['PATH'] == '/bin'))
    g = settings({'grok': {'deny_mcp_servers': ['work-tracker'], 'deny_mcp_prefixes': ['vendor_'],
                           'deny_plugins': ['work-plugin']}})
    h, root = '/h', '/r'
    good = {'mcpServers': [], 'hooks': [{'event': 'x', 'source': {'path': h + '/.claude'}, 'disabled': True}],
            'plugins': [{'name': 'work-plugin', 'enabled': False}],
            'projectInstructions': [{'path': h + '/.claude/CLAUDE.md', 'disabled': True}, {'path': root + '/AGENTS.md'}]}
    r = inspect_rows(good, g, h, root)
    checks.append(('--inspect: a clean state has no FAIL', [m for m, _ in r] == ['ok'] * 5))
    bad = json.loads(json.dumps(good))
    bad['mcpServers'] = [{'name': 'vendor_Mail'}, {'name': 'work-tracker'}]
    bad['hooks'][0]['disabled'] = False
    bad['plugins'][0]['enabled'] = True
    bad['projectInstructions'] = [{'path': h + '/.claude/CLAUDE.md'}]
    r = inspect_rows(bad, g, h, root)
    checks.append(('--inspect: denied MCP, hook, plugin, global file, missing AGENTS.md - five FAIL',
                   [m for m, _ in r].count('FAIL') == 5 and 'work-tracker' in r[0][1]))
    for label, ok in checks:
        print('ok  ' if ok else 'FAIL', label)
    return all(ok for _, ok in checks)


if __name__ == '__main__':
    sys.exit(main())
