"""Bind a preserved Stock Chart receipt to the existing dated company research input."""

from app.services.dated_research_model import (
    CompanySubjectNotInArchive, bound_reference_catalog, build_prompt, digest, encoded, load_bound_view,
    research_market_date, stock_chart_reference,
)
from app.services.stock_chart_handoff import load_handoff_receipt, prepare_company_analysis_input


def prepare(*, receipt_dir, receipt, ticker, market, analysis_as_of, archive=None, archive_sha=None, lookup=None):
    record = load_handoff_receipt(receipt, artifact_dir=receipt_dir)
    return prepare_from_receipt(record, receipt=receipt, ticker=ticker, market=market,
                                analysis_as_of=analysis_as_of, archive=archive, archive_sha=archive_sha,
                                lookup=lookup)


def prepare_from_receipt(record, *, receipt, ticker, market, analysis_as_of, archive=None, archive_sha=None,
                         lookup=None, allow_unavailable_subject=False, reference_only=False):
    if (archive is None) != (archive_sha is None):
        raise ValueError('company_archive_and_sha_required_together')
    handoff = record['handoff']
    result = dict(NO_SEND=True, Strict_NATIVE_STAGE_READY=False, model_executed=False,
                  decision=None, ticker=ticker, market=market.lower(), analysis_as_of=analysis_as_of,
                  receipt=receipt, handoff_sha256=digest(encoded(handoff)))
    if archive is not None:
        try:
            view, binding = load_bound_view(archive, expected_zip_sha256=archive_sha, ticker=ticker)
        except CompanySubjectNotInArchive:
            if not allow_unavailable_subject:
                raise
            archive = None

    if archive is None:
        chart = stock_chart_reference(record, ticker=ticker, market=market, analysis_as_of=analysis_as_of,
                                      lookup=lookup)
        prepared = prepare_company_analysis_input(
            packet={'packet_id': receipt, 'market': market.lower(),
                    'assessment_date': research_market_date(analysis_as_of, market)},
            stock={'ticker': ticker, 'company_name': chart['instrument']['name']}, record=record,
        )
        return dict(**result, state='COMPANY_EVIDENCE_UNAVAILABLE', company_evidence_as_of=None,
                    external_technical_reference=chart,
                    technical_intake_packet=prepared['company_evidence'].model_dump(mode='json'))

    if market.lower() != view['market']:
        raise ValueError('company_reference_instrument_mismatch')
    if not view['financial_numeric_catalog'] or not view['ECONOMIC_REASONING_INPUT_READY']:
        raise ValueError('company_economic_research_input_required')
    args = dict(stock_chart_receipt=record, analysis_as_of=analysis_as_of, lookup=lookup)
    if reference_only:
        catalog = bound_reference_catalog(view, binding, **args)
    else:
        prompt, schema, catalog = build_prompt(view, binding, stage='BLIND', **args)
        result.update(input_digest=schema['properties']['input_digest']['const'],
                      research_prompt_sha256=digest(prompt), research_prompt_bytes=len(prompt),
                      model_input={'prompt': prompt.decode('utf-8'), 'output_schema': schema})
    return dict(**result, state='COMPANY_RESEARCH_INPUT_READY',
                company_evidence_as_of=view['as_of'], source_binding=binding,
                external_technical_reference=catalog['stock_chart']['reference'])
