#!/usr/bin/env python3
"""Git rules that hold for every process: humans, agents, SSH sessions, background jobs.

Entry of the pre-commit, pre-merge-commit and pre-push git hooks (see hooks/).

  * pre-commit / pre-merge-commit: author AND committer email must be the studio email.
  * pre-push: the destination must be the studio's GitHub (local folders pass); every
    outgoing commit must carry an accepted email (merge, cherry-pick, revert, rebase and
    am never run pre-commit, so this is the only place that catches them); and no push
    may drop commits on the remote: a rewrite, a remote tip this copy has not fetched,
    deleting main, or deleting a branch whose commits live nowhere else.

Every refusal has five parts (what / why / how to fix / what to do instead / what is
already ruled out), so an agent that is stopped gets the next step, not just a no.

  python3 studio/git_rules.py --selftest
  git config core.hooksPath <repo>/hooks     # install
"""
import json
import os
import posixpath
import re
import subprocess
import sys
import tempfile
import urllib.parse
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import config  # noqa: E402

PARTS = (('what', ''), ('why', 'Why: '), ('fix', 'How to fix: '),
         ('instead', 'Instead: '), ('ruled_out', 'Already ruled out: '))
RULES = {
    'email': {
        'what': 'Commit stopped: the {who} email is {email}, but commits here carry only the studio email {personal}.',
        'why': 'git records the author and committer email in the commit for good. It comes from --author, from '
               'GIT_AUTHOR_EMAIL / GIT_COMMITTER_EMAIL, or from user.email of the repository, and when that is empty, '
               'from the global setting, which is often a work address. The history goes to a public account, and a '
               'work email would tie it to an employer.',
        'fix': 'git -C "{repo}" config user.email {personal} - then {after}.',
        'instead': 'if the email is overridden by --author, -c user.email, GIT_AUTHOR_EMAIL or GIT_COMMITTER_EMAIL, '
                   'drop the override.',
        'ruled_out': '--no-verify (removes the check while the wrong email stays in history for good); changing the '
                     'global email (other projects need it); rewriting old commits (old history is not touched).',
    },
    'push': {
        'what': 'Push stopped: {url} is not the studio GitHub ({prefixes}).',
        'why': 'a push sends the history to the destination and it stays there even if the remote is removed later. '
               'This studio publishes only to its own account.',
        'fix': 'git push origin <branch> - origin should point to {prefixes}.',
        'instead': 'check the address with: git remote get-url --push origin. A push to a local folder (a path or '
                   'file://) is not a publication and passes.',
        'ruled_out': 'an SSH address git@github.com:... (the SSH key chooses the account, and it may be the wrong one); '
                     'push --no-verify (removes this check).',
    },
    'push_email': {
        'what': 'Push stopped: some outgoing commits do not carry an accepted email {personal} (hash, author, '
                'committer, subject):\n{commits}',
        'why': 'GitHub keeps the author and committer email of every commit forever. Merge, cherry-pick, revert, rebase '
               'and am do not run pre-commit, so a foreign email gets into history past it; after the push it cannot be '
               'removed without rewriting history.',
        'fix': 'git config user.email {personal} in this repository; the listed commits have not left yet, so they can '
               'be recreated with the right email - the owner decides, because finished commits change: '
               'git rebase --exec "git commit --amend --no-edit --reset-author" <last pushed commit>.',
        'instead': 'commits that cannot be recreated stay on their own branch; ask the owner.',
        'ruled_out': 'push --no-verify (removes this check, and the email goes out for good); rewriting history that '
                     'was already pushed.',
    },
    'push_rewrite': {
        'what': 'Push stopped: {items}',
        'why': 'a plain push passes only if the pushed history continues the branch on the remote. A forced push '
               '(--force, --force-with-lease, +<branch>) puts the pushed history in the branch\'s place: commits that '
               'are not in it vanish from the branch, and other copies diverge. This hook holds the rule for any '
               'process, not only for the one that agreed to it.',
        'fix': 'git fetch {remote}, then git merge {remote}/<branch> and a plain git push {remote} <branch>.',
        'instead': 'if the history cannot be continued, push it under a new name: git push {remote} HEAD:<new branch> '
                   'and ask the owner.',
        'ruled_out': '--force-with-lease as the "safe" one (it compares with the last fetch only: commits fetched but '
                     'not merged vanish the same way); push --no-verify (removes this check); deleting the remote '
                     'branch and pushing again (the same rewrite in two steps; deleting main, or a branch whose '
                     'commits exist nowhere else, is stopped too).',
    },
    'push_unknown': {
        'what': 'Push stopped: {items}',
        'why': 'these commits were pushed from another machine or session and this copy does not have them yet. The '
               'hook compares the remote branch with the pushed history, and without those commits it cannot see what '
               'the push would throw away. A plain push would be rejected by git itself ("fetch first"); a forced '
               'one would throw them away blindly.',
        'fix': 'first get and merge the remote branch: git fetch {remote}, then git merge {remote}/<branch> and a '
               'plain git push {remote} <branch>.',
        'instead': 'see what arrived: after the fetch, git log --oneline <branch>..{remote}/<branch>.',
        'ruled_out': 'a forced push (throws these commits away without showing them); push --no-verify.',
    },
    'push_delete': {
        'what': 'Push stopped: {items}',
        'why': 'git deletes a remote branch with no checks, and commits that are in no other branch vanish with it, '
               'while other copies may not have them. main is the shared history of all copies and sessions and is '
               'never deleted. The rule is the one for local branches: git branch -d deletes only a merged branch.',
        'fix': 'delete only a merged branch: merge it into main and push main, then git push {remote} --delete <branch> '
               '- or in one push: git push {remote} main :<branch>. The hook knows the branches of {remote} as of the '
               'last fetch: if the branch was merged in another copy, run git fetch {remote} first.',
        'instead': 'the branch is not merged - leave it: a branch costs nothing. Deleting an unmerged branch is the '
                   'owner\'s call, done by hand on the branches page of GitHub.',
        'ruled_out': 'push --no-verify; push --mirror or --prune (delete everything on the remote that this copy lacks '
                     '- the hook checks each such deletion the same way).',
    },
}
ZERO = re.compile(r'^0+$')
BRANCH = 'refs/heads/'
SHOWN = 5  # lost commits listed in a refusal; the rest are counted


def facts(data, **more):
    emails, prefixes = config.accepted(data)
    base = {'personal': data['git']['email'], 'prefixes': ', '.join(prefixes)}
    base.update(more)
    return base


def render(rule, **values):
    return '\n'.join(label + rule[key].format(**values) for key, label in PARTS)


def email_of(ident):
    found = re.search(r'<([^<>]*)>', ident or '')
    return found.group(1).strip() if found else ''


def identity(cwd=None, env=None, opts=()):
    found = {}
    for role, var in (('author', 'GIT_AUTHOR_IDENT'), ('committer', 'GIT_COMMITTER_IDENT')):
        out = subprocess.run(['git', *opts, 'var', var], cwd=cwd, env=env, capture_output=True, text=True)
        found[role] = email_of(out.stdout) if out.returncode == 0 else ''
    return found


def email_problem(found, personal):
    bad = {role: email for role, email in found.items() if email.lower() != personal.lower()}
    if not bad:
        return None
    return {'who': ' and '.join(bad), 'email': ', '.join(sorted({e or 'not set' for e in bad.values()}))}


def is_local(url):
    if url.startswith('file://'):
        return True
    if '://' in url:
        return False
    return ':' not in url.split('/', 1)[0]


def push_ok(url, prefix):
    """prefix - one GitHub prefix or a list of them (config.accepted(data)[1])."""
    if is_local(url):
        return True
    parts = urllib.parse.urlsplit(url)
    path = posixpath.normpath(urllib.parse.unquote(parts.path) or '/')
    normal = urllib.parse.urlunsplit((parts.scheme, parts.netloc, path, '', ''))
    return any(normal.lower().startswith(p.lower()) for p in ([prefix] if isinstance(prefix, str) else prefix))


def pre_commit(after='repeat the commit'):
    data = config.load()
    problem = email_problem(identity(), data['git']['email'])
    if not problem:
        return 0
    top = subprocess.run(['git', 'rev-parse', '--show-toplevel'], capture_output=True, text=True).stdout.strip()
    print(render(RULES['email'], **facts(data, repo=top or os.getcwd(), after=after, **problem)), file=sys.stderr)
    return 1


def trusted_remotes(prefix, env=None):
    names = subprocess.run(['git', 'remote'], env=env, capture_output=True, text=True).stdout.split()
    trusted = []
    for name in names:
        urls = subprocess.run(['git', 'remote', 'get-url', '--all', name], env=env, capture_output=True,
                              text=True).stdout.splitlines()
        if urls and all(not is_local(url) and push_ok(url, prefix) for url in urls):
            trusted.append(name)
    return trusted


def outgoing(lines, personal, prefix, env=None):
    """Outgoing commits whose author or committer email is not accepted, as text rows.

    Commits already on a remote that points at the studio GitHub are old history and are not checked again.
    personal - one email or a list of them; prefix - as in push_ok.
    """
    allowed = {e.lower() for e in ([personal] if isinstance(personal, str) else personal)}
    bad, seen, known = [], set(), None
    for line in lines:
        parts = line.split()
        if len(parts) != 4 or ZERO.match(parts[1]):
            continue
        if known is None:
            known = ['--remotes=' + name for name in trusted_remotes(prefix, env)]
        revs = [parts[1]]
        if not ZERO.match(parts[3]) and subprocess.run(['git', 'cat-file', '-e', parts[3] + '^{commit}'], env=env,
                                                       capture_output=True).returncode == 0:
            revs.append('^' + parts[3])
        out = subprocess.run(['git', 'log', '--format=%h%x09%ae%x09%ce%x09%s', *revs] + (['--not'] + known if known else []),
                             env=env, capture_output=True, text=True)
        for row in out.stdout.splitlines():
            short, author, committer, subject = (row.split('\t') + ['', '', ''])[:4]
            if short in seen:
                continue
            seen.add(short)
            if author.lower() not in allowed or committer.lower() not in allowed:
                bad.append(' '.join((short, author, committer, subject)))
    return bad


def git_text(args, env=None):
    out = subprocess.run(['git', *args], env=env, capture_output=True, text=True)
    return out.returncode, out.stdout.strip()


def named(ref):
    """'branch main' for a branch, 'ref refs/tags/v1' for any other ref."""
    if ref.startswith(BRANCH):
        return 'branch ' + ref[len(BRANCH):]
    return 'ref ' + ref


def dropped(tip, keep, env=None):
    """How many commits reachable from tip none of keep reaches, and the first SHOWN of them as text."""
    code, count = git_text(['rev-list', '--count', tip, '--not', *keep], env)
    if code != 0 or not count.isdigit():
        return 'unknown', '.'
    rows = git_text(['log', '--format=%h %s', '-n', str(SHOWN), tip, '--not', *keep], env)[1].splitlines()
    rows += ['... and %d more' % (int(count) - SHOWN)] if int(count) > SHOWN else []
    return int(count), (':\n' + '\n'.join('  ' + row for row in rows) if rows else '.')


def main_refs(remote, env=None):
    """The remote's branches that are never deleted: main and the branch its HEAD points to, as of the last fetch."""
    found, prefix = {BRANCH + 'main'}, 'refs/remotes/%s/' % remote
    code, head = git_text(['symbolic-ref', '-q', prefix + 'HEAD'], env)
    if code == 0 and head.startswith(prefix):
        found.add(BRANCH + head[len(prefix):])
    return found


def fetched(remote, skip, env=None):
    """Tips of the remote's branches as of the last fetch (refs/remotes/<remote>/*), except the branches in skip."""
    prefix = 'refs/remotes/%s/' % remote
    code, out = git_text(['for-each-ref', '--format=%(objectname) %(refname)', prefix.rstrip('/')], env)
    tips = []
    for row in out.splitlines() if code == 0 else []:
        sha, ref = row.split(' ', 1)
        if ref.startswith(prefix) and BRANCH + ref[len(prefix):] not in skip:
            tips.append(sha)
    return tips


def rewrites(lines, remote, env=None):
    """Pushed ref updates that drop commits on the remote, as [(rule, values)].

    Four cases: the old tip is not an ancestor of the new one; the old tip is not in this copy, so nothing
    can be checked; deleting main; deleting a ref whose commits stay neither in the remote's other branches
    (as of the last fetch) nor in this push.
    """
    parts = [p for p in (line.split() for line in lines) if len(p) == 4]
    gone = {p[2] for p in parts if ZERO.match(p[1])}
    found, keep, mains = {'push_rewrite': [], 'push_unknown': [], 'push_delete': []}, None, None
    for _, new, ref, old in parts:
        if ZERO.match(old) or new == old:
            continue
        known = git_text(['cat-file', '-e', old], env)[0] == 0
        where = {'remote': remote, 'what': named(ref), 'short': old[:7]}
        if ZERO.match(new):
            if mains is None:
                mains = main_refs(remote, env)
            if ref in mains:
                found['push_delete'].append('it deletes {what} on {remote}, and that branch is never deleted.'.format(**where))
            elif not known:
                found['push_delete'].append('it deletes {what} on {remote}, and its last commit {short} is not in this '
                                            'copy - cannot check whether its commits stay on {remote}.'.format(**where))
            else:
                if keep is None:
                    keep = [p[1] for p in parts if not ZERO.match(p[1])] + fetched(remote, gone, env)
                count, shown = dropped(old, keep, env)
                if count != 0:
                    found['push_delete'].append('it deletes {what} on {remote} - commits that vanish: {count}; they '
                                                'are in no other branch of {remote} (as of the last fetch) and not '
                                                'in the pushed history{shown}'.format(count=count, shown=shown, **where))
        elif not known:
            found['push_unknown'].append('{what} on {remote} has commits this copy does not have (the last one is '
                                         '{short}): cannot check that the push does not rewrite it.'.format(**where))
        elif git_text(['merge-base', '--is-ancestor', old, new], env)[0] != 0:
            count, shown = dropped(old, [new], env)
            found['push_rewrite'].append('it rewrites {what} on {remote} - commits that vanish: {count}; they are not '
                                         'in the pushed history{shown}'.format(count=count, shown=shown, **where))
    return [(key, {'remote': remote, 'items': '\n'.join(items[:1] + [s[:1].upper() + s[1:] for s in items[1:]])})
            for key, items in found.items() if items]


def pre_push(args):
    # push sends the real objects: a local `git replace` or graft must not change the history the checks below read
    os.environ['GIT_NO_REPLACE_OBJECTS'] = '1'
    os.environ['GIT_GRAFT_FILE'] = os.devnull
    refs = sys.stdin.buffer.read()
    url = args[1] if len(args) > 1 else (args[0] if args else '')
    data = config.load()
    emails, prefixes = config.accepted(data)
    if not push_ok(url, prefixes):
        print(render(RULES['push'], **facts(data, url=url)), file=sys.stderr)
        return 1
    lines = refs.decode('utf-8', 'replace').splitlines()
    found = rewrites(lines, args[0] if args else url)
    bad = outgoing(lines, emails, prefixes)
    found += [('push_email', {'commits': '\n'.join('  ' + b for b in bad)})] if bad else []
    if found:
        print('\n\n'.join(render(RULES[key], **facts(data, **values)) for key, values in found), file=sys.stderr)
        return 1
    return 0


# ---------------------------------------------------------------- self-test

def run_hooks_check(cfg_path, personal, prefix):
    """Real git, real hooks, local bare remote: commit with a work email is refused, pushes to foreign URLs are
    refused, merges and cherry-picks under a work email do not reach the remote, a previous email still passes."""
    hooks = str(Path(__file__).resolve().parent.parent / 'hooks')
    with tempfile.TemporaryDirectory(prefix='studio-githooks-') as tmp:
        tmp = Path(tmp).resolve()
        env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
        env.update(GIT_TERMINAL_PROMPT='0', STUDIO_CONFIG=str(cfg_path), GIT_CONFIG_NOSYSTEM='1',
                   GIT_CONFIG_GLOBAL=os.devnull)

        def git(*args, cwd=None, extra=None, ok=True):
            out = subprocess.run(['git', *args], cwd=cwd, env=dict(env, **(extra or {})), capture_output=True, text=True)
            assert not ok or out.returncode == 0, 'git %s: %s' % (' '.join(args), out.stderr)
            return out

        def ran(out, hook):
            return any('run_command' in line and re.search(r'hooks/%s\b' % hook, line) for line in out.stderr.splitlines())

        bare, work = tmp / 'bare.git', tmp / 'work'
        git('init', '-q', '--bare', '-b', 'main', str(bare))
        git('init', '-q', '-b', 'main', str(work))
        for key, value in (('user.email', personal), ('user.name', 'studio selftest'), ('core.hooksPath', hooks)):
            git('config', key, value, cwd=work)
        git('remote', 'add', 'origin', str(bare), cwd=work)
        (work / 'a.txt').write_text('a\n')
        git('add', 'a.txt', cwd=work)
        first = git('commit', '-q', '-m', 'personal', cwd=work, extra={'GIT_TRACE': '1'})
        assert ran(first, 'pre-commit'), 'pre-commit must run from ' + hooks
        (work / 'b.txt').write_text('b\n')
        git('add', 'b.txt', cwd=work)
        for args, extra in ((['-c', 'user.email=work@example.com', 'commit', '-q', '-m', 'w', '--', 'b.txt'], {}),
                            (['commit', '-q', '-m', 'w', '--', 'b.txt'], {'GIT_COMMITTER_EMAIL': 'work@example.com'}),
                            (['commit', '-q', '--author=W <work@example.com>', '-m', 'w', '--', 'b.txt'], {})):
            out = git(*args, cwd=work, extra=extra, ok=False)
            assert out.returncode != 0 and personal in out.stderr and 'work@example.com' in out.stderr, \
                'a work email must be refused by pre-commit: ' + ' '.join(args) + ' ' + str(extra)
        assert git('rev-list', '--count', 'HEAD', cwd=work).stdout.strip() == '1', 'refused commits must not land'
        git('rm', '-q', '--cached', 'b.txt', cwd=work)
        (work / 'b.txt').unlink()
        head = git('rev-parse', 'HEAD', cwd=work).stdout.strip()
        refs = 'refs/heads/main %s refs/heads/main %s\n' % (head, '0' * 40)
        for url in ('https://github.com/someone-else/x.git', 'git@github.com:someone-else/x.git'):
            out = subprocess.run([hooks + '/pre-push', 'origin', url], cwd=work, env=env, input=refs,
                                 capture_output=True, text=True)
            assert out.returncode != 0 and url in out.stderr, 'pre-push must refuse ' + url
        pushed = git('push', '-q', 'origin', 'main', cwd=work, extra={'GIT_TRACE': '1'})
        assert ran(pushed, 'pre-push'), 'pre-push must run on a local push'
        base, work_email = git('rev-parse', 'HEAD', cwd=work).stdout.strip(), ['-c', 'user.email=work@example.com']
        for branch, name in (('side', 's.txt'), ('m1', 'm.txt')):
            git('switch', '-q', '-c', branch, base, cwd=work)
            (work / name).write_text(name + '\n')
            git('add', name, cwd=work)
            git('commit', '-q', '-m', name, '--', name, cwd=work)
        stopped = git(*work_email, 'merge', '-q', '--no-ff', '-m', 'merge', 'side', cwd=work, extra={'GIT_TRACE': '1'},
                      ok=False)
        assert ran(stopped, 'pre-merge-commit') and stopped.returncode != 0 and 'work@example.com' in stopped.stderr, \
            'pre-merge-commit must refuse a merge under a work email: ' + stopped.stderr[-400:]
        git('merge', '--abort', cwd=work)
        git(*work_email, 'merge', '-q', '--no-verify', '--no-ff', '-m', 'merge', 'side', cwd=work)
        git('switch', '-q', '-c', 'c1', base, cwd=work)
        git(*work_email, 'cherry-pick', 'side', cwd=work)
        for branch in ('m1', 'c1'):
            out = git('push', '-q', 'origin', branch, cwd=work, ok=False)
            last = git('log', '-1', '--format=%h', branch, cwd=work).stdout.strip()
            assert out.returncode != 0 and last in out.stderr and 'work@example.com' in out.stderr, \
                'pre-push must refuse %s: a merge or cherry-pick under a work email' % branch
            assert git('rev-parse', '-q', '--verify', 'refs/heads/' + branch, cwd=bare, ok=False).returncode != 0, \
                branch + ' must not reach the bare repo'
        git('push', '-q', 'origin', base + ':refs/heads/gone', cwd=work)
        git('push', '-q', 'origin', '--delete', 'gone', cwd=work)
        old = json.loads(Path(cfg_path).read_text())['git']['previous_emails'][0]
        git('switch', '-q', '-c', 'p1', base, cwd=work)
        (work / 'p.txt').write_text('p\n')
        git('add', 'p.txt', cwd=work)
        refused = git('-c', 'user.email=' + old, 'commit', '-q', '-m', 'p', '--', 'p.txt', cwd=work, ok=False)
        assert refused.returncode != 0 and personal in refused.stderr, 'pre-commit takes only the current email, not ' + old
        git('-c', 'user.email=' + old, 'commit', '-q', '--no-verify', '-m', 'p', '--', 'p.txt', cwd=work)
        out = git('push', '-q', 'origin', 'p1', cwd=work, ok=False)
        assert out.returncode == 0, 'pre-push must let out a commit made under the previous email %s: %s' % (old, out.stderr)
        assert outgoing(['refs/heads/x %s refs/heads/x %s' % ('0' * 40, base)], personal, prefix) == [], \
            'a deletion has no commits'
        # a work commit fetched from another remote is not "old history": only the studio GitHub counts as that
        mini = tmp / 'mini'
        git('init', '-q', '-b', 'main', str(mini))
        for key, value in (('user.email', 'work@example.com'), ('user.name', 'mini')):
            git('config', key, value, cwd=mini)
        (mini / 'n.txt').write_text('n\n')
        git('add', 'n.txt', cwd=mini)
        git('commit', '-q', '-m', 'mini', '--', 'n.txt', cwd=mini)
        git('switch', '-q', '-c', 'f1', base, cwd=work)
        git('remote', 'add', 'mini', str(mini), cwd=work)
        git('fetch', '-q', 'mini', cwd=work)
        git('merge', '-q', '--no-ff', '--allow-unrelated-histories', '-m', 'merge mini', 'mini/main', cwd=work)
        fetched_sha = git('rev-parse', '--short', 'mini/main', cwd=work).stdout.strip()
        out = git('push', '-q', 'origin', 'f1', cwd=work, ok=False)
        assert out.returncode != 0 and fetched_sha in out.stderr and 'work@example.com' in out.stderr, \
            'a work commit fetched from another remote must be refused'
        assert 'work@example.com' not in git('log', '--all', '--format=%ae %ce', cwd=bare).stdout, \
            'the bare repo must stay free of work emails'
        git('remote', 'add', 'studio', prefix + 'repo.git', cwd=work)
        git('update-ref', 'refs/remotes/studio/main', 'mini/main', cwd=work)
        assert git('push', '-q', 'origin', 'f1', cwd=work, ok=False).returncode == 0, \
            'a commit already on the studio GitHub is old history and is not checked again'
    return True


def run_rewrite_check(cfg_path, personal):
    """pre-push on a bare remote and two clones: pushes that keep every commit pass, pushes that would drop
    commits are refused and the remote stays as it was. Returns [(case, passed, detail)]."""
    hooks = str(Path(__file__).resolve().parent.parent / 'hooks')
    results = []
    with tempfile.TemporaryDirectory(prefix='studio-prepush-') as tmp:
        tmp = Path(tmp).resolve()
        env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
        env.update(GIT_TERMINAL_PROMPT='0', STUDIO_CONFIG=str(cfg_path), GIT_CONFIG_NOSYSTEM='1',
                   GIT_CONFIG_GLOBAL=os.devnull)
        bare, a, b = tmp / 'remote.git', tmp / 'a', tmp / 'b'

        def git(repo, *args, ok=True):
            out = subprocess.run(['git', '-C', str(repo), *args], env=env, capture_output=True, text=True)
            assert not ok or out.returncode == 0, 'git %s: %s' % (' '.join(args), out.stderr)
            return out

        def tip(ref):
            return git(bare, 'rev-parse', '-q', '--verify', ref, ok=False).stdout.strip()

        def commit(repo, name):
            (repo / name).write_text(name + '\n')
            git(repo, 'add', name)
            git(repo, 'commit', '-q', '-m', name, '--', name)
            return git(repo, 'rev-parse', '--short', 'HEAD').stdout.strip()

        def case(name, out, ref, expect, words=()):
            """words - a refusal is expected, with these words in it; expect - the remote's ref after the push."""
            refused, text = out.returncode != 0, out.stderr
            good = refused == bool(words) and tip(ref) == expect and all(w in text for w in words)
            results.append((name, good, 'code %d, %s = %s instead of %s; %s' % (out.returncode, ref, tip(ref)[:7] or 'none',
                                                                                expect[:7] or 'none', text.strip()[-600:])))

        def setup(repo):
            for key, value in (('user.email', personal), ('user.name', 'studio selftest'), ('core.hooksPath', hooks)):
                git(repo, 'config', key, value)

        git(tmp, 'init', '-q', '--bare', '-b', 'main', str(bare))
        git(tmp, 'init', '-q', '-b', 'main', str(a))
        setup(a)
        git(a, 'remote', 'add', 'origin', str(bare))
        commit(a, 'one')
        git(a, 'push', '-q', 'origin', 'main')
        git(tmp, 'clone', '-q', str(bare), str(b))
        setup(b)

        commit(a, 'two')
        case('a plain push forward passes', git(a, 'push', '-q', 'origin', 'main', ok=False), 'refs/heads/main',
             git(a, 'rev-parse', 'main').stdout.strip())
        git(a, 'switch', '-q', '-c', 'feature')
        commit(a, 'f')
        case('a new branch passes', git(a, 'push', '-q', 'origin', 'feature', ok=False), 'refs/heads/feature',
             git(a, 'rev-parse', 'feature').stdout.strip())
        git(a, 'switch', '-q', 'main')
        commit(a, 'three')
        case('a forced push that only continues the branch passes',
             git(a, 'push', '-q', '--force', 'origin', 'main', ok=False), 'refs/heads/main',
             git(a, 'rev-parse', 'main').stdout.strip())

        git(a, 'switch', '-q', '-c', 'r4')
        git(a, 'push', '-q', 'origin', 'r4')
        git(b, 'fetch', '-q', 'origin')
        git(b, 'switch', '-q', '-c', 'r4', 'origin/r4')
        theirs = commit(b, 'b1')
        git(b, 'push', '-q', 'origin', 'r4')
        git(a, 'fetch', '-q', 'origin')
        commit(a, 'a1')
        before = tip('refs/heads/r4')
        words = ('Push stopped: it rewrites branch r4 on origin - commits that vanish: 1', theirs + ' b1',
                 '\nWhy: ', '\nAlready ruled out: ')
        case('a forced push that rewrites a branch (two diverged histories) is refused',
             git(a, 'push', '-q', '--force', 'origin', 'r4', ok=False), 'refs/heads/r4', before, words)
        case('push +r4:r4 that rewrites a branch is refused',
             git(a, 'push', '-q', 'origin', '+r4:r4', ok=False), 'refs/heads/r4', before, words)
        # a local replace ref or graft that adopts the remote tip as a parent must not hide the rewrite
        mine = git(a, 'rev-parse', 'r4').stdout.strip()
        git(a, 'replace', '--graft', mine, 'r4~1', before)
        case('a forced push behind `git replace --graft <new> <parent> <remote tip>` is refused',
             git(a, 'push', '-q', '--force', 'origin', 'r4', ok=False), 'refs/heads/r4', before, words[:1])
        git(a, 'replace', '-d', mine)
        grafts = a / '.git' / 'info' / 'grafts'
        grafts.parent.mkdir(exist_ok=True)
        grafts.write_text('%s %s %s\n' % (git(a, 'rev-parse', 'r4').stdout.strip(),
                                          git(a, 'rev-parse', 'r4~1').stdout.strip(), before))
        case('a forced push behind a graft that adopts the remote tip is refused',
             git(a, 'push', '-q', '--force', 'origin', 'r4', ok=False), 'refs/heads/r4', before, words[:1])
        grafts.unlink()
        git(a, 'tag', 't1', 'r4')
        git(a, 'push', '-q', 'origin', 't1')
        git(a, 'tag', '-f', 't1', 'r4~1')
        before = tip('refs/tags/t1')
        case('a tag moved back by a forced push is refused', git(a, 'push', '-q', '--force', 'origin', 't1', ok=False),
             'refs/tags/t1', before, ('it rewrites ref refs/tags/t1 on origin',))

        git(a, 'switch', '-q', '-c', 'u5', 'main')
        git(a, 'push', '-q', 'origin', 'u5')
        git(b, 'fetch', '-q', 'origin')
        git(b, 'switch', '-q', '-c', 'u5', 'origin/u5')
        commit(b, 'b2')
        git(b, 'push', '-q', 'origin', 'u5')
        commit(a, 'a2')
        before = tip('refs/heads/u5')
        words = ('branch u5 on origin has commits this copy does not have (the last one is %s)' % before[:7],
                 'git fetch origin, then git merge origin/<branch>')
        case('a plain push when the remote has unfetched commits is refused with a hint to fetch first',
             git(a, 'push', '-q', 'origin', 'u5', ok=False), 'refs/heads/u5', before, words)
        case('a forced push over an unknown remote sha is refused',
             git(a, 'push', '-q', '--force', 'origin', 'u5', ok=False), 'refs/heads/u5', before, words)

        before = tip('refs/heads/feature')
        case('deleting a branch whose commits live nowhere else is refused',
             git(a, 'push', '-q', 'origin', '--delete', 'feature', ok=False), 'refs/heads/feature', before,
             ('it deletes branch feature on origin - commits that vanish: 1',))
        git(a, 'push', '-q', 'origin', 'main~1:refs/heads/done')
        case('deleting a branch merged into main passes', git(a, 'push', '-q', 'origin', '--delete', 'done', ok=False),
             'refs/heads/done', '')
        git(a, 'switch', '-q', '-c', 'g8', 'main')
        commit(a, 'g')
        git(a, 'push', '-q', 'origin', 'g8')
        case('renaming a branch in one push (new name and delete the old) passes',
             git(a, 'push', '-q', 'origin', 'g8:refs/heads/g8b', ':g8', ok=False), 'refs/heads/g8b',
             git(a, 'rev-parse', 'g8').stdout.strip())
        before = tip('refs/heads/main')
        case('deleting main is refused', git(a, 'push', '-q', 'origin', '--delete', 'main', ok=False),
             'refs/heads/main', before, ('it deletes branch main on origin, and that branch is never deleted.',))
    return results


def selftest():
    example = config.REPO / 'studio.example.json'
    data = config.load(example)
    personal = data['git']['email']
    prefix = data['github']['push_prefixes'][0]
    assert email_of('studio <studio@example.com> 1727000000 +0300') == 'studio@example.com', 'email_of must read <...>'
    assert push_ok(prefix + 'repo.git', prefix), 'the studio GitHub must pass'
    assert push_ok(prefix.upper() + 'repo.git', prefix), 'GitHub owner names are case-insensitive'
    for url in ('https://github.com/someone-else/x.git', prefix + '../someone-else/x.git',
                prefix + '%2e%2e/someone-else/x.git', 'git@github.com:example-studio/x.git',
                'ssh://git@github.com/example-studio/x.git', 'https://x@github.com/example-studio/x.git'):
        assert not push_ok(url, prefix), 'must refuse ' + url
    for url in ('/tmp/bare.git', 'file:///tmp/bare.git', '../bare', 'bare.git'):
        assert push_ok(url, prefix), 'a local folder is not a publication: ' + url
    assert email_problem({'author': personal, 'committer': personal.upper()}, personal) is None, 'studio email passes'
    assert email_problem({'author': 'w@x', 'committer': personal}, personal) == {'who': 'author', 'email': 'w@x'}, \
        'only the bad role is named'
    assert email_problem({'author': '', 'committer': ''}, personal)['email'] == 'not set', 'a missing email is refused'
    moved = {'git': {'email': 'new@x', 'previous_emails': ['old@x']},
             'github': {'push_prefixes': ['https://github.com/new/'], 'previous_prefixes': ['https://github.com/old/']}}
    emails, prefixes = config.accepted(moved)
    assert emails == ['new@x', 'old@x'] and prefixes == ['https://github.com/new/', 'https://github.com/old/'], \
        'accepted: the current account first, then the previous one'
    assert config.accepted({'git': {'email': 'a@x'}, 'github': {'push_prefixes': ['p']}}) == (['a@x'], ['p']), \
        'previous is optional'
    assert push_ok('https://github.com/old/x.git', prefixes) and push_ok('https://github.com/NEW/x.git', prefixes), \
        'every accepted owner passes'
    values = facts(data, who='author', email='w@x', repo='/r', url='u', after='repeat', commits='x',
                   remote='origin', items='it rewrites branch main on origin')
    for rule in RULES.values():
        text = render(rule, **values)
        assert all('\n' + label in text for _, label in PARTS[1:]), 'every refusal has five parts'
    https_only = ['https://github.com/example-studio/']
    assert not push_ok('git@github.com:example-studio/x.git', https_only), 'the ssh form passes only when it is listed'
    assert push_ok('git@github.com:example-studio/x.git', https_only + ['git@github.com:example-studio/']), \
        'a listed ssh prefix passes'
    assert not push_ok('git@github.com:example-studio/../other/x.git', ['git@github.com:example-studio/']), \
        'a .. in the path does not climb out of the prefix'
    assert named('refs/heads/main') == 'branch main', 'a branch is named by its short name'
    assert named('refs/tags/v1') == 'ref refs/tags/v1', 'another ref is named in full'
    assert rewrites(['refs/heads/x %s refs/heads/x %s' % ('1' * 40, '0' * 40)], 'origin') == [], 'a new branch drops nothing'
    print('ok  unit checks: email, URL and refusal-format rules')
    with tempfile.TemporaryDirectory(prefix='studio-cfg-') as tmp:
        cfg = Path(tmp) / 'studio.json'
        moved_cfg = json.loads(example.read_text())
        moved_cfg['git']['previous_emails'] = ['old-studio@example.com']
        cfg.write_text(json.dumps(moved_cfg))
        run_hooks_check(cfg, personal, prefix)
        print('ok  git hooks in the real git: email, foreign URL, merge, cherry-pick, previous email')
        for name, good, detail in run_rewrite_check(cfg, personal):
            assert good, 'pre-push: %s - %s' % (name, detail)
            print('ok  pre-push: ' + name)
    print('selftest: ok')
    return True


if __name__ == '__main__':
    command = sys.argv[1:2]
    if command == ['--selftest']:
        sys.exit(0 if selftest() else 1)
    if command == ['pre-commit']:
        sys.exit(pre_commit())
    if command == ['pre-merge-commit']:
        sys.exit(pre_commit('finish the merge: git merge --continue (cancel: git merge --abort)'))
    if command == ['pre-push']:
        sys.exit(pre_push(sys.argv[2:]))
    print('usage: git_rules.py --selftest | pre-commit | pre-merge-commit | pre-push <remote> <url>', file=sys.stderr)
    sys.exit(2)
