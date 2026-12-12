"""Display replay compatibility only; no acquisition, acceptance or model call."""
from copy import deepcopy

import pytest

from app.services import quality_comparison_render as render
from app.services.analysis_topology import INTEGRATED
from tests.test_quality_comparison_render import fake_origin


@pytest.mark.parametrize('revision', [None, 'investor-clarity-20261211', 'investor-clarity-20261212-f01-f03', 'investor-clarity-20261212-f01-f06'])
@pytest.mark.parametrize('holder_fallback', [False, True])
def test_saved_detail_revision_survives_replay_and_holder_only_fallback(
        tmp_path, monkeypatch, revision, holder_fallback):
    _, record = fake_origin(tmp_path, monkeypatch, holder=holder_fallback)
    record['child_binding']['analysis_topology'] = INTEGRATED
    original = record['terminal']['messages'][-1]
    if revision is not None:
        original['display_revision'] = revision
    if holder_fallback:
        record.update(holder_context={'original': 'holder'}, stock_reference={'original': 'stock'})
    before = deepcopy(record)
    request, receipt, accepted, prepared = {'request_sha256': 'original'}, object(), {}, object()
    monkeypatch.setattr(render, '_integrated_detail',
                        lambda *args: (prepared, request, receipt, accepted))
    monkeypatch.setattr(render, '_guidance',
                        lambda value: {'newly_added_model_guidance_applied': False})
    calls = []

    def finish(p, q, authorization, result, **kwargs):
        assert (p, q, authorization, result) == (prepared, request, receipt, accepted)
        calls.append(deepcopy(kwargs))
        if 'private_holder' in kwargs:
            raise ValueError('exact_holder_fixture_limitation')
        return dict(message_id='006400', generation_id='original-analysis',
                    text='fixture display', NO_SEND=True,
                    **({'display_revision': kwargs['display_revision']}
                       if 'display_revision' in kwargs else {}))

    monkeypatch.setattr(render, 'finish_stock_message', finish)
    message, outcome = render._detail(record, render._Reader(record['consumer']),
                                      '006400', include_summary=False)
    assert len(calls) == (2 if holder_fallback else 1)
    assert all(call.get('display_revision') == revision for call in calls)
    assert all(('display_revision' in call) is (revision is not None) for call in calls)
    assert message.get('display_revision') == revision
    assert outcome['preserved_guidance']['newly_added_model_guidance_applied'] is False
    assert outcome['holder_status'] == (
        'ORIGINAL_HOLDER_UNCHANGED_SEPARATE' if holder_fallback else 'NOT_APPLICABLE')
    assert record == before
