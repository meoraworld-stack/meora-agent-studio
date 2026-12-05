"""Shared configuration lookup for the studio tools.

Order: $STUDIO_CONFIG, then studio.json found by walking up from the working
directory, then studio.json next to this repository's top level. No file means
no guesses: the tools stop and say where they looked.
"""
import json
import os
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent


def find(start=None):
    env = os.environ.get('STUDIO_CONFIG')
    if env:
        return Path(env)
    here = Path(start or os.getcwd()).resolve()
    for folder in [here, *here.parents]:
        if (folder / 'studio.json').is_file():
            return folder / 'studio.json'
    if (REPO / 'studio.json').is_file():
        return REPO / 'studio.json'
    return None


def load(path=None):
    path = Path(path) if path else find()
    if not path or not path.is_file():
        raise SystemExit('No studio config found. Copy studio.example.json to studio.json '
                         '(or set STUDIO_CONFIG=/path/to/file.json) and edit it.')
    return json.loads(path.read_text(encoding='utf-8'))


def accepted(data):
    """(emails, prefixes) that a push may carry: the current ones first, then the previous ones.

    A move of the studio account keeps commits made under the previous email, and
    copies whose origin still names the previous owner, pushable. A new commit
    takes only the current email.
    """
    git, hub = data['git'], data['github']
    emails = [git['email']] + list(git.get('previous_emails') or [])
    prefixes = list(hub['push_prefixes']) + list(hub.get('previous_prefixes') or [])
    return emails, prefixes
