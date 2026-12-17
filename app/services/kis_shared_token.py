"""Local KIS REST token custody shared by the existing, serialized live jobs.

Only the provider's token, its verified expiry and last auth attempt are kept
here. This is private runtime state, never Source evidence or a report. The
existing pair lease owns network serialization; readers never issue a token.
"""
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import tempfile
from zoneinfo import ZoneInfo

ORIGIN = 'https://openapi.koreainvestment.com:9443'
TOKEN_EXPIRED = 'KIS_TOKEN_EXPIRED'
_INTERVAL = 60
_MARGIN = timedelta(seconds=30)
_TOKEN = re.compile(r'[A-Za-z0-9._~+/-]{8,2048}={0,2}')


def _time(value):
    value = datetime.fromisoformat(value) if isinstance(value, str) else value
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError('KIS_TOKEN_TIME_REQUIRED')
    return value.astimezone(timezone.utc)


def expiry(payload, received_at):
    """Use the provider's actual lifetime, with the earlier limit if both exist."""
    received = _time(received_at)
    limits = []
    seconds = payload.get('expires_in')
    if isinstance(seconds, str) and seconds.isdecimal():
        seconds = int(seconds)
    if type(seconds) is int and 0 < seconds <= 86400:
        limits.append(received + timedelta(seconds=seconds))
    raw = payload.get('access_token_token_expired')
    if isinstance(raw, str):
        try:
            at = datetime.fromisoformat(raw)
            if at.utcoffset() is None:
                at = at.replace(tzinfo=ZoneInfo('Asia/Seoul'))
            at = _time(at)
            if at <= received:
                return None
            if received < at <= received + timedelta(days=1, seconds=60):
                limits.append(min(at, received + timedelta(days=1)))
        except ValueError:
            pass
    return min(limits) if limits else None


def reported_token_expiry(body):
    try:
        value = json.loads(body)
    except (TypeError, ValueError, UnicodeError):
        return False
    return isinstance(value, dict) and value.get('msg_cd') == 'EGW00123'


def expired_response(status, body):
    # Invalidation also covers an unqualified 401, which alone cannot diagnose expiry.
    return status == 401 or reported_token_expiry(body)


class KisSharedTokenStore:
    def __init__(self, directory):
        self.directory = Path(directory)
        if not self.directory.is_absolute() or '..' in self.directory.parts:
            raise ValueError('KIS_TOKEN_CACHE_ABSOLUTE_PATH_REQUIRED')

    def _directory(self, *, create):
        p = self.directory
        if any(x.is_symlink() for x in (p,*p.parents)):
            raise ValueError('KIS_TOKEN_CACHE_SYMLINK_DENIED')
        if create:
            p.mkdir(mode=0o700, exist_ok=True)
        try:
            info = p.lstat()
        except FileNotFoundError:
            return False
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077):
            raise ValueError('KIS_TOKEN_CACHE_PRIVATE_DIRECTORY_REQUIRED')
        return True

    def _path(self, credentials):
        if (not isinstance(credentials, (tuple,list)) or len(credentials) != 2
                or any(not isinstance(x,str) or not x for x in credentials)):
            raise ValueError('KIS_TOKEN_CREDENTIAL_BINDING_REQUIRED')
        pin = hashlib.sha256(json.dumps([ORIGIN,*credentials],separators=(',',':')).encode()).hexdigest()
        return self.directory / (pin+'.json')

    def _read(self, credentials):
        path = self._path(credentials)
        if not self._directory(create=False):
            return None
        try:
            fd = os.open(path, os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
        except FileNotFoundError:
            return None
        with os.fdopen(fd,'rb') as f:
            info = os.fstat(f.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077
                    or info.st_nlink != 1 or not 0 < info.st_size <= 8192):
                raise ValueError('KIS_TOKEN_CACHE_PRIVATE_FILE_REQUIRED')
            raw = f.read(8193)
        try:
            row = json.loads(raw)
            if set(row) != {'token','expires_at','last_attempt_at'}:
                raise ValueError
            _time(row['last_attempt_at'])
            if row['token'] is None:
                if row['expires_at'] is not None:
                    raise ValueError
            elif (not isinstance(row['token'],str) or not _TOKEN.fullmatch(row['token'])
                    or not row['expires_at'] or _time(row['expires_at']) > _time(row['last_attempt_at'])+timedelta(days=1)):
                raise ValueError
        except (ValueError,TypeError,KeyError,UnicodeError):
            raise ValueError('KIS_TOKEN_CACHE_INVALID') from None
        return row

    def _write(self, credentials, row):
        path = self._path(credentials)
        self._directory(create=True)
        self._read(credentials)  # Never overwrite a foreign/malformed/symlink record.
        fd, name = tempfile.mkstemp(prefix='.pending-',dir=self.directory)
        try:
            with os.fdopen(fd,'w',encoding='utf8') as out:
                json.dump(row,out,separators=(',',':'))
                out.flush()
                os.fsync(out.fileno())
            os.replace(name,path)
            dirfd=os.open(self.directory,os.O_RDONLY|os.O_DIRECTORY)
            try: os.fsync(dirfd)
            finally: os.close(dirfd)
        finally:
            Path(name).unlink(missing_ok=True)

    def valid(self, credentials, now):
        if not credentials:
            return None
        row = self._read(credentials)
        if row and row['token'] and _time(now)+_MARGIN < _time(row['expires_at']):
            return row['token']
        return None

    def delay(self, credentials, now):
        row = self._read(credentials)
        if row is None:
            return 0.
        elapsed = (_time(now)-_time(row['last_attempt_at'])).total_seconds()
        return max(0.,_INTERVAL-max(0.,elapsed))

    def attempt(self, credentials, at):
        """Persist before transport, while the existing shared pair lease is held."""
        if self.delay(credentials,at):
            raise ValueError('KIS_TOKEN_ISSUANCE_SPACING')
        self.finished(credentials,at)

    def finished(self, credentials, at):
        self._write(credentials,dict(token=None,expires_at=None,last_attempt_at=_time(at).isoformat()))

    def remember(self, token, credentials, payload, received_at):
        at = _time(received_at)
        until = expiry(payload,at)
        if not isinstance(token,str) or not _TOKEN.fullmatch(token) or until is None or until <= at+_MARGIN:
            return False
        self._write(credentials,dict(token=token,expires_at=until.isoformat(),last_attempt_at=at.isoformat()))
        return True

    def invalidate(self, credentials, token):
        row = self._read(credentials)
        if row and row['token'] == token and token:
            self._write(credentials,dict(row,token=None,expires_at=None))


def shared_store(settings):
    root = getattr(settings,'kis_shared_token_cache_dir',None)
    return KisSharedTokenStore(root) if root else None
