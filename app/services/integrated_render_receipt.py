"""A read-only rendering binding, explicitly not a B2 dispatch authorization."""
from typing import Literal

from app.services.unified_snapshot_contract import ContractModel, digest


class IntegratedDecisionRenderReceipt(ContractModel):
    contract: Literal['integrated-decision-render-receipt-v1'] = 'integrated-decision-render-receipt-v1'
    model_stage: Literal['INVESTMENT_DECISION'] = 'INVESTMENT_DECISION'
    model_dispatch_authority: Literal[False] = False
    separate_b2_model_call: Literal[False] = False
    generation_id: str
    source_generation_id: str
    ticker: str
    security_id: str
    core_sha256: str
    pass_a_sha256: str
    pass_b_sha256: str
    authority_sha256: str
    request_sha256: str
    integrated_slot_id: str
    integrated_payload_sha256: str
    integrated_raw_sha256: str
    derivation_sha256: str


def verify_render_receipt(receipt, result, request):
    if type(receipt) is not IntegratedDecisionRenderReceipt:
        raise ValueError('integrated_render_receipt_exact_type_required')
    from app.services.integrated_investment_decision import _verify
    from app.services import new_buyer_request_owner as owner
    proof = result.get('integrated_derivation', {})
    _verify(proof, 'integrated_render_derivation_changed')
    if (result.get('execution_origin') != 'INTEGRATED_ANALYSIS_V1'
            or result.get('separate_b2_model_call') is not False
            or result.get('render_receipt_sha256') != digest(receipt.model_dump(mode='json'))
            or receipt.derivation_sha256 != digest(proof)
            or receipt.request_sha256 != request['request_sha256']
            or proof['derived_b2_request_sha256'] != receipt.request_sha256
            or proof['derived_b2_output_sha256'] != digest(result['output'])
            or proof['b_decision_sha256'] != receipt.pass_b_sha256
            or proof['ticker'] != receipt.ticker
            or proof['source_generation'] != receipt.source_generation_id
            or result.get('integrated_execution') != dict(slot_id=receipt.integrated_slot_id,
                payload_sha256=receipt.integrated_payload_sha256, raw_sha256=receipt.integrated_raw_sha256)):
        raise ValueError('integrated_render_binding_changed')
    return owner.verify_accepted_output(result, request)
