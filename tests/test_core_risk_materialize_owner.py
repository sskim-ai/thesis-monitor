"""Full CORE materialization regression; synthetic, no network."""
from copy import deepcopy
from scripts import m12ds_r4_r4_policy as policy
from test_phase2_business_assessment import inputs


def test_distinct_explanations_keep_original_directional_binding():
    rows, authority, economic, raw = inputs(True)
    original = policy.materialize_core('FICTIONAL', raw, rows, authority, economic_context=economic)
    risk = deepcopy(raw['business_assessment']['risk_materiality'][0])
    risk['reason'] = '영업 현금과 투자 부담을 함께 살펴야 한다.'
    raw['business_assessment']['risk_materiality'].append(risk)
    result = policy.materialize_core('FICTIONAL', raw, rows, authority, economic_context=economic)
    assert result['business_assessment'] == raw['business_assessment']
    for key in ('atomic_claims', 'effects', 'binding_sha256', 'observations'):
        assert result[key] == original[key]
