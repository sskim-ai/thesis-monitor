from app.services.dart_business_report import _text_candidate
from app.services.reported_filing_context import _FilingDocument


def test_form_instruction_does_not_replace_operating_downside():
    parser = _FilingDocument()
    boilerplate = ('Section II must also be completed by a listed issuer where it has made a repurchase '
                   'of shares which is discloseable under applicable listing rules.')
    downside = 'Revenue declined due to lower shipments under our largest customer contract.'
    plan = 'A Participant shall have no rights by reason of an increase in dividends or a subdivision of shares.'
    parser.feed(f'<p>{boilerplate}</p><p>{plan}</p><p>{downside}</p>')
    parser.close()
    assert list(parser.excerpts) == [downside]


def test_dart_missing_segment_disclosure_and_generic_fx_do_not_take_a_driver_slot():
    def selected(sentence):
        return _text_candidate(sentence, '영업부문', 'consolidated', 2, '')
    assert not selected('보고부문별 부채는 최고영업의사결정자에게 정기적으로 제공되지 않음에 따라 보고부문별로 별도 공시하지 않습니다.')
    assert not selected('연결회사는 국제적으로 영업활동을 영위하고 있어 외환위험, 특히 주로 달러화와 관련된 환율변동위험에 노출되어 있습니다.')
    assert selected('원재료 가격과 환율 변동으로 원가율이 상승하여 영업이익이 감소했습니다.')
