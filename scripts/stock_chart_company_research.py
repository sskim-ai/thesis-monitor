"""Prepare or recheck a private NO-SEND company research input from a Stock receipt."""

import argparse
from pathlib import Path

from app.services.dated_research_model import encoded
from app.services.research_artifact_budget import plain_path
from app.services.stock_chart_company_research import prepare
from app.services.unified_run_artifacts import durable_json, load_json


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--receipt-dir', type=Path, required=True)
    parser.add_argument('--receipt', required=True)
    parser.add_argument('--ticker', required=True)
    parser.add_argument('--market', choices=('KR', 'US'), required=True)
    parser.add_argument('--analysis-as-of', required=True)
    parser.add_argument('--archive', type=Path)
    parser.add_argument('--archive-sha')
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--verify', action='store_true', help='Verify an existing result after reopening the sources')
    parser.add_argument('--review-onboarding', action='store_true',
                        help='Build a no-write candidate review from the preserved sources')
    args = parser.parse_args()
    prepare_result = prepare
    status_field = 'state'
    if args.review_onboarding:
        from app.services.stock_chart_onboarding_review import review_saved_candidate

        prepare_result = review_saved_candidate
        status_field = 'REGISTRATION_ELIGIBILITY_STATUS'
    result = prepare_result(receipt_dir=args.receipt_dir, receipt=args.receipt, ticker=args.ticker, market=args.market,
                            analysis_as_of=args.analysis_as_of, archive=args.archive, archive_sha=args.archive_sha)
    output = plain_path(args.output)
    readback = 'MATCHED'
    if args.verify:
        if encoded(load_json(output)) != encoded(result):
            raise ValueError('company_research_readback_mismatch')
    else:
        try:
            durable_json(output, result, exclusive=True)
            readback = 'WRITTEN'
        except FileExistsError:
            if encoded(load_json(output)) != encoded(result):
                raise ValueError('company_research_readback_mismatch') from None
    print(encoded(dict(ticker=args.ticker, state=result[status_field], NO_SEND=True,
                       readback=readback)).decode())


if __name__ == '__main__':
    main()
