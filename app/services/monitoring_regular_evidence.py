"""Read-only bindings for the optional inventory view. No user-supplied paths."""
from datetime import date
import hashlib
from pathlib import Path
import re

from app.services.research_artifact_budget import plain_path
from app.services.unified_run_artifacts import load_json

CONTRACT = 'monitoring-regular-view-v1'


def root_path(root):
    root = Path(root)
    if not root.is_absolute() or not plain_path(root).is_dir():
        raise ValueError('inventory_regular_root_unavailable')
    return root


def binding(path):
    path = plain_path(path)
    if not path.exists():
        return None
    if not path.is_file():
        raise ValueError('inventory_expected_file')
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def evidence(root, market, session):
    """Pin the outer cycle and the set of relevant registered candidates.

    Do not traverse Source, snapshots, research jobs, reports or private recoveries.
    Re-evaluation of admissions belongs solely to the regular writer.
    """
    scheduled = plain_path(root / f'{market}-{session}')
    result = {'scheduled': {name: binding(scheduled / name)
                           for name in ('intent.json', 'terminal.json', 'STOP', 'registration-eligibility.json')}}
    once = plain_path(root / 'one-shot')
    for day in once.glob('????-??-??'):
        try:
            when = date.fromisoformat(day.name)
        except ValueError:
            continue
        if when < session or day.name != str(when):
            continue
        for folder in plain_path(day).glob(f'{market}-*'):
            if not re.fullmatch(rf'{market}-{when:%Y%m%d}-[a-z0-9]{{8}}', folder.name):
                continue
            intent = plain_path(folder / 'intent.json')
            if not intent.is_file():
                continue
            item = load_json(intent)
            if (item.get('market'), item.get('session')) == (market, str(session)):
                result[folder.name] = {name: binding(folder / name) for name in (
                    'intent.json', 'terminal.json', 'STOP', 'registration-eligibility.json')}
    return result
