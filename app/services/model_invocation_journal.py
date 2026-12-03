"""Append-only local invocation accounting. An interrupted intent is never retried."""
import fcntl
import json
import os
from pathlib import Path

from app.services.unified_snapshot_contract import digest, encoded


def read_invocation_journal(raw, identity=None):
    if not raw or not raw.endswith(b'\n'):
        raise ValueError('model_journal_torn_write_no_replay')
    rows = [json.loads(line) for line in raw.splitlines()]
    identity = identity if identity is not None else rows[0]['identity']
    state = dict(bound={}, used=set(), accepted={}, inherited={}, stopped=False)
    previous = None
    for index, row in enumerate(rows):
        pin = row.pop('sha256')
        if (digest(row) != pin or row['previous'] != previous or row['sequence'] != index
                or row['identity'] != identity or (index == 0) != (row['event'] == 'OPEN')):
            raise ValueError('model_journal_identity_or_chain_drift')
        _apply(state, row['event'], row['value'], identity)
        previous = pin
    return dict(state, _previous=previous, _count=len(rows))


class ModelInvocationJournal:
    def __init__(self, path, *, plan_sha256, maximum, inherited_market_slot=None):
        self.path = Path(path)
        if any(p.is_symlink() for p in (self.path, *self.path.parents)):
            raise ValueError('model_journal_symlink')
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.identity = dict(contract='model-invocation-journal-v1', plan_sha256=plan_sha256, maximum=maximum)
        if inherited_market_slot is not None:
            self.identity['inherited_market_slot'] = inherited_market_slot
        self.transact('OPEN')

    def transact(self, event, **value):
        flags = os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW
        with os.fdopen(os.open(self.path, flags, 0o600), 'r+b') as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            raw = f.read()
            state = read_invocation_journal(raw, self.identity) if raw else dict(
                bound={}, used=set(), accepted={}, inherited={}, stopped=False, _previous=None, _count=0)
            previous, count = state.pop('_previous'), state.pop('_count')
            if event != 'OPEN' or not raw:
                _apply(state, event, value, self.identity)
                row = dict(identity=self.identity, sequence=count, previous=previous, event=event, value=value)
                row['sha256'] = digest(row)
                content = encoded(row)+b'\n'
                from app.services.research_artifact_budget import active_budget
                if (budget := active_budget()) is not None:
                    budget.before_write(self.path, len(content), role='result')
                f.write(content)
                f.flush()
                os.fsync(f.fileno())
            return state

def _apply(state, event, value, identity):
        if event == 'OPEN':
            return
        if event == 'STOP':
            state['stopped'] = True
            return
        if state['stopped']:
            raise ValueError('model_journal_failed_cycle_no_more_calls')
        slot = value['slot_id']
        if event == 'BIND':
            scope = value['scope']
            if (slot in state['bound'] or slot != scope['slot_id']
                    or any(state['accepted'].get(k) != v for k,v in scope['dependency_outputs'].items())):
                raise ValueError('model_journal_binding_or_dependency_gap')
            state['bound'][slot] = scope
        elif event == 'INHERIT_MARKET':
            scope = state['bound'].get(slot, {})
            lineage = value['lineage']
            if (slot != identity.get('inherited_market_slot') or scope.get('stage') != 'MARKET'
                    or state['used'] or state['accepted'] or lineage['payload_sha256'] != scope['payload_sha256']
                    or lineage['source_generation'] != scope['source_generation'] or lineage['new_model_invocations'] != 0):
                raise ValueError('model_journal_market_inheritance_gap')
            state['inherited'][slot] = lineage
            state['accepted'][slot] = lineage['output_sha256']
        elif event == 'CONSUME':
            if (slot not in state['bound'] or slot in state['used']
                    or slot == identity.get('inherited_market_slot')
                    or state['used'] - state['accepted'].keys()
                    or len(state['used']) >= identity['maximum']):
                raise ValueError('model_journal_used_parallel_or_exhausted')
            state['used'].add(slot)
        elif event == 'ACCEPT':
            if slot not in state['used'] or slot in state['accepted']:
                raise ValueError('model_journal_acceptance_gap')
            state['accepted'][slot] = value['output_sha256']
        else:
            raise ValueError('model_journal_unknown_event')
