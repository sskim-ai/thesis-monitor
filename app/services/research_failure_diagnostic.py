"""Bounded local failure metadata, without prompts, credentials or error text."""

from pathlib import Path


_ROOT = Path(__file__).resolve().parents[2]
_SAFE_CODES = frozenset({
    'local_model_runtime_generation_invalid',
    'local_model_runtime_os_home_owner_required',
    'production_model_input_root_inside_repository',
    'local_model_runtime_existing_invocation_required',
    'local_model_runtime_private_directory_required',
    'local_model_runtime_free_space_guard',
    'exact_research_common_model_admission_drift',
    'EXECUTION_OUTCOME_UNVERIFIED',
})


class ModelRuntimeFreeSpaceError(ValueError):
    """Measured values for the existing 12 GiB guard, never a lower threshold."""

    def __init__(self, free_bytes, minimum_free_bytes):
        super().__init__('local_model_runtime_free_space_guard')
        self.free_bytes = free_bytes
        self.minimum_free_bytes = minimum_free_bytes


def exception_diagnostic(error):
    """Use only fixed error codes and source locations; never serialize args/locals."""
    frames = []
    trace = error.__traceback__
    while trace is not None:
        code = trace.tb_frame.f_code
        filename = Path(code.co_filename).resolve()
        if filename.is_relative_to(_ROOT):
            relative = filename.relative_to(_ROOT)
            if relative.parts[0] in {'app', 'scripts'}:
                frames.append(dict(module=relative.as_posix()[-120:],
                                   function=code.co_name[:64], line=trace.tb_lineno))
        trace = trace.tb_next
    value = dict(exception_class=type(error).__name__[:80], application_frames=frames[-3:])
    if isinstance(error, OSError):
        value['errno'] = error.errno
    candidate = error.args[0] if len(error.args) == 1 and type(error.args[0]) is str else None
    if candidate in _SAFE_CODES:
        value['stable_error_code'] = candidate
    from app.services.core_business_risk_explanations import bounded_business_assessment_error
    if business_code := bounded_business_assessment_error(error):
        value['stable_error_code'] = business_code
    if type(error) is ModelRuntimeFreeSpaceError:
        value['disk'] = dict(free_bytes=error.free_bytes, minimum_free_bytes=error.minimum_free_bytes)
    # Import lazily: the renderer imports many production owners. Diagnostics
    # must also work before that dependency graph has successfully imported.
    try:
        from app.services.accepted_calibration_message_service import AcceptedCalibrationRenderError
    except ImportError:
        AcceptedCalibrationRenderError = ()
    if isinstance(error, AcceptedCalibrationRenderError):
        fields = {'overall_reason', 'holder_reason', 'new_buyer_reason'}
        rules = {'TRADE_INSTRUCTION', 'INTERNAL_LABEL', 'UNBOUND_NUMERIC', 'INTERNAL_REF'}
        rows = getattr(error, 'diagnostics', {}).get('fields', [])
        if (isinstance(rows, list) and len(rows) <= 12
                and all(isinstance(row, dict) and set(row) == {'field', 'rule'}
                        and row['field'] in fields and row['rule'] in rules for row in rows)):
            value['stable_error_code'] = 'ACCEPTED_CALIBRATION_RENDER_INVALID'
            value['validation'] = dict(fields=[dict(row) for row in rows])
    return value
