"""The render-only revision is explicit and never changes model authority."""
from copy import deepcopy
from types import SimpleNamespace

import pytest

from app.services import quality_comparison_render as render
from app.services.investor_display import DISPLAY_REVISION, REFINED_DISPLAY_REVISION, FINAL_DISPLAY_REVISION
from app.services.analysis_topology import INTEGRATED
from scripts.quality_comparison import parser


def test_cli_omission_and_explicit_revision_are_distinct():
    args = ['render', '--manifest', 'original.json', '--output-root', 'isolated']
    assert parser().parse_args(args).display_revision is None
    assert parser().parse_args(args + ['--display-revision', REFINED_DISPLAY_REVISION]).display_revision == REFINED_DISPLAY_REVISION
    assert parser().parse_args(args + ['--display-revision', FINAL_DISPLAY_REVISION]).display_revision == FINAL_DISPLAY_REVISION
    with pytest.raises(SystemExit):
        parser().parse_args(args + ['--display-revision', 'unreviewed-format'])


def test_unknown_revision_is_rejected_before_origin_or_output(tmp_path, monkeypatch):
    monkeypatch.setattr(render.origins, 'origin_record', lambda _: pytest.fail('must reject revision first'))
    with pytest.raises(ValueError, match='unsupported_display_revision'):
        render.render_preserved(origin=object(), output_root=tmp_path/'preview', display_revision='unknown')
    assert not (tmp_path/'preview').exists()


@pytest.mark.parametrize('revision,expected', [(None, DISPLAY_REVISION), (REFINED_DISPLAY_REVISION, REFINED_DISPLAY_REVISION), (FINAL_DISPLAY_REVISION, FINAL_DISPLAY_REVISION)])
def test_detail_revision_never_changes_original_request_receipt_or_acceptance(monkeypatch, revision, expected):
    ticker = 'AAA'
    record = dict(child_binding=dict(analysis_topology=INTEGRATED, run_id='original'), snapshot={},
                  terminal={'messages':[dict(message_id=ticker, display_revision=DISPLAY_REVISION)]})
    request, receipt, accepted, prepared = {'request_sha256':'old-request'}, object(), {'raw':'old-accepted'}, object()
    original = deepcopy((record, request, accepted))
    monkeypatch.setattr(render, '_integrated_detail', lambda *args: (prepared, request, receipt, accepted))
    monkeypatch.setattr(render, '_guidance', lambda value: {'newly_added_model_guidance_applied':False})
    seen = []
    def finish(p, q, r, a, **kwargs):
        assert p is prepared and q is request and r is receipt and a is accepted
        seen.append(kwargs)
        return dict(message_id=ticker, generation_id='original', text='표시 문안')
    monkeypatch.setattr(render, 'finish_stock_message', finish)
    result, details = render._detail(record, SimpleNamespace(), ticker, include_summary=True, display_revision=revision)
    assert seen == [dict(include_summary=True, display_revision=expected)]
    assert (record, request, accepted) == original
    assert result['NO_SEND'] is True
    assert details['original_request_sha256'] == 'old-request'


@pytest.mark.parametrize('revision', [None, REFINED_DISPLAY_REVISION, FINAL_DISPLAY_REVISION])
def test_scope_forwards_revision_to_detail_and_summary_without_touching_market(monkeypatch, revision):
    record = dict(proof={'subjects':['AAA']}, child_binding={'include_summary':True})
    original = [dict(message_id='MARKET_US', text='시장 원문'), dict(message_id='SUMMARY_US'), dict(message_id='AAA')]
    frozen = deepcopy(original)
    calls = []
    def detail(record, reader, ticker, **kwargs):
        calls.append(('detail', kwargs))
        return dict(message_id=ticker, text='종목'), {'status':'RENDERED_FROM_ORIGINAL_ACCEPTANCE', 'holder_status':'NOT_APPLICABLE'}
    def summary(record, reader, messages, **kwargs):
        calls.append(('summary', kwargs))
        return dict(message_id='SUMMARY_US',text='요약'), {'status':'RENDERED_SUMMARY_V7_FROM_ORIGINAL_ACCEPTANCES'}
    monkeypatch.setattr(render, '_detail', detail)
    monkeypatch.setattr(render, '_summary', summary)
    result = render._render_scope(record, None, ['AAA'], original, display_revision=revision)
    extra = {'display_revision':revision} if revision is not None else {}
    assert calls == [('detail',dict(include_summary=True,**extra)), ('summary',extra)]
    assert original == frozen and result[3][0] == original[0]


def test_named_revision_does_not_turn_export_dictionary_into_verified_origin(tmp_path):
    with pytest.raises(ValueError, match='live_verified_original_required'):
        render.render_preserved(origin={'redacted_export':True}, output_root=tmp_path/'preview',
                                display_revision=REFINED_DISPLAY_REVISION)
    assert not (tmp_path/'preview').exists()


@pytest.mark.parametrize('saved,expected', [(DISPLAY_REVISION, DISPLAY_REVISION),
    (REFINED_DISPLAY_REVISION, REFINED_DISPLAY_REVISION), (FINAL_DISPLAY_REVISION, FINAL_DISPLAY_REVISION), (None, None), ('future-unknown', None)])
def test_default_summary_retains_known_saved_revision(saved, expected):
    summary = {'summary_binding': {'regular_context': {'market_view': {'display_revision': saved}}}}
    assert render._preserved_summary_revision(summary, None) == expected
    assert render._preserved_summary_revision(summary, REFINED_DISPLAY_REVISION) == REFINED_DISPLAY_REVISION
