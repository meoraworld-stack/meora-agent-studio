# meora-agent-studio

Small, dependency-free tools that let **several AI coding agents work in one repository at the same time without
destroying each other's work**. Extracted from the setup of [MEORA](https://meowgli.app), a one-person indie studio
that ships children's apps ([Meowgli Books on the App Store](https://apps.apple.com/app/id6822866783)) with four
agents running in parallel: Claude, Codex, **Grok** and Gemini.

Grok is a working member of that team, not a guest: it sits in its own terminal tab like the others, and in the
"council" it is the **independent, read-only critic** that reviews plans written by the other agents.

Pure Python 3 standard library plus `git`. No network, no packages. Tested on macOS; Linux should work but is not tested yet.

```
git clone https://github.com/meoraworld-stack/meora-agent-studio.git && cd meora-agent-studio && python3 selftest.py
```

## What is in the box

| Tool | What it does |
|---|---|
| [`studio/leases.py`](studio/leases.py) | **Leases on shared resources.** A device, a port, a signing identity, a GPU can have one user at a time. Claim, release, reclaim after a crash, or `hold` a resource while a command runs. Atomic under `flock`, token-protected, refuses with a next step. |
| [`studio/git_rules.py`](studio/git_rules.py) + [`hooks/`](hooks) | **Git guard for every process** (agents, SSH, cron): author and committer email, push only to the studio's own GitHub, and no push that drops commits on the remote (rewrite, unfetched remote tip, deleting `main`, deleting a branch whose commits live nowhere else), with local `git replace` and grafts ignored. Catches merges and cherry-picks, which never run `pre-commit`. |
| [`studio/guard_git.py`](studio/guard_git.py) | **Claude Code `PreToolUse` hook** that refuses the git commands that wreck a shared working copy: `stash`, `clean`, `reset --hard`, `checkout -- .`, `add -A`, bare `commit` (or `commit -- .`), `--amend`, force push, `branch -D`, `rm -rf` of a repository, hook bypasses, `gh auth switch`, also when hidden in a git alias or behind `timeout`, `nice`, `sudo`. |
| [`studio/guard_handoff.py`](studio/guard_handoff.py) | **Claude Code session hand-off guard** (`PreToolUse`, `PreCompact`, `UserPromptSubmit`). Blocks spawning new helpers (`Agent`/`Task`, `codex exec`, `grok -p` / `--prompt-file` / `agent`, `grok_launch.py`, `council.py grok`, including via `python -m`, `python -c`, and `xargs`) once a lead session crosses 350k tokens, hits a 2nd compaction (or grows back to 200k after the 1st), or runs active for 6h — while keeping commits, edits, and lease release unblocked so the lead must hand off to a fresh session instead of spiraling through auto-compactions. |
| [`studio/council.py`](studio/council.py) | **Council of models.** Runs Grok headless as a read-only critic (`--permission-mode plan`, no memory, MCP denied, `--output-format json`, `--rules` that forbid creating files). Optional `--json-schema`. Checks that a council folder is complete before a decision is called made. |
| [`studio/grok_launch.py`](studio/grok_launch.py) | **Grok launcher.** Pins the model, switches off Claude-compatibility inheritance (agents, hooks, MCP, rules from `~/.claude`), and `--inspect` verifies against `grok inspect --json` that nothing denied was loaded. Opens Grok in `bypassPermissions` (the studio's agents run unattended behind the git hooks); `--ask` keeps Grok's permission prompts. |

Every refusal in the tools has the same five parts: **what** was stopped, **why**, **how to fix**, **what to do
instead**, and **what is already ruled out**. An agent that gets a bare "no" tries the next workaround; an agent that
gets the ruled-out list does not.

## How it fits together

```mermaid
flowchart LR
    Author([Author]) --> Lead
    subgraph Agents
        Lead[Lead agent<br/>Claude]
        Codex[Codex]
        Grok[Grok]
        Gemini[Gemini]
    end
    Lead -- "task files" --> Codex
    Lead -- "task files" --> Grok
    Lead -- "task files" --> Gemini
    Agents -- "claim / release" --> Leases[(leases.py<br/>state.json + flock)]
    Agents -- "every git command" --> Guard[guard_git.py<br/>PreToolUse hook]
    Guard --> Git[git]
    Git -- "pre-commit<br/>pre-merge-commit<br/>pre-push" --> Rules[git_rules.py]
    Rules --> Remote[(studio GitHub)]
    Lead -- "decision that matters" --> Council
    subgraph Council[Council]
        direction TB
        Q[00_Question.md] --> R1[01_* round 1<br/>Claude, Codex, Grok]
        R1 --> R2[02_Review_*<br/>Codex, Grok]
        R2 --> Plan[Plan.md]
    end
```

### Leases

```mermaid
sequenceDiagram
    participant A as Session A
    participant S as state.json (flock)
    participant B as Session B
    A->>S: claim device:test-phone
    S-->>A: granted, token t1
    B->>S: claim device:test-phone
    S-->>B: refused: held by A since 21:22 (working)
    Note over B: works on something else
    A->>S: release (token t1)
    B->>S: claim device:test-phone
    S-->>B: granted, token t2
    Note over S: if A's process dies without end, B sees "gone"<br/>and may run reclaim
```

### Git protection in two layers

```mermaid
flowchart TB
    Cmd[agent runs a shell command] --> L1{guard_git.py<br/>agent's own shell}
    L1 -- "stash, clean, reset --hard, add -A,<br/>force push, branch -D, --no-verify ..." --> Deny1[deny + five-part reason]
    L1 -- ok --> Git[git]
    Git --> L2{git hooks<br/>any process}
    L2 -- "wrong email, foreign remote,<br/>history-dropping push" --> Deny2[refuse + five-part reason]
    L2 -- ok --> Remote[(remote)]
```

The first layer exists only for the agent that cooperates with it (it can be bypassed by a process that is not
Claude Code). The second layer sits in git itself and holds for every process, so the rules that must never be
broken (a work email in public history, a force push over a neighbour's commits) live there.

### Session hand-off barrier

A written rule ("hand off before compaction") fails at the exact moment it is needed, because an auto-compacted
lead session forgets the rule too. Built after a 17-hour overnight lead session compacted 21 times without handing
off, `guard_handoff.py` enforces the boundary in code:

```mermaid
flowchart TB
    Call[lead spawns a helper<br/>Agent / Task / codex exec / grok_launch / council grok] --> Check{guard_handoff.py<br/>transcript + PreCompact log}
    Check -- "< 300k, 0 compacts" --> Allow[allow]
    Check -- "300k–349k, 1st compact (< 200k),<br/>or >= 4h active" --> Warn[allow + amber warning<br/>finish step, prepare hand-off]
    Check -- ">= 350k, 1st compact + >= 200k,<br/>2nd compact, or >= 6h active" --> Deny[deny with five-part reason<br/>commits, edits & leases end stay open]
```

Subagents (`agent_id` / `agent_type` in the hook event) and idle daytime tabs (`< 150k` tokens, 0 compactions) are
never blocked. `PreCompact` logs to `compacts.jsonl` in `$STUDIO_STATE_DIR` so the guard closes the race window
before Claude Code flushes `compact_boundary` to the transcript. Thresholds and extra dispatcher commands can be
tuned under `"handoff"` in `studio.json`; emergency bypass is `STUDIO_SKIP_HANDOFF_GUARD=1`.

## Quick start (under 60 seconds)

```bash
git clone https://github.com/meoraworld-stack/meora-agent-studio.git && cd meora-agent-studio
python3 selftest.py                         # all self-checks, ~7 s
cp studio.example.json studio.json          # then edit: your email, your GitHub account (https and ssh forms)

# 1. git guard for this repository
git config core.hooksPath "$PWD/hooks"

# 2. Claude Code hooks (git guard + session hand-off guard): merge examples/claude-settings.json into .claude/settings.json

# 3. leases
python3 studio/leases.py start "Night run"
export STUDIO_SESSION="Night run"
python3 studio/leases.py claim device:test-phone
python3 studio/leases.py hold port:8080 --wait 30 -- python3 -c "print('port 8080 is mine')"  # claim, run, release; waits up to 30 min if busy
python3 studio/leases.py status
python3 studio/leases.py end

# 4. council: Grok as the read-only critic, then check the folder
python3 studio/council.py grok examples/council/run/00_Question.md answer.md --print   # show the Grok command first
python3 studio/council.py check examples/council/run
```

A captured review of this repository, with reproduction commands, is [`examples/grok_review.md`](examples/grok_review.md). The files under `examples/council/` are a format example for `check`, not that review. `AGENTS.md` is the note Grok Build reads in this tree.

Configuration is one JSON file, `studio.json` (see [`studio.example.json`](studio.example.json)); point
`STUDIO_CONFIG` at another path if you prefer. Leases keep their state in `$STUDIO_STATE_DIR`
(default `~/.local/state/agent-studio`).

## From the production studio

Figures from MEORA's own records. The main repository starts on 2026-09-27. Sessions and decisions below were counted on 2026-12-05 and were not re-counted for this revision. Commits were counted on 2026-12-07 with `git rev-list --count HEAD`.

| Figure | Value |
|---|---|
| Parallel sessions finished through the lease registry | 173 (plus 2 running, 1 that died without `end`), as of 2026-12-05 |
| Decisions of the author recorded in the studio's decision register | 160, as of 2026-12-05 |
| Commits in the studio's main repository | 9,662, as of 2026-12-07 |
| Agents working side by side | 4 (Claude, Codex, Grok, Gemini) |

This repository is the generic core. The internal system around it (session registry with leadership hand-over,
task hand-off files with acceptance checks, device and signing management, the content factory, the games and
books themselves) is tied to MEORA's private facts and is **deliberately not included**.

## Language

The production system talks to its agents in Russian. In this repository all messages, docs and self-checks are in
English; the logic is the same.

## Development

```bash
python3 selftest.py            # everything
python3 studio/leases.py --selftest
python3 studio/git_rules.py --selftest      # builds real git repos and bare remotes in a temp folder
python3 studio/guard_git.py --selftest      # 127 command cases
python3 studio/guard_handoff.py --selftest  # compaction, token, age & wrapper cases
```

Limits worth knowing: `guard_git.py` is a seatbelt for cooperative agents, not a sandbox. It does not expand shell
variables or `$(...)` and does not look inside `xargs` or `find -exec`; a command it cannot parse is refused. The
git hooks in `hooks/` are the part that holds for every process.

`guard_handoff.py` is the same kind of seatbelt. It now treats these as helper launches: `grok -p`, `grok --prompt-file`, `grok agent`, `python -m ...council grok`, a `python -c` string that names a helper, and `xargs` in front of one of those. It still does not expand `$(...)` or variables, and it does not look inside `find -exec`. A command it does not recognize as a helper is allowed: the guard blocks new helpers, it does not block the shell. `grok --help` and `grok version` are allowed. `python3 -c "print(1)"` is allowed.

## License

MIT, see [LICENSE](LICENSE). Copyright (c) 2026 MEORA.
