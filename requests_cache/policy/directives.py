from datetime import timedelta
from typing import Optional

from attrs import define, field
from requests.structures import CaseInsensitiveDict

from .._utils import decode, get_valid_kwargs, try_int
from ..models import RichMixin
from . import DO_NOT_CACHE, HeaderDict, get_expiration_seconds
from .expiration import _timedelta_from_seconds

# Used internally to pass `expire_after=DO_NOT_CACHE` through session methods; not sent to server
NO_CACHE_HEADER = 'X-ACTUAL-NO-CACHE'


@define(repr=False)
class CacheDirectives(RichMixin):
    """Parses Cache-Control directives and other relevant cache settings from either request or
    response headers
    """

    expires: str = field(default=None)
    immutable: bool = field(default=False)
    max_age: Optional[int] = field(default=None, converter=try_int)
    max_stale: Optional[int] = field(default=None, converter=try_int)
    min_fresh: Optional[int] = field(default=None, converter=try_int)
    must_revalidate: bool = field(default=False)
    no_cache: bool = field(default=False)
    no_store: bool = field(default=False)
    actual_no_cache: bool = field(default=False)  # Nonstandard value/internal use only
    invalid_max_age: bool = field(default=False)  # Internal use only
    only_if_cached: bool = field(default=False)
    stale_if_error: Optional[int] = field(default=None, converter=try_int)
    stale_while_revalidate: Optional[int] = field(default=None, converter=try_int)
    etag: str = field(default=None)
    last_modified: str = field(default=None)

    @classmethod
    def from_headers(cls, headers: HeaderDict):
        """Parse cache directives and other settings from request or response headers"""
        headers = CaseInsensitiveDict(headers)
        directives = decode(headers.get('Cache-Control', '')).split(',')
        # If a directive is repeated, use the first occurrence (RFC 9111, 4.2.1)
        kv_directives: dict = {}
        for directive in directives:
            key, value = _split_kv_directive(directive)
            kv_directives.setdefault(key, value)
        # max-stale with no value accepts a stale response of any age (RFC 9111, 5.2.1.2)
        if kv_directives.get('max-stale') is True:
            kv_directives['max-stale'] = int(timedelta.max.total_seconds())
        # A max-age that is missing a value or isn't an integer is invalid
        max_age = kv_directives.get('max-age')
        invalid_max_age = max_age is True or (max_age is not None and try_int(max_age) is None)
        if invalid_max_age:
            del kv_directives['max-age']
        kwargs = get_valid_kwargs(
            cls.__init__, {k.replace('-', '_'): v for k, v in kv_directives.items()}
        )

        kwargs['invalid_max_age'] = invalid_max_age
        kwargs['actual_no_cache'] = headers.pop(NO_CACHE_HEADER, False)
        kwargs['expires'] = headers.get('Expires')
        kwargs['etag'] = headers.get('ETag')
        kwargs['last_modified'] = headers.get('Last-Modified')
        return cls(**kwargs)

    def get_expire_offset(self) -> timedelta:
        """Return the time offset to use for expiration, if either min-fresh or max-stale is set"""
        offset_seconds = 0
        if self.max_stale:
            offset_seconds = self.max_stale
        elif self.min_fresh:
            offset_seconds = -self.min_fresh
        return _timedelta_from_seconds(offset_seconds)

    @property
    def has_validator(self) -> bool:
        return bool(self.etag or self.last_modified)


def _split_kv_directive(directive: str):
    """Split a cache directive into a `(key, value)` pair, or `(key, True)` if value-only.
    Values may use either token or quoted-string form (RFC 9111, 5.2).
    """
    directive = directive.strip().lower()
    if '=' not in directive:
        return directive, True
    key, value = directive.split('=', 1)
    return key.strip(), value.strip().strip('"')


def set_request_headers(
    headers: Optional[HeaderDict], expire_after, only_if_cached, refresh, force_refresh
):
    """Translate keyword arguments into equivalent request headers"""
    headers = CaseInsensitiveDict(headers)
    cache_control = headers.get('Cache-Control')
    directives = decode(cache_control).split(',') if cache_control else []

    if only_if_cached:
        directives.append('only-if-cached')
    if refresh:
        directives.append('must-revalidate')
    if force_refresh:
        directives.append('no-cache')

    # Handle custom value to completely skip the cache; much be passed via headers to make the
    # round trip from CachedSession.request() -> Session.request() -> CachedSession.send()
    if expire_after == DO_NOT_CACHE:
        headers[NO_CACHE_HEADER] = 'true'
    elif expire_after is not None:
        directives.append(f'max-age={get_expiration_seconds(expire_after)}')

    if directives:
        headers['Cache-Control'] = ','.join(sorted(set(directives)))
    return headers
