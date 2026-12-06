#!/usr/bin/env python3
"""A Claude Code PreToolUse hook (matcher: Bash) that stops git commands which destroy other sessions' work.

When several agents share one working copy, "tidy" git commands are weapons: `git stash` hides a neighbour's
edits, `git clean` deletes files that are not in git yet, `git reset --hard` and `git checkout -- .` overwrite
them, `git add -A` and a bare `git commit` sweep the neighbour's files into your commit, a forced push rewrites
the remote. This hook reads the command before it runs and answers with a refusal in five parts (what / why /
how to fix / instead / already ruled out), so the agent gets the next step, not just a no.

Wire it in .claude/settings.json:
  {"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [
      {"type": "command", "command": "python3 \\"$CLAUDE_PROJECT_DIR/studio/guard_git.py\\""}]}]}}

  python3 studio/guard_git.py --selftest
  echo '{"tool_name":"Bash","tool_input":{"command":"git stash"}}' | python3 studio/guard_git.py

What it understands: `;` `&&` `||` `|` chains, `( … )`, `bash -c '…'` / `sh -c`, leading `VAR=value`,
`env` (also `-S`), `command`, `nohup`, `time`, `sudo`, `exec`, `timeout`, `nice` and a few more wrappers with their
options, the git options that sit before the subcommand (`-C dir`, `-c key=value`, `--git-dir`, …), git aliases
(`-c alias.x=…` and the ones saved in the git config, `!shell` aliases included), and paths that name everything
(`.`, `:/`, `*`, `:(top)`, an exclude like `:!x`), which count as no paths. It is a seatbelt for cooperative agents, not a sandbox: it does not
expand variables or `$(…)` and does not look inside `xargs` or `find -exec`. A command it cannot parse is
refused (a broken guard must not silently turn into no guard). Settings live in the "guard" section of
studio.json: {"require_commit_paths": true, "block_add_all": true, "block_gh_account_switch": true}.
The git hooks in hooks/ (git_rules.py) hold the email and remote rules for every process; this hook holds the
rules that only an agent's own shell can break.
"""
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import config  # noqa: E402
import git_rules  # noqa: E402

RULES = {
    'reset': (
        '{cmd} stopped: of git reset only unstaging your own files is allowed - git reset -q -- <paths>.',
        'files, index and branch of a working copy are shared by several sessions. --hard, --keep and --merge erase '
        'uncommitted edits; --soft, --mixed and a reset to a commit rewrite the branch everybody commits to; reset '
        'without paths, or with a path that names everything (., :/, *), unstages the neighbours\' work too.',
        'git reset -q -- <your paths> unstages your files (the files on disk do not change). Undo your own edit by '
        'editing the file; look at it with git diff -- <path>.',
        'need a clean slate - make your own working copy: git worktree add .worktrees/<name> -b <branch>; fix a '
        'mistake in a commit with the next commit.',
        'git stash (shared by all copies); git checkout -- . and git restore . (erase the neighbours\' edits); '
        'git reset --soft HEAD~1 and a new commit (rewrites history, and the last commit may be somebody else\'s).'),
    'stash': (
        '{cmd} stopped: there is one stash for all working copies of a repository.',
        'the stash lives in the shared .git: a session hides the neighbours\' edits together with its own, and '
        'another session\'s pop or apply takes changes that are not its own. Work vanishes from the folder where it '
        'is expected.',
        'park your work in a commit of your own paths: git commit -m "WIP: ..." -- <your paths>.',
        'a parallel task wants its own working copy: git worktree add .worktrees/<name> -b <branch>.',
        'git stash push -m <label> (a label does not stop somebody else\'s pop); git stash list "just to look" (the '
        'rule is one for the whole stash: a list leads to applying somebody else\'s entry).'),
    'clean': (
        '{cmd} stopped: it deletes untracked files.',
        'new files of other sessions are not in git yet, and for clean they are garbage: it deletes them for good.',
        'delete your own file by its exact path: rm <path>.',
        'see what is extra: git status --short.',
        'git clean -n and then -f (between the two another session creates files); rm -r on a folder (erases the '
        'neighbours\' files too).'),
    'discard': (
        '{cmd} stopped: it overwrites files of the working copy with the version from git.',
        'several sessions edit one working copy at the same time. An uncommitted edit exists only in the file; the '
        'overwrite erases it for good, and git cannot tell your edits from the neighbours\'.',
        'undo your own edit by editing the file (look at it with git diff -- <path>); unstage your own file with '
        'git reset -q -- <path>.',
        'a file deleted by mistake comes back with: git show HEAD:<path> > <path>.',
        'git stash (shared by all copies); git reset --hard (erases everything at once).'),
    'amend': (
        '{cmd} stopped: it rewrites the last commit.',
        'sessions commit to one branch, so the last commit may be somebody else\'s. --amend changes its content and '
        'hash, and a commit that was already pushed diverges from the remote.',
        'a new commit on top: git commit -m "..." -- <paths>.',
        'explain a mistake in a message with the next commit.',
        'git commit --amend --no-edit "just to add a file" (the same new hash for a commit that may be foreign).'),
    'add_all': (
        '{cmd} stopped: it stages every change in the folder, the neighbours\' included.',
        'the index of a working copy is one for all sessions: what lands in it is taken by the next commit of any of '
        'them.',
        'git add <your paths> - or at once git commit -m "..." -- <your paths>.',
        'the list of your changes: git status --short.',
        'git add . in your own subfolder (others edit it too); git add -u (the same sweep).'),
    'no_paths': (
        '{cmd} stopped: such a commit takes everything that is in the index.',
        'the index is shared by the sessions of a working copy and may hold files of another session. A commit '
        'without paths, with -a or with -i takes it whole; with paths only, git commits just those paths.',
        'git commit -m "..." -- <path> [<path> ...].',
        'many files in your task folder - name the folder: git commit -m "..." -- <task folder>.',
        'git add your files, then git commit without paths (between the two commands another session adds its own); '
        'git commit -a (takes all modified files); git commit -i -- <paths> (adds the whole index to the paths); '
        'a path that names everything (-- ., -- :/, -- *, an exclude like -- \':!x\').'),
    'push_force': (
        '{cmd} stopped: a forced push rewrites or deletes branches on the remote.',
        'a plain push passes only if your history continues the remote branch. --force, --force-with-lease, '
        '--force-if-includes and +<branch> put yours in its place: commits you do not have vanish, and other copies '
        'diverge. --mirror and --prune also delete remote branches you lack.',
        'git fetch origin, then git merge origin/<branch> and a plain git push origin <branch>.',
        'the history cannot be continued - push it under a new name: git push origin HEAD:<new branch> and ask the '
        'owner.',
        '--force-with-lease as the "safe" one (it compares with your last fetch only: fetched but unmerged commits '
        'vanish the same way); deleting the remote branch and pushing again (the same rewrite in two steps).'),
    'branch_delete': (
        '{cmd} stopped: it deletes a branch without checking that its commits are merged.',
        'a session branch may hold work that exists nowhere else: commits not merged into main and not pushed. '
        'git branch -d deletes only a merged branch; -D, --delete --force and update-ref -d delete any, and the '
        'commits stay only in the reflog of this machine until git cleans it.',
        'git branch -d <branch> - git deletes it only if the commits are merged, otherwise refuses and names it.',
        'git branch -d refused - see what is not merged: git log --oneline main..<branch>; merge what is needed, '
        'leave the rest: a branch costs nothing. Deleting an unmerged branch is the owner\'s call.',
        'git branch -D "everything is in the reflog anyway" (the reflog is local and cleans itself); deleting and '
        're-creating the branch under the same name (its commits drop out the same way).'),
    'overwrite': (
        '{cmd} stopped: it moves an existing branch, and commits that are not at the new point would drop out of it.',
        'sessions commit to the branch and not all of its commits are pushed. Moving it back or sideways (branch -f, '
        'checkout -B, switch -C, update-ref) drops commits that the new point lacks; they stay only in the local '
        'reflog and nobody learns that work vanished.',
        'a new branch under a new name: git switch -c <new branch> <from>; to catch your branch up: git merge <from>.',
        'see what would drop: git log --oneline <from>..<branch>.',
        'git reset --hard <from> and git update-ref (the same loss); deleting and re-creating the branch.'),
    'rm_all': (
        '{cmd} stopped: it removes the whole tree of the folder - other sessions\' files too.',
        'git rm on ., :/ or * takes every tracked file; several sessions edit them at the same time. The files '
        'vanish from disk (with -f, with their uncommitted edits) and the shared index marks the whole tree deleted.',
        'git rm <your paths>; to stop tracking your own file without deleting it: git rm --cached <path> by exact path.',
        'many files in your task folder - name the folder: git rm -r <task folder>.',
        'git rm -r --cached . and then git add . (the "fix" for .gitignore that rebuilds everybody\'s index at once); '
        'rm -rf on a folder.'),
    'worktree_force': (
        '{cmd} stopped: git removes the working copy together with uncommitted edits and new files.',
        'a session\'s working copy holds its work that is not in git yet. Without --force git removes only a clean '
        'copy; with it, any copy, and what is erased does not come back.',
        'git worktree remove <folder> without --force; if git refuses, look at what is left: git -C <folder> '
        'status --short, and give it to the owner of the copy.',
        'a throw-away copy belongs in a temporary folder: there --force is not needed.',
        'rm -rf <folder> and then git worktree prune (the same removal around git\'s check).'),
    'rm_tree': (
        '{cmd} stopped: it deletes {path} - a git repository, a working copy, or a folder that contains them.',
        'a working copy holds uncommitted edits and new files that are not in git yet, and .git holds the whole '
        'history, including branches that were never pushed. rm erases them for good and does not ask whose they are.',
        'remove a working copy with git worktree remove <folder> without --force: git refuses if something '
        'uncommitted is left; your own file or folder inside a copy - rm by its exact path.',
        'keep throw-away repositories in a temporary folder: there rm -r passes.',
        'rm -rf <working copy> and then git worktree prune; git worktree remove --force.'),
    'rewrite_all': (
        '{cmd} stopped: it rewrites history - every commit gets a new hash.',
        'after filter-branch or filter-repo the branches of other sessions and other machines diverge from main, '
        'and pushed history from the remote; only a forced push can join them again.',
        'remove an extra file from the next commits: a line in .gitignore, then git rm --cached -- <path>.',
        'a secret or a foreign file got into history - stop and tell the owner: whether to rewrite history is their call.',
        'git rebase over all of history plus push --force (the same rewrite); BFG (the same result by another tool).'),
    'prune': (
        '{cmd} stopped: it erases git\'s safety net - reflog entries or unreachable objects.',
        'a deleted branch or a dropped commit can still be recovered from the reflog until git cleans it by itself. '
        'reflog expire/delete erase those entries; git prune and gc --prune=<age> delete the objects - including the '
        'ones a neighbouring session is writing right now for its commit, which comes out corrupt.',
        'nothing to clean: git runs git gc --auto itself with safe ages.',
        'disk space: git count-objects -vH; git gc without --prune=<age> is safe.',
        'git gc --prune=now "only in my copy" (objects are shared by all copies of the repository).'),
    'global_identity': (
        '{cmd} stopped: it changes the git identity of the whole machine, not of this repository.',
        'the global email is used by every project on this machine, work ones included: a studio email would '
        'leak into their history for good.',
        'git -C <repository> config --local user.email <studio email>.',
        'check the repository setting: git config --local user.email.',
        'a global email "for a while" (commits made in that time keep the wrong address forever); GIT_AUTHOR_EMAIL in '
        'the shell profile (the same reach).'),
    'identity': (
        '{cmd} stopped: it overrides the author or committer email for this command.',
        'the hooks check the email anyway, but an override in the command line is the first step of getting a '
        'foreign email into history; the studio email comes from the repository setting.',
        'drop the override: git config --local user.email <studio email>, then the plain command.',
        'check the setting: git var GIT_AUTHOR_IDENT.',
        '--author and -c user.email "just once" (the address stays in history for good).'),
    'bypass': (
        'The command was stopped: {cmd} switches off the git hooks.',
        'the hooks in hooks/ check the email and the push address for any process - an agent, SSH, a background '
        'job. Without them a commit under a wrong email or a push to the wrong remote passes silently.',
        'the same command without the bypass; if a hook refused, fix what it named.',
        'reconnect the hooks: git config core.hooksPath <repo>/hooks.',
        'a bypass "just once" (the email and the address stay in history for good).'),
    'gh_account': (
        '{cmd} stopped: it changes the login or the active account of GitHub CLI for the whole machine.',
        'the login and the active account of gh are shared by everybody on the machine: other sessions and '
        'background jobs work from them. switch and login move them to another account, logout removes the login '
        'they work from.',
        'nothing needs switching: give the command its own token for one call (GH_TOKEN=<token fetched by name> gh ...).',
        'check the active account: gh api user --jq .login.',
        'a separate GH_CONFIG_DIR (the active-account key in the system credential store is shared); switch there and back from a '
        'session (while it is switched, others work as the wrong account).'),
    'broken': (
        'The git check did not run: {cmd}.',
        'the hook parses every git command before it runs; while parsing fails, nobody knows whether the command is safe.',
        'split the command into simple steps without nested quotes and substitutions.',
        'if a simple command fails too - repair the hook: python3 studio/guard_git.py --selftest shows what is broken.',
        'letting a command through when the hook errors (then any breakage silently turns the protection off).'),
}
PARTS = git_rules.PARTS
SEPARATORS = set(';&|()<>')
SHELLS = {'bash', 'sh', 'zsh', 'dash', 'ksh'}
# wrapper -> (its options that take a value, positional words before the command)
WRAPPERS = {'command': ((), 0), 'builtin': ((), 0), 'exec': (('-a',), 0), 'nohup': ((), 0), 'time': (('-o', '-f'), 0),
            'sudo': (('-u', '-g', '-h', '-p', '-C', '-D', '-R', '-T', '-U', '--user', '--group'), 0),
            'env': (('-u', '-C', '-P', '--unset', '--chdir'), 0), 'nice': (('-n', '--adjustment'), 0),
            'timeout': (('-s', '-k', '--signal', '--kill-after'), 1), 'stdbuf': (('-i', '-o', '-e'), 0),
            'caffeinate': (('-t', '-w'), 0), 'chronic': ((), 0), 'ionice': (('-c', '-n', '-p'), 0)}
# git commands that git never lets an alias override; any other subcommand may be an alias and is looked up
BUILTIN = set('''add am annotate apply archive bisect blame branch bundle cat-file check-ignore checkout cherry
cherry-pick clean clone commit commit-graph config count-objects describe diff diff-files diff-index diff-tree
difftool fetch for-each-ref format-patch fsck gc grep hash-object help init log ls-files ls-remote ls-tree
maintenance merge merge-base mergetool mv notes prune pull push range-diff read-tree rebase reflog remote repack
replace reset restore rev-list rev-parse revert rm shortlog show show-ref sparse-checkout stash status submodule
switch symbolic-ref tag update-index update-ref var verify-commit version whatchanged worktree write-tree'''.split())
GIT_VALUE = {'-C', '-c', '--git-dir', '--work-tree', '--namespace', '--exec-path', '--config-env'}
ASSIGN = re.compile(r'^[A-Za-z_][A-Za-z0-9_]*=')
DEFAULTS = {'require_commit_paths': True, 'block_add_all': True, 'block_gh_account_switch': True}
TEMP = tuple(sorted({os.path.realpath(p) for p in (os.environ.get('TMPDIR') or '/tmp', '/tmp', '/var/folders')}))


def render(rule, **values):
    return '\n'.join(label + text.format(**values) for (_, label), text in zip(PARTS, RULES[rule]))


def split(text):
    """Tokens of a shell command line, cut into simple commands at ; & | ( ) and redirects."""
    lex = shlex.shlex(text.replace('\n', ' ; '), posix=True, punctuation_chars=True)
    lex.whitespace_split = True
    cmds, cur = [], []
    for tok in lex:
        if tok and set(tok) <= SEPARATORS:
            if cur:
                cmds.append(cur)
            cur = []
        else:
            cur.append(tok)
    if cur:
        cmds.append(cur)
    return cmds


def unwrap(argv):
    """(environment assignments, real argv): drop VAR=value and the wrappers in WRAPPERS with their options."""
    env = {}
    while argv:
        head = os.path.basename(argv[0])
        if ASSIGN.match(argv[0]):
            k, v = argv[0].split('=', 1)
            env[k] = v
            argv = argv[1:]
        elif head in WRAPPERS:
            takes, positional = WRAPPERS[head]
            argv = argv[1:]
            while argv:
                a = argv[0]
                if a == '--':
                    argv = argv[1:]
                    break
                if head in ('env', 'sudo') and ASSIGN.match(a):
                    k, v = a.split('=', 1)
                    env[k] = v
                    argv = argv[1:]
                elif head == 'env' and a.split('=', 1)[0] in ('-S', '--split-string'):
                    text = a.split('=', 1)[1] if '=' in a else (argv[1] if len(argv) > 1 else '')
                    argv = shlex.split(text) + argv[1 if '=' in a else 2:]
                    break
                elif a.startswith('-') and a != '-':
                    argv = argv[2:] if a in takes else argv[1:]
                else:
                    break
            argv = argv[positional:]
        else:
            break
    return env, argv


def whole_tree(path, cwd=''):
    """True for a pathspec that names a whole folder or the whole repository: `.`, `..`, `*`, `src/..`, the absolute
    path of the folder or of one above it, `:/`, `:(top)`, and any exclude (`:!x`, `:^x`, `:(exclude)x`), which
    means everything but x."""
    p, magic = path, set()
    if p.startswith(':('):
        words, _, p = p[2:].partition(')')
        magic = {w.strip().split(':')[0] for w in words.split(',')}
    elif p.startswith(':'):
        i = 1
        while i < len(p) and p[i] in '/!^':
            magic.add(p[i])
            i += 1
        p = p[i + 1:] if p[i:i + 1] == ':' else p[i:]
    if magic & {'!', '^', 'exclude'}:
        return True
    if os.path.isabs(p):
        p = os.path.relpath(os.path.realpath(p), os.path.realpath(cwd or os.getcwd()))
    return set(os.path.normpath(p) if p else '.') <= set('./*')


def alias_value(opts, sub, cwd):
    """The text of alias.<sub> when sub is not a git command: from `-c alias.<sub>=...` or from the git config."""
    if not sub or sub.startswith('-') or sub in BUILTIN:
        return None
    for name, value in reversed(opts):
        if name == '-c' and value and value.split('=', 1)[0].lower() == 'alias.' + sub.lower():
            return value.split('=', 1)[1] if '=' in value else ''
    where = cwd
    for name, value in opts:
        if name == '-C' and value:
            where = os.path.join(where, os.path.expanduser(value))
    try:
        out = subprocess.run(['git', '-C', where, 'config', '--get', 'alias.' + sub], capture_output=True, text=True,
                             timeout=5)
    except (OSError, subprocess.SubprocessError):
        return None
    return out.stdout.strip() if out.returncode == 0 else None


def git_parts(argv):
    """(global options as [(name, value)], subcommand, rest) of a git argv, argv[0] being git."""
    opts, i = [], 1
    while i < len(argv) and argv[i].startswith('-'):
        a = argv[i]
        if a in GIT_VALUE and i + 1 < len(argv):
            opts.append((a, argv[i + 1]))
            i += 2
        else:
            opts.append((a.split('=', 1)[0], a.split('=', 1)[1] if '=' in a else None))
            i += 1
    return opts, (argv[i] if i < len(argv) else ''), argv[i + 1:]


def flags(rest):
    """Option words before a bare `--`, as a set: long names, and every letter of a short cluster."""
    out = set()
    for a in rest:
        if a == '--':
            break
        if a.startswith('--'):
            out.add(a.split('=', 1)[0])
        elif a.startswith('-') and len(a) > 1:
            out.update('-' + c for c in a[1:])
    return out


def before_dd(rest):
    return rest[:rest.index('--')] if '--' in rest else rest


def paths_after_dd(rest):
    return rest[rest.index('--') + 1:] if '--' in rest else []


def under_temp(path):
    real = os.path.realpath(path)
    return any(real == t or real.startswith(t + os.sep) for t in TEMP)


def rm_problem(rest, cwd):
    f = flags(rest)
    if not f & {'-r', '-R', '--recursive'}:
        return None
    for a in rest:
        if a.startswith('-'):
            continue
        p = os.path.realpath(os.path.join(cwd, os.path.expanduser(a)))
        if under_temp(p) or not os.path.isdir(p):
            continue
        if os.path.basename(p) == '.git' or os.path.exists(os.path.join(p, '.git')):
            return p
        top = os.path.realpath(cwd)
        if top == p or top.startswith(p + os.sep):  # an ancestor of where we stand holds the working copy
            if os.path.exists(os.path.join(top, '.git')):
                return p
    return None


def git_problems(argv, env, cwd, guard, depth=0):
    """Rule names (with the command text) that this git command breaks."""
    found = []
    opts, sub, rest = git_parts(argv)
    alias = alias_value(opts, sub, cwd) if depth < 4 else None
    if alias:  # git runs the alias, so check what it expands to
        if alias.startswith('!'):
            return [x for c in split(alias[1:]) for x in command_problems(c, cwd, guard, depth + 1)]
        at = len(argv) - len(rest) - 1
        return git_problems(argv[:at] + shlex.split(alias) + rest, env, cwd, guard, depth + 1)
    cmd = ' '.join(['git', sub] + rest[:2]).strip()
    f, head = flags(rest), before_dd(rest)

    def add(rule, text=None, **more):
        found.append((rule, text or cmd, more))

    for name, value in opts:
        if name == '-c' and value:
            key = value.split('=', 1)[0].lower()
            if key == 'core.hookspath':
                add('bypass')
            if key in ('user.email', 'author.email', 'committer.email'):
                add('identity')
    if any(k.startswith('GIT_') and k.endswith('_EMAIL') for k in env) and sub in ('commit', 'merge', 'am', 'cherry-pick',
                                                                                   'revert', 'rebase', 'pull'):
        add('identity')
    if sub in ('commit', 'merge', 'push', 'am', 'cherry-pick', 'rebase', 'pull') and ('--no-verify' in f or
                                                                                     (sub == 'commit' and '-n' in f)):
        add('bypass', 'git %s --no-verify' % sub)
    if sub == 'commit' and any(a.startswith('--author') for a in rest):
        add('identity')
    if sub == 'config':
        words = [a for a in rest if not a.startswith('-')]
        write = len(words) >= 2 or f & {'--unset', '--unset-all', '--add', '--replace-all'}
        if words and words[0].lower() == 'core.hookspath' and write:
            add('bypass', 'git config core.hooksPath')
        if '--global' in f or '--system' in f:
            if words and words[0].lower() in ('user.email', 'user.name') and write:
                add('global_identity')
    if sub == 'reset':
        safe = '--' in rest and not f & {'--hard', '--soft', '--mixed', '--keep', '--merge'} and \
            all(a in ('-q', '--quiet') for a in head) and bool(paths_after_dd(rest)) and \
            not any(whole_tree(a, cwd) for a in paths_after_dd(rest))
        if not safe:
            add('reset')
    elif sub == 'stash':
        add('stash')
    elif sub == 'clean':
        add('clean')
    elif sub == 'restore' and not (f & {'--staged', '-S'} and not f & {'--worktree', '-W'}):
        add('discard')
    elif sub == 'checkout' and ('--' in rest or '.' in head or f & {'-f', '--force'} or
                                (head and head[-1] == '.' and len(head) >= 1)):
        if '-b' not in f and '-B' not in f:
            add('discard')
    elif sub == 'switch' and f & {'-f', '--force', '--discard-changes'}:
        add('discard')
    if sub in ('checkout', 'switch') and f & {'-B', '-C'} or sub == 'branch' and f & {'-f', '--force', '-M', '-C'} \
            and not f & {'-d', '-D', '--delete'} or sub == 'update-ref' and '-d' not in f:
        add('overwrite', branch=(head[-2] if len(head) >= 2 else '<branch>'))
    if sub == 'branch' and (f & {'-D'} or (f & {'-d', '--delete'} and f & {'-f', '--force'})):
        add('branch_delete')
    if sub == 'update-ref' and '-d' in f:
        add('branch_delete')
    if sub == 'commit':
        if '--amend' in f:
            add('amend')
        given = paths_after_dd(rest)
        if guard['require_commit_paths'] and (not given or any(whole_tree(a, cwd) for a in given)) or \
                f & {'-a', '--all', '-i', '--include', '--pathspec-from-file'}:
            if '--amend' not in f and not f & {'--help'}:
                add('no_paths')
    if sub == 'add' and guard['block_add_all']:
        words = set(head) | set(paths_after_dd(rest))
        if not f & {'-n', '--dry-run', '--help'} and (f & {'-A', '--all', '-u', '--update', '--pathspec-from-file'} or not words or
                                                       any(whole_tree(w, cwd) for w in words if not w.startswith('-'))):
            add('add_all')
    if sub == 'push':
        if f & {'--force', '-f', '--force-with-lease', '--force-if-includes', '--mirror', '--prune'} or \
                any(a.startswith('+') or a.startswith('--force-with-lease=') for a in rest):
            add('push_force')
    if sub == 'rm' and any(whole_tree(a, cwd) for a in [w for w in before_dd(rest) if not w.startswith('-')] +
                           paths_after_dd(rest)):
        add('rm_all')
    if sub == 'worktree' and rest[:1] == ['remove'] and f & {'-f', '--force'} and not any(
            under_temp(os.path.join(cwd, a)) for a in rest[1:] if not a.startswith('-')):
        add('worktree_force', path=next((a for a in rest[1:] if not a.startswith('-')), '<folder>'))
    if sub in ('filter-branch', 'filter-repo'):
        add('rewrite_all')
    if sub == 'reflog' and rest[:1] and rest[0] in ('expire', 'delete') or sub == 'prune' or \
            sub == 'gc' and any(a.startswith('--prune') for a in rest):
        add('prune')
    return found


def command_problems(argv, cwd, guard, depth=0):
    if depth > 3 or not argv:
        return []
    env, argv = unwrap(argv)
    if not argv:
        return []
    head = os.path.basename(argv[0])
    if head in SHELLS and '-c' in argv[1:argv.index('-c') + 2 if '-c' in argv else 1]:
        script = argv[argv.index('-c') + 1] if argv.index('-c') + 1 < len(argv) else ''
        return [x for c in split(script) for x in command_problems(c, cwd, guard, depth + 1)]
    if head == 'git':
        return git_problems(argv, env, cwd, guard, depth)
    if head == 'gh' and guard['block_gh_account_switch']:
        words = [a for a in argv[1:] if not a.startswith('-')]
        if words[:1] == ['auth'] and words[1:2] and words[1] in ('switch', 'login', 'logout'):
            return [('gh_account', 'gh auth ' + words[1], {})]
    if head == 'rm':
        p = rm_problem(argv[1:], cwd)
        if p:
            return [('rm_tree', 'rm ' + ' '.join(argv[1:3]), {'path': p})]
    return []


def problems(command, cwd=None, guard=None):
    guard = dict(DEFAULTS, **(guard or {}))
    cwd = cwd or os.getcwd()
    out = []
    for argv in split(command):
        out += command_problems(argv, cwd, guard)
    return out


def refusal(found):
    seen, texts = set(), []
    for rule, cmd, more in found:
        if rule in seen:
            continue
        seen.add(rule)
        texts.append(render(rule, cmd=cmd, **{'path': '', 'branch': '', **more}))
    return '\n\n'.join(texts)


def guard_settings():
    path = config.find()
    if path and path.is_file():
        return json.loads(path.read_text(encoding='utf-8')).get('guard') or {}
    return {}


def verdict(event):
    if event.get('tool_name', 'Bash') != 'Bash':
        return None
    command = (event.get('tool_input') or {}).get('command') or ''
    try:
        found = problems(command, event.get('cwd') or os.getcwd(), guard_settings())
        reason = refusal(found) if found else None
    except Exception as error:
        if not re.search(r'\b(git|gh)\b', command):
            return None
        reason = render('broken', cmd='%s: %s' % (type(error).__name__, error))
    if not reason:
        return None
    return {'hookSpecificOutput': {'hookEventName': 'PreToolUse', 'permissionDecision': 'deny',
                                   'permissionDecisionReason': reason}}


def selftest():
    global TEMP
    with tempfile.TemporaryDirectory() as tmp:
        tmp = os.path.realpath(tmp)
        TEMP = ()  # the sandbox below sits in a temp folder, which is exempt from the rm and worktree rules
        repo = os.path.join(tmp, 'repo')
        os.makedirs(os.path.join(repo, '.git'))
        cases = [
            # (command, expected rule or None)
            ('git status', None), ('git log --oneline -5', None), ('git diff -- a.py', None),
            ('git add a.py b.py', None), ('git add -- src/', None),
            ('git commit -m "x" -- a.py', None), ('git commit -m "x" -- src/ docs/', None),
            ('git reset -q -- a.py', None), ('git push origin main', None), ('git push -u origin feature', None),
            ('git branch -d merged', None), ('git switch -c new', None), ('git checkout -b new', None),
            ('git restore --staged a.py', None), ('git worktree add .worktrees/x -b x', None),
            ('git -C /tmp/x status', None), ('git config --local user.email studio@example.com', None),
            ('git status && git log', None), ('echo "git stash" | cat', None), ('ls; git diff', None),
            ('gh pr list', None), ('rm a.txt', None), ('rm -rf build', None),
            ('git commit -m "x"', 'no_paths'), ('git commit -am "x"', 'no_paths'), ('git commit -a -m x', 'no_paths'),
            ('git commit -m x -i -- a.py', 'no_paths'), ('git commit --amend -m x -- a.py', 'amend'),
            ('git add -A', 'add_all'), ('git add .', 'add_all'), ('git add --all', 'add_all'), ('git add -u', 'add_all'),
            ('git add', 'add_all'),
            ('git stash', 'stash'), ('git stash pop', 'stash'), ('git clean -fd', 'clean'),
            ('git reset --hard', 'reset'), ('git reset', 'reset'), ('git reset --soft HEAD~1', 'reset'),
            ('git checkout -- .', 'discard'), ('git checkout .', 'discard'), ('git restore .', 'discard'),
            ('git checkout -f main', 'discard'), ('git switch --discard-changes main', 'discard'),
            ('git push --force', 'push_force'), ('git push -f origin main', 'push_force'),
            ('git push --force-with-lease origin main', 'push_force'), ('git push origin +main', 'push_force'),
            ('git push --mirror', 'push_force'),
            ('git branch -D old', 'branch_delete'), ('git branch -d -f old', 'branch_delete'),
            ('git update-ref -d refs/heads/x', 'branch_delete'),
            ('git branch -f main HEAD~3', 'overwrite'), ('git checkout -B main origin/main', 'overwrite'),
            ('git switch -C main', 'overwrite'),
            ('git rm -r .', 'rm_all'), ('git rm -rf -- :/', 'rm_all'),
            ('git filter-branch --all', 'rewrite_all'), ('git filter-repo --path x', 'rewrite_all'),
            ('git reflog expire --expire=now --all', 'prune'), ('git gc --prune=now', 'prune'), ('git prune', 'prune'),
            ('git config --global user.email me@example.com', 'global_identity'),
            ('git -c user.email=x@example.com commit -m x -- a.py', 'identity'),
            ('git commit --author="X <x@example.com>" -m x -- a.py', 'identity'),
            ('GIT_AUTHOR_EMAIL=x@example.com git commit -m x -- a.py', 'identity'),
            ('git commit --no-verify -m x -- a.py', 'bypass'), ('git push --no-verify', 'bypass'),
            ('git -c core.hooksPath=/dev/null commit -m x -- a.py', 'bypass'), ('git config core.hooksPath /dev/null', 'bypass'),
            ('gh auth switch', 'gh_account'), ('gh auth login', 'gh_account'), ('gh auth logout', 'gh_account'),
            ('git status && git stash', 'stash'), ('cd /x; git clean -fdx', 'clean'),
            ('bash -c "git stash"', 'stash'), ("sh -c 'git push --force origin main'", 'push_force'),
            ('FOO=1 git stash', 'stash'), ('env GIT_PAGER=cat git stash', 'stash'), ('command git clean -f', 'clean'),
            ('nohup git push -f &', 'push_force'), ('sudo git clean -f', 'clean'),
            ('(git stash)', 'stash'), ('git -C /repo -c x.y=z stash', 'stash'),
            # paths that name everything are no paths at all
            ('git commit -m x -- src/a.py', None), ('git reset -q -- src/', None), ('git add -- ../lib/a.py', None),
            ('git commit -m x -- .', 'no_paths'), ('git commit -m x -- :/', 'no_paths'),
            ("git commit -m x -- '*'", 'no_paths'), ("git commit -m x -- ':!a.py'", 'no_paths'),
            ('git reset -q -- .', 'reset'), ('git reset -q -- :/', 'reset'), ("git reset -q -- ':(top)'", 'reset'),
            ('git add :/', 'add_all'), ("git add -- ':(exclude)a.py'", 'add_all'), ('git rm -r --cached ..', 'rm_all'),
            ('git commit -m x -- src/..', 'no_paths'), ('git commit -m x -- ./src/../', 'no_paths'),
            ("git commit -m x -- ':(top)src/..'", 'no_paths'), ('git commit -m x -- ' + repo, 'no_paths'),
            ('git commit -m x -- ' + repo + '/', 'no_paths'), ('git add src/..', 'add_all'),
            ('git reset -q -- src/../', 'reset'), ('git add --pathspec-from-file=list.txt', 'add_all'),
            ('git commit -m x --pathspec-from-file=list.txt -- a.py', 'no_paths'),
            ('git commit -m x -- ' + os.path.join(repo, 'src', 'a.py'), None), ('git add -- ../other/a.py', None),
            ('git commit -m x -- src/../docs/a.md', None),
            # a one-off alias runs what it expands to; git never lets an alias replace a git command
            ('git -c alias.s=stash s', 'stash'), ("git -c alias.s='reset --hard' s", 'reset'),
            ("git -c alias.s='!git clean -fd' s", 'clean'), ('git -c alias.status=stash status', None),
            # wrappers with their own options
            ('command -p git stash', 'stash'), ('timeout 5 git reset --hard', 'reset'),
            ('timeout -s KILL 5 git stash', 'stash'), ('nice -n 5 git clean -f', 'clean'),
            ('sudo -u root git stash', 'stash'), ("env -S 'git stash'", 'stash'), ('timeout 60 git push origin main', None),
            ('git worktree remove --force ' + os.path.join(repo, 'wt'), 'worktree_force'),
            ('rm -rf ' + repo, 'rm_tree'), ('rm -rf ' + os.path.join(repo, '.git'), 'rm_tree'),
            ('git commit -m "unbalanced', 'broken'),
        ]
        bad = 0
        for command, expect in cases:
            try:
                found = problems(command, cwd=repo)
                got = found[0][0] if found else None
            except ValueError:
                got = 'broken'
            ok = got == expect
            bad += not ok
            print(('ok   ' if ok else 'FAIL ') + f'{command!r} -> {got}' + ('' if ok else f' (expected {expect})'))
        # an alias saved in the repository's config is looked up too
        real = os.path.join(tmp, 'real')
        os.makedirs(real)
        quiet = {'capture_output': True, 'text': True}
        subprocess.run(['git', 'init', '-q', real], **quiet)
        subprocess.run(['git', '-C', real, 'config', 'alias.wipe', 'reset --hard'], **quiet)
        subprocess.run(['git', '-C', real, 'config', 'alias.tidy', '!git stash && git clean -fd'], **quiet)
        for command, expect in (('git wipe', 'reset'), ('git tidy', 'stash'), ('git -C real wipe', 'reset')):
            found = problems(command, cwd=real if 'real' not in command else tmp)
            got = found[0][0] if found else None
            ok = got == expect
            bad += not ok
            print(('ok   ' if ok else 'FAIL ') + f'{command!r} (alias in the repository config) -> {got}' +
                  ('' if ok else f' (expected {expect})'))
        # the hook entry: a deny verdict carries all five parts; an allowed command gives no verdict
        v = verdict({'tool_name': 'Bash', 'tool_input': {'command': 'git stash'}, 'cwd': repo})
        reason = v['hookSpecificOutput']['permissionDecisionReason'] if v else ''
        ok = bool(v) and v['hookSpecificOutput']['permissionDecision'] == 'deny' and \
            all(w in reason for w in ('\nWhy: ', '\nHow to fix: ', '\nInstead: ', '\nAlready ruled out: '))
        print(('ok   ' if ok else 'FAIL ') + 'a refusal is a PreToolUse deny with five parts')
        bad += not ok
        ok = verdict({'tool_name': 'Bash', 'tool_input': {'command': 'git status'}, 'cwd': repo}) is None and \
            verdict({'tool_name': 'Read', 'tool_input': {}}) is None
        print(('ok   ' if ok else 'FAIL ') + 'allowed commands and other tools give no verdict')
        bad += not ok
        for rule in RULES:
            ok = len(RULES[rule]) == 5
            bad += not ok
            if not ok:
                print('FAIL rule has not five parts: ' + rule)
        return bad == 0


def main():
    if sys.argv[1:] == ['--selftest']:
        return 0 if selftest() else 1
    try:
        event = json.load(sys.stdin)
    except ValueError:
        return 0
    result = verdict(event)
    if result:
        print(json.dumps(result))
    return 0


if __name__ == '__main__':
    sys.exit(main())
