"""HTTP adapter used only by the opted-in, whole-plan-admitted collector."""
import json

import httpx

from app.services.sealed_fresh_dispatch import consume_bound_result, wire_identity
from app.services.sealed_response_binding import SlotNotSelected
from app.services.unified_live_source_transport import SourceSafetyStop
from app.services.unified_run_artifacts import sha256_bytes


class CapturedFragment:
    def __init__(self, descriptor):
        self.identity = (descriptor.normalizer, descriptor.owner_sha256)
        self.descriptor = descriptor

    def __call__(self, raw):
        if not raw:
            raise ValueError('empty_source_fragment')
        if self.descriptor.provider == 'kiwoom':
            payload = json.loads(raw)
            if not isinstance(payload, dict) or str(payload.get('return_code', '0')) not in {'0', ''}:
                raise ValueError('kiwoom_source_status_denied')
        return dict(value={'bytes': len(raw), 'source_fact_qualified': False},
            source_period='SOURCE_FRAGMENT_PENDING_NATIVE_OWNER', consumer_complete=True)


class SealedSourceTransport(httpx.AsyncBaseTransport):
    """No client retry or implicit provider routing; native owners parse results."""
    def __init__(self, dispatcher, inner, *, providers):
        self.dispatcher, self.inner, self.providers = dispatcher, inner, frozenset(providers)
        self.auth_request_hash = None
        self.auth_reuses = 0

    async def handle_async_request(self, request, *, native_kiwoom_pid=None):
        run = self.dispatcher
        if run.halted:
            raise SourceSafetyStop('systemic_stop_latched')
        public = wire_identity(request, run.secrets)
        public_request = json.loads(public)
        public_route = httpx.URL(public_request['url'])
        auth = str(request.url) == 'https://api.kiwoom.com/oauth2/token'
        if auth and run.credential_response is not None:
            if public != self.auth_request_hash:
                raise SourceSafetyStop('credential_reuse_identity_mismatch')
            self.auth_reuses += 1
            return httpx.Response(200, content=run.credential_response.content, request=request)
        matches = []
        for d in run.plan.descriptors:
            if d.provider not in self.providers or d.logical_request_id in run.used:
                continue
            template = json.loads(d.request_json)
            route = httpx.URL(template['url'])
            if (template['method'], route.host, route.path) != (
                    public_request['method'], public_route.host, public_route.path):
                continue
            if request.method == 'POST':
                body, planned = json.loads(request.content), json.loads(template['body'])
                if (dict(template['headers']).get('api-id') != request.headers.get('api-id')
                        or planned.get('stk_cd') != body.get('stk_cd')):
                    continue
            if d.response_binding and any(k not in run.results for k in d.response_binding.parents):
                continue
            try:
                resolved, _, _ = run.resolve(d.logical_request_id)
            except SlotNotSelected:
                continue
            if resolved == public:
                matches.append(d)
        if len(matches) != 1:
            reject=getattr(run,'reject_unbound_wire',None)
            if reject is not None:
                await reject()
            raise SourceSafetyStop('native_request_not_unique_sealed_slot')
        d = matches[0]
        options = {}
        if native_kiwoom_pid is not None:
            if (run.plan.contract != 'selected-original-source-request-plan-v1' or d.provider != 'kiwoom'
                    or type(native_kiwoom_pid) is not int or native_kiwoom_pid <= 0):
                raise SourceSafetyStop('selected_native_kiwoom_origin_invalid')
            options['native_kiwoom_pid'] = native_kiwoom_pid
        if (run.plan.contract == 'selected-original-source-request-plan-v1' and d.market == 'us'
                and d.consumer_role == 'us_market:' + d.subject and d.endpoint_operation == 'usa06012'):
            origins = [r for p in run.plan.descriptors if p.page_ordinal == d.page_ordinal
                       and p.consumer_role == f'stock:us:{d.subject}:adjusted_daily'
                       and (r := run.results.get(p.logical_request_id)) and r['status'] == 'PASS'
                       and r.get('resolved_request_sha256') == sha256_bytes(public.encode())]
            if len(origins) > 1:
                raise SourceSafetyStop('selected_us_market_reuse_ambiguous')
            if origins:
                options['reuse_us_market_origin'] = dict(logical_id=origins[0]['logical_request_id'],
                                                        receipt_sha256=origins[0]['receipt_sha256'])
        final = await run.execute(d.logical_request_id, request, transport=self.inner, normalize=CapturedFragment(d), **options)
        if final['status'] != 'PASS':
            last = final['attempts'][-1]
            # Returning an invented 502 would erase an owner's original failure.
            if last['status'] is None:
                raise httpx.TransportError('sealed_transport_failed', request=request)
            raw = (run.root / last['artifact']).read_bytes() if last.get('artifact') else b''
            return httpx.Response(last['status'], content=raw, request=request)
        consume_bound_result(root=run.root, plan=run.plan, logical_id=d.logical_request_id,
                             receipt_sha256=final['receipt_sha256'])
        if auth:
            self.auth_request_hash = public
            raw = run.credential_response.content
        else:
            raw = (run.root / d.raw_path).read_bytes()
        return httpx.Response(200, content=raw, headers=final['response_headers'], request=request)

    async def aclose(self):
        # Native providers own short-lived clients; the run owns the one transport.
        pass

    async def shutdown(self):
        await self.inner.aclose()
