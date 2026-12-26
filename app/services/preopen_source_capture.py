"""Keep the existing opening HTTP evidence without another provider request."""

import json
from pathlib import Path
from urllib.parse import quote, quote_plus, unquote

from app.services.research_artifact_budget import plain_path
from app.services.unified_run_artifacts import durable_bytes, sanitized, sha256_bytes
from app.services.unified_snapshot_contract import digest, encoded


_PUBLIC_PARAMS = {
    'symbol', 'count', 'market', 'periods', 'include_indicators', 'indicator_limit', 'adjusted',
    'query', 'q', 'display', 'sort', 'start',
    'series_id', 'file_type', 'sort_order', 'limit', 'observation_end', 'corp_code', 'bgn_de', 'end_de',
    'page_no', 'page_count', 'last_reprt_at', 'pblntf_ty', 'hl', 'gl', 'ceid', 'basDd',
    'FID_COND_MRKT_DIV_CODE', 'FID_INPUT_ISCD', 'FID_INPUT_HOUR_1', 'EXCD', 'TDAY', 'SYMB',
}
_SETTING_SECRETS = (
    'ecos_api_key', 'fred_api_key', 'opendart_api_key', 'naver_client_id', 'naver_client_secret',
    'ohlcv_api_key', 'action_api_key', 'sec_user_agent', 'krx_open_api_key',
)
_PUBLIC_RESPONSE_HEADERS = ('content-type', 'date', 'retry-after')


class OpeningSourceCapture:
    def __init__(self, directory, *, clock, settings):
        self.directory = Path(directory)
        self.clock = clock
        values = (getattr(settings, field, None) for field in _SETTING_SECRETS)
        self.secrets = tuple({variant for s in values if s for variant in (s, quote(s, safe=''), quote_plus(s))})
        self.scope = {}
        self.active = {}
        self.receipts = []
        self.hooks = {'request': [self.request], 'response': [self.response]}

    def protect_secrets(self, *values):
        # KIS credentials are SecretStrs and the shared token is known only at dispatch.
        # Apply the same retention filter to these values; never record headers.
        self.secrets = tuple(set(self.secrets) | {
            variant for value in values if isinstance(value, str) and value
            for variant in (value, quote(value, safe=''), quote_plus(value))
        })

    async def request(self, request):
        url = request.url
        path = unquote(url.path)
        if url.host == 'ecos.bok.or.kr':
            # ECOS embeds its credential in the third path component.
            parts = path.split('/')
            if len(parts) > 3 and parts[1] == 'api':
                parts[3] = '[REDACTED]'
                path = '/'.join(parts)
        fields = dict(method=request.method, host=url.host, path=path,
                      params=[(name, value if name in _PUBLIC_PARAMS else '[REDACTED]')
                              for name, value in url.params.multi_items()])
        self.active[id(request)] = dict(self.scope, request=sanitized(fields, self.secrets),
                                        requested_at=self.clock().isoformat(), body_status='NOT_RECEIVED')

    async def response(self, response):
        receipt = self.active[id(response.request)]
        public_headers = {key: response.headers[key] for key in _PUBLIC_RESPONSE_HEADERS
                          if key in response.headers}
        receipt.update(http_status=response.status_code, headers_received_at=self.clock().isoformat(),
                       response_headers=sanitized(public_headers, self.secrets),
                       body_status='HEADERS_ONLY')
        limit = response.request.extensions.get('opening_body_limit')
        if limit is None:
            body = await response.aread()
        else:
            if response.headers.get('content-encoding', 'identity').lower() != 'identity':
                receipt['body_status'] = 'BODY_ENCODING_UNSUPPORTED'
                return
            buffered = bytearray()
            async for chunk in response.aiter_bytes(chunk_size=65536):
                if len(buffered) + len(chunk) > limit:
                    receipt['body_status'] = 'BODY_SIZE_LIMIT_EXCEEDED'
                    return
                buffered.extend(chunk)
            body = bytes(buffered)
        receipt.update(received_at=self.clock().isoformat(), raw_sha256=sha256_bytes(body), raw_bytes=len(body))
        if not self._safe_body(body):
            receipt['body_status'] = 'WITHHELD_SENSITIVE_CONTENT'
            return
        name = 'body-' + receipt['raw_sha256'] + '.bin'
        receipt['body_status'] = 'BODY_WRITE_FAILED'
        if self._write(name, body):
            receipt.update(body_path='source/' + name, body_status='RETAINED')

    def _safe_body(self, body):
        try:
            text = body.decode('utf-8')
        except UnicodeDecodeError:
            return False
        if sanitized(text, self.secrets) != text:
            return False
        try:
            structured = json.loads(text)
        except (RecursionError, OverflowError):
            return False
        except ValueError:
            return True
        try:
            return sanitized(structured, self.secrets) == structured
        except RecursionError:
            return False

    def start(self, scope):
        self.scope = scope

    def finish(self, outcome):
        references, attempts = [], []
        for receipt in self.active.values():
            receipt['read_outcome'] = outcome
            sha = digest(receipt)
            name = 'receipt-' + sha + '.json'
            attempt = {key: receipt[key] for key in ('requested_at', 'headers_received_at', 'received_at',
                'http_status', 'raw_sha256', 'raw_bytes', 'body_status', 'body_path') if key in receipt}
            attempt.update(request_sha256=digest(receipt['request']), read_outcome=outcome,
                           receipt_status='RECEIPT_WRITE_FAILED')
            if self._write(name, encoded(receipt) + b'\n'):
                reference = dict(receipt_sha256=sha, receipt_path='source/' + name)
                references.append(reference)
                self.receipts.append(reference)
                attempt.update(reference, receipt_status='RETAINED')
            attempts.append(attempt)
        self.active.clear()
        self.scope = {}
        summary = dict(status='ATTEMPTED' if attempts else 'NO_REQUEST', attempts=attempts)
        return references, summary

    def _write(self, name, body):
        try:
            path = plain_path(self.directory / name)
            try:
                durable_bytes(path, body, exclusive=True)
            except FileExistsError:
                return path.read_bytes() == body
            return True
        except (OSError, ValueError):
            return False
