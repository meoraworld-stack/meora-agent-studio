#!/usr/bin/env python3
"""A Claude Code hook that enforces session hand-off before context compaction ruins a long run.

When a lead session works for many hours and auto-compacts repeatedly, it forgets rules, overwrites
earlier decisions, and burns quotas in loops. A written rule ("hand off before compaction") fails at
the exact moment it is needed, because a compacted session forgets the rule too.

This hook puts a technical barrier on launching new helpers (Claude Code Agent/Task subagents and
Bash calls to `codex exec`, `grok` (`-p`, `--prompt-file`, `agent`), `grok_launch.py`,
`council.py grok`, or custom dispatchers) while keeping
commits, file edits, status checks, and hand-off preparation unblocked:

  * amber (warning via additionalContext; finish the current step):
      - context >= 300k tokens, OR
      - 1 compaction has already happened (while context is still < 200k), OR
      - session age >= 4h with >= 150k tokens (or >= 1 compaction).
  * red (hard PreToolUse deny with a five-part refusal):
      - context >= 350k tokens (before first compaction; leaves headroom before a 400k window), OR
      - 1 compaction and context grew back to >= 200k tokens, OR
      - >= 2 compactions (hard stop regardless of current token count), OR
      - session age >= 6h with >= 150k tokens or >= 1 compaction (idle tabs with < 150k pass).

Wire it in .claude/settings.json on PreToolUse (Agent|Task and Bash), PreCompact, and
UserPromptSubmit (see examples/claude-settings.json). Subagents (events carrying `agent_id` or
`agent_type`) are never blocked. Thresholds can be tuned in the optional "handoff" section of
studio.json; without studio.json the defaults above apply. Escape hatch: STUDIO_SKIP_HANDOFF_GUARD=1.

  python3 studio/guard_handoff.py --selftest
"""
import datetime as dt
import hashlib
import json
import os
import re
import shlex
import sys
import tempfile
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import config  # noqa: E402

CACHE_VERSION = 1

DEFAULTS = {
    'warn_tokens': 300_000,
    'handoff_tokens': 350_000,
    'post_compact_tokens': 200_000,
    'hard_compacts': 2,
    'warn_age_hours': 4.0,
    'hard_age_hours': 6.0,
    'age_min_tokens': 150_000,
    'helper_scripts': ['grok_launch.py'],
    'helper_commands': [['codex', 'exec'], ['codex', 'e'], ['council.py', 'grok']],
}

USAGE_KEYS = ('input_tokens', 'cache_creation_input_tokens', 'cache_read_input_tokens')
NON_EXEC_PREFIXES = {
    'echo', 'printf', 'grep', 'rg', 'cat', 'head', 'tail', 'less', 'more',
    'git', 'ls', 'stat', 'wc', 'sed', 'awk',
}
SHELL_SEPS = {';', '&&', '||', '|', '&', '\n'}
SHELL_EXECUTABLES = {'sh', 'bash', 'zsh', 'dash', 'ksh'}
WRAPPERS_NO_ARG = {'command', 'exec', 'nohup', 'time', 'caffeinate'}
WRAPPERS_OPT_VALUE = {
    'env': {'-u', '-C', '-S', '--unset', '--chdir'},
    'nice': {'-n'},
    'sudo': {'-u', '-g', '-C', '-p', '-h'},
    'timeout': {'-k', '-s', '--kill-after', '--signal'},
}


def state_dir(env=None):
    env = env if env is not None else os.environ
    custom = env.get('STUDIO_STATE_DIR')
    if custom:
        return Path(custom)
    home = Path(env.get('HOME') or Path.home())
    return home / '.local' / 'state' / 'agent-studio'


def claude_dir(env=None):
    env = env if env is not None else os.environ
    configured = env.get('CLAUDE_CONFIG_DIR')
    if configured:
        return Path(configured).expanduser()
    home = Path(env.get('HOME') or Path.home())
    return home / '.claude'


def load_settings(cwd=None, env=None):
    env = env if env is not None else os.environ
    cfg = {
        k: (list(v) if isinstance(v, list) else v)
        for k, v in DEFAULTS.items()
    }
    cfg_path = env.get('STUDIO_CONFIG')
    path = Path(cfg_path) if cfg_path else config.find(cwd)
    if path and path.is_file():
        try:
            data = json.loads(path.read_text(encoding='utf-8'))
            section = data.get('handoff') if isinstance(data, dict) else None
            if isinstance(section, dict):
                for key in ('warn_tokens', 'handoff_tokens', 'post_compact_tokens',
                            'hard_compacts', 'age_min_tokens'):
                    if isinstance(section.get(key), int) and section[key] >= 0:
                        cfg[key] = section[key]
                for key in ('warn_age_hours', 'hard_age_hours'):
                    val = section.get(key)
                    if isinstance(val, (int, float)) and val >= 0:
                        cfg[key] = float(val)
                if isinstance(section.get('helper_scripts'), list):
                    cfg['helper_scripts'] = [str(x) for x in section['helper_scripts'] if x]
                if isinstance(section.get('helper_commands'), list):
                    cfg['helper_commands'] = [
                        [str(p) for p in pair]
                        for pair in section['helper_commands']
                        if isinstance(pair, list) and len(pair) >= 2
                    ]
        except Exception:
            pass
    return cfg


def parse_iso(value):
    if not isinstance(value, str) or not value:
        return None
    try:
        s = value[:-1] + '+00:00' if value.endswith('Z') else value
        t = dt.datetime.fromisoformat(s)
        return t if t.tzinfo else t.replace(tzinfo=dt.timezone.utc)
    except ValueError:
        return None


def find_transcript(event, env=None):
    raw = (event or {}).get('transcript_path')
    if raw:
        p = Path(raw).expanduser()
        if p.is_file():
            return p
    sid = (event or {}).get('session_id') or (env or {}).get('CLAUDE_CODE_SESSION_ID')
    if not sid or not re.fullmatch(r'[\w-]+', str(sid)):
        return None
    hits = sorted(claude_dir(env).glob(f'projects/*/{sid}.jsonl'), key=lambda f: f.stat().st_mtime)
    return hits[-1] if hits else None


def _cache_path(path, sdir):
    key = hashlib.sha1(os.path.realpath(str(path)).encode('utf-8')).hexdigest()[:16]
    return Path(sdir) / 'handoff_guard_cache' / f'{key}.json'


def _load_cache(cpath):
    try:
        data = json.loads(cpath.read_text(encoding='utf-8'))
        if isinstance(data, dict) and data.get('version') == CACHE_VERSION:
            return data
    except Exception:
        pass
    return None


def _save_cache(cpath, data):
    try:
        cpath.parent.mkdir(parents=True, exist_ok=True)
        tmp = cpath.with_suffix('.tmp')
        tmp.write_text(json.dumps(data), encoding='utf-8')
        os.replace(tmp, cpath)
    except Exception:
        pass


def _scan_line(line, state):
    if state['first_ts'] is None and b'"timestamp"' in line:
        try:
            d = json.loads(line)
            if not d.get('isSidechain') and parse_iso(d.get('timestamp')):
                state['first_ts'] = d['timestamp']
        except ValueError:
            pass
    if b'"compact_boundary"' in line:
        try:
            d = json.loads(line)
            if d.get('type') == 'system' and d.get('subtype') == 'compact_boundary' and not d.get('isSidechain'):
                state['compacts'] += 1
                if d.get('timestamp'):
                    state['last_compact_at'] = d['timestamp']
        except ValueError:
            pass
    if b'"usage"' in line and b'"assistant"' in line:
        try:
            d = json.loads(line)
            if d.get('type') == 'assistant' and not d.get('isSidechain'):
                u = (d.get('message') or {}).get('usage') or {}
                total = sum(int(u.get(k) or 0) for k in USAGE_KEYS)
                if total > 0:
                    state['tokens'] = total
                    state['tokens_at'] = d.get('timestamp')
        except (ValueError, TypeError, AttributeError):
            pass


def analyze_transcript(path, sdir=None, now=None):
    """Incrementally compute compactions, latest main-branch context tokens, and session age."""
    p = Path(path)
    st = p.stat()
    cpath = _cache_path(p, sdir) if sdir else None
    cached = _load_cache(cpath) if cpath else None

    with p.open('rb') as f:
        head_hash = hashlib.sha1(f.read(256)).hexdigest()
        same_file = (
            cached is not None
            and cached.get('ino') == st.st_ino
            and cached.get('head') == head_hash
        )
        if same_file and cached.get('size') == st.st_size and cached.get('mtime_ns') == st.st_mtime_ns:
            state = dict(cached)
        else:
            if (same_file and isinstance(cached.get('offset'), int)
                    and 0 <= cached['offset'] <= st.st_size
                    and st.st_size > (cached.get('size') or 0)):
                state = dict(cached)
                start_offset = cached['offset']
            else:
                state = {
                    'version': CACHE_VERSION,
                    'ino': st.st_ino,
                    'head': head_hash,
                    'offset': 0,
                    'compacts': 0,
                    'last_compact_at': None,
                    'first_ts': None,
                    'tokens': None,
                    'tokens_at': None,
                }
                start_offset = 0

            pos = start_offset
            f.seek(start_offset)
            while True:
                line = f.readline()
                if not line:
                    break
                if not line.endswith(b'\n'):
                    # Partial trailing line still being flushed — leave offset before it
                    break
                pos += len(line)
                _scan_line(line, state)

            state['ino'] = st.st_ino
            state['head'] = head_hash
            state['offset'] = pos
            state['size'] = st.st_size
            state['mtime_ns'] = st.st_mtime_ns
            if cpath:
                _save_cache(cpath, state)

    now_utc = now if now is not None else dt.datetime.now(dt.timezone.utc)
    if now_utc.tzinfo is None:
        now_utc = now_utc.replace(tzinfo=dt.timezone.utc)
    first_dt = parse_iso(state.get('first_ts'))
    age_hours = max(0.0, (now_utc - first_dt).total_seconds() / 3600.0) if first_dt else None

    return {
        'transcript': str(p),
        'compacts': int(state.get('compacts') or 0),
        'last_compact_at': state.get('last_compact_at'),
        'first_ts': state.get('first_ts'),
        'age_hours': round(age_hours, 2) if age_hours is not None else None,
        'tokens': state.get('tokens'),
        'tokens_at': state.get('tokens_at'),
    }


def compacts_log_path(sdir):
    return Path(sdir) / 'compacts.jsonl'


def logged_compacts(sdir, session_id):
    if not session_id:
        return 0
    log = compacts_log_path(sdir)
    if not log.is_file():
        return 0
    count = 0
    try:
        for line in log.read_text(encoding='utf-8', errors='replace').splitlines():
            if not line.strip() or session_id not in line:
                continue
            try:
                rec = json.loads(line)
                if rec.get('session_id') == session_id:
                    count += 1
            except ValueError:
                continue
    except OSError:
        return 0
    return count


def record_precompact(sdir, event, stats):
    log = compacts_log_path(sdir)
    rec = {
        'time': dt.datetime.now().astimezone().isoformat(timespec='seconds'),
        'session_id': event.get('session_id'),
        'trigger': event.get('trigger') or 'unknown',
        'transcript_path': event.get('transcript_path') or (stats or {}).get('transcript'),
        'compacts_in_file': (stats or {}).get('compacts'),
        'tokens': (stats or {}).get('tokens'),
        'age_hours': (stats or {}).get('age_hours'),
    }
    try:
        log.parent.mkdir(parents=True, exist_ok=True)
        with log.open('a', encoding='utf-8') as f:
            f.write(json.dumps(rec) + '\n')
    except OSError:
        pass


def _split_shell_segments(command):
    """Split a shell command into simple command token lists across ; && || | & \\n."""
    try:
        lex = shlex.shlex(command, posix=True, punctuation_chars=';&|')
        lex.whitespace_split = True
        tokens = list(lex)
    except ValueError:
        tokens = command.split()
    segments, cur = [], []
    for tok in tokens:
        if tok in SHELL_SEPS or (len(tok) > 1 and set(tok) <= set(';&|')):
            if cur:
                segments.append(cur)
                cur = []
        else:
            cur.append(tok)
    if cur:
        segments.append(cur)
    return segments


def _strip_wrappers(seg):
    i = 0
    while i < len(seg):
        tok = seg[i]
        if re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*=.*', tok):
            i += 1
            continue
        base = os.path.basename(tok)
        if base in WRAPPERS_NO_ARG:
            i += 1
            while i < len(seg) and seg[i].startswith('-'):
                if seg[i] == '--':
                    i += 1
                    break
                i += 1
            continue
        if base in WRAPPERS_OPT_VALUE:
            opts_with_val = WRAPPERS_OPT_VALUE[base]
            i += 1
            while i < len(seg) and seg[i].startswith('-'):
                opt = seg[i]
                i += 1
                if opt == '--':
                    break
                if opt in opts_with_val and i < len(seg):
                    i += 1
            # `timeout` takes a positional duration before the wrapped command
            if base == 'timeout' and i < len(seg):
                i += 1
            continue
        break
    return seg[i:]


_XARGS_VALUE_OPTS = {
    '-I', '-i', '-n', '-P', '-L', '-s', '-a', '-d', '-E', '-e', '-J',
    '--replace', '--max-args', '--max-procs', '--max-lines', '--max-chars',
    '--arg-file', '--delimiter', '--eof', '--exit',
}


def _after_xargs(seg):
    """The command xargs will run, or [] when xargs has no command of its own."""
    i = 1
    while i < len(seg):
        tok = seg[i]
        if tok == '--':
            return seg[i + 1:]
        if tok.startswith('-'):
            i += 1
            base = tok.split('=', 1)[0]
            if base in _XARGS_VALUE_OPTS and '=' not in tok and i < len(seg) and not seg[i].startswith('-'):
                i += 1
            continue
        return seg[i:]
    return []


def _grok_starts_session(argv):
    """True for a headless prompt or `grok agent`. `grok --help` and `grok version` are not sessions."""
    i = 1
    positionals = []
    while i < len(argv):
        tok = argv[i]
        if tok in ('-p', '--single', '--prompt-file', '--prompt-json'):
            return True
        if tok == '--':
            return i + 1 < len(argv)
        if tok.startswith('-'):
            i += 1
            continue
        positionals.append(tok)
        i += 1
    return bool(positionals) and positionals[0] == 'agent'


def _payload_names_helper(payload, cfg, depth):
    """True when a `python -c` string launches a helper, including via os.system."""
    if not payload:
        return False
    if is_helper_launch(payload, cfg, _depth=depth + 1):
        return True
    low = payload.lower()
    for name in cfg.get('helper_scripts') or ():
        if str(name).lower() in low:
            return True
    if re.search(r'council(?:\.py)?[^\n]{0,80}\bgrok\b', payload):
        return True
    if re.search(r'\bgrok\b', payload) and re.search(r'(--prompt-file|--single|\s-p\b|\bagent\b)', payload):
        return True
    return False


def is_helper_launch(command, cfg=None, _depth=0):
    """True when a Bash command launches another agent/helper session."""
    if not command or not isinstance(command, str) or _depth > 4:
        return False
    cfg = cfg or DEFAULTS
    helper_scripts = set(cfg.get('helper_scripts') or ())
    helper_commands = [tuple(pair) for pair in (cfg.get('helper_commands') or ()) if len(pair) >= 2]

    for raw_seg in _split_shell_segments(command):
        seg = _strip_wrappers(raw_seg)
        if not seg:
            continue
        head = os.path.basename(seg[0])
        if head in NON_EXEC_PREFIXES:
            continue
        # Recurse into `sh -c '...'` / `bash -lc '...'`
        if head in SHELL_EXECUTABLES:
            for idx in range(1, len(seg) - 1):
                if re.fullmatch(r'-[a-zA-Z]*c', seg[idx]):
                    if is_helper_launch(seg[idx + 1], cfg, _depth=_depth + 1):
                        return True
                    break
            continue
        if head == 'xargs':
            rest = _after_xargs(seg)
            if rest and is_helper_launch(shlex.join(rest), cfg, _depth=_depth + 1):
                return True
            continue

        # Resolve `python3 [flags] <script> [args]` or direct `<executable> [args]`
        idx = 0
        python_inline = False
        if head.startswith('python'):
            idx = 1
            while idx < len(seg) and seg[idx].startswith('-'):
                flag = seg[idx]
                if flag == '-c':
                    python_inline = True
                    payload = seg[idx + 1] if idx + 1 < len(seg) else ''
                    if _payload_names_helper(payload, cfg, _depth):
                        return True
                    break
                if flag == '-m':
                    python_inline = True
                    module = seg[idx + 1] if idx + 1 < len(seg) else ''
                    rest = seg[idx + 2:]
                    mod_base = module.split('.')[-1]
                    positional = [t for t in rest if not t.startswith('-')]
                    if mod_base == 'council' and positional and positional[0] == 'grok':
                        return True
                    break
                idx += 1
        if python_inline or idx >= len(seg):
            continue

        target = os.path.basename(seg[idx])
        if target == 'grok':
            if _grok_starts_session(seg[idx:]):
                return True
            continue
        if target in helper_scripts:
            return True

        positional = [t for t in seg[idx + 1:] if not t.startswith('-')]
        for cmd_name, subcmd in helper_commands:
            if target == cmd_name and positional and positional[0] == subcmd:
                return True
    return False


def classify(stats, cfg=None, extra_compacts=0):
    """Return ('red'|'amber'|'green', reason) for a session transcript."""
    if not stats:
        return 'green', ''
    cfg = cfg or DEFAULTS
    compacts = max(int(stats.get('compacts') or 0), int(extra_compacts or 0))
    tokens = stats.get('tokens')
    age = stats.get('age_hours')
    k = (tokens // 1000) if isinstance(tokens, int) else None
    active_for_age = compacts >= 1 or (isinstance(tokens, int) and tokens >= cfg['age_min_tokens'])

    red = []
    if compacts >= cfg['hard_compacts']:
        red.append(
            f'session already has {compacts} context compactions '
            f'(hard limit is {cfg["hard_compacts"]})'
        )
    elif compacts == 1 and isinstance(tokens, int) and tokens >= cfg['post_compact_tokens']:
        red.append(
            f'after compaction context grew back to {k}k tokens '
            f'(post-compact limit is {cfg["post_compact_tokens"] // 1000}k)'
        )
    if isinstance(tokens, int) and tokens >= cfg['handoff_tokens']:
        red.append(
            f'context reached {k}k tokens '
            f'(hand-off limit is {cfg["handoff_tokens"] // 1000}k)'
        )
    if age is not None and age >= cfg['hard_age_hours'] and active_for_age:
        red.append(f'session has been active for {age:.1f}h (limit is {cfg["hard_age_hours"]:.0f}h)')
    if red:
        return 'red', '; '.join(red)

    amber = []
    if compacts == 1:
        amber.append(
            f'session already compacted once (now {k if k is not None else "?"}k tokens; '
            f'hard stop at {cfg["post_compact_tokens"] // 1000}k or on a 2nd compaction)'
        )
    if isinstance(tokens, int) and tokens >= cfg['warn_tokens']:
        amber.append(
            f'context reached {k}k tokens (approaching {cfg["handoff_tokens"] // 1000}k hand-off limit)'
        )
    if age is not None and age >= cfg['warn_age_hours'] and active_for_age:
        amber.append(f'session has been active for {age:.1f}h (approaching {cfg["hard_age_hours"]:.0f}h limit)')
    if amber:
        return 'amber', '; '.join(amber)

    return 'green', ''


def refusal_message(reason, stats):
    tokens = (stats or {}).get('tokens')
    k_str = f'{tokens // 1000}k' if isinstance(tokens, int) else 'unknown'
    age = (stats or {}).get('age_hours')
    age_str = f'{age:.1f}h' if age is not None else '-'
    return (
        f'Launching a new helper stopped by the session hand-off guard: {reason} '
        f'(context: {k_str}, age: {age_str}).\n'
        'Why: after compaction or context overflow a lead session loses project rules, user decisions, and '
        'task boundaries, then burns quota in loops.\n'
        'How to fix: commits, file edits, status checks, and lease release are NOT blocked - commit your '
        'paths with git commit -m "..." -- <paths>, write a short hand-off note with current state and '
        'next step, release leases (studio/leases.py end), and start a fresh session.\n'
        'Instead: hand the next wave of helpers to the fresh session so it starts with a clean context.\n'
        'Already ruled out: spawning another wave of subagents or external agent CLIs inside an already '
        'compacted or overgrown session.'
    )


def amber_message(reason):
    return (
        f'Session hand-off warning: {reason}. '
        'Finish the current step, do not start a large new wave, and prepare a clean hand-off '
        '(commit your paths, write hand-off state, release leases, open a fresh session) before compaction.'
    )


def verdict(event, env=None, now=None):
    env = env if env is not None else os.environ
    if not isinstance(event, dict):
        return None
    if env.get('STUDIO_SKIP_HANDOFF_GUARD') == '1':
        return None
    # Subagents are never blocked by the lead hand-off guard
    if 'agent_id' in event or event.get('agent_type'):
        return None

    name = event.get('hook_event_name') or ''
    sdir = state_dir(env)
    cfg = load_settings(event.get('cwd'), env)
    sid = event.get('session_id') or env.get('CLAUDE_CODE_SESSION_ID')
    tx = find_transcript(event, env)
    stats = None
    if tx:
        try:
            stats = analyze_transcript(tx, sdir=sdir, now=now)
        except OSError:
            stats = None

    if name == 'PreCompact':
        record_precompact(sdir, event, stats)
        return {
            'systemMessage': (
                'Session hand-off guard: context compaction is running. Launching new helpers '
                '(Agent/Task, codex exec, grok_launch, council grok) will be blocked automatically once '
                'post-compact limits are hit - commit your files and hand off to a fresh session.'
            )
        }

    extra_c = logged_compacts(sdir, sid)
    if stats is None and extra_c > 0:
        stats = {'transcript': None, 'compacts': extra_c, 'tokens': None, 'age_hours': None}
    level, reason = classify(stats, cfg=cfg, extra_compacts=extra_c)
    if level == 'green':
        return None

    if name == 'UserPromptSubmit':
        if level == 'red':
            msg = refusal_message(reason, stats)
            return {
                'systemMessage': f'Session hand-off required ({reason}). Launching new helpers is blocked.',
                'hookSpecificOutput': {'hookEventName': 'UserPromptSubmit', 'additionalContext': msg},
            }
        return {
            'hookSpecificOutput': {'hookEventName': 'UserPromptSubmit', 'additionalContext': amber_message(reason)}
        }

    if name == 'PreToolUse':
        tool = event.get('tool_name') or ''
        if tool in ('Agent', 'Task'):
            if level == 'red':
                return {
                    'hookSpecificOutput': {
                        'hookEventName': 'PreToolUse',
                        'permissionDecision': 'deny',
                        'permissionDecisionReason': refusal_message(reason, stats),
                    }
                }
            return {
                'hookSpecificOutput': {
                    'hookEventName': 'PreToolUse',
                    'additionalContext': amber_message(reason),
                }
            }
        if tool == 'Bash':
            cmd = (event.get('tool_input') or {}).get('command') or ''
            if not is_helper_launch(cmd, cfg):
                return None
            if level == 'red':
                return {
                    'hookSpecificOutput': {
                        'hookEventName': 'PreToolUse',
                        'permissionDecision': 'deny',
                        'permissionDecisionReason': refusal_message(reason, stats),
                    }
                }
            return {
                'hookSpecificOutput': {
                    'hookEventName': 'PreToolUse',
                    'additionalContext': amber_message(reason),
                }
            }

    return None


def selftest():
    bad = 0

    def check(label, cond):
        nonlocal bad
        bad += not cond
        print(('ok   ' if cond else 'FAIL ') + label)

    example_settings = config.REPO / 'examples' / 'claude-settings.json'
    settings = json.loads(example_settings.read_text(encoding='utf-8'))
    hooks = settings.get('hooks') or {}
    for ev_name in ('PreCompact', 'UserPromptSubmit', 'PreToolUse'):
        cmds = [h.get('command', '') for grp in hooks.get(ev_name, []) for h in grp.get('hooks', [])]
        check(f'examples/claude-settings.json wires guard_handoff.py on {ev_name}',
              any('guard_handoff.py' in c for c in cmds))

    now = dt.datetime(2026, 12, 6, 16, 0, 0, tzinfo=dt.timezone.utc)

    def make_assistant(tokens, ts, sidechain=False):
        return json.dumps({
            'type': 'assistant',
            'timestamp': ts,
            'isSidechain': sidechain,
            'message': {'usage': {
                'input_tokens': 10,
                'cache_creation_input_tokens': 990,
                'cache_read_input_tokens': tokens - 1000,
                'output_tokens': 50,
            }},
        })

    def make_compact(ts, sidechain=False):
        return json.dumps({
            'type': 'system',
            'subtype': 'compact_boundary',
            'timestamp': ts,
            'isSidechain': sidechain,
            'compactMetadata': {'trigger': 'auto', 'preTokens': 370000, 'postTokens': 42000},
        })

    with tempfile.TemporaryDirectory(prefix='studio-handoff-guard-') as tmp:
        tmp_p = Path(tmp)
        env = {'STUDIO_STATE_DIR': str(tmp_p / 'state'), 'STUDIO_CONFIG': str(tmp_p / 'none.json')}

        # 1. Fresh session (120k, 1h, 0 compacts) with high sidechain usage passes
        tx_fresh = tmp_p / 'fresh.jsonl'
        tx_fresh.write_text('\n'.join([
            make_assistant(120_000, '2026-12-06T15:00:00Z'),
            make_compact('2026-12-06T15:10:00Z', sidechain=True),
            make_assistant(999_000, '2026-12-06T15:20:00Z', sidechain=True),
        ]) + '\n', encoding='utf-8')
        check('fresh session passes (sidechain compact and usage ignored)',
              verdict({'hook_event_name': 'PreToolUse', 'tool_name': 'Agent',
                       'transcript_path': str(tx_fresh)}, env, now) is None)

        # 2. Amber zone (310k, 1h, 0 compacts) warns without denying
        tx_amber = tmp_p / 'amber.jsonl'
        tx_amber.write_text(make_assistant(310_000, '2026-12-06T15:00:00Z') + '\n', encoding='utf-8')
        res_amber = verdict({'hook_event_name': 'PreToolUse', 'tool_name': 'Agent',
                             'transcript_path': str(tx_amber)}, env, now)
        check('310k tokens gives amber additionalContext without deny',
              bool(res_amber) and 'additionalContext' in res_amber['hookSpecificOutput']
              and 'permissionDecision' not in res_amber['hookSpecificOutput'])

        # 3. Red zone by tokens (360k) denies helpers, allows git/leases/council check
        tx_high = tmp_p / 'high.jsonl'
        tx_high.write_text(make_assistant(360_000, '2026-12-06T15:00:00Z') + '\n', encoding='utf-8')
        res_agent = verdict({'hook_event_name': 'PreToolUse', 'tool_name': 'Agent',
                             'transcript_path': str(tx_high)}, env, now)
        reason = (res_agent or {}).get('hookSpecificOutput', {}).get('permissionDecisionReason', '')
        check('>=350k denies Agent with five-part refusal',
              bool(res_agent) and res_agent['hookSpecificOutput']['permissionDecision'] == 'deny'
              and all(w in reason for w in ('\nWhy: ', '\nHow to fix: ', '\nInstead: ', '\nAlready ruled out: ')))

        for cmd, should_deny in (
            ('codex exec "do work"', True),
            ('timeout 60 codex exec "do work"', True),
            ('bash -c "codex exec do-work"', True),
            ('python3 studio/grok_launch.py --print', True),
            ('python3 studio/council.py grok q.md a.md', True),
            ('python3 studio/council.py check examples/council/run', False),
            ('python3 studio/leases.py end', False),
            ('git commit -m "fix council.py grok" -- README.md', False),
            ('echo "codex exec"', False),
            ('grok -p "review"', True),
            ('grok --prompt-file task.md', True),
            ('grok agent', True),
            ('grok --help', False),
            ('grok version', False),
            ('python3 -m studio.council grok q.md a.md', True),
            ('python3 -m studio.council check run', False),
            ('python3 -c "import os; os.system(\'python3 studio/grok_launch.py\')"', True),
            ('python3 -c "print(1)"', False),
            ('xargs -I{} python3 grok_launch.py', True),
            ('xargs ls', False),
        ):
            res = verdict({'hook_event_name': 'PreToolUse', 'tool_name': 'Bash',
                           'tool_input': {'command': cmd}, 'transcript_path': str(tx_high)}, env, now)
            denied = bool(res) and res.get('hookSpecificOutput', {}).get('permissionDecision') == 'deny'
            check(f'Bash {cmd!r} -> {"deny" if should_deny else "allow"}', denied == should_deny)

        check('subagent (agent_id present) is never blocked',
              verdict({'hook_event_name': 'PreToolUse', 'tool_name': 'Agent', 'agent_id': 'sub-1',
                       'transcript_path': str(tx_high)}, env, now) is None)
        check('STUDIO_SKIP_HANDOFF_GUARD=1 escape hatch allows',
              verdict({'hook_event_name': 'PreToolUse', 'tool_name': 'Agent',
                       'transcript_path': str(tx_high)},
                      dict(env, STUDIO_SKIP_HANDOFF_GUARD='1'), now) is None)

        # 4. Compaction lifecycle: 1st compact low -> amber; 1st compact + 210k -> red; 2nd compact at 38k -> red
        with tx_fresh.open('a', encoding='utf-8') as f:
            f.write(make_compact('2026-12-06T15:30:00Z') + '\n')
            f.write(make_assistant(42_000, '2026-12-06T15:31:00Z') + '\n')
        res_c1_low = verdict({'hook_event_name': 'PreToolUse', 'tool_name': 'Agent',
                              'transcript_path': str(tx_fresh)}, env, now)
        check('1st compaction at 42k warns (amber) so current step can finish',
              bool(res_c1_low) and 'additionalContext' in res_c1_low['hookSpecificOutput']
              and 'permissionDecision' not in res_c1_low['hookSpecificOutput'])

        with tx_fresh.open('a', encoding='utf-8') as f:
            f.write(make_assistant(210_000, '2026-12-06T15:40:00Z') + '\n')
        res_c1_high = verdict({'hook_event_name': 'PreToolUse', 'tool_name': 'Agent',
                               'transcript_path': str(tx_fresh)}, env, now)
        check('1st compaction + 210k denies Agent',
              bool(res_c1_high) and res_c1_high['hookSpecificOutput']['permissionDecision'] == 'deny')

        with tx_fresh.open('a', encoding='utf-8') as f:
            f.write(make_compact('2026-12-06T15:45:00Z') + '\n')
            f.write(make_assistant(38_000, '2026-12-06T15:46:00Z') + '\n')
        res_zombie = verdict({'hook_event_name': 'PreToolUse', 'tool_name': 'Agent',
                              'transcript_path': str(tx_fresh)}, env, now)
        check('2nd compaction even at 38k denies Agent (stops zombie lead)',
              bool(res_zombie) and res_zombie['hookSpecificOutput']['permissionDecision'] == 'deny'
              and '2 context compactions' in res_zombie['hookSpecificOutput']['permissionDecisionReason'])

        res_prompt = verdict({'hook_event_name': 'UserPromptSubmit',
                              'transcript_path': str(tx_fresh)}, env, now)
        check('UserPromptSubmit surfaces systemMessage and additionalContext in red state',
              bool(res_prompt) and 'systemMessage' in res_prompt
              and 'additionalContext' in res_prompt['hookSpecificOutput'])

        # 5. Same-size in-place overwrite invalidates cache
        tx_same = tmp_p / 'same.jsonl'
        tx_same.write_text(make_assistant(380_000, '2026-12-06T15:00:00Z') + '\n', encoding='utf-8')
        v1 = verdict({'hook_event_name': 'PreToolUse', 'tool_name': 'Agent',
                      'transcript_path': str(tx_same)}, env, now)
        tx_same.write_text(make_assistant(120_000, '2026-12-06T15:00:00Z') + '\n', encoding='utf-8')
        v2 = verdict({'hook_event_name': 'PreToolUse', 'tool_name': 'Agent',
                      'transcript_path': str(tx_same)}, env, now)
        check('same-size in-place overwrite invalidates incremental cache',
              bool(v1) and v1['hookSpecificOutput']['permissionDecision'] == 'deny' and v2 is None)

        # 6. Idle daytime tab (7h, 40k, 0 compacts) allowed; active (6.5h, 180k) denied
        tx_idle = tmp_p / 'idle.jsonl'
        tx_idle.write_text(make_assistant(40_000, '2026-12-06T09:00:00Z') + '\n', encoding='utf-8')
        check('idle 7h tab with 40k tokens and 0 compactions is not blocked',
              verdict({'hook_event_name': 'PreToolUse', 'tool_name': 'Agent',
                       'transcript_path': str(tx_idle)}, env, now) is None)
        tx_long = tmp_p / 'long.jsonl'
        tx_long.write_text(make_assistant(180_000, '2026-12-06T09:30:00Z') + '\n', encoding='utf-8')
        res_long = verdict({'hook_event_name': 'PreToolUse', 'tool_name': 'Agent',
                            'transcript_path': str(tx_long)}, env, now)
        check('active 6.5h session with 180k tokens is denied',
              bool(res_long) and res_long['hookSpecificOutput']['permissionDecision'] == 'deny')

        # 7. PreCompact logs to compacts.jsonl and closes race window before compact_boundary is flushed
        tx_pre = tmp_p / 'pre.jsonl'
        tx_pre.write_text(make_assistant(210_000, '2026-12-06T15:00:00Z') + '\n', encoding='utf-8')
        res_pc = verdict({'hook_event_name': 'PreCompact', 'session_id': 'sid-pc', 'trigger': 'auto',
                          'transcript_path': str(tx_pre)}, env, now)
        res_after_pc = verdict({'hook_event_name': 'PreToolUse', 'tool_name': 'Agent',
                                'session_id': 'sid-pc', 'transcript_path': str(tx_pre)}, env, now)
        check('PreCompact logs and blocks Agent before compact_boundary flushes',
              bool(res_pc) and 'systemMessage' in res_pc
              and compacts_log_path(env['STUDIO_STATE_DIR']).is_file()
              and bool(res_after_pc)
              and res_after_pc['hookSpecificOutput']['permissionDecision'] == 'deny')

        # 8. Custom thresholds and helper commands from studio.json
        custom_cfg = tmp_p / 'studio.json'
        custom_cfg.write_text(json.dumps({
            'handoff': {
                'handoff_tokens': 100_000,
                'helper_commands': [['dispatch.py', 'worker']],
            }
        }), encoding='utf-8')
        env_custom = dict(env, STUDIO_CONFIG=str(custom_cfg))
        res_custom = verdict({'hook_event_name': 'PreToolUse', 'tool_name': 'Bash',
                              'tool_input': {'command': 'python3 dispatch.py worker task.md'},
                              'transcript_path': str(tx_fresh)}, env_custom, now)
        check('custom studio.json handoff thresholds and helper_commands are honoured',
              bool(res_custom) and res_custom['hookSpecificOutput']['permissionDecision'] == 'deny')

    return bad == 0


def main():
    if sys.argv[1:] == ['--selftest']:
        return 0 if selftest() else 1
    try:
        raw = sys.stdin.read()
        event = json.loads(raw) if raw.strip() else {}
    except Exception:
        event = {}
    try:
        out = verdict(event, os.environ)
        if out:
            print(json.dumps(out))
    except BaseException as exc:
        try:
            sys.stderr.write(f'guard_handoff: {type(exc).__name__}: {exc}\n')
        except BaseException:
            pass
    return 0


if __name__ == '__main__':
    sys.exit(main())
