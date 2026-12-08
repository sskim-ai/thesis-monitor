"""A new quality request cannot borrow an older validator on any supported wire."""
import pytest

from app.services import new_buyer_compact_output as compact
from app.services import new_buyer_request_owner as owner
from app.services import production_b2_execution as execution
from app.services.b2_reviewed_archive_pins import REVIEWED_MODULE_SHA256
from app.services.new_buyer_base_contract import output_schema
from app.services.new_buyer_v2_contract import QUALITY_CONTEXT_PROMPT_SUFFIX
from app.services.unified_snapshot_contract import digest
from app.services.vnext_execution_profile import SOL_HIGH_V1
from tests.test_newbuyer_b2_v2 import inputs


@pytest.mark.parametrize('compact_wire,wire_contract', [
    (False, compact.CONTRACT),
    (True, compact.LEGACY_CONTRACT),
    (True, compact.CONTRACT),
])
def test_quality_request_rejects_all_historical_pins_on_each_wire(compact_wire, wire_contract):
    data = inputs()
    frozen = data['v1_request']
    subject = frozen['subject']
    subject['frozen_authority'] = {key: digest(key) for key in ('core', 'pass_a', 'accepted_b', 'context')}
    subject['economic_context'] = dict(observations=[], relationships=[])
    frozen['output_schema'] = output_schema(subject)
    frozen['request_sha256'] = digest({key: value for key, value in frozen.items() if key != 'request_sha256'})
    request = owner.build_request(**data, step2_quality=True, compact_wire=compact_wire,
                                  compact_wire_contract=wire_contract)
    assert QUALITY_CONTEXT_PROMPT_SUFFIX in owner.semantic_input(request)['prompt_version']
    binding = dict(generation_id=subject['source_generation_id'], source_envelope_sha256=digest('source-envelope'),
                   owner_sha256=digest('owner'), core_sha256=digest('core'), pass_a_sha256=digest('pass_a'),
                   pass_b_sha256=digest('accepted_b'))
    auth = execution.authorize_b2(request, **binding, execution_profile=SOL_HIGH_V1)
    execution.verify_authorization(request, auth, **binding)
    execution.verify_authorization(request, auth, **binding, archived=True)
    names = ['new_buyer_request_owner', 'new_buyer_v2_contract', 'new_buyer_base_contract']
    if compact_wire:
        names.extend(('new_buyer_compact_output', 'model_input_projection'))
    pins = {
        execution._LEGACY_COMPACT_VALIDATOR_SHA256 if compact_wire else execution._LEGACY_VALIDATOR_SHA256,
        execution._HANDOFF_VALIDATOR_PINS[(compact_wire, False, False)],
        digest([REVIEWED_MODULE_SHA256[name] for name in names]),
    }
    assert not execution._archive_validator_pins(request).intersection(pins)
    for pin in pins:
        with pytest.raises(ValueError, match='authorization_drift'):
            execution.verify_authorization(request, auth.model_copy(update={'validator_sha256': pin}),
                                           **binding, archived=True)
