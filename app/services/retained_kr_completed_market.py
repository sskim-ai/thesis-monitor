"""Replay a sealed regular KR market graph for the same completed session.

Current-only Kiwoom endpoints cannot answer a prior-session request overnight.
An exact research Source may retain the original regular graph before its own
seal, with original timestamps and receipts. The existing Kiwoom owner remains
the only normalizer. No current index, HTTP accounting or directional flow
authority is replaced by this optional supplement.
"""

from copy import deepcopy
from datetime import date, datetime
import json
from pathlib import Path

from app.services.research_artifact_budget import plain_path
from app.services.unified_run_artifacts import durable_bytes, durable_json, sha256_bytes
from app.services.unified_snapshot_contract import digest


CONTRACT = 'retained-kr-completed-market-v1'
DIRECTORY = 'publications/retained-kr-completed-market'
RECEIPT = DIRECTORY + '/receipt.json'
METADATA = ('production-frozen-source-plan.json', 'acquisition-outcome.json', 'markets/kr-query.json')
FIELDS = ('sectors', 'breadth', 'breadth_by_scope')


def _read(path):
    return json.loads(plain_path(path).read_bytes())


def _instant(value):
    result = datetime.fromisoformat(value)
    if result.utcoffset() is None:
        raise ValueError('retained_kr_market_aware_time_required')
    return result


def _scope(frozen):
    if (frozen.get('scope') != 'SELECTED_ORIGINAL_RESEARCH_V1'
            or frozen.get('execution_purpose') != 'EXACT_RESEARCH_NO_SEND'
            or frozen.get('selected_market') != 'kr' or set(frozen['sessions']) != {'kr'}):
        raise ValueError('retained_kr_market_exact_research_scope_required')
    session = frozen['sessions']['kr']
    if date.fromisoformat(session).isoformat() != session:
        raise ValueError('retained_kr_market_session_invalid')
    return dict(contract=CONTRACT, generation_id=frozen['generation_id'], target_session=session,
        research_cutoff=frozen['frozen_at'])


def _original(root, seal, relative):
    path = plain_path(root / relative)
    raw = path.read_bytes()
    if seal['files'].get(relative) != dict(bytes=len(raw), sha256=sha256_bytes(raw)):
        raise ValueError('retained_kr_market_original_hash_mismatch')
    return raw


def _replay(root, *, current, policy):
    """Re-run original byte/plan/page checks and the existing aggregate owner."""
    from app.services.selected_source_composition import selected_market_packet
    from app.services.unified_aggregate_owners import kiwoom_aggregate_owner
    from app.services.unified_aggregate_receipt import AggregateReceipt
    from app.services.unified_kiwoom_observer import KiwoomRead
    from app.services.unified_source_composition import A, SourceInput, SourceRole

    seal = _read(root / 'original-seal.json')
    pin = seal['receipt_sha256']
    if (seal['contract'] != 'production-source-collection-seal-v1'
            or pin != digest({key: value for key, value in seal.items() if key != 'receipt_sha256'})
            or seal.get('slot_dispositions', {}).get('status') != 'PASS'):
        raise ValueError('retained_kr_market_source_seal_mismatch')
    files = _read(root / 'copied-files.json')
    expected = sorted([*METADATA, *(path for path in seal['files'] if path.startswith('markets/kr/'))])
    if sorted(files) != expected:
        raise ValueError('retained_kr_market_original_graph_incomplete')
    for relative, pinned in files.items():
        if (pinned != seal['files'].get(relative)
                or Path(relative).is_absolute() or '..' in Path(relative).parts):
            raise ValueError('retained_kr_market_copied_manifest_mismatch')
        _original(root / 'source', seal, relative)
    frozen = json.loads(_original(root / 'source', seal, METADATA[0]))
    outcome = json.loads(_original(root / 'source', seal, METADATA[1]))
    query = json.loads(_original(root / 'source', seal, METADATA[2]))
    session = current['target_session']
    cutoff = _instant(current['research_cutoff'])
    start, observed, completed = (_instant(value) for value in (
        frozen['frozen_at'], query['observed_at'], outcome['completed_at']))
    if (frozen.get('sessions') != {'kr': session}
            or frozen.get('execution_purpose') == 'EXACT_RESEARCH_NO_SEND'
            or seal['generation_id'] != frozen['generation_id']
            or seal['source_plan_sha256'] != digest(frozen)
            or not start <= observed <= completed <= cutoff):
        raise ValueError('retained_kr_market_original_scope_or_time_mismatch')
    path = root / 'source/markets/kr'
    receipt = AggregateReceipt.model_validate(_read(path / 'aggregate.json'))
    role = SourceRole(key='kr_local_indices_sectors_breadth', owner='kiwoom_pages', market='kr',
        symbol='*', provider='kiwoom_rest', basis='query_time', session=session,
        acquisition_class=A, mandatory=True)
    reads = tuple(KiwoomRead.model_validate(row) for row in frozen['candidate']['kr_market_reads'])
    owner = kiwoom_aggregate_owner(role=role, observed_at=observed, max_pages=frozen['kr_local_cap'],
        max_requests_per_page=1, policy=policy, consumer_complete=True, selected_reads=reads)
    item = SourceInput(role=role.key, run_id=receipt.run_id, attempt_id=receipt.attempt_id, acquisition_class=A,
        requested_at=receipt.requested_at, received_at=receipt.received_at, artifact=receipt.artifact,
        artifact_sha256=receipt.artifact_sha256, receipt_artifact='aggregate.json',
        receipt_sha256=sha256_bytes((path / 'aggregate.json').read_bytes()))
    packet = selected_market_packet(dict(item=item, role=role, root=path, run_id=frozen['generation_id'],
        attempt_id=receipt.attempt_id, start=start, cutoff=completed, policy=policy, owners={role.owner: owner}))
    values = {key: deepcopy(packet['component']['value'].get(key)) for key in FIELDS}
    available = bool(values['sectors'] and values['breadth'])
    return dict(**current, status='AVAILABLE_SAME_COMPLETED_SESSION' if available else 'OPTIONAL_UNAVAILABLE',
        reason='ORIGINAL_REGULAR_GRAPH_REPLAYED' if available else 'RETAINED_SECTORS_OR_BREADTH_UNAVAILABLE',
        value=values if available else None, value_sha256=digest(values) if available else None,
        aggregate_flows=deepcopy(packet.get('aggregate_flows', {})) if available else {},
        original_generation_id=frozen['generation_id'], original_source_time=observed.isoformat(),
        original_received_at=receipt.received_at.isoformat(), original_completed_at=completed.isoformat(),
        original_source_seal_sha256=pin, original_aggregate_receipt_sha256=item.receipt_sha256,
        original_graph_sha256=digest(files), new_financial_http=0, new_model_calls=0,
        current_price_replaced=False, freshness_claim='RETAINED_COMPLETED_SESSION_ORIGINAL_TIMES')


def freeze_retained_kr_completed_market(root, frozen, *, policy):
    """Copy only one eligible original graph before the new research Source seals."""
    from app.services.production_source_seal import verify_collection_seal

    root = Path(root)
    current = _scope(frozen)
    target = root / DIRECTORY
    if (root / RECEIPT).exists():
        return read_retained_kr_completed_market(root, frozen, policy=policy)
    archive = frozen.get('research_kr_archive_root')
    directory = Path(archive) / ('kr-' + current['target_session']) if archive else None
    source = directory / 'source' if directory is not None else None
    if directory is None or not source.is_dir() or not (directory / 'source-seal.json').is_file():
        value = dict(**current, status='OPTIONAL_UNAVAILABLE', reason='NO_SEALED_REGULAR_SOURCE_FOR_COMPLETED_SESSION',
            value=None, new_financial_http=0, new_model_calls=0)
    else:
        seal = _read(directory / 'source-seal.json')
        original_frozen = _read(source / METADATA[0])
        verify_collection_seal(source, seal, original_frozen)
        completed = _instant(_read(source / METADATA[1])['completed_at'])
        if completed > _instant(frozen['frozen_at']):
            value = dict(**current, status='OPTIONAL_UNAVAILABLE', reason='REGULAR_SOURCE_NOT_AVAILABLE_AT_RESEARCH_CUTOFF',
                value=None, new_financial_http=0, new_model_calls=0)
        else:
            selected = sorted([*METADATA, *(path for path in seal['files'] if path.startswith('markets/kr/'))])
            files = {}
            for relative in selected:
                raw = _original(source, seal, relative)
                durable_bytes(target / 'source' / relative, raw, exclusive=True)
                files[relative] = seal['files'][relative]
            durable_bytes(target / 'original-seal.json', plain_path(directory / 'source-seal.json').read_bytes(), exclusive=True)
            durable_json(target / 'copied-files.json', files, exclusive=True)
            value = _replay(target, current=current, policy=policy)
    durable_json(root / RECEIPT, dict(payload=value, sha256=digest(value)), exclusive=True)
    return value


def read_retained_kr_completed_market(root, frozen, *, policy):
    root = Path(root)
    if not (root / RECEIPT).exists():
        return None
    saved = _read(root / RECEIPT)
    value, current = saved['payload'], _scope(frozen)
    if digest(value) != saved['sha256'] or any(value.get(key) != expected for key, expected in current.items()):
        raise ValueError('retained_kr_market_research_binding_changed')
    if value.get('original_graph_sha256') is not None:
        if value != _replay(root / DIRECTORY, current=current, policy=policy):
            raise ValueError('retained_kr_market_owner_replay_changed')
    elif (value.get('status') != 'OPTIONAL_UNAVAILABLE' or value.get('value') is not None
            or value.get('new_financial_http') != 0 or value.get('new_model_calls') != 0):
        raise ValueError('retained_kr_market_unavailable_receipt_changed')
    return value
