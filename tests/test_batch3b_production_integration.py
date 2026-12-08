"""Mac full-checkout boundary tests using existing in-memory model transport."""
import asyncio
import json
import pytest
from app.services import valuation_method_owner as owner, new_buyer_request_owner as b2
from app.services.economic_entry_review import OWNED_PRESENTATION_VERSION
from app.services.detailed_stock_message_v2 import _method_scenario_row
from app.services.production_b2_execution import execute_b2, verify_authorization, _validator_components, _archive_validator_pins
from app.services.unified_snapshot_contract import digest
from tests.test_production_economic_methods import request_and_auth, selected_wire, Transport


@pytest.mark.parametrize('selection',['VALUE_RANGE_ONLY','CONDITIONAL_PREFERRED'])
def test_frozen_new_review_reaches_real_owner_index_and_renderer(tmp_path,selection):
    req,auth,binding=request_and_auth(tmp_path,reviewed=True)
    context=b2.semantic_input(req)
    assert context['valuation_method_owner']['inputs']['economic_review_context']['post_selection_presentation_version']==OWNED_PRESENTATION_VERSION
    wire=selected_wire(req,state=selection)
    transport=Transport([json.dumps(wire,ensure_ascii=False).encode()])
    result=asyncio.run(execute_b2(req,auth,current_binding=binding,transport=transport,directory=tmp_path/'results/case/b2/SYN_A'))
    output=result['output']['new_buyer_shadow'];v=owner.projection(context,output)
    before=owner.accept_selection(output['method_scenario_review'],context)
    assert {k:x for k,x in v.items() if k!='post_selection_review'}==before
    assert v['state']==selection and not v['action_authority']
    rows=owner.numeric_registry(v);keys={r['key'] for r in rows}
    added=[r for r in rows if ':post_selection_review.' in r['key']]
    assert len(added)==2 and [r['display_value'] for r in added]==['16.67','83.33']
    assert all(set(r['input_registry_keys'])<=keys for r in added)
    row=_method_scenario_row(context,output)
    assert '16.67%' in row.text and '83.33%' in row.text and '실측 아님' in row.text
    assert set(row.numeric_registry_keys)==keys
    from scripts.regular_review_indexes import economic_method_provenance
    index,=economic_method_provenance(tmp_path)['rows']
    assert index['selected']==v
    stored = {r['key']: r for r in index['numeric_registry']}
    assert len(stored)==len(index['numeric_registry'])==len(rows)
    assert stored=={r['key']: r for r in rows}
    assert len(transport.calls)==1


def test_exact_batch3a_archive_pin_only_and_legacy_projection(tmp_path):
    req,auth,binding=request_and_auth(tmp_path/'old',reviewed=True,legacy_batch3a=True)
    context=b2.semantic_input(req)
    output=selected_wire(req)['new_buyer_shadow']
    value=owner.projection(context,output)
    assert 'post_selection_review' not in value
    pin=digest(_validator_components(req,context,prior_batch3a=True))
    assert _archive_validator_pins(req)=={pin}
    old=auth.model_copy(update={'validator_sha256':pin})
    verify_authorization(req,old,**binding,archived=True)
    with pytest.raises(ValueError):verify_authorization(req,old,**binding,archived=False)
    new,na,nb=request_and_auth(tmp_path/'new',reviewed=True)
    assert not _archive_validator_pins(new)
    with pytest.raises(ValueError):verify_authorization(new,na.model_copy(update={'validator_sha256':pin}),**nb,archived=True)
