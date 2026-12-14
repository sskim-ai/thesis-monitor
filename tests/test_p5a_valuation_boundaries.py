"""Focused, offline owner-boundary tests over a copied P5-A evidence fixture.

The view adapter supplies the preserved fields to _book; its existing scope,
security, period and reference checks still run. These tests do not replace the
full CurrentValuationView/app import, model execution, or Mac cold readback.
Mutated copies below are synthetic counterexamples, never amended Source.
Run with: python -m unittest tests.test_p5a_valuation_boundaries -v
"""
from copy import deepcopy
from datetime import date
import json
from pathlib import Path
from types import SimpleNamespace
import unittest

from jsonschema import Draft202012Validator

from app.services import valuation_method_owner as owner
from app.services.security_valuation_basis import SecurityValuationBasisReceipt
from app.services.unified_snapshot_contract import digest
from app.services.valuation_method_scenarios import Denominator, Subject, proposal_schema


FIXTURE = Path(__file__).parent / 'fixtures/p5a_preserved_kr_valuation_boundary.json'


def boundary_view(raw):
    """Read-only attribute adapter, with the actual bound security receipt type."""
    value = deepcopy(raw)
    attributes = deepcopy(value)
    attributes['security_basis_receipt'] = SecurityValuationBasisReceipt.model_validate(
        value['security_basis_receipt'])
    attributes.setdefault('independent_filing_denominators', None)
    attributes['price_session'] = date.fromisoformat(value['price_session'])
    attributes['model_dump'] = lambda **kwargs: deepcopy(value)
    return SimpleNamespace(**attributes)


class P5AValuationBoundaries(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fixture = json.loads(FIXTURE.read_text())
        cls.inputs = cls.fixture['review']['inputs']
        cls.subject = Subject.model_validate(cls.inputs['subject'])

    def fresh_reference_inputs(self):
        value = deepcopy(self.inputs)
        value.pop('receipt_sha256')
        value['proposal_reference_version'] = owner.PROPOSAL_REFERENCE_VERSION
        return dict(value, receipt_sha256=digest(value))

    def test_preserved_qualified_kr_weighted_eps_reaches_method_without_recalculation(self):
        raw = self.fixture['view']
        expected = raw['official_per_share']['PER']
        denominator, quote = owner._book(self.subject, boundary_view(raw), metric='PER')
        self.assertIsNotNone(denominator)
        self.assertEqual(denominator.value, expected['value'])
        self.assertEqual(denominator.origin, 'DERIVED_VERIFIED_VALUE')
        self.assertEqual(denominator.source_context['field'], expected['method'])
        self.assertEqual(denominator.source_context['period_basis'], 'TTM')
        self.assertEqual(denominator.period, expected['period_end'])
        self.assertEqual(denominator.evidence_refs, tuple(expected['evidence_refs']))
        self.assertEqual(quote.status, 'QUALIFIED_COMPLETED_CLOSE')
        self.assertEqual(quote.value, raw['price'])

    def test_official_annual_and_quarter_method_vocab_keeps_basic_diluted_and_market(self):
        # Exercise actual consumer with synthetic method labels from the existing
        # SEC, DART annual, and DART four-quarter producer families.
        for prefix, period in (('ANNUAL_REPORTED_', 'ANNUAL'),
                               ('FOUR_QUARTER_REPORTED_', 'TTM'),
                               ('DART_REPORTED_ANNUAL_', 'ANNUAL'),
                               ('DART_FOUR_QUARTER_REPORTED_', 'TTM')):
            for metric in ('BASIC_EPS', 'DILUTED_EPS'):
                with self.subTest(method=prefix + metric):
                    raw = deepcopy(self.fixture['view'])
                    raw['official_per_share']['PER']['method'] = prefix + metric
                    denominator, _ = owner._book(self.subject, boundary_view(raw), metric='PER')
                    self.assertEqual(denominator.source_context['period_basis'], period)
                    self.assertEqual(denominator.source_context['field'], prefix + metric)

    def test_unknown_or_nonannual_method_does_not_gain_denominator_support(self):
        for method in ('ANNUAL_REPORTED_UNVERIFIED', 'DART_REPORTED_QUARTER_BASIC_EPS',
                       'DART_TRAILING_WEIGHTED_ORDINARY_BASIC_EPS_UNVERIFIED'):
            with self.subTest(method=method):
                raw = deepcopy(self.fixture['view'])
                raw['official_per_share']['PER']['method'] = method
                self.assertEqual(owner._book(self.subject, boundary_view(raw), metric='PER'), (None, None))

    def test_new_mapping_preserves_source_and_price_restrictions(self):
        raw = deepcopy(self.fixture['view'])
        raw['security_sha256'] = '0' * 64
        with self.assertRaisesRegex(ValueError, 'filing_denominator_binding'):
            owner._book(self.subject, boundary_view(raw), metric='PER')
        raw = deepcopy(self.fixture['view'])
        raw['denominator_scope_receipt']['metrics']['PER']['owned_denominator_refs'] = []
        with self.assertRaisesRegex(ValueError, 'owner_changed'):
            owner._book(self.subject, boundary_view(raw), metric='PER')
        raw = deepcopy(self.fixture['view'])
        raw['official_per_share']['PER']['qualified'] = False
        self.assertEqual(owner._book(self.subject, boundary_view(raw), metric='PER'), (None, None))
        raw = deepcopy(self.fixture['view'])
        raw['official_per_share']['PER']['quote_basis_comparable'] = False
        denominator, quote = owner._book(self.subject, boundary_view(raw), metric='PER')
        self.assertIsNotNone(denominator)
        self.assertFalse(denominator.source_context['comparison_eligible'])
        self.assertEqual(quote.status, 'CONFLICT')

    def test_preserved_review_retains_original_schema_and_original_exclusion(self):
        raw = self.fixture['review']['raw_reviews']
        before = digest(self.fixture)
        self.assertNotIn('proposal_reference_version', self.inputs)
        self.assertTrue(Draft202012Validator(owner.review_schema(self.inputs)).is_valid(raw))
        fy1 = next(row for row in self.fixture['review']['method_review_audit']
                   if row['method_id'] == 'FY1_EPS_MULTIPLE')
        self.assertEqual(fy1['state'], 'PROPOSAL_EXCLUDED')
        self.assertEqual(fy1['reasons'], ['valuation_method_basis_refs_unused'])
        self.assertEqual(digest(self.fixture), before)

    def test_fresh_business_schema_prevents_observed_basis_ref_failure(self):
        raw = self.fixture['review']['raw_reviews']
        validator = Draft202012Validator(owner.review_schema(self.fresh_reference_inputs()))
        self.assertFalse(validator.is_valid(raw))
        errors = list(validator.iter_errors(raw))
        self.assertTrue(errors)
        synthetic = deepcopy(raw)
        synthetic['FY1_EPS_MULTIPLE']['proposal']['basis_refs'] = []
        self.assertTrue(validator.is_valid(synthetic))
        # This is a schema counterfactual, not a repaired model acceptance.
        self.assertTrue(raw['FY1_EPS_MULTIPLE']['proposal']['basis_refs'])

    def test_only_fresh_business_basis_wire_changes_and_legitimate_declines_remain(self):
        old = owner.review_schema(self.inputs)
        fresh = owner.review_schema(self.fresh_reference_inputs())
        normalised = deepcopy(fresh)
        for family, node in normalised['properties'].items():
            for branch in node['anyOf'][0]['properties']['proposal']['anyOf']:
                if branch['properties']['basis'].get('const') == 'BUSINESS_JUDGMENT':
                    branch['properties']['basis_refs']['maxItems'] = 8
        self.assertEqual(old, normalised)
        raw = deepcopy(self.fixture['review']['raw_reviews'])
        raw['FY1_EPS_MULTIPLE'] = {'not_proposed': {
            'reason_code': 'INSUFFICIENT_EVIDENCE',
            'rationale': '지속 이익에 적합한 배수 가정의 근거가 부족하다.',
            'evidence_refs': [],
        }}
        self.assertTrue(Draft202012Validator(fresh).is_valid(raw))
        typed = owner._typed(self.inputs)
        self.assertEqual(
            proposal_schema(typed['subject'], typed['denominators'], include_reported_eps=False),
            proposal_schema(typed['subject'], typed['denominators'], include_reported_eps=False,
                            strict_business_basis_refs=True))


if __name__ == '__main__':
    unittest.main()
