# meora-agent-studio

Dependency-free Python tools for several coding agents in one git repository: resource leases, git hooks, a Claude Code hook against destructive git commands, a session hand-off guard, and Grok as a working participant and the read-only critic.

Grok Build reads this file when it is started in this repository. The launcher is `studio/grok_launch.py`. The headless critic is `studio/council.py grok`.

## Check

```bash
python3 selftest.py
```

Python 3.8+ and git. No network and no packages. Exit 0 only when every module passes.

## Git

Author and committer email come from `studio.json` (`git.email`). The hooks in `hooks/` refuse the wrong email, a push to a foreign GitHub account, and a push that drops commits on the remote. `studio/guard_git.py` is a seatbelt for cooperative agents: it does not expand shell variables, and a git command it cannot parse is refused.

Do not commit secrets, personal home-directory paths, or private records. `studio.json` is gitignored; copy `studio.example.json`.
