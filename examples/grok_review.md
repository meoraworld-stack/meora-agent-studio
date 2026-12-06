# Grok review of meora-agent-studio

Read-only review of commit `505fd0e` (the public tree before the hand-off parser and headless-critic changes in the commit that adds this file). The reproduction commands below were run from a clone of that tree. This file is the captured review. The sample council under `examples/council/` is only a format example.

## Remarks

1. The hand-off guard failed open on the obvious way to start Grok. `is_helper_launch` treated `grok -p "review"`, `grok --prompt-file task.md`, `grok agent`, `python3 -m studio.council grok q.md a.md`, `python3 -c "import os; os.system('python3 studio/grok_launch.py')"`, and `xargs -I{} python3 grok_launch.py` as not a helper, while `python3 studio/grok_launch.py` was blocked. Reproduce on `505fd0e`:

```bash
python3 -c "import importlib.util; p='studio/guard_handoff.py'; s=importlib.util.spec_from_file_location('g', p); m=importlib.util.module_from_spec(s); s.loader.exec_module(m); print(m.is_helper_launch('grok -p \"review\"', m.DEFAULTS))"
```

That printed `False`. The same tree's `guard_git.py` refuses a git command it cannot parse. This guard allowed one.

2. `studio/council.py grok` could finish with no verdict. It passed `--permission-mode plan` and treated any non-empty stdout as the answer. Plan mode cancels a command that writes, including `git init` in a temporary directory, and a cancelled run then has nothing a reviewer can keep. The sample folder also passed `council.py check` on a three-line stub, because the checker looks for the word Maximum. Reproduce:

```bash
python3 studio/council.py check examples/council/run
```

On `505fd0e` that exited 0 while `examples/council/run/01_Grok.md` was a placeholder.

3. A two-minute look at the GitHub profile did not show Grok building anything. The profile sidebar fields were empty on 2026-12-06, four of the five commits said `Co-Authored-By: Claude Opus 5.5`, and there was no captured Grok answer in the tree. That is a fitness problem for a program whose public page asks for people building with Grok. It is not a defect in the lease or git-hook code. `python3 selftest.py` on `505fd0e` passed.

## Not checked

A live `python3 studio/council.py grok` was not run. That starts a Grok session and spends quota. The flags were compared with `grok --help` of Grok Build 1.0.104 only. Whether plan mode still aborts the whole turn after a cancelled tool, once `--rules` is set, was not observed. Session and decision totals in the README were not re-counted from the private registry. The commit total was counted separately on 2026-12-07.
