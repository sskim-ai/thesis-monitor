"""Reuse the prior sealed ECOS publication as dated FX comparison evidence."""
from datetime import date, datetime
import json
from pathlib import Path
from string import hexdigits

from app.services.kr_close_fx import RetainedEcosFxCapture, retained_ecos_fx_display
from app.services.macro_source_time import publication_context
from app.services.research_artifact_budget import ArtifactCapacityError, plain_path
from app.services.sealed_fresh_dispatch import consume_bound_result, decode_request_plan
from app.services.unified_run_artifacts import durable_json, sha256_bytes
from app.services.unified_snapshot_contract import digest


ARTIFACT = 'publications/retained-ecos-usd-close.json'
ROLE = 'ecos:USDKRW'
ROUTE = 'https://ecos.bok.or.kr/api/KeyStatisticList/[REDACTED]/json/kr/1/100'
CLOSE_IDENTITY = {'CLASS_NAME': '환율', 'KEYSTAT_NAME': '원/달러 환율(종가)', 'UNIT_NAME': '원'}
MAX_BODY_BYTES = 512 * 1024
MAX_PRIOR_RUNS = 7


def _exact_close_row(row):
    return isinstance(row, dict) and all(row.get(key) == value for key, value in CLOSE_IDENTITY.items())


def _publication(body, receipt, query_at, cutoff):
    requested, received = (datetime.fromisoformat(receipt[key]) for key in ('requested_at', 'received_at'))
    if (receipt['provider'] != 'ecos' or receipt['sealed_logical_id'] != ROLE
            or receipt['request'] != dict(method='GET', route=ROUTE, params={})
            or receipt['outcome'] != 'HTTP_RESPONSE' or receipt['http_status'] != 200
            or len(body) > MAX_BODY_BYTES or receipt['artifact_sha256'] != sha256_bytes(body)
            or not all(value.utcoffset() is not None for value in (query_at, requested, received, cutoff))
            or not query_at <= requested <= received <= cutoff):
        raise ValueError('retained_usd_close_original_response_mismatch')
    rows = json.loads(body)['KeyStatisticList']['row']
    matches = [row for row in rows
               if isinstance(row, dict) and row.get('KEYSTAT_NAME') in ('원/달러 환율(종가)', '원/달러 환율')]
    if len(matches) != 1 or not _exact_close_row(matches[0]):
        raise ValueError('retained_usd_close_exact_series_unavailable')
    return publication_context(provider='ecos', series='USDKRW', period=matches[0]['CYCLE'],
        query_as_of=query_at, retrieved_at=received, response_bytes=body,
        cadence='source_period', latest_verified=True, daily_required=True)


def _from_regular_run(directory, cutoff):
    source = directory / 'source'
    seal = json.loads(plain_path(directory / 'source-seal.json').read_bytes())
    pin = seal['receipt_sha256']
    if (seal['contract'] != 'production-source-collection-seal-v1'
            or pin != digest({key: value for key, value in seal.items() if key != 'receipt_sha256'})):
        raise ValueError('retained_usd_close_source_seal_mismatch')

    def original(relative, *, max_bytes=None):
        expected = seal['files'][relative]
        path = plain_path(source / relative)
        if max_bytes is not None and path.stat().st_size > max_bytes:
            raise ValueError('retained_usd_close_original_body_too_large')
        raw = path.read_bytes()
        if expected != dict(bytes=len(raw), sha256=sha256_bytes(raw)):
            raise ValueError('retained_usd_close_original_hash_mismatch')
        return raw

    frozen = json.loads(original('production-frozen-source-plan.json'))
    if (frozen.get('selected_market') != 'kr' or frozen['sessions'] != {'kr': directory.name[3:]}
            or seal['source_plan_sha256'] != digest(frozen)
            or seal['generation_id'] != frozen['generation_id']):
        raise ValueError('retained_usd_close_regular_run_mismatch')
    plan = decode_request_plan(frozen['plan'])
    descriptor, = (row for row in plan.descriptors if row.logical_request_id == ROLE
                   and row.provider == 'ecos' and row.endpoint_operation == 'KeyStatisticList')
    receipt, = (row for path in sorted(seal['files'])
        if path.startswith('publications/ecos/receipt-') and path.endswith('.json')
        and (row := json.loads(original(path))).get('sealed_logical_id') == ROLE)
    dispatch = f'dispatch/receipts/{ROLE}'
    final = json.loads(original(dispatch + '/final.json'))
    raw = original('dispatch/' + descriptor.raw_path, max_bytes=MAX_BODY_BYTES)
    query_at = datetime.fromisoformat(frozen['frozen_at'])
    observed = _publication(raw, receipt, query_at, cutoff)
    if (receipt['run_id'] != plan.generation_id or plan.generation_id != seal['generation_id']
            or receipt['artifact'] != descriptor.raw_path or receipt['artifact_sha256'] != final['raw_sha256']
            or receipt['received_at'] != final['retrieval_time']
            or receipt['sealed_final_receipt_sha256'] != final['receipt_sha256']):
        raise ValueError('retained_usd_close_receipt_mismatch')
    consume_bound_result(root=source / 'dispatch', plan=plan, logical_id=ROLE,
                         receipt_sha256=final['receipt_sha256'])
    return dict(body=raw.decode(), receipt=receipt, publication=observed, source_seal_sha256=pin)


def freeze_retained_usd_close(root, frozen):
    """Pin only prior responses in the new regular KR Source before it seals."""
    root = Path(root)
    session = frozen['sessions']['kr']
    directories = sorted((path for path in root.parent.parent.glob('kr-????-??-??')
                          if path.name[3:] < session), reverse=True)
    if not directories:
        return
    cutoff = datetime.fromisoformat(frozen['frozen_at'])
    captures = []
    for directory in directories[:MAX_PRIOR_RUNS]:
        try:
            date.fromisoformat(directory.name[3:])
            captures.append(_from_regular_run(directory, cutoff))
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            continue
    if captures:
        data = dict(generation_id=frozen['generation_id'], cutoff=frozen['frozen_at'], captures=captures)
        path = plain_path(root / ARTIFACT)
        try:
            durable_json(path, dict(payload=data, sha256=digest(data)), exclusive=True)
        except (OSError, ArtifactCapacityError):
            # An unavailable optional write leaves only the current level. Any
            # existing sidecar must still agree with the same pinned captures.
            if path.exists() and read_retained_usd_close(root, frozen) != captures:
                raise ValueError('retained_usd_close_existing_sidecar_mismatch')


def read_retained_usd_close(root, frozen):
    path = root / ARTIFACT
    if not path.exists():
        return ()
    saved = json.loads(plain_path(path).read_bytes())
    data = saved['payload']
    if (digest(data) != saved['sha256'] or data['generation_id'] != frozen['generation_id']
            or data['cutoff'] != frozen['frozen_at'] or len(data['captures']) > MAX_PRIOR_RUNS):
        raise ValueError('retained_usd_close_freeze_mismatch')
    return data['captures']


def compare(observation, *, bodies, retained, policy):
    """Project the same exact published closing series without adding direction rights."""
    if not retained or not _exact_close_row(observation.raw_payload.get('source_row')):
        return None
    current = observation.raw_payload['publication_context']
    cutoff = datetime.fromisoformat(current['query_as_of'])
    captures, originals = [], {}
    for row in retained:
        try:
            receipt, publication, pin = (row[key] for key in ('receipt', 'publication', 'source_seal_sha256'))
            body = row['body'].encode()
            verified = _publication(body, receipt, datetime.fromisoformat(publication['query_as_of']), cutoff)
            if verified != publication or len(pin) != 64 or any(char not in hexdigits for char in pin):
                continue
        except (ValueError, KeyError, TypeError, AttributeError):
            continue
        body_sha = receipt['artifact_sha256']
        captures.append(RetainedEcosFxCapture(body=row['body'], publication=publication, source_hashes=(body_sha,)))
        originals.setdefault(body_sha, dict(generation_id=receipt['run_id'],
            final_receipt_sha256=receipt['sealed_final_receipt_sha256'], source_seal_sha256=pin))
    if not captures:
        return None
    current_hash = current['response_sha256']
    raw = next((body for body in bodies.values() if sha256_bytes(body) == current_hash), None)
    if raw is None:
        return None
    try:
        item, proof = retained_ecos_fx_display(raw.decode(), publication=current, source_hashes=(current_hash,),
            anchor_value=observation.value, source_policy=policy, prior_captures=captures)['USDKRW_KR_CLOSE']
    except (KeyError, TypeError, ValueError):
        return None
    prior_hash = proof.get('comparison_response_sha256')
    if not prior_hash or prior_hash not in originals or item.comparison_date is None:
        return None
    return dict(previous_value=proof['comparison_value'], change_value=item.change_value,
        change_pct=round(item.change_pct, 4), previous_observation_date=item.comparison_date,
        current_response_sha256=current_hash, previous_response_sha256=prior_hash,
        previous_row_sha256=proof['comparison_row_sha256'], previous_retrieved_at=proof['comparison_retrieved_at'],
        previous_origin=originals[prior_hash], series_basis=proof['series_basis'], quote_unit=proof['unit'])
