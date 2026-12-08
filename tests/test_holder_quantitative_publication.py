"""Private quantitative readback must equal the context consumed by B2."""

from copy import deepcopy
import json

import pytest

from app.services import canonical_research_publication as publication
from app.services.research_holder_context import bound_common_holder_context
from tests.test_canonical_research_publication import PINS, make_common_archive
from tests.test_research_holder_context import payload as original_payload, research_case as original_research_case


@pytest.fixture
def research_case(tmp_path):
    return original_research_case.__wrapped__(tmp_path, original_payload.__wrapped__())


def test_new_quantitative_finding_cannot_be_injected_after_model_consumption(tmp_path, research_case):
    stock, request = research_case
    projection = bound_common_holder_context(request, stock)
    scope = make_common_archive(tmp_path / 'seed')['request_scope']
    scope.update(ticker=request['ticker'], analysis_as_of=request['analysis_as_of'],
        stock_receipt_sha256=request['stock_receipt_sha256'], context_sha256=projection['sha256'])
    common = tmp_path / 'common'
    accepted = make_common_archive(common, dict(request_scope=scope, holder_context=projection, **PINS),
        model_adjudicated=True)
    folder = common / 'unified-snapshot-runs' / accepted['terminal']['child_binding']['run_id'] / 'b2' / scope['ticker']
    b2 = json.loads((folder / 'accepted.json').read_bytes())
    auth = json.loads((folder / 'authorization.json').read_bytes())
    finding = deepcopy(accepted['holder']['finding'])
    # Legacy archived outputs with no derived field still pass unchanged.
    publication._check_holder_model_artifacts(folder, finding, b2, dict(authorization=auth))
    finding['quantitative_context'] = dict(contract='tm-private-holder-quantitative-v1', result='unconsumed')
    with pytest.raises(ValueError, match='quantitative_context_changed'):
        publication._check_holder_model_artifacts(folder, finding, b2, dict(authorization=auth))
