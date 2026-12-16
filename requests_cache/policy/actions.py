from datetime import datetime, timedelta
from logging import DEBUG, getLogger
from typing import TYPE_CHECKING, Dict, List, Mapping, MutableMapping, Optional, Union

from attrs import define, field
from requests import PreparedRequest, Response
from requests.structures import CaseInsensitiveDict

from .._utils import coalesce, try_int
from ..cache_keys import normalize_headers
from ..models import RichMixin
from . import (
    DO_NOT_CACHE,
    EXPIRE_IMMEDIATELY,
    NEVER_EXPIRE,
    CacheDirectives,
    ExpirationTime,
    KeyCallback,
    get_expiration_datetime,
    get_expiration_seconds,
    get_url_expiration,
    utcnow,
)
from .expiration import _parse_http_date, _saturated_add, _timedelta_from_seconds
from .settings import CacheSettings

if TYPE_CHECKING:
    from ..models import CachedRequest, CachedResponse

# Nonstandard headers that can be used to override the request method
METHOD_OVERRIDE_HEADERS = [
    'X-HTTP-Method-Override',
    'X-HTTP-Method',
    'X-Method-Override',
]

# Largest delta-seconds value to use (RFC 9111, section 1.2.2)
MAX_DELTA_SECONDS = 2**31

logger = getLogger(__name__)


@define(repr=False)
class CacheActions(RichMixin):
    """Translates cache settings and headers into specific actions to take for a given cache item.
     The resulting actions are then handled in :py:meth:`CachedSession.send`.

    .. rubric:: Notes

    * See :ref:`precedence` for behavior if multiple sources provide an expiration
    * See :ref:`headers` for more details about header behavior
    * The following arguments/properties are the outputs of this class:

    Args:
        cache_key: The cache key created based on the initial request
        error_504: Indicates the request cannot be fulfilled based on cache settings
        expire_after: User or header-provided expiration value
        send_request: Send a new request
        resend_request: Send a new request to refresh a stale cache item
        resend_async: Return a stale cache item, and send a non-blocking request to refresh it
        skip_read: Skip reading from the cache
        skip_write: Skip writing to the cache
    """

    # Outputs
    cache_key: str = field(default=None, repr=False)
    error_504: bool = field(default=False)
    expire_after: ExpirationTime = field(default=None)
    send_request: bool = field(default=False)
    resend_request: bool = field(default=False)
    resend_async: bool = field(default=False)
    skip_read: bool = field(default=False)
    skip_write: bool = field(default=False)
    vary_cache_key: Optional[str] = field(default=None)

    # Inputs
    _directives: CacheDirectives = field(factory=CacheDirectives, repr=False)
    _settings: CacheSettings = field(default=None, repr=False)

    # Temporary attributes
    _only_if_cached: bool = field(default=False, repr=False)
    _refresh: bool = field(default=False, repr=False)
    _request: PreparedRequest = field(default=None, repr=False)
    _stale_if_error: Union[bool, ExpirationTime] = field(default=None, repr=False)
    _stale_while_revalidate: Union[bool, ExpirationTime] = field(default=None, repr=False)
    _validation_headers: Dict[str, str] = field(factory=dict, repr=False)
    # Age of a new response when received, in seconds, if its expiration is based on headers
    _initial_age: float = field(default=0, repr=False)
    _vary_matched: bool = field(default=True, repr=False)

    # Get session-level setting for stale_if_error and stale_while_revalidate, kept separate
    # from the above so a non-matching Vary variant's headers don't affect a later matching one
    _base_stale_if_error: Union[bool, ExpirationTime] = field(default=None, repr=False)
    _base_stale_while_revalidate: Union[bool, ExpirationTime] = field(default=None, repr=False)

    @classmethod
    def from_request(
        cls,
        cache_key: str,
        request: PreparedRequest,
        settings: Optional[CacheSettings] = None,
    ):
        """Initialize from request info and cache settings.

        Note on refreshing: `must-revalidate` isn't a standard request header, but is used here to
        indicate a user-requested refresh. Typically that's only used in response headers, and
        `max-age=0` would be used by a client to request a refresh. However, this would conflict
        with the `expire_after` option provided in :py:meth:`.CachedSession.request`.

        Args:
            cache_key: The cache key created based on the initial request
            request: The outgoing request
            settings: Session-level cache settings
        """
        settings = settings or CacheSettings()
        directives = CacheDirectives.from_headers(request.headers)
        logger.debug(f'Cache directives from request headers: {directives}')

        # Check expiration values in order of precedence
        expire_after = coalesce(
            directives.max_age,
            get_url_expiration(request.url, settings.urls_expire_after),
            settings.expire_after,
        )

        # Merge values that may come from either settings (requests-cache-specific) or headers (standard)
        actual_no_cache = directives.actual_no_cache or expire_after == DO_NOT_CACHE
        only_if_cached = settings.only_if_cached or directives.only_if_cached
        refresh = directives.max_age == EXPIRE_IMMEDIATELY or directives.must_revalidate
        stale_if_error = settings.stale_if_error or directives.stale_if_error
        stale_while_revalidate = (
            settings.stale_while_revalidate or directives.stale_while_revalidate
        )

        # Check and log conditions for reading from the cache
        read_criteria = {
            'disabled cache': settings.disabled,
            'disabled method': not _is_method_allowed(request, settings),
            # Request no-store only prevents storing a response, not reusing a stored one
            # (RFC 9111, section 5.2.1.5)
            'disabled by headers or refresh': directives.no_cache,
            'disabled by expiration': actual_no_cache,
        }
        _log_cache_criteria('read', read_criteria)

        actions = cls(
            cache_key=cache_key,
            directives=directives,
            expire_after=expire_after,
            only_if_cached=only_if_cached,
            refresh=refresh,
            request=request,
            settings=settings,
            skip_read=any(read_criteria.values()),
            skip_write=directives.no_store,
            stale_if_error=stale_if_error,
            stale_while_revalidate=stale_while_revalidate,
            base_stale_if_error=stale_if_error,
            base_stale_while_revalidate=stale_while_revalidate,
        )
        return actions

    @property
    def expires(self) -> Optional[datetime]:
        """Convert the user/header-provided expiration value to a datetime. Applies to new cached
        responses, and previously cached responses that are being revalidated.
        """
        # Header-based freshness lifetimes start from when the response was generated, not
        # when it was received (RFC 9111, 4.2.3)
        start_time = None
        if self._initial_age:
            start_time = _saturated_add(utcnow(), _timedelta_from_seconds(-self._initial_age))
        return get_expiration_datetime(self.expire_after, start_time=start_time)

    def is_usable(self, cached_response: Optional['CachedResponse'], error: bool = False):
        """Determine whether a given cached response is "fresh enough" to satisfy the request,
        based on:

        * min-fresh
        * max-stale
        * stale-if-error (if an error has occurred)
        * stale-while-revalidate
        * no-cache and must-revalidate in cached response headers (if ``cache_control=True``)
        """
        if cached_response is None or self._requires_validation(cached_response):
            return False
        # A refresh (or request max-age=0) requires a new or conditional request; a stale response
        # may still be used if that request fails
        elif self._refresh and not error:
            return False
        elif (
            cached_response.expires is None
            or (cached_response.is_expired and self._stale_while_revalidate is True)
            or (error and self._stale_if_error is True)
        ):
            return True
        # Handle stale_if_error as a time value
        elif error and self._stale_if_error:
            offset = timedelta(seconds=get_expiration_seconds(self._stale_if_error))
        # Handle stale_while_revalidate as a time value
        elif cached_response.is_expired and self._stale_while_revalidate:
            offset = timedelta(seconds=get_expiration_seconds(self._stale_while_revalidate))
        # Handle min-fresh and max-stale
        else:
            offset = self._directives.get_expire_offset()

        # Saturate instead of raising OverflowError if the expiration is at datetime.max
        # and the offset pushes it past the representable range; such a response is
        # effectively never-expired
        return utcnow() < _saturated_add(cached_response.expires, offset)

    def _requires_validation(self, cached_response: 'CachedResponse') -> bool:
        """Check for cached response directives that prohibit reusing it without validation, even
        if stale responses are otherwise allowed (RFC 9111, sections 4.2.4, 5.2.2.2, and 5.2.2.4)
        """
        if not self._settings.cache_control:
            return False
        directives = CacheDirectives.from_headers(cached_response.headers)
        return bool(
            directives.no_cache or (directives.must_revalidate and cached_response.is_expired)
        )

    def update_from_cached_response(
        self,
        cached_response: Optional['CachedResponse'],
        create_key: Optional[KeyCallback] = None,
        **key_kwargs,
    ):
        """Determine if we can reuse a cached response, or set headers for a conditional request
        if possible.

        Used after fetching a cached response, but before potentially sending a new request.

        Args:
            cached_response: Cached response to examine
            create_key: Cache key function, used for validating ``Vary`` headers
            key_kwargs: Additional keyword arguments for ``create_key``.
        """
        self._vary_matched = True
        # If the cached response fails the Vary check, it is a plain cache miss.
        # Reject it before it can affect any other decision below: only-if-cached,
        # freshness, stale-if-error/stale-while-revalidate directives inherited from
        # its headers, and revalidation validators must all be based on a response
        # for this variant only.
        if (
            cached_response is not None
            and create_key
            and not self._validate_vary(cached_response, create_key, **key_kwargs)
        ):
            self._vary_matched = False
            if self._only_if_cached:
                self.error_504 = True
            else:
                self.send_request = True
            logger.debug(f'Post-read cache actions: {self}')
            return

        if cached_response is not None and self._settings.cache_control:
            self._update_from_cached_response_headers(cached_response)

        usable_response = self.is_usable(cached_response)
        usable_if_error = self.is_usable(cached_response, error=True)

        # Can't satisfy the request
        if not usable_response and self._only_if_cached and not usable_if_error:
            self.error_504 = True
        # Send the request for the first time
        elif cached_response is None:
            self.send_request = True
        # Resend the request, unless settings permit a stale response
        elif not usable_response and not (self._only_if_cached and usable_if_error):
            self.resend_request = True
        # Resend the request in the background; meanwhile return stale response
        elif (
            cached_response.is_expired
            and usable_response
            and self._stale_while_revalidate
            and not self._only_if_cached
        ):
            self.resend_async = True

        if cached_response is not None and not self._only_if_cached:
            self._update_validation_headers(cached_response)
        logger.debug(f'Post-read cache actions: {self}')

    def update_from_response(
        self, response: Response, cached_response: Optional['CachedResponse'] = None
    ):
        """Update expiration + actions based on headers and other details from a new response.

        Used after receiving a new response, but before saving it to the cache.

        Args:
            response: The new response
            cached_response: The cached response being revalidated, if any
        """
        directives = CacheDirectives.from_headers(_get_freshness_headers(response, cached_response))
        if self._settings.cache_control:
            self._update_from_response_headers(directives, response)

        from ..models import CachedResponse  # Imported here to avoid a circular import

        if isinstance(response, CachedResponse):
            # A cached response (e.g., reached via a redirect) already has an absolute expiration,
            # which must not be extended by settings or recalculated from its headers
            self.expire_after = coalesce(response.expires, NEVER_EXPIRE)
            self._initial_age = 0

        # If "expired" but there's a validator, save it to the cache and revalidate on use
        skip_stale = self.expire_after == EXPIRE_IMMEDIATELY and not directives.has_validator
        # A per-request DO_NOT_CACHE is passed via a request header, instead of expire_after
        do_not_cache = self.expire_after == DO_NOT_CACHE or self._directives.actual_no_cache

        # Apply filter callback, if any
        callback = self._settings.filter_fn
        filtered_out = callback is not None and not callback(response)

        # Check and log conditions for writing to the cache
        write_criteria = {
            'disabled cache': self._settings.disabled,
            'disabled method': not _is_method_allowed(response.request, self._settings),
            'disabled status': response.status_code not in self._settings.allowable_codes,
            'disabled by filter': filtered_out,
            'disabled by headers': self.skip_write,
            'disabled by expiration': do_not_cache or skip_stale,
            'disabled by read-only': self._settings.read_only,
        }
        self.skip_write = any(write_criteria.values())
        _log_cache_criteria('write', write_criteria)

    def update_request(self, request: PreparedRequest) -> PreparedRequest:
        """Apply validation headers (if any) before sending a request"""
        request.headers.update(self._validation_headers)
        return request

    def update_revalidated_response(
        self, response: Response, cached_response: 'CachedResponse'
    ) -> 'CachedResponse':
        """After revalidation, update the cached response's creation time, expiration, and headers"""
        logger.debug(f'Response for URL {response.request.url} has not been modified')

        # Content-Length describes the stored content, not the 304 response, so it must not be
        # updated (RFC 9111, section 3.2)
        new_headers = {k: v for k, v in response.headers.items() if k.lower() != 'content-length'}

        # Skip updating the cached response if expiration and headers are unchanged
        # OR if session/request settings skip it.
        # Ignore validators missing from new response, since they may be omitted
        headers_changed = any(cached_response.headers.get(k) != v for k, v in new_headers.items())
        expiration_changed = self.expires != cached_response.expires
        response_no_store = (
            self._settings.cache_control and CacheDirectives.from_headers(response.headers).no_store
        )
        permanent_skip = (
            self._settings.read_only
            or self._settings.disabled
            or self._directives.no_store
            or response_no_store
        )
        self.skip_write = permanent_skip or not (expiration_changed or headers_changed)

        cached_response.expires = self.expires
        # A response's age is measured from when it was last validated (RFC 9111, section 4.2).
        # Note: this alone doesn't cause the cached response to be re-saved (see skip_write above).
        cached_response.created_at = utcnow()

        cached_response.headers.update(new_headers)
        cached_response.revalidated = True
        cached_response.has_content_changed = False
        return cached_response

    def _update_from_cached_response_headers(self, cached_response: 'CachedResponse'):
        """Recover stale-if-error and stale-while-revalidate directives from a cached response"""
        directives = CacheDirectives.from_headers(cached_response.headers)
        self._stale_if_error = self._base_stale_if_error or directives.stale_if_error
        self._stale_while_revalidate = (
            self._base_stale_while_revalidate or directives.stale_while_revalidate
        )

    def _update_from_response_headers(self, directives: CacheDirectives, response: Response):
        """Check response headers for expiration and other cache directives.

        Args:
            directives: Directives from the response headers (for a 304 response, merged with
                the cached response's headers)
            response: The response as received, used for its ``Age`` and ``Date`` headers
        """
        logger.debug(f'Cache directives from response headers: {directives}')

        self._stale_if_error = self._stale_if_error or directives.stale_if_error
        # A negative max-age is invalid; treat it as already expired, not as NEVER_EXPIRE.
        # Likewise for a non-integer or missing value (RFC 9111, 4.2.1).
        max_age = directives.max_age
        if directives.invalid_max_age or (max_age is not None and max_age < 0):
            max_age = EXPIRE_IMMEDIATELY

        expires_lifetime = _get_expires_lifetime(directives.expires, response.headers.get('Date'))
        self._initial_age = 0
        if directives.immutable:
            self.expire_after = NEVER_EXPIRE
        elif max_age is not None or expires_lifetime is not None:
            self.expire_after = coalesce(max_age, expires_lifetime)
            self._initial_age = _get_initial_age(response)
        self.skip_write = self.skip_write or directives.no_store

    def _update_validation_headers(self, cached_response: 'CachedResponse'):
        """If needed, get validation headers based on a cached response. Revalidation may be
        triggered by a stale response, request headers, or cached response headers.
        """
        directives = CacheDirectives.from_headers(cached_response.headers)
        # These conditions always apply
        revalidate = directives.has_validator and (
            cached_response.is_expired or self._refresh or self._settings.always_revalidate
        )
        # These conditions only apply if cache_control=True. Note: must-revalidate only applies
        # once a response is stale, which is already covered above.
        cc_revalidate = self._settings.cache_control and directives.no_cache

        # Add the appropriate validation headers, if needed
        if revalidate or cc_revalidate:
            if directives.etag:
                self._validation_headers['If-None-Match'] = directives.etag
            if directives.last_modified:
                self._validation_headers['If-Modified-Since'] = directives.last_modified
            self.send_request = False
            self.resend_request = True

    def _validate_vary(
        self, cached_response: 'CachedResponse', create_key: KeyCallback, **key_kwargs
    ) -> bool:
        """If the cached response contains Vary, check that the specified request headers match"""
        vary = cached_response.headers.get('Vary')
        if not vary:
            return True

        # Generate a secondary cache key based on Vary for both the cached request and new request.
        # If there are redirects, compare the new request against the last request in the chain.
        match_headers = [k.strip().lower() for k in vary.split(',')]
        # A member "*" always fails to match, alone or in a list (RFC 9111, 4.1)
        if '*' in match_headers:
            return False
        vary_request = (
            cached_response.history[-1].request
            if cached_response.history
            else cached_response.request
        )

        # Handle 'Vary: Cookie' separately since requests doesn't store cookies with other headers
        if 'cookie' in match_headers:
            if not self._cookies_match(vary_request):
                logger.debug('Failed Vary check: cookies do not match')
                return False
            match_headers.remove('cookie')

        if not match_headers:
            return True

        # If a Vary header is in ignored_parameters and on the request, treat it as a cache miss
        # rather than potentially returning an invalid response
        ignored = {h.lower() for h in (self._settings.ignored_parameters or [])}
        ignore_overlap = ignored & set(match_headers)
        if ignore_overlap and any(h in self._request.headers for h in ignore_overlap):
            logger.debug(
                f'Failed Vary check: Vary header(s) are in ignored_parameters: {ignore_overlap}'
            )
            return False

        key_kwargs['match_headers'] = match_headers
        vary_key_cached = create_key(vary_request, **key_kwargs)
        vary_key_current = create_key(self._request, **key_kwargs)
        headers_match = vary_key_current == vary_key_cached
        if not headers_match:
            _log_vary_diff(
                self._request.headers,
                vary_request.headers,
                key_kwargs['match_headers'],
            )
            # Compute secondary cache key with merged Vary + user match_headers
            merged = self._merge_match_headers(match_headers)
            key_kwargs['match_headers'] = merged
            self.vary_cache_key = create_key(self._request, **key_kwargs)
        return headers_match

    def _cookies_match(self, cached_request: 'CachedRequest') -> bool:
        """Compare cookies between the current request and cached request for Vary: Cookie"""

        def normalize_cookies(cookies: Optional[Mapping]) -> str:
            cookie_list = [f'{k}={v}' for k, v in (cookies or {}).items()]
            return '; '.join(sorted(cookie_list))

        cached_cookies = normalize_cookies(cached_request.cookies)
        request_cookies = normalize_cookies(getattr(self._request, '_cookies', None))
        return request_cookies == cached_cookies

    def _merge_match_headers(self, vary_headers: List[str]) -> Union[List[str], bool]:
        """Merge Vary headers with user-configured match_headers to build a complete
        set of headers for the secondary cache key."""
        user_headers = self._settings.match_headers
        if user_headers is True:
            return True
        if not user_headers:
            return vary_headers
        return sorted(set(vary_headers + [h.lower() for h in user_headers]))


def _get_freshness_headers(
    response: Response, cached_response: Optional['CachedResponse']
) -> CaseInsensitiveDict:
    """Get the headers to use for freshness calculations. For a 304 response, the stored
    response's headers are updated with the 304's headers, so freshness is calculated from
    the merged result rather than the 304's headers alone (RFC 9111, sections 3.2 and 4.3.4)
    """
    if response.status_code != 304 or cached_response is None:
        return CaseInsensitiveDict(response.headers)
    headers = CaseInsensitiveDict(cached_response.headers)
    headers.update(response.headers)
    return headers


def _get_expires_lifetime(expires: Optional[str], date: Optional[str]) -> ExpirationTime:
    """Get the freshness lifetime given by an ``Expires`` header: its value minus the ``Date``
    header, or minus the time the response was received if ``Date`` is missing or invalid
    (RFC 9111, section 4.2.1). This avoids depending on the client and server clocks agreeing.
    """
    validated_expires = _validate_expires_header(expires)
    expires_dt = _parse_http_date(validated_expires) if isinstance(validated_expires, str) else None
    # Missing, invalid, or a non-date value (like '0') that means 'already expired'
    if expires_dt is None:
        return validated_expires
    date_dt = _parse_http_date(date) if date else None
    return expires_dt - (date_dt or utcnow())


def _get_initial_age(response: Response) -> float:
    """Get the age of a response when it was received, in seconds: its ``Age`` header plus the
    time it took to receive the response (``corrected_age_value`` in RFC 9111, section 4.2.3).

    Note: ``apparent_age`` (the time received minus the ``Date`` header) is not used, since it's
    only reliable if the client and server clocks agree.
    """
    # If there's a list of values, use the first one; ignore invalid values (RFC 9111, 5.1)
    age_value = try_int(str(response.headers.get('Age', '')).split(',')[0].strip())
    if age_value is None or age_value < 0:
        age_value = 0
    # Clamp values too large to represent (RFC 9111, section 1.2.2)
    age_value = min(age_value, MAX_DELTA_SECONDS)
    return age_value + response.elapsed.total_seconds()


def _validate_expires_header(expires: Optional[str]) -> ExpirationTime:
    """An ``Expires`` header with an invalid date must be treated as 'already expired'
    (RFC 9111, section 5.3), rather than raising an error for the whole request"""
    if expires is None:
        return None
    try:
        get_expiration_datetime(expires)
    except ValueError:
        logger.debug(f'Invalid Expires header: {expires!r}; treating as expired')
        return EXPIRE_IMMEDIATELY
    return expires


def _is_method_allowed(request: PreparedRequest, settings: CacheSettings) -> bool:
    """Check request method as well as method override headers"""
    headers = request.headers or CaseInsensitiveDict()
    methods = [headers.get(k) for k in METHOD_OVERRIDE_HEADERS]
    methods += [request.method]
    return any(m is not None and m in settings.allowable_methods for m in methods)


def _log_vary_diff(
    headers_1: MutableMapping[str, str],
    headers_2: MutableMapping[str, str],
    vary: List[str],
):
    """Log which specific headers specified by Vary did not match"""
    if logger.level > DEBUG:
        return
    headers_1 = normalize_headers(headers_1)
    headers_2 = normalize_headers(headers_2)
    nonmatching = [k for k in vary if headers_1.get(k) != headers_2.get(k)]
    logger.debug(f'Failed Vary check. Non-matching headers: {", ".join(nonmatching)}')


def _log_cache_criteria(operation: str, criteria: Dict):
    """Log details on any failed checks for cache read or write"""
    if logger.level > DEBUG:
        return
    if any(criteria.values()):
        status = ', '.join([k for k, v in criteria.items() if v])
    else:
        status = 'Passed'
    logger.debug(f'Pre-{operation} cache checks: {status}')
