import json

from app.services.accepted_calibration_message_service import AcceptedCalibrationRenderError
from app.services.research_failure_diagnostic import exception_diagnostic
from app.services.research_no_send_run import _first_failure, _persist_first_failure


def test_renderer_field_rule_survives_first_failure_without_original_text(tmp_path):
    fields = [(field, rule) for field in ('overall_reason','holder_reason','new_buyer_reason')
              for rule in ('TRADE_INSTRUCTION','INTERNAL_LABEL','UNBOUND_NUMERIC','INTERNAL_REF')]
    error = AcceptedCalibrationRenderError(['accepted_language_invalid'], fields)
    first = _first_failure(error, 'VALIDATE')
    assert first['diagnostic']['stable_error_code'] == 'ACCEPTED_CALIBRATION_RENDER_INVALID'
    assert first['diagnostic']['validation']['fields'] == [dict(field=f,rule=r) for f,r in fields]
    state = dict(first_failure=first)
    _persist_first_failure(tmp_path, state)
    assert state['first_failure_receipt']['status'] == 'PERSISTED'
    assert len((tmp_path/'first-failure.json').read_bytes()) <= 4096
    assert json.loads((tmp_path/'first-failure.json').read_bytes()) == first


def test_invalid_diagnostic_fields_do_not_export_unknown_values():
    error = AcceptedCalibrationRenderError(['accepted_language_invalid'])
    error.diagnostics = dict(fields=[dict(field='private user paragraph',rule='unknown')])
    assert 'private user' not in json.dumps(exception_diagnostic(error))


def test_missing_dependency_keeps_no_exception_message_or_local_path():
    error = ModuleNotFoundError('No module at /Users/private/sensitive/runtime')
    assert exception_diagnostic(error) == dict(exception_class='ModuleNotFoundError', application_frames=[])
