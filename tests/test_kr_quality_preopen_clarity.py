"""Preserve the existing COMPACT V3 holder quote across the new detail title."""
from copy import deepcopy


def test_preopen_v3_preserves_holder_paragraph_for_old_and_new_detail():
    from app.services.investor_display import AXIS_LABELS, DISPLAY_REVISION
    from app.services.preopen_compact import _accepted_sections
    from app.services.unified_snapshot_contract import digest

    row = dict(ticker='EXAMPLE', holder='HOLD')
    reason = '현재의 영업현금 회복 근거는 보유를 지지한다.\n추가 자본 투입이 회수를 앞서면 대안을 다시 비교한다.'
    for label, revision in [('기업 기준 보유 판단', None), (AXIS_LABELS['holder'], DISPLAY_REVISION)]:
        text = f'기업 방향: BUY\n{label}: HOLD\n{reason}\n판단 균형: BUY 6.0 : SELL 4.0'
        detail = dict(text=text, content_sha256=digest(text), summary_row=deepcopy(row))
        if revision:
            detail['display_revision'] = revision
        before = deepcopy(detail)
        assert _accepted_sections(row, detail, modern=True)['holder'] == reason
        assert 'holder' not in _accepted_sections(row, detail, modern=False)
        assert detail == before
        detail['text'] += '\n변경된 문안'
        assert _accepted_sections(row, detail, modern=True) == {}
