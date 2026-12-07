"""One complete offline Source-to-render economic-method acceptance.

Only financial HTTP bodies and raw model responses are synthetic. The source
owners, B/B2 validators, execution authority, local validation and renderer are
the unchanged production path. No accepted owner/projection or price-basis
flag is injected into that path.
"""
from copy import deepcopy
import json
from pathlib import Path

import httpx

from app.services import economic_entry_review as display
from app.services import new_buyer_request_owner as b2
from app.services import valuation_method_owner as methods
from app.services.monitoring_summary import telegram_message_parts
from app.services.unified_snapshot_contract import digest
from app.services.valuation_method_scenarios import BOOK
from tests import production_entrypoint_wire_fixture as model_wire
from tests.test_exact_research_pipeline import (
    test_exact_owner_routes_to_common_model_validate_render as exercise_pipeline,
)


def _book_primary():
    """Corroborate the same issuer, filing period, common class and raw amounts."""
    cells = ''.join(
        f'<ix:nonFraction name="g:{name}" contextRef="end" '
        f'unitRef="{unit}" decimals="0">{value}</ix:nonFraction>'
        for name, unit, value in (
            ('StockholdersEquity', 'usd', 400_000_000),
            ('PreferredStockSharesOutstanding', 'shares', 0),
            ('CommonStockSharesOutstanding', 'shares', 100_000_000),
        )
    )
    return f'''<html xmlns="http://www.w3.org/1999/xhtml"
        xmlns:ix="http://www.xbrl.org/2013/inlineXBRL"
        xmlns:xbrli="http://www.xbrl.org/2003/instance"
        xmlns:iso="http://www.xbrl.org/2003/iso4217"
        xmlns:dei="http://xbrl.sec.gov/dei/2026"
        xmlns:g="http://fasb.org/us-gaap/2026">
        <xbrli:context id="end"><xbrli:entity>
        <xbrli:identifier scheme="https://www.sec.gov/CIK">1234</xbrli:identifier>
        </xbrli:entity><xbrli:period><xbrli:instant>2026-06-30</xbrli:instant>
        </xbrli:period></xbrli:context>
        <xbrli:unit id="usd"><xbrli:measure>iso:USD</xbrli:measure></xbrli:unit>
        <xbrli:unit id="shares"><xbrli:measure>xbrli:shares</xbrli:measure></xbrli:unit>
        <ix:nonNumeric name="dei:Security12bTitle" contextRef="end">Common Stock</ix:nonNumeric>
        <ix:nonNumeric name="dei:TradingSymbol" contextRef="end">XACT</ix:nonNumeric>
        {cells}</html>'''.encode()


def _wire_book_evidence(monkeypatch):
    original = httpx.MockTransport
    observed = []

    class FinancialWire(original):
        def __init__(self, handler):
            def enriched(request):
                response = handler(request)
                path = request.url.path
                if '/companyfacts/' in path:
                    value = response.json()
                    facts = value['facts']['us-gaap']
                    current = deepcopy(facts['Revenues']['units']['USD'][0])
                    assert (value['cik'], current['accn'], current['end']) == (
                        1234, '0000001234-26-000001', '2026-06-30')
                    # A real source-qualified counterpoint to rising revenue.
                    facts['OperatingIncomeLoss']['units']['USD'][0]['val'] = 15_000_000
                    instant = {key: item for key, item in current.items() if key != 'start'}
                    facts['StockholdersEquity'] = dict(units={'USD': [dict(instant, val=400_000_000)]})
                    facts['CommonStockSharesOutstanding'] = dict(
                        units={'shares': [dict(instant, val=100_000_000)]})
                    response = httpx.Response(200, json=value)
                    observed.append('companyfacts')
                elif path.endswith('/primary.htm'):
                    response = httpx.Response(200, content=_book_primary())
                    observed.append('primary')
                return response
            super().__init__(enriched)

    monkeypatch.setattr(httpx, 'MockTransport', FinancialWire)
    return observed


def _wire_economic_model(monkeypatch):
    original_communicate = model_wire.SyntheticModelProcess.communicate
    original_response = model_wire.raw_schema_response
    active = {}
    observed = {}

    async def communicate(self, raw_frame):
        frame = json.loads(raw_frame)
        root = Path(frame['directory'])
        stage = json.loads((root/'production-authorization.json').read_bytes())['stage']
        prompt = (root/'approved-input/prompt.txt').read_text()
        active.update(stage=stage, context=json.loads(prompt.rsplit('\nFROZEN_CONTEXT:\n', 1)[1]))
        return await original_communicate(self, raw_frame)

    def response(schema):
        raw = original_response(schema)
        if (active.get('stage') == 'CORE'
                and set(schema.get('properties', {})) == {'facets', 'risk_materiality'}):
            from scripts.m12ds_r3_policy import ADVERSE
            subject, = active['context'].values()
            raw['risk_materiality'] = [dict(observation_id=oid, assessment='UNRESOLVED',
                evidence_refs=[row['source_ref']],
                reason='관측된 수익성의 약화는 지속성과 원인을 추가로 확인해야 합니다.')
                for oid, row in list(subject['observed_propositions'].items())[:8]
                if row['effect'] in ADVERSE]
        if active.get('stage') == 'B' and isinstance(raw, dict) and 'decisions' in raw:
            for ticker, decision in raw['decisions'].items():
                owned = active['context'][ticker]['valuation_method_inputs']
                denominator, = [r for r in owned['denominators'] if r['kind'] == 'BPS']
                assert denominator['value'] == 4
                drivers = [r['ref_id'] for r in owned['evidence'] if r['role'] == 'BUSINESS_DRIVER']
                counters = [r['ref_id'] for r in owned['evidence'] if r['role'] == 'COUNTEREVIDENCE']
                assert drivers and counters, owned
                proposal = dict(method_id=BOOK, denominator_ref=denominator['ref_id'],
                    period=denominator['period'], basis='ECONOMIC_MECHANISM',
                    scenarios={boundary: dict(unit='DECIMAL_FRACTION', required_return=.12,
                        sustainable_growth=1e-7, sustainable_roe=roe)
                        for boundary, roe in zip(('low', 'base', 'high'), (.08, .10, .12))},
                    basis_refs=[], driver_refs=[drivers[0]], counterevidence_refs=[counters[0]],
                    rationale='매출의 성장과 수익성의 약화를 함께 고려해 자본 효율 가정을 검토합니다.',
                    invalidators=['수익성의 지속 근거가 약해지면 가정을 다시 검토합니다.'])
                decision['valuation_method_reviews'] = {BOOK: dict(proposal=proposal)}
                observed['B'] = deepcopy(owned)
        if active.get('stage') == 'B2' and isinstance(raw, dict) and 'new_buyer_shadow' in raw:
            catalog = active['context']['valuation_method_catalog']
            candidate, = [r for r in catalog['candidates'] if r['method_id'] == BOOK]
            raw['new_buyer_shadow']['method_scenario_review'] = dict(
                state='CONDITIONAL_PREFERRED', candidate_id=candidate['candidate_id'], boundary='base',
                rationale='지속 수익 가정을 보수적으로 검토하며 반대 근거와 남은 조건을 함께 반영합니다.',
                counterevidence_refs=candidate['counterevidence_refs'])
            observed['B2'] = deepcopy(catalog)
        return raw

    monkeypatch.setattr(model_wire.SyntheticModelProcess, 'communicate', communicate)
    monkeypatch.setattr(model_wire, 'raw_schema_response', response)
    return observed


def test_source_to_render_accepts_positive_owned_economic_presentation(tmp_path, monkeypatch):
    financial_wire = _wire_book_evidence(monkeypatch)
    model_observed = _wire_economic_model(monkeypatch)
    run = tmp_path/'pipeline'
    run.mkdir()
    # Reuses the complete actual source owner/ledger/admission and model stages.
    # Its socket, subprocess and operations-database blockers stay in force.
    exercise_pipeline(run, monkeypatch, 'us', None)

    result = json.loads((run/'common/RESULT.json').read_bytes())
    assert financial_wire == ['companyfacts', 'primary']
    assert set(model_observed) == {'B', 'B2'}
    assert result['status'] == 'ACCEPTED_RESEARCH'
    assert result['accounting']['model_invocations'] == 5
    assert result['accounting']['financial_http'] == 0

    request_path, = (run/'common').glob('**/b2/XACT/request.json')
    request = json.loads(request_path.read_bytes())
    accepted = json.loads(request_path.with_name('accepted.json').read_bytes())
    b2.verify_accepted_output(accepted, request)
    context = b2.semantic_input(request)
    owned = context['valuation_method_owner']
    value = methods.projection(context, accepted['output']['new_buyer_shadow'])
    assert value['production_authorized'] is True and value['action_authority'] is False
    assert value['state'] == 'CONDITIONAL_PREFERRED'
    assert value['selection']['boundary'] == 'base'
    assert any(r['method_id'] == BOOK and r['state'] == 'PROPOSAL_COMPILED'
               for r in value['method_review_audit'])
    assert owned['inputs']['denominators'][0]['value'] == 4
    assert value['post_selection_review']['version'] == display.OWNED_PRESENTATION_VERSION
    assert value['post_selection_review']['cross_basis_verified'] is False
    rows = methods.numeric_registry(value)
    added = [row for row in rows if ':post_selection_review.' in row['key']]
    retention, = [row for row in added if row['field'] == 'implied_retention_pct']
    assert retention['display_value'] == '0.00'
    assert retention['display_qualifier'] == 'POSITIVE_BELOW_DISPLAY_PRECISION'
    assert retention['exact_fraction'] == [1, 1_000_000]
    assert retention['accepted_selection_sha256'] == digest(value['selection'])
    assert all(set(row['input_registry_keys']) <= {r['key'] for r in rows} for row in added)

    message, = [r for r in result['rendered']['messages'] if r['message_id'] == 'XACT']
    assert '0.00% (양수이나 표시 정밀도 미만)' in message['text']
    assert '실측 아님' in message['text']
    assert all(line in message['text'] for line in display.owned_presentation_lines(value))

    # The same accepted request/response, not a separately fabricated owner,
    # must be discoverable by the production independent-review index.
    from scripts.regular_review_indexes import economic_method_provenance
    review_root = tmp_path/'independent-review'
    archived = review_root/'results/positive/b2/XACT'
    archived.mkdir(parents=True)
    for filename in ('request.json', 'accepted.json'):
        (archived/filename).write_bytes((request_path.parent/filename).read_bytes())
    index = economic_method_provenance(review_root)
    indexed, = index['rows']
    assert indexed['status'] == 'B2_ACCEPTED' and indexed['selected'] == value
    assert indexed['numeric_registry'] == rows

    parts = telegram_message_parts(message)
    assert parts and max(len(part.encode('utf-16-le'))//2 for part in parts) <= 4096
    restored = ''.join(part.split('\n', 1)[1] for part in parts) if len(parts) > 1 else parts[0]
    assert restored == message['text']
