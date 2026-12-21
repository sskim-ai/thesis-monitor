"""Shared cost limiter over SelectedRunLedger's existing file, not authorization.

This module has no app imports so the ordinary OHLCV service can use identical
code without importing a second app package. It never creates a journal, grants
Source rights or replaces the account Lane. The approved backend creates it.
"""
from copy import deepcopy
import asyncio
from datetime import datetime, timedelta, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re


def encoded(value):
    return json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(',',':'),allow_nan=False).encode()


def digest(value):
    return hashlib.sha256(encoded(value)).hexdigest()


def runtime_state():
    return dict(total=0,providers={},pending={},attempts={},stopped_providers=[],first_external_failure=None)


OPTIONAL_NEWS_429 = 'SELECTED_US_OPTIONAL_NEWS_429_V1'
OPTIONAL_NIGHT = 'SELECTED_US_OPTIONAL_NIGHT_V1'


class OptionalNightCollectionError(Exception):
    """An already recorded optional night request failed; stop this probe only."""
    def __init__(self, logical_request_id, physical_attempt_id):
        super().__init__('optional_night_collection_failed')
        self.logical_request_id = logical_request_id
        self.physical_attempt_id = physical_attempt_id


def optional_night_attempt(attempt, identity):
    scope = attempt.get('optional_night', {})
    child = identity.get('children', {}).get('us', {})
    return (identity.get('runtime_cap', {}).get('optional_night') == OPTIONAL_NIGHT
        and attempt.get('provider') == 'krx_night_futures' and attempt.get('market') == 'us'
        and attempt.get('subject') == '*' and attempt.get('phase') == 'SOURCE'
        and attempt.get('method') == 'GET' and attempt.get('owner') == 'SelectedSourceDispatcher'
        and attempt.get('generation') == child.get('generation')
        and re.fullmatch(r'night:KOSPI200:\d{4}-\d{2}-\d{2}', scope.get('logical_id', '')) is not None
        and scope.get('mandatory') is False and scope.get('operation') == 'fut_bydd_trd'
        and all(re.fullmatch('[a-f0-9]{64}', scope.get(k, ''))
                for k in ('plan_sha256', 'descriptor_sha256')))


def optional_night_result(attempt, identity):
    if not optional_night_attempt(attempt, identity):
        return False
    # Auth, cancellation, storage, budget and implementation errors retain the
    # normal whole-campaign stop. Only original HTTP/transport failures qualify.
    if attempt.get('outcome') == 'HTTP_RESPONSE':
        status = attempt.get('status')
        return type(status) is int and 400 <= status <= 599 and status not in (401, 403)
    return (attempt.get('outcome') == 'TRANSPORT_UNKNOWN'
        and attempt.get('error_type') in {'TransportError', 'TimeoutException', 'ConnectTimeout',
            'ReadTimeout', 'WriteTimeout', 'PoolTimeout', 'NetworkError', 'ConnectError',
            'ReadError', 'WriteError', 'CloseError', 'RemoteProtocolError', 'ProxyError', 'TimeoutError'})


def optional_news_attempt(attempt, identity):
    scope = attempt.get('optional_news', {})
    child = identity.get('children', {}).get('us', {})
    return (identity.get('runtime_cap', {}).get('optional_news_429') == OPTIONAL_NEWS_429
        and attempt.get('provider') == 'google_news_rss' and attempt.get('market') == 'us'
        and attempt.get('phase') == 'SOURCE' and attempt.get('method') == 'GET'
        and attempt.get('endpoint') == 'GOOGLE_NEWS_RSS'
        and attempt.get('owner') == 'SelectedSourceDispatcher'
        and attempt.get('generation') == child.get('generation')
        and attempt.get('subject') in child.get('subjects', ())
        and scope.get('logical_id') == 'events:' + attempt.get('subject', '')
        and scope.get('mandatory') is False and scope.get('operation') == 'news'
        and all(re.fullmatch('[a-f0-9]{64}', scope.get(k, ''))
                for k in ('plan_sha256', 'descriptor_sha256')))


def optional_news_result(attempt, identity):
    return (optional_news_attempt(attempt, identity)
        and attempt.get('outcome') == 'HTTP_RESPONSE' and attempt.get('status') == 429)


def _optional_financial_slot(slot, subject):
    return bool(re.fullmatch(rf'financial:{re.escape(subject)}:(?:filing1:report|capital:discovery|capital[12]:report)',
                             slot or ''))


def optional_dart_result(attempt, identity):
    subject = attempt.get('subject', '')
    slot = attempt.get('optional_dart')
    return (identity.get('plan_http_market') == 'kr' and attempt.get('market') == 'kr'
        and _optional_financial_slot(slot, subject)
        and attempt.get('provider') == 'opendart' and attempt.get('phase') == 'SOURCE'
        and attempt.get('method') == 'GET' and attempt.get('owner') == 'SelectedSourceDispatcher'
        and (attempt.get('outcome') == 'HTTP_RESPONSE' and attempt.get('status') in (404, 410)
            or attempt.get('outcome') == 'TRANSPORT_UNKNOWN'
            and attempt.get('error_type') in {'TimeoutError', 'TimeoutException', 'ReadTimeout'}))


def optional_sec_ttm_result(attempt, identity):
    slot, subject = attempt.get('optional_sec_ttm'), attempt.get('subject', '')
    return (identity.get('plan_http_market') == 'us' and attempt.get('market') == 'us'
        and bool(re.fullmatch(rf'financial:{re.escape(subject)}:ttm[123]:primary', slot or ''))
        and attempt.get('provider') == 'sec_edgar' and attempt.get('phase') == 'SOURCE'
        and attempt.get('method') == 'GET' and attempt.get('owner') == 'SelectedSourceDispatcher'
        and attempt.get('outcome') == 'HTTP_RESPONSE' and attempt.get('status') in (404, 410))


def optional_regular_night_result(attempt, identity):
    slot = attempt.get('optional_regular_kis_night', '')
    market = attempt.get('market')
    child = identity.get('children', {}).get(market, {})
    return (identity.get('runtime_cap', {}).get('optional_regular_kis_night') is True
        and identity.get('plan_http_market') == market and market in {'us', 'kr'}
        and attempt.get('generation') == child.get('generation') and attempt.get('subject') == '*'
        and attempt.get('phase') == 'SOURCE' and attempt.get('owner') == 'RegularKisNightSource'
        and (attempt.get('provider') == 'kis_night_rest' and slot.startswith('kis-night:')
             or attempt.get('provider') == 'krx_night_futures' and slot.startswith('kis-night-krx:'))
        and (attempt.get('outcome') == 'HTTP_RESPONSE' and type(attempt.get('status')) is int
             and 300 <= attempt['status'] <= 599
             or attempt.get('outcome') == 'TRANSPORT_UNKNOWN' and attempt.get('error_type') in {
                 'TimeoutError', 'TimeoutException', 'ConnectTimeout', 'ReadTimeout', 'WriteTimeout',
                 'PoolTimeout', 'TransportError', 'NetworkError', 'ConnectError', 'ReadError',
                 'WriteError', 'RemoteProtocolError', 'ProxyError', 'CloseError'}))


_RESEARCH_LOCAL_PROVIDERS = frozenset({'sec_edgar', 'opendart', 'fred', 'eia', 'ecos',
                                      'finnhub', 'google_news_rss', 'naver_news'})
_RESEARCH_TEMPORARY_HTTP = frozenset({408, 429, 500, 502, 503, 504})
_RESEARCH_TIMEOUTS = frozenset({'TimeoutError', 'ConnectTimeout', 'ReadTimeout', 'WriteTimeout', 'PoolTimeout'})


def research_provider_failure(attempt, identity):
    market = identity.get('plan_http_market')
    return (identity.get('runtime_cap', {}).get('isolate_exact_research_provider_failure') is True
        and identity.get('exact_research_limits', {}).get('max_http', 0) is None
        and not optional_sec_ttm_result(attempt, identity)
        and not (':capital' in (attempt.get('optional_dart') or '') and optional_dart_result(attempt, identity))
        and attempt.get('market') == market and attempt.get('phase') == 'SOURCE'
        and attempt.get('generation') == identity.get('children', {}).get(market, {}).get('generation')
        and attempt.get('owner') == 'SelectedSourceDispatcher'
        and attempt.get('provider') in _RESEARCH_LOCAL_PROVIDERS
        and bool(attempt.get('research_logical_slot')) and attempt.get('transport_entered') is True
        and (attempt.get('outcome') == 'HTTP_RESPONSE' and attempt.get('status') in _RESEARCH_TEMPORARY_HTTP
             or attempt.get('outcome') == 'TRANSPORT_UNKNOWN' and attempt.get('error_type') in _RESEARCH_TIMEOUTS))


def apply_plan_http_event(state, event, value, identity):
    """Replay the same frozen budget and pending Source slot in parent and worker."""
    market = identity['plan_http_market']
    if event == 'PLAN':
        budget = value['http_budget']
        caps = budget['providers']
        if (state.get('http_budget') is not None or state['total'] or value['market'] != market
                or not caps or set(caps) - set(identity['runtime_cap']['endpoints'])
                or any(type(n) is not int or n <= 0 for n in caps.values())
                or budget['total'] != sum(caps.values())):
            raise ValueError('PHYSICAL_FROZEN_BUDGET_INVALID_OR_ALREADY_BOUND')
        if limits := identity.get('exact_research_limits'):
            read = limits['identity_http']
            if (caps.keys() | read.keys()) - limits['providers'].keys():
                raise ValueError('exact_research_provider_or_physical_budget_exceeded')
            if limits['max_http'] is not None and (budget['total'] + sum(read.values()) > limits['max_http'] or any(
                    caps.get(provider, 0) + read.get(provider, 0) > limits['providers'].get(provider, 0)
                    for provider in caps.keys() | read.keys())):
                raise ValueError('exact_research_provider_or_physical_budget_exceeded')
        state.update(http_budget=budget, http_slots=value['http_slots'], http_plan=value['sha256'],
                     logical_provider=None)
    elif event == 'INTENT' and value['kind'] == 'HTTP':
        key = value['key']
        provider = value['provider']
        prefix = 'HTTP:' + market + ':'
        if (not state.get('http_budget') or value.get('market') != market or not key.startswith(prefix)
                or value['plan'] != state['http_plan'] or state.get('logical_provider')):
            raise ValueError('PHYSICAL_FROZEN_PLAN_SLOT_REQUIRED')
        slot = key[len(prefix):]
        if provider == 'kis':
            match = re.fullmatch(r'kis-wire:([1-9][0-9]*)', slot)
            allowed = match and int(match[1]) == state['providers'].get('kis', 0) + 1
        else:
            allowed = state['http_slots'].get(slot) == provider
        if (not allowed or provider in state.get('research_stopped_providers', ())
                or state['providers'].get(provider, 0) >= state['http_budget']['providers'].get(provider, 0)):
            raise ValueError('PHYSICAL_OUTSIDE_FROZEN_SOURCE_SLOTS')
        state['logical_provider'] = provider
        state['logical_slot'] = slot
    elif event == 'RESULT':
        state['logical_provider'] = None
        state['logical_slot'] = None


def _check_kiwoom_slot(state, provider, proof):
    if (provider != 'kiwoom' or not isinstance(proof, dict)
            or set(proof) != {'route', 'generation', 'sequence', 'physical_entered_monotonic'}
            or proof['route'] not in ('DIRECT', 'NATIVE_RPC')
            or not isinstance(proof['generation'], str) or not proof['generation'].strip()
            or type(proof['sequence']) is not int or proof['sequence'] < 1
            or type(proof['physical_entered_monotonic']) not in (int, float)
            or not 0 <= proof['physical_entered_monotonic'] < float('inf')):
        raise ValueError('PHYSICAL_KIWOOM_LANE_RECEIPT_INVALID')
    for attempt in state['attempts'].values():
        prior = attempt.get('kiwoom_lane')
        if (prior and prior['generation'] == proof['generation']
                and prior['sequence'] == proof['sequence']):
            raise ValueError('PHYSICAL_KIWOOM_LANE_RECEIPT_REUSED')


def apply_runtime_event(state,event,value,identity):
    if event=='PHYSICAL_INTENT':
        caps=identity['runtime_cap']
        provider=value['provider']
        key=value['attempt_id']
        if (market:=identity.get('fresh_timeout_retry_market')) and (
                value['market']!=market or value['phase']!='SOURCE'):
            raise ValueError('PHYSICAL_FRESH_TIMEOUT_RETRY_MARKET_SCOPE')
        if identity.get('plan_http_market'):
            if (not state.get('http_budget') or state.get('logical_provider') != provider
                    or value['market'] != identity['plan_http_market'] or value['phase'] != 'SOURCE'):
                raise ValueError('PHYSICAL_PENDING_PLAN_SLOT_REQUIRED')
            if value.get('optional_dart') and value['optional_dart'] != state.get('logical_slot'):
                raise ValueError('PHYSICAL_OPTIONAL_DART_SLOT_MISMATCH')
            if value.get('optional_sec_ttm') and value['optional_sec_ttm'] != state.get('logical_slot'):
                raise ValueError('PHYSICAL_OPTIONAL_SEC_TTM_SLOT_MISMATCH')
            if value.get('optional_regular_kis_night') and value['optional_regular_kis_night'] != state.get('logical_slot'):
                raise ValueError('PHYSICAL_OPTIONAL_REGULAR_NIGHT_SLOT_MISMATCH')
            max_http, provider_caps = state['http_budget']['total'], state['http_budget']['providers']
            if caps.get('isolate_exact_research_provider_failure') is True:
                value = {**value, 'research_logical_slot': state['logical_slot']}
            state['logical_provider'] = None
        else:
            max_http, provider_caps = identity['max_http'], identity['provider_caps']
        if (key in state['attempts'] or provider in state['stopped_providers']
                or (identity.get('staged_markets') and state['pending'])
                or state['first_external_failure'] is not None
                or state['total']>=max_http
                or state['providers'].get(provider,0)>=provider_caps.get(provider,0)):
            raise ValueError('CAP_EXHAUSTED_OR_ATTEMPT_ALREADY_USED')
        if value['generation']!=identity['children'][value['market']]['generation']:
            raise ValueError('PHYSICAL_CAMPAIGN_GENERATION_MISMATCH')
        state['total']+=1
        state['providers'][provider]=state['providers'].get(provider,0)+1
        state['attempts'][key]=value
        state['pending'][key]=value
    elif event=='PHYSICAL_DISPATCH':
        key=value['attempt_id']
        if key not in state['pending'] or state['pending'][key].get('transport_entered'):
            raise ValueError('PHYSICAL_DISPATCH_WITHOUT_NEW_INTENT')
        if 'kiwoom_lane' in value:
            proof = value['kiwoom_lane']
            # Repeat under the append lock, including on cold replay. Historical
            # dispatches without the optional proof remain readable.
            _check_kiwoom_slot(state, state['pending'][key]['provider'], proof)
            state['attempts'][key]['kiwoom_lane'] = proof
        state['pending'][key]['transport_entered']=True
        state['attempts'][key]['transport_entered']=True
    elif event=='PHYSICAL_RESULT':
        key=value['attempt_id']
        if key not in state['pending']:
            raise ValueError('PHYSICAL_RESULT_WITHOUT_PENDING_INTENT')
        provider=state['pending'].pop(key)['provider']
        state['attempts'][key]={**state['attempts'][key],**value}
        night_unavailable = optional_night_result(state['attempts'][key], identity)
        dart_unavailable = optional_dart_result(state['attempts'][key], identity)
        ttm_unavailable = optional_sec_ttm_result(state['attempts'][key], identity)
        regular_night_unavailable = optional_regular_night_result(state['attempts'][key], identity)
        isolated = research_provider_failure(state['attempts'][key], identity)
        if isolated and not optional_news_result(state['attempts'][key], identity):
            blocked = state.setdefault('research_stopped_providers', [])
            if provider not in blocked:
                blocked.append(provider)
        if (not optional_news_result(state['attempts'][key], identity)
                and not (night_unavailable or dart_unavailable or ttm_unavailable or regular_night_unavailable or isolated)
                and identity['runtime_cap'].get('stop_on_first_external_failure') and
                (value['outcome']=='TRANSPORT_UNKNOWN' or (value.get('status') or 0)>=400)):
            state['first_external_failure']=key
        if (night_unavailable or isolated or value.get('status') in (401,403,429)
                or (value['outcome']=='TRANSPORT_UNKNOWN' and not (dart_unavailable or ttm_unavailable or regular_night_unavailable))):
            if provider not in state['stopped_providers']:
                state['stopped_providers'].append(provider)
    else:
        raise ValueError('UNKNOWN_PHYSICAL_EVENT')


class RuntimeCap:
    def __init__(self,binding):
        self.path=Path(binding['path'])
        if (not self.path.is_absolute() or not self.path.is_file()
                or any(p.is_symlink() for p in (self.path,*self.path.parents))):
            raise ValueError('EXISTING_CAMPAIGN_JOURNAL_REQUIRED')
        self.pin=binding['identity_sha256']
        self._locked()

    def _locked(self,event=None,value=None):
        with os.fdopen(os.open(self.path,os.O_RDWR|os.O_APPEND|os.O_NOFOLLOW),'r+b') as stream:
            fcntl.flock(stream,fcntl.LOCK_EX)
            raw=stream.read()
            if not raw or not raw.endswith(b'\n'):
                raise ValueError('CAMPAIGN_JOURNAL_MISSING_OR_TORN')
            state=runtime_state()
            previous=None
            identity=None
            terminal=False
            capture_cutoff=None
            market_capture_cutoffs={}
            pending_markets=[]
            rendered_markets=set()
            frozen_plans={}
            closed_source=set()
            for sequence,line in enumerate(raw.splitlines()):
                row=json.loads(line)
                pin=row.pop('sha256')
                if identity is None:
                    identity=row['identity']
                    if digest(identity)!=self.pin:
                        raise ValueError('CAMPAIGN_JOURNAL_CHAIN_DRIFT')
                if (row['identity']!=identity
                        or row['sequence']!=sequence or row['previous']!=previous or digest(row)!=pin):
                    raise ValueError('CAMPAIGN_JOURNAL_CHAIN_DRIFT')
                if row['event'] in ('STOP','RENDER'):terminal=True
                if row['event']=='DB_INTENT':pending_markets=row['value'].get('markets',list(identity['children']))
                if row['event']=='REGISTRATION':
                    capture_cutoff=row['value']['receipt']['cutoff']
                    market_capture_cutoffs.update({m:capture_cutoff for m in pending_markets})
                if row['event']=='EXACT_RESEARCH_ADMITTED':
                    receipt = row['value']['receipt']
                    if identity.get('source_admission_sha256') != digest(receipt):
                        raise ValueError('EXACT_RESEARCH_CAMPAIGN_SOURCE_ADMISSION_MISMATCH')
                    market_capture_cutoffs[row['value']['market']] = receipt['cutoff']
                if identity.get('plan_http_market') and row['event'] in ('PLAN', 'INTENT', 'RESULT'):
                    apply_plan_http_event(state,row['event'],row['value'],identity)
                if row['event']=='PLAN':
                    frozen_plans[row['value']['market']]=row['value']['sha256']
                if row['event']=='CAPTURE':closed_source.add(row['value']['market'])
                if identity.get('staged_markets') and row['event'] in ('RENDER_MARKET','MARKET_FAILED'):
                    rendered_markets.add(row['value']['market'])
                    if rendered_markets==set(identity['children']):terminal=True
                if row['event'].startswith('PHYSICAL_'):
                    apply_runtime_event(state,row['event'],row['value'],identity)
                previous=pin
            if not identity.get('runtime_cap'):
                raise ValueError('RUNTIME_LIMITER_NOT_ENABLED')
            if event is None:
                state['terminal']=terminal
                return identity,state
            if event=='PHYSICAL_INTENT':
                if value.get('optional_news') and (not optional_news_attempt(value, identity)
                        or value['optional_news']['plan_sha256'] != frozen_plans.get(value['market'])):
                    raise ValueError('PHYSICAL_OPTIONAL_NEWS_FROZEN_PLAN_MISMATCH')
                if value.get('optional_night') and (not optional_night_attempt(value, identity)
                        or value['optional_night']['plan_sha256'] != frozen_plans.get(value['market'])):
                    raise ValueError('PHYSICAL_OPTIONAL_NIGHT_FROZEN_PLAN_MISMATCH')
                now=datetime.now(timezone.utc)
                if (terminal or not datetime.fromisoformat(identity['authorized_at'])<=now<
                        datetime.fromisoformat(identity['expires_at'])):
                    raise ValueError('CAMPAIGN_EXPIRED_OR_STOPPED')
                if identity.get('staged_markets'):
                    capture_cutoff=market_capture_cutoffs.get(value['market']) if value['phase']=='SOURCE' else None
                    if value['phase']=='SOURCE' and capture_cutoff is None:
                        raise ValueError('CAMPAIGN_CURRENT_MARKET_CAPTURE_REQUIRED')
                if (identity.get('fresh_timeout_retry_market') or identity.get('plan_http_market')) and (
                        value['market'] not in frozen_plans or value['market'] in closed_source):
                    raise ValueError('CAMPAIGN_FROZEN_OPEN_SOURCE_REQUIRED')
                if capture_cutoff:
                    at = datetime.fromisoformat(capture_cutoff)
                    if identity.get('source_admission_sha256'):
                        if now < at:
                            raise ValueError('EXACT_RESEARCH_SOURCE_CUTOFF_NOT_REACHED')
                    elif now >= at + timedelta(hours=1):
                        raise ValueError('CAMPAIGN_ORIGINAL_CAPTURE_WINDOW_EXPIRED')
                maximum=identity.get('wallclock_seconds_max')
                if maximum is not None and (now-datetime.fromisoformat(identity['authorized_at'])).total_seconds()>=maximum:
                    raise ValueError('CAMPAIGN_WALLCLOCK_EXHAUSTED')
            apply_runtime_event(state,event,value,identity)
            row=dict(identity=identity,sequence=sequence+1,previous=previous,event=event,value=value,
                recorded_at=datetime.now(timezone.utc).isoformat())
            row['sha256']=digest(row)
            stream.write(encoded(row)+b'\n')
            stream.flush()
            os.fsync(stream.fileno())
            return identity,state

    def state(self):
        return self._locked()[1]

    def require_current(self):
        identity,state=self._locked()
        now=datetime.now(timezone.utc)
        if state['terminal'] or state['first_external_failure'] is not None or not datetime.fromisoformat(identity['authorized_at'])<=now<datetime.fromisoformat(identity['expires_at']):
            raise ValueError('CAMPAIGN_EXPIRED_OR_STOPPED')
        return identity

    def reserve(self,*,provider,method,host,path,market,subject,phase,owner,
                request_sha256,attempt_id=None,optional_news=None,optional_night=None,optional_regular_kis_night=None):
        identity,state=self._locked()
        child=identity['children'].get(market,{})
        market_subjects = identity['runtime_cap'].get('market_subjects',{}).get(market,()) if phase=='SOURCE' else ()
        if subject not in (*child.get('subjects',()),*market_subjects,'*') or phase not in ('ONBOARDING','SOURCE'):
            raise ValueError('PHYSICAL_SUBJECT_OR_PHASE_OUTSIDE_CAMPAIGN')
        matches=[rule for rule in identity['runtime_cap']['endpoints'].get(provider,())
            if method in rule['methods'] and host==rule['host'] and path.startswith(rule['prefix'])]
        if not matches:
            raise ValueError('PHYSICAL_ENDPOINT_OUTSIDE_CAMPAIGN')
        rule=max(matches,key=lambda r:len(r['prefix']))
        if not re.fullmatch('[A-Za-z0-9_.:-]{1,100}',owner):
            raise ValueError('PHYSICAL_OWNER_LABEL_INVALID')
        key=attempt_id or digest([identity['master_id'],child['generation'],phase,subject,provider,request_sha256])
        value=dict(attempt_id=key,campaign_id=identity['master_id'],generation=child['generation'],
            provider=provider,endpoint=rule['endpoint'],method=method,subject=subject,market=market,
            phase=phase,owner=owner,worker_pid=os.getpid(),timestamp=datetime.now(timezone.utc).isoformat(),
            request_sha256=request_sha256)
        if optional_news is not None:
            value['optional_news'] = deepcopy(optional_news)
        if optional_night is not None:
            value['optional_night'] = deepcopy(optional_night)
        if optional_regular_kis_night is not None:
            value['optional_regular_kis_night'] = optional_regular_kis_night
        if identity.get('plan_http_market') and provider == 'opendart':
            slot = state.get('logical_slot') or ''
            document_slot = bool(re.fullmatch(rf'financial:{re.escape(subject)}:(?:filing1|capital[12]):report', slot))
            capital_index = slot == f'financial:{subject}:capital:discovery'
            if path.startswith('/api/document.xml') or document_slot or capital_index or slot.endswith(':filing1:report'):
                if (not (document_slot or capital_index) or method != 'GET' or host != 'opendart.fss.or.kr'
                        or path != ('/api/list.json' if capital_index else '/api/document.xml')
                        or market != 'kr' or phase != 'SOURCE'
                        or subject not in child.get('subjects', ()) or owner != 'SelectedSourceDispatcher'):
                    raise ValueError('PHYSICAL_OPTIONAL_DART_ROUTE_MISMATCH')
                value['optional_dart'] = slot
        if identity.get('plan_http_market') == 'us' and provider == 'sec_edgar':
            slot = state.get('logical_slot') or ''
            if re.fullmatch(r'financial:[^:]+:ttm[123]:primary', slot):
                if (not re.fullmatch(rf'financial:{re.escape(subject)}:ttm[123]:primary', slot)
                        or method != 'GET' or host != 'www.sec.gov'
                        or not re.fullmatch(r'/Archives/edgar/data/\d+/\d{18}/[A-Za-z0-9_.-]+', path)
                        or market != 'us' or phase != 'SOURCE' or subject not in child.get('subjects', ())
                        or owner != 'SelectedSourceDispatcher'):
                    raise ValueError('PHYSICAL_OPTIONAL_SEC_TTM_ROUTE_MISMATCH')
                value['optional_sec_ttm'] = slot
        self._locked('PHYSICAL_INTENT',value)
        return key

    def finish(self,key,*,status=None,error=None):
        value=dict(attempt_id=key,status=status,outcome='TRANSPORT_UNKNOWN' if error else 'HTTP_RESPONSE')
        if error:value['error_type']=type(error).__name__
        self._locked('PHYSICAL_RESULT',value)

    def dispatched(self,key,*,kiwoom_lane=None):
        self._locked('PHYSICAL_DISPATCH',dict(attempt_id=key, **(
            {'kiwoom_lane':kiwoom_lane} if kiwoom_lane is not None else {})))


_SECRET=re.compile(r'key|secret|token|authorization|password|cookie',re.I)


def public_fingerprint(*,method,endpoint,query=(),body=None,api_id=None):
    def clean(value):
        if isinstance(value,dict):
            return {k:clean(v) for k,v in value.items() if not _SECRET.search(k)}
        if isinstance(value,list):return [clean(v) for v in value]
        return value
    return digest(dict(method=method,endpoint=endpoint,
        query=sorted((k,v) for k,v in query if not _SECRET.search(k)),body=clean(body),api_id=api_id))


def reserve_request(cap,request,*,provider,market,subject,phase,owner,optional_news=None,optional_night=None,
                    optional_regular_kis_night=None):
    try:body=json.loads(request.content) if request.content else None
    except (ValueError,RuntimeError):body=None
    # ECOS credentials can be in the path; record only the approved endpoint label.
    identity,_=cap._locked()
    rules=[r for r in identity['runtime_cap']['endpoints'].get(provider,())
        if request.url.host==r['host'] and request.url.path.startswith(r['prefix'])]
    if (request.url.scheme!='https' or not any((request.url.port or 443) in r.get('ports',[443]) for r in rules)):
        raise ValueError('PHYSICAL_TLS_OR_PORT_OUTSIDE_CAMPAIGN')
    if identity.get('plan_http_market') and provider == 'opendart' and request.url.path == '/api/document.xml':
        params = request.url.params
        if (sorted(key for key, _ in params.multi_items()) != ['crtfc_key', 'rcept_no']
                or not params.get('crtfc_key') or not re.fullmatch('[0-9]{14}', params.get('rcept_no', ''))):
            raise ValueError('PHYSICAL_OPTIONAL_DART_RECEIPT_REQUIRED')
    if optional_night is not None:
        day = optional_night.get('logical_id', '').removeprefix('night:KOSPI200:').replace('-', '')
        if (provider != 'krx_night_futures' or request.method != 'GET'
                or request.url.host != 'data-dbg.krx.co.kr'
                or request.url.path != '/svc/apis/drv/fut_bydd_trd'
                or request.url.params.multi_items() != [('basDd', day)]):
            raise ValueError('PHYSICAL_OPTIONAL_NIGHT_ROUTE_MISMATCH')
    endpoint=max(rules,key=lambda r:len(r['prefix']))['endpoint'] if rules else 'UNAPPROVED'
    route=endpoint if any(r.get('path_contains_credentials') for r in rules) else endpoint+':'+request.url.path
    if provider == 'ecos' and request.url.path.startswith('/api/StatisticSearch/'):
        # The API key occupies exactly one path component. Keep only the public
        # table/date/item identity so different currencies are separate attempts;
        # a repeated request for the same currency still has the same identity.
        public = re.fullmatch(r'/api/StatisticSearch/[^/]+/(json/kr/1/100/731Y001/D/'
                              r'\d{8}/\d{8}/(?:0000002|0000003))', request.url.path)
        if public is None:
            raise ValueError('PHYSICAL_ECOS_PUBLIC_ROUTE_REQUIRED')
        route = endpoint + ':/api/StatisticSearch/[REDACTED]/' + public[1]
    cursor=digest(request.headers.get('next-key',''))
    fingerprint=public_fingerprint(method=request.method,endpoint=route,query=request.url.params.multi_items(),
        body=body,api_id=[request.headers.get('api-id') or request.headers.get('tr_id'),cursor])
    return cap.reserve(provider=provider,method=request.method,host=request.url.host,path=request.url.path,
        market=market,subject=subject,phase=phase,owner=owner,request_sha256=fingerprint,
        optional_news=optional_news,optional_night=optional_night,
        optional_regular_kis_night=optional_regular_kis_night)


def provider_for_request(cap,request,*,kiwoom_lane=None):
    identity,state=cap._locked()
    matches={provider for provider,rules in identity['runtime_cap']['endpoints'].items()
        for rule in rules if request.method in rule['methods'] and request.url.host==rule['host']
        and request.url.path.startswith(rule['prefix'])}
    if len(matches)!=1:
        raise ValueError('PHYSICAL_ENDPOINT_PROVIDER_UNBOUND')
    provider = matches.pop()
    # Use the existing read before reservation. A known invalid slot must
    # neither consume a physical attempt nor invent a transport failure.
    if kiwoom_lane is not None:
        _check_kiwoom_slot(state, provider, kiwoom_lane)
    return provider


class _TransportMixin:
    def _setup(self,*,binding,market,subject,phase,owner,inner):
        self.cap=RuntimeCap(binding)
        self.context=dict(market=market,subject=subject,phase=phase,owner=owner)
        self.inner=inner


# Shared code is imported in each service's own app namespace; never co-import
# Thesis Monitor and ohlcv-analyst app packages into one process.
import httpx


class MeteredAsyncTransport(_TransportMixin,httpx.AsyncBaseTransport):
    def __init__(self,*,binding,market,subject='*',phase='ONBOARDING',owner='OriginalProvider',inner=None,
                 optional_news=None,optional_night=None):
        self._setup(binding=binding,market=market,subject=subject,phase=phase,owner=owner,
            inner=inner if inner is not None else httpx.AsyncHTTPTransport(retries=0))
        if optional_news is not None:
            self.context['optional_news'] = optional_news
        if optional_night is not None:
            self.context['optional_night'] = optional_night

    async def handle_async_request(self,request,*,kiwoom_lane=None):
        provider=provider_for_request(self.cap,request,kiwoom_lane=kiwoom_lane)
        if (provider == 'kiwoom' and self.context['owner'] == 'SelectedSourceDispatcher'
                and kiwoom_lane is None):
            raise ValueError('PHYSICAL_KIWOOM_LANE_RECEIPT_REQUIRED')
        key=reserve_request(self.cap,request,provider=provider,**self.context)
        try:
            if kiwoom_lane is None:
                self.cap.dispatched(key)
            else:
                self.cap.dispatched(key,kiwoom_lane=kiwoom_lane)
            response=await self.inner.handle_async_request(request)
            await response.aread()
        except BaseException as exc:
            deadline = request.extensions.get('_thesis_optional_source_timeout')
            timed_out = (deadline is not None
                and isinstance(exc, asyncio.CancelledError)
                and isinstance(deadline, asyncio.Timeout) and deadline.expired())
            self.cap.finish(key,error=TimeoutError() if timed_out else exc)
            raise
        self.cap.finish(key,status=response.status_code)
        return response

    async def aclose(self):
        pass  # The campaign owns its shared underlying transport lifetime.


class MeteredSyncTransport(_TransportMixin,httpx.BaseTransport):
    def __init__(self,*,binding,market,subject='*',phase='SOURCE',owner='OriginalWorker',inner=None):
        self._setup(binding=binding,market=market,subject=subject,phase=phase,owner=owner,
            inner=inner if inner is not None else httpx.HTTPTransport(retries=0))

    def handle_request(self,request):
        provider=provider_for_request(self.cap,request)
        key=reserve_request(self.cap,request,provider=provider,**self.context)
        try:
            self.cap.dispatched(key)
            response=self.inner.handle_request(request)
            response.read()
        except BaseException as exc:
            self.cap.finish(key,error=exc)
            raise
        self.cap.finish(key,status=response.status_code)
        return response

    def close(self):
        self.inner.close()


class CampaignOhlcvTransport(httpx.AsyncBaseTransport):
    """An internal service GET is not charged as an external Kiwoom POST."""
    def __init__(self,*,binding,market,subject,phase='ONBOARDING',inner=None):
        self.binding=deepcopy(binding)
        self.cap=RuntimeCap(binding)
        self.market,self.subject,self.phase=market,subject,phase
        self.inner=inner if inner is not None else httpx.AsyncHTTPTransport(retries=0)
        self._service_checked=False

    def require_binding(self,ledger,ticker):
        if ledger.worker_binding()!=self.binding or ticker!=self.subject:
            raise ValueError('OHLCV_CAMPAIGN_BINDING_CHANGED')

    async def handle_async_request(self,request):
        if (request.method!='GET' or request.url.path!='/ohlcv'
                or request.url.host not in ('127.0.0.1','localhost','::1')
                or request.url.params.get('symbol')!=self.subject):
            raise ValueError('OHLCV_ORDINARY_LOCAL_CAMPAIGN_ROUTE_REQUIRED')
        # Validate the existing durable journal before asking the local service.
        identity=self.cap.require_current()
        allowed=identity['children'][self.market]['subjects']
        if self.phase=='SOURCE':
            allowed=[*allowed,*identity['runtime_cap'].get('market_subjects',{}).get(self.market,())]
        if self.subject not in allowed:
            raise ValueError('OHLCV_SUBJECT_OUTSIDE_CAMPAIGN')
        if not self._service_checked:
            probe=httpx.Request('OPTIONS',request.url.copy_with(query=None),headers=request.headers)
            support=await self.inner.handle_async_request(probe)
            await support.aread()
            if support.status_code!=200 or support.json().get('campaign_budget_protocol')!='selected-run-physical-cap-v1':
                raise ValueError('PHYSICAL_EGRESS_NOT_METERED_SERVICE_NOT_PREPARED')
            self._service_checked=True
        request.headers['X-Campaign-Budget']=json.dumps(dict(binding=self.binding,
            market=self.market,subject=self.subject,phase=self.phase),separators=(',',':'))
        request.headers['X-Research-Run']='campaign_'+digest([self.binding,self.subject,self.phase])[:40]
        request.headers['X-Research-Remaining-Max']='44'
        return await self.inner.handle_async_request(request)

    async def aclose(self):
        pass
