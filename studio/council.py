#!/usr/bin/env python3
"""A council of models: Grok as the independent, read-only critic, plus a checker for the council folder.

  python3 studio/council.py grok <task.md> <answer.md> [--max-turns 40] [--timeout 900] [--print]
  python3 studio/council.py check <council folder> [--stage 0|1|2|plan]
  python3 studio/council.py --selftest

How the studio uses it. For a decision that matters, a council folder is opened:

  00_Question.md             the question: headings "Bar", "Frame", "Hard constraints" (stage 0 also "Goal" with a
                             number and a "Bar" with a link or path to the best existing example)
  01_<Agent>*.md             round 1, one file per agent (Claude, Codex, Grok), each states its "Maximum" variant
  02_Review_<Agent>*.md      round 2, the other agents review (Codex, Grok)
  Plan.md                    the lead's plan: a "Goal" line with a number, "Maximum", a section on what was "Rejected"

`grok` runs Grok headless as the critic: plan mode (reads, never writes), no memory, MCP tools denied, effort and
model from studio.json. The critic never edits the files it criticises; the owner of the file fixes it. `check`
reports which files and words are missing so a council cannot be declared done on a thin folder.
"""
import argparse
import glob
import os
import re
import shlex
import subprocess
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import grok_launch  # noqa: E402

AGENTS = ('Claude', 'Codex', 'Grok')
REVIEWERS = ('Codex', 'Grok')


def grok_cmd(task, max_turns=40, grok=None, workdir=None, g=None):
    g = g or grok_launch.settings()
    return [grok or grok_launch.grok_bin() or 'grok', '--cwd', workdir or os.getcwd(), '--permission-mode', 'plan',
            '--no-memory', '-m', g['model'], '--reasoning-effort', g['reasoning_effort'],
            '--deny', 'MCPTool(*)', '--disallowed-tools', 'search_tool,use_tool',
            '--max-turns', str(max_turns), '--prompt-file', task]


def strip_progress(text):
    """Cut the work log before the first Markdown heading, if that heading is in the first 12 lines."""
    lines = text.split('\n')
    for i, ln in enumerate(lines[:12]):
        if ln.startswith('#'):
            return '\n'.join(lines[i:]) if i else text
    return text


def run_grok(args):
    if not os.path.isfile(args.task):
        print(f'no task file: {args.task}', file=sys.stderr)
        return 1
    cmd = grok_cmd(args.task, args.max_turns)
    if args.print:
        print(' '.join(shlex.quote(c) for c in cmd))
        return 0
    if not grok_launch.grok_bin():
        print('no grok in PATH', file=sys.stderr)
        return 1
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=args.timeout, env=grok_launch.env_for())
    except subprocess.TimeoutExpired:
        print(f'Grok did not finish in {args.timeout} s; the answer was not written', file=sys.stderr)
        return 1
    out = strip_progress(p.stdout).strip()
    if p.returncode != 0 or not out:
        print(f'Grok failed or answered empty (code {p.returncode}); the answer file is untouched. '
              f'stderr: {p.stderr.strip()[-300:]}', file=sys.stderr)
        return 1
    with open(args.answer, 'w', encoding='utf-8') as f:
        f.write(out + '\n')
    print(f'answer written: {args.answer} ({len(out)} characters)')
    return 0


def _read(path):
    with open(path, encoding='utf-8') as f:
        return f.read()


def _has(text, word):
    return word.lower() in text.lower()


LINK = re.compile(r'https?://|[\w.-]{2,}/[\w./-]+|\b[\w-]+\.(?:md|json|py|png|jpe?g|mp4|mov|txt|html|pdf)\b', re.I)


def _section_or_line(text, word, test):
    """A line with the word that passes test, or a "## word" heading whose body has a line that passes it."""
    lines = text.split('\n')
    for i, l in enumerate(lines):
        if word.lower() in l.lower():
            if test(l):
                return True
            if l.startswith('#'):
                for n in lines[i + 1:]:
                    if n.startswith('#'):
                        break
                    if test(n):
                        return True
    return False


def goal_line(text):
    return _section_or_line(text, 'Goal', lambda l: bool(re.search(r'\d', l)))


def bar_link(text):
    return _section_or_line(text, 'Bar', lambda l: bool(LINK.search(l)))


def check(folder, stage='plan'):
    folder = os.path.abspath(folder)
    rows = []

    def add(ok, label):
        rows.append((ok, label))

    q = os.path.join(folder, '00_Question.md')
    if os.path.isfile(q):
        add(True, '00_Question.md exists')
        heads = [l.lower() for l in _read(q).split('\n') if l.startswith('#')]
        for w in ('Bar', 'Frame', 'Hard constraints'):
            add(any(w.lower() in h for h in heads), f'the question has a heading with the words "{w}"')
        if stage == '0':
            qt = _read(q)
            add(goal_line(qt), 'the question has a "Goal" with a number')
            add(bar_link(qt), 'the question has a "Bar" with an http link or a file path')
    else:
        add(False, '00_Question.md exists')
    if stage in ('1', '2', 'plan'):
        for who in AGENTS:
            fs = sorted(glob.glob(os.path.join(folder, f'01_{who}*.md')))
            add(bool(fs), f'round 1: 01_{who}*.md exists')
            for f in fs:
                add(_has(_read(f), 'Maximum'), f'{os.path.basename(f)}: has the word "Maximum"')
    if stage in ('2', 'plan'):
        for who in REVIEWERS:
            add(bool(glob.glob(os.path.join(folder, f'02_Review_{who}*.md'))), f'round 2: 02_Review_{who}*.md exists')
    if stage == 'plan':
        plan = next((p for p in (os.path.join(folder, 'Plan.md'), os.path.join(os.path.dirname(folder), 'Plan.md'))
                     if os.path.isfile(p)), None)
        add(plan is not None, 'Plan.md exists (in the council folder or next to it)')
        if plan:
            t = _read(plan)
            add(_has(t, 'Maximum'), 'Plan.md: has the word "Maximum"')
            add(_has(t, 'Rejected'), 'Plan.md: has a section with "Rejected"')
            add(goal_line(t), 'Plan.md: has a "Goal" line with a number')
    for ok, label in rows:
        print(('ok   ' if ok else 'FAIL ') + label)
    return 0 if all(ok for ok, _ in rows) else 1


def selftest():
    res = []
    with tempfile.TemporaryDirectory() as d:
        def w(path, txt):
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, 'w', encoding='utf-8') as f:
                f.write(txt)
        full, part = os.path.join(d, 'run', 'council'), os.path.join(d, 'p', 'council')
        g0, b0, np_ = (os.path.join(d, n, 'council') for n in ('g0', 'b0', 'np'))
        q = '# Question\n## Bar\n## Frame\n## Hard constraints\n'
        w(os.path.join(full, '00_Question.md'), q)
        for n in ('01_Claude', '01_Codex', '01_Grok', '02_Review_Codex', '02_Review_Grok'):
            w(os.path.join(full, n + '.md'), 'Maximum: test\n')
        w(os.path.join(d, 'run', 'Plan.md'), '# Plan\nGoal: 25k views\nMaximum\n## Rejected\n')
        w(os.path.join(part, '00_Question.md'), '# Question\n## Bar\n')
        w(os.path.join(part, '01_Claude.md'), 'without the word\n')
        w(os.path.join(g0, '00_Question.md'), q + '## Goal\n25k views\nBar: https://example.com/post/1\n')
        w(os.path.join(b0, '00_Question.md'), q + '## Goal\nbetter than all\nBar: the best post\n')
        w(os.path.join(np_, '00_Question.md'), q)
        w(os.path.join(d, 'np', 'Plan.md'), '# Plan\nGoal: be better\nMaximum\n## Rejected\n')
        for n in ('01_Claude', '01_Codex', '01_Grok', '02_Review_Codex', '02_Review_Grok'):
            w(os.path.join(np_, n + '.md'), 'Maximum\n')
        old, sys.stdout = sys.stdout, open(os.devnull, 'w')
        try:
            c = dict(full=check(full, 'plan'), part=check(part, 'plan'), s1=check(full, '1'),
                     g0=check(g0, '0'), b0=check(b0, '0'), np=check(np_, 'plan'), bare=check(full, '0'))
        finally:
            sys.stdout = old
        res += [('a full folder passes', c['full'] == 0), ('a partial folder fails', c['part'] == 1),
                ('stage 1 on a full folder passes', c['s1'] == 0),
                ('stage 0: a Goal with a number and a Bar with a link pass', c['g0'] == 0),
                ('stage 0: a Goal without a number and a Bar without a link fail', c['b0'] == 1),
                ('stage 0: a question with no Goal fails', c['bare'] == 1),
                ('stage plan: a Plan.md whose Goal has no number fails', c['np'] == 1)]
    g = grok_launch.settings({'grok': {'model': 'grok-4.7', 'reasoning_effort': 'high'}})
    cmd = ' '.join(grok_cmd('x.md', 40, 'grok', '/work', g))
    for s in ('--reasoning-effort high', '-m grok-4.7', '--permission-mode plan', 'MCPTool(*)', '--no-memory', '--cwd /work'):
        res.append((f'grok --print contains {s}', s in cmd))
    res.append(('the work log is cut before the first heading', strip_progress('log\n\n# H\ntext') == '# H\ntext'))
    res.append(('without a log the text is kept', strip_progress('# H\nt') == '# H\nt'))
    for label, ok in res:
        print('ok  ' if ok else 'FAIL', label)
    return 0 if all(ok for _, ok in res) else 1


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ['--selftest']:
        return selftest()
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    sub = ap.add_subparsers(dest='cmd', required=True)
    g = sub.add_parser('grok')
    g.add_argument('task')
    g.add_argument('answer')
    g.add_argument('--max-turns', type=int, default=40)
    g.add_argument('--timeout', type=int, default=900)
    g.add_argument('--print', action='store_true')
    c = sub.add_parser('check')
    c.add_argument('folder')
    c.add_argument('--stage', choices=['0', '1', '2', 'plan'], default='plan')
    a = ap.parse_args(argv)
    return run_grok(a) if a.cmd == 'grok' else check(a.folder, a.stage)


if __name__ == '__main__':
    sys.exit(main())
