from email.message import Message
from types import SimpleNamespace

import pytest

from app.services.filing_per_share import _preferred_absence
from app.services.official_security_identity_service import parse_sec_cover_page_identity
from scripts import opendart_revenue_pilot as pilot


CIK = '0000000042'


def _context(id_, axis=None, member='g:CommonStockMember'):
    segment = f'<x:segment><d:explicitMember dimension="{axis}">{member}</d:explicitMember></x:segment>' if axis else ''
    return (f'<x:context id="{id_}"><x:entity><x:identifier scheme="http://www.sec.gov/CIK">{CIK}</x:identifier>'
            f'{segment}</x:entity><x:period><x:instant>2026-09-30</x:instant></x:period></x:context>')


def _facts(c, **kwargs):
    return ''.join(f'<ix:nonNumeric contextRef="{c}" name="dei:{k}">{v}</ix:nonNumeric>' for k,v in kwargs.items())


def _parse(*, title='Common Shares, $0.10 par value', target='shares', extra='', member='g:CommonStockMember'):
    start = ('<html xmlns:ix="http://www.xbrl.org/2013/inlineXBRL" xmlns:x="http://www.xbrl.org/2003/instance" '
             'xmlns:d="http://xbrl.org/2006/xbrldi" xmlns:g="http://fasb.org/us-gaap/2026" '
             'xmlns:dei="http://xbrl.sec.gov/dei/2026">')
    raw = (start + _context('issuer') + _context('subsidiary','dei:LegalEntityAxis')
        + _context('shares','g:StatementClassOfStockAxis',member)
        + _facts('issuer',EntityCentralIndexKey=CIK,EntityRegistrantName='Issuer',DocumentType='10-Q',
                 EntityIncorporationStateCountryCode='Maryland')
        + _facts('subsidiary',EntityCentralIndexKey='0000000123',EntityRegistrantName='Subsidiary')
        + _facts(target,Security12bTitle=title,TradingSymbol='ABC',SecurityExchangeName='NYSE') + extra + '</html>')
    return parse_sec_cover_page_identity(raw,ticker='ABC',cik=CIK,source_form='10-Q',
        source_url='https://www.sec.gov/Archives/example',filing_accession='0000000042-26-000001',filing_date='2026-11-12')


def test_joint_cover_connects_main_registrant_and_same_issuer_stock_class():
    evidence = _parse()
    assert (evidence.issuer_name,evidence.cik,evidence.security_type)==('Issuer',CIK,'common_stock')


@pytest.mark.parametrize('changes',[
    {'target':'subsidiary'},
    {'title':'Common Shares Units'},
    {'title':'Depositary Shares representing Common Shares, $0.10 par value'},
    {'member':'g:SeriesFPreferredStockMember'},
    {'extra':_facts('shares',EntityCentralIndexKey='0000000123')},
    {'extra':_facts('issuer',EntityRegistrantName='Another parent')},
    {'target':'subsidiary','extra':_facts('shares',TradingSymbol='ABC',SecurityExchangeName='NYSE')},
    {'extra':_context('other','g:StatementClassOfStockAxis','g:CommonClassBMember')
        + _facts('other',Security12bTitle='Common Shares, $0.10 par value',TradingSymbol='ABC',SecurityExchangeName='NYSE')},
])
def test_joint_cover_never_merges_subsidiary_or_competing_identity(changes):
    with pytest.raises(ValueError,match='official_cover_|official_security_type_not_supported'):
        _parse(**changes)


def _zero(concept='PreferredStockSharesIssued',**changes):
    return dict(dict(concept=concept,value=0,unit='shares',sign='',precision=None,decimals='INF',
                format=('http://www.xbrl.org/inlineXBRL/transformation/2020-02-12','fixed-zero'),
                literal='none',dims=(),context_id='issuer',cell='p-1'),**changes)


@pytest.mark.parametrize('changes,accepted',[
    ({},True),({'decimals':'-6'},False),({'dims':('class',)},False),({'value':None},False),
])
def test_exact_issued_amount_only_after_instant_and_aggregate_checks(changes,accepted):
    result=_preferred_absence([_zero(**changes)],'issuer')
    assert result[0] is accepted
    if accepted:
        assert result[1:] == (['p-1'],'PreferredStockSharesIssued')


def test_issued_or_outstanding_proofs_keep_their_actual_concept_and_claim_limits():
    issued=_zero()
    assert _preferred_absence([_zero('PreferredStockSharesOutstanding')],'issuer')[2]=='PreferredStockSharesOutstanding'
    assert not _preferred_absence([_zero('PreferredStockSharesAuthorized')],'issuer')[0]
    assert not _preferred_absence([issued,_zero('PreferredStockSharesOutstanding',value=10)],'issuer')[0]
    assert not _preferred_absence([issued,_zero('PreferredStockValue',value=1)],'issuer')[0]
    assert not _preferred_absence([issued],'issuer',preferred_listing=True)[0]


@pytest.mark.parametrize('case,expected,stage,status',[
    ('descriptor','REQUEST_DESCRIPTOR_DRIFT','REQUEST_VALIDATION',None),
    ('network','TRANSIENT_TRANSPORT_FAILURE','CONNECT_AND_SEND',None),
    ('mime','RESPONSE_CONTENT_TYPE_DENIED','RESPONSE_HEADERS',200),
    ('body','TRANSIENT_TRANSPORT_FAILURE','RESPONSE_BODY',200),
    ('ok',None,'RESPONSE_COMPLETE',200),
])
def test_child_keeps_only_observed_diagnostics(monkeypatch,case,expected,stage,status):
    params={'rcept_no':'20261113001008'}
    descriptor=pilot.request_contract('document.xml')
    request=pilot.public_request_identity('document.xml',params,descriptor)
    header=Message()
    header['Content-Type']='text/plain' if case=='mime' else 'application/zip'
    def send(*a,**k):
        if case=='network':
            raise ConnectionError('never record free text')
    def body(_):
        if case=='body':
            raise TimeoutError('never record free text')
        return b''
    conn=SimpleNamespace(request=send,close=lambda:None,set_debuglevel=lambda _:None,
                         getresponse=lambda:SimpleNamespace(headers=header,status=200,read1=body))
    monkeypatch.setattr(pilot.os,'dup2',lambda *a:None)
    monkeypatch.setattr(pilot.http.client,'HTTPSConnection',lambda *a,**k:conn)
    out=[]
    pipe=SimpleNamespace(send=out.append,close=lambda:None)
    pilot._transport_worker(pipe,'document.xml',params,'test-secret',1,
                            frozen_request={} if case=='descriptor' else request)
    reply,=out
    assert (reply['error'],reply['observation_stage'],reply.get('http_status'))==(expected,stage,status)
    assert 'free text' not in str(reply)
    if status is not None:
        assert reply['public_request_sha256']==pilot.contract_digest(request)
        assert reply['content_type']==('UNRECOGNIZED_NOT_LOGGED' if case=='mime' else 'application/zip')
