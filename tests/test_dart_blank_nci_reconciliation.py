"""A blank NCI presentation is usable only with an independent zero residual."""
from copy import deepcopy

import pytest

from tests.test_dart_common_bps import API, AXIS, CTX, balance, cell, evaluate


_PARENT = 'ifrs-full_EquityAttributableToOwnersOfParentMember'
_NCI = 'ifrs-full_NoncontrollingInterestsMember'
_HEADER = (
    '<THEAD><TR><TH ROWSPAN="3"></TH><TH COLSPAN="5">자본의 구성요소</TH></TR>'
    '<TR><TH COLSPAN="3">지배기업의 소유주에게 귀속되는 지분</TH>'
    '<TH ROWSPAN="2">비지배지분</TH><TH ROWSPAN="2">자본의 구성요소</TH></TR>'
    '<TR><TH>자본금</TH><TH>이익잉여금</TH><TH>지배주주 자본 합계</TH></TR></THEAD>'
)


def blank_balance(*, header=_HEADER, total=120, blank='\u3000'):
    return balance().replace(
        '<TABLE BORDER="1">', '<TABLE BORDER="1">' + header,
    ).replace(
        cell('ifrs-full_Equity', 10, CTX + AXIS + _NCI),
        cell('ifrs-full_Equity', blank),
    ).replace(cell('ifrs-full_Equity', 130, CTX), cell('ifrs-full_Equity', total, CTX))


def test_labelled_blank_has_derived_zero_proof_not_a_reported_zero():
    result = evaluate(capital=blank_balance())
    assert result['qualified'] and result['value'] == 120 / 45
    component = result['operands']['closing_components'][_NCI]
    assert component['value'] == 0 and component['reported_value'] is None
    assert component['context'] is None and component['text'] == ''
    assert component['header']['label'] == '비지배지분'
    assert component['header']['column'] == 5
    assert component['derivation'] == 'ZERO_RESIDUAL_FROM_REPORTED_TOTAL_AND_RECONCILED_PARENT'
    assert component['operands'] == {'parent_krw': 120, 'total_krw': 120}


@pytest.mark.parametrize('header', [
    '',
    _HEADER.replace('비지배지분', '미확인 자본 항목'),
    _HEADER.replace('비지배지분', '지배기업의 소유주 지분'),
    _HEADER.replace('자본금', '비지배지분'),
    _HEADER.replace('ROWSPAN="2">비지배지분', 'ROWSPAN="1">비지배지분'),
    _HEADER.replace('ROWSPAN="2">비지배지분', 'ROWSPAN="4">비지배지분'),
    _HEADER.replace('COLSPAN="3"', 'COLSPAN="4"'),
    _HEADER.replace('COLSPAN="5"', 'COLSPAN="-1"'),
    _HEADER.replace('COLSPAN="5"', 'COLSPAN="invalid"'),
    _HEADER.replace('ROWSPAN="2">비지배지분', 'COLSPAN="2" ROWSPAN="2">비지배지분'),
    _HEADER + _HEADER,
])
def test_ambiguous_missing_duplicate_or_shifted_nci_header_never_grants_equity(header):
    result = evaluate(capital=blank_balance(header=header))
    assert not result['qualified']
    assert result['reasons'] == ['PARENT_CLOSING_EQUITY_COMPONENTS_NOT_RECONCILED']


@pytest.mark.parametrize('total', [119, 121, 130])
def test_blank_is_not_assumed_zero_if_reported_total_differs_from_parent(total):
    assert not evaluate(capital=blank_balance(total=total))['qualified']


@pytest.mark.parametrize('value', ['-', '0', '1', '미확인'])
def test_nonblank_untagged_number_or_placeholder_is_not_zero(value):
    assert not evaluate(capital=blank_balance(blank=value))['qualified']


def test_known_reported_components_must_sum_to_parent():
    capital = blank_balance().replace(
        cell('ifrs-full_Equity', 90, CTX + AXIS + 'ifrs-full_RetainedEarningsMember'),
        cell('ifrs-full_Equity', 89, CTX + AXIS + 'ifrs-full_RetainedEarningsMember'),
    )
    assert not evaluate(capital=capital)['qualified']


def test_other_blank_component_cannot_be_silently_dropped():
    capital = blank_balance().replace(
        cell('ifrs-full_Equity', 30, CTX + AXIS + 'ifrs-full_IssuedCapitalMember'),
        cell('ifrs-full_Equity', ''),
    )
    assert not evaluate(capital=capital)['qualified']


def test_present_but_foreign_nci_context_is_still_rejected():
    capital = blank_balance().replace(
        cell('ifrs-full_Equity', '\u3000'), cell('ifrs-full_Equity', '', 'PFY2025eTQA'),
    )
    assert not evaluate(capital=capital)['qualified']


@pytest.mark.parametrize('attribute', ['COLSPAN="2"', 'ROWSPAN="2"', 'COLSPAN="bad"',
                                     'ROWSPAN="0"', 'COLSPAN="-1"'])
def test_merged_or_malformed_body_cells_cannot_shift_header_alignment(attribute):
    capital = blank_balance().replace(
        cell('ifrs-full_Equity', '\u3000'),
        f'<TE ACODE="ifrs-full_Equity" {attribute}>\u3000</TE>',
    )
    assert not evaluate(capital=capital)['qualified']


def test_a_merged_other_body_cell_also_invalidates_blank_header_alignment():
    capital = blank_balance().replace('<TD>2026.09.30', '<TD COLSPAN="2">2026.09.30')
    assert not evaluate(capital=capital)['qualified']


def test_independent_cfs_api_reconciliation_is_not_skipped():
    wrong = deepcopy(API)
    wrong['source_occurrence']['thstrm_amount'] = '121'
    result = evaluate(capital=blank_balance(), api=wrong)
    assert not result['qualified']
    assert result['reasons'] == ['COMMON_EQUITY_CFS_ACCOUNT_NOT_RECONCILED']


def test_single_common_share_class_remains_required():
    from tests.test_dart_common_bps import note, ORDINARY

    notes = note('ifrs-full_NumberOfSharesOutstanding', 1, '기말 유통주식수 (단위:주)',
                 axis=ORDINARY.replace('OrdinarySharesMember', 'PreferenceSharesMember'))
    result = evaluate(capital=blank_balance(), notes=notes)
    assert not result['qualified']
    assert result['reasons'] == ['MULTIPLE_SHARE_CLASSES_REQUIRE_ALLOCATED_COMMON_EQUITY']
