from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from unittest.mock import patch

import pytest
from requests import PreparedRequest, Request
from requests.cookies import RequestsCookieJar

from requests_cache.cache_keys import create_key
from requests_cache.models import CachedRequest, CachedResponse
from requests_cache.policy import EXPIRE_IMMEDIATELY, CacheActions, CacheSettings, utcnow
from requests_cache.policy.actions import _validate_expires_header
from tests.conftest import ETAG, HTTPDATE_STR, LAST_MODIFIED, MOCKED_URL, create_mock_response

IGNORED_DIRECTIVES = [
    'no-transform',
    'private',
    'proxy-revalidate',
    'public',
    's-maxage=<seconds>',
]
BASIC_REQUEST = Request(method='GET', url='https://site.com/img.jpg', headers={})
EXPIRED_RESPONSE = CachedResponse(expires=utcnow() - timedelta(1))


@pytest.mark.parametrize(
    'request_expire_after, url_expire_after, expected_expiration',
    [
        (2, 3, 2),
        (None, 3, 3),
        (2, None, 2),
        (None, None, 1),
    ],
)
@patch('requests_cache.policy.actions.get_url_expiration')
def test_init(
    get_url_expiration,
    request_expire_after,
    url_expire_after,
    expected_expiration,
):
    """Test precedence with various combinations or per-request, per-session, per-URL, and
    Cache-Control expiration
    """
    request = PreparedRequest()
    request.url = 'https://img.site.com/base/img.jpg'
    if request_expire_after:
        request.headers = {'Cache-Control': f'max-age={request_expire_after}'}
    get_url_expiration.return_value = url_expire_after

    settings = CacheSettings(cache_control=True, expire_after=1)
    actions = CacheActions.from_request(cache_key='key', request=request, settings=settings)
    assert actions.expire_after == expected_expiration


@pytest.mark.parametrize(
    'headers, expected_expiration',
    [
        ({}, None),
        ({'Expires': HTTPDATE_STR}, None),  # Only valid for response headers
        ({'Cache-Control': 'max-age=60'}, 60),
        ({'Cache-Control': 'public, max-age=60'}, 60),
        ({'Cache-Control': b'public, max-age=60'}, 60),  # requests-oauthlib casts headers to bytes
        ({'Cache-Control': 'max-age=0'}, EXPIRE_IMMEDIATELY),
    ],
)
def test_init_from_headers(headers, expected_expiration):
    """Test with Cache-Control request headers"""
    settings = CacheSettings(cache_control=True)
    request = Request(method='GET', url=MOCKED_URL, headers=headers).prepare()
    actions = CacheActions.from_request('key', request, settings)

    assert actions.cache_key == 'key'
    if expected_expiration != EXPIRE_IMMEDIATELY:
        assert actions.expire_after == expected_expiration
        assert actions.skip_read is False
        assert actions.skip_write is False


def test_init_from_headers__no_store():
    """Request no-store should skip writing, but still allow reading a cached response"""
    settings = CacheSettings(cache_control=True)
    request = Request(method='GET', url=MOCKED_URL, headers={'Cache-Control': 'no-store'}).prepare()
    actions = CacheActions.from_request('key', request, settings)

    assert actions.skip_read is False
    assert actions.skip_write is True


@pytest.mark.parametrize(
    'url, request_expire_after, expected_expiration',
    [
        ('https://img.site_1.com', None, timedelta(hours=12)),
        ('https://img.site_1.com', 60, 60),
        ('https://img.site.com/base/', None, 1),
        ('https://img.site.com/base/img.jpg', None, 1),
        ('http://site_2.com/resource_1', None, timedelta(hours=20)),
        ('ftp://site_2.com/resource_1/index.html', None, timedelta(hours=20)),
        ('http://site_2.com/resource_2/', None, timedelta(days=7)),
        ('http://site_2.com/static/', None, -1),
        ('http://site_2.com/static/img.jpg', None, -1),
        ('http://site_2.com', None, 1),
        ('http://site_2.com', 60, 60),
        ('https://some_other_site.com', None, 1),
        ('https://some_other_site.com', 60, 60),
    ],
)
def test_init_from_settings(url, request_expire_after, expected_expiration):
    """Test with per-session, per-request, and per-URL expiration"""
    settings = CacheSettings(
        expire_after=1,
        urls_expire_after={
            '*.site_1.com': timedelta(hours=12),
            'site_2.com/resource_1': timedelta(hours=20),
            'site_2.com/resource_2': timedelta(days=7),
            'site_2.com/static': -1,
        },
    )
    request = Request(method='GET', url=url)
    if request_expire_after:
        request.headers = {'Cache-Control': f'max-age={request_expire_after}'}

    actions = CacheActions.from_request('key', request.prepare(), settings)
    assert actions.expire_after == expected_expiration


@pytest.mark.parametrize(
    'headers, expire_after, expected_expiration, expected_skip_read',
    [
        ({'Cache-Control': 'max-age=60'}, 1, 60, False),
        ({}, 1, 1, False),
        ({}, 0, 0, False),
        ({'Cache-Control': 'max-age=60'}, 1, 60, False),
        ({'Cache-Control': 'max-age=0'}, 1, 0, False),
        ({'Cache-Control': 'no-store'}, 1, 1, False),
        ({'Cache-Control': 'no-cache'}, 1, 1, True),
    ],
)
def test_init_from_settings_and_headers(
    headers, expire_after, expected_expiration, expected_skip_read
):
    """Test behavior with both cache settings and request headers."""
    request = Request(method='GET', url=MOCKED_URL, headers=headers)
    settings = CacheSettings(expire_after=expire_after)
    actions = CacheActions.from_request('key', request, settings)

    assert actions.expire_after == expected_expiration
    assert actions.skip_read == expected_skip_read


def test_update_from_cached_response__new_request():
    actions = CacheActions.from_request('key', BASIC_REQUEST)
    actions.update_from_cached_response(None)
    assert actions.send_request is True


def test_update_from_cached_response__resend_request():
    actions = CacheActions.from_request('key', BASIC_REQUEST)

    actions.update_from_cached_response(EXPIRED_RESPONSE)
    assert actions.resend_request is True


@pytest.mark.parametrize(
    'response_headers, expected_validation_headers',
    [
        ({}, {}),
        ({'ETag': ETAG}, {'If-None-Match': ETAG}),
        ({'Last-Modified': LAST_MODIFIED}, {'If-Modified-Since': LAST_MODIFIED}),
        (
            {'ETag': ETAG, 'Last-Modified': LAST_MODIFIED},
            {'If-None-Match': ETAG, 'If-Modified-Since': LAST_MODIFIED},
        ),
    ],
)
def test_update_from_cached_response__revalidate(response_headers, expected_validation_headers):
    """Conditional request headers should be added if the cached response is expired"""
    actions = CacheActions.from_request('key', BASIC_REQUEST)
    cached_response = CachedResponse(headers=response_headers, expires=utcnow() - timedelta(1))

    actions.update_from_cached_response(cached_response)
    assert actions.send_request is False
    assert actions.resend_request is True
    assert actions._validation_headers == expected_validation_headers


@pytest.mark.parametrize('cache_control', [True, False])
def test_update_from_cached_response__force_revalidate(cache_control):
    """Conditional request headers should be added if requested by response headers, even if the
    response is not expired
    """
    actions = CacheActions.from_request(
        'key',
        request=Request(url='https://img.site.com/base/img.jpg', headers={}),
        settings=CacheSettings(cache_control=cache_control),
    )
    cached_response = CachedResponse(
        headers={'ETag': ETAG, 'Cache-Control': 'no-cache'}, expires=None
    )

    actions.update_from_cached_response(cached_response)

    # cache_control=False overrides revalidation in this case
    if cache_control is False:
        assert actions.resend_request is False
        assert not actions._validation_headers
    else:
        assert actions.resend_request is True
        assert actions._validation_headers == {'If-None-Match': ETAG}


@pytest.mark.parametrize(
    'expires, expected_revalidate',
    [
        (None, False),
        (utcnow() + timedelta(hours=1), False),
        (utcnow() - timedelta(hours=1), True),
    ],
)
def test_update_from_cached_response__must_revalidate(expires, expected_revalidate):
    """must-revalidate should only require revalidation once the cached response is expired"""
    actions = CacheActions.from_request(
        'key', BASIC_REQUEST, settings=CacheSettings(cache_control=True)
    )
    cached_response = CachedResponse(
        headers={'ETag': ETAG, 'Cache-Control': 'max-age=3600,must-revalidate'}, expires=expires
    )

    actions.update_from_cached_response(cached_response)
    assert actions.resend_request is expected_revalidate
    expected_headers = {'If-None-Match': ETAG} if expected_revalidate else {}
    assert actions._validation_headers == expected_headers


def test_update_from_cached_response__no_revalidation():
    """Conditional request headers should NOT be added if the cached response is not expired and
    revalidation is otherwise not requested"""
    actions = CacheActions.from_request('key', BASIC_REQUEST)
    cached_response = CachedResponse(
        headers={'ETag': ETAG, 'Last-Modified': LAST_MODIFIED}, expires=None
    )

    actions.update_from_cached_response(cached_response)
    assert actions._validation_headers == {}


def test_update_from_cached_response__504():
    settings = CacheSettings(only_if_cached=True)
    actions = CacheActions.from_request('key', BASIC_REQUEST, settings=settings)
    actions.update_from_cached_response(EXPIRED_RESPONSE)
    assert actions.error_504 is True


def test_update_from_cached_response__stale_if_error():
    settings = CacheSettings(only_if_cached=True, stale_if_error=True)
    actions = CacheActions.from_request('key', BASIC_REQUEST, settings=settings)
    actions.update_from_cached_response(EXPIRED_RESPONSE)
    assert actions.error_504 is False and actions.resend_request is False


def test_update_from_cached_response__stale_while_revalidate():
    """only_if_cached should return the stale cached response as-is"""
    settings = CacheSettings(only_if_cached=True, stale_while_revalidate=True)
    actions = CacheActions.from_request('key', BASIC_REQUEST, settings=settings)
    actions.update_from_cached_response(EXPIRED_RESPONSE)
    assert actions.error_504 is False
    assert actions.resend_async is False


@pytest.mark.parametrize(
    'vary, cached_headers, new_headers, expected_match',
    [
        ({}, {}, {}, True),
        ({'Vary': 'Accept'}, {'Accept': 'application/json'}, {'Accept': 'application/json'}, True),
        ({'Vary': 'Accept'}, {'Accept': 'application/json'}, {}, False),
        (
            {'Vary': 'Accept'},
            {'Accept': 'application/json'},
            {'Accept': 'application/json', 'Accept-Language': 'en'},
            True,
        ),
        (
            {'Vary': 'Accept-Encoding'},
            {'Accept': 'application/json'},
            {'Accept': 'text/html'},
            True,
        ),
        ({'Vary': 'Accept'}, {'Accept': 'application/json'}, {'Accept': 'text/html'}, False),
        (
            {'Vary': 'Accept-Encoding'},
            {'Accept-Encoding': 'gzip,deflate'},
            {'Accept-Encoding': 'gzip,deflate'},
            True,
        ),
        # Only basic header normalization is done in create_key() (whitespace, case, order)
        (
            {'Vary': 'Accept-Encoding'},
            {'Accept-Encoding': 'gzip,deflate'},
            {'Accept-Encoding': 'dEfLaTe,  GZIP, '},
            True,
        ),
        (
            {'Vary': 'Accept-Encoding'},
            {'Accept-Encoding': 'gzip,deflate'},
            {'Accept-Encoding': 'gzip,br'},
            False,
        ),
        (
            {'Vary': 'Accept, Accept-Encoding'},
            {'Accept': 'application/json', 'Accept-Encoding': 'gzip,deflate'},
            {'Accept': 'application/json', 'Accept-Encoding': 'gzip,deflate'},
            True,
        ),
        (
            {'Vary': 'Accept, Accept-Encoding'},
            {'Accept': 'application/json', 'Accept-Encoding': 'gzip,deflate'},
            {'Accept': 'application/json', 'Accept-Encoding': 'br'},
            False,
        ),
        (
            {'Vary': 'Accept, Accept-Encoding'},
            {'Accept': 'application/json', 'Accept-Encoding': 'gzip,deflate'},
            {'Accept': 'text/html', 'Accept-Encoding': 'gzip,deflate'},
            False,
        ),
        (
            {'Vary': 'Accept, Accept-Encoding'},
            {'Accept': 'application/json', 'Accept-Encoding': 'gzip,deflate'},
            {'Accept-Encoding': 'gzip,deflate'},
            False,
        ),
        ({'Vary': '*'}, {}, {}, False),
        ({'Vary': '*'}, {'Accept': 'application/json'}, {'Accept': 'application/json'}, False),
        # A member "*" in a list also always fails to match (RFC 9111, 4.1)
        (
            {'Vary': 'Accept, *'},
            {'Accept': 'application/json'},
            {'Accept': 'application/json'},
            False,
        ),
        ({'Vary': '*, Accept'}, {'Accept': 'text/html'}, {'Accept': 'text/html'}, False),
    ],
)
def test_update_from_cached_response__vary_headers(
    vary, cached_headers, new_headers, expected_match
):
    cached_response = CachedResponse(
        headers=vary,
        request=Request(method='GET', url='https://site.com/img.jpg', headers=cached_headers),
    )
    request = Request(method='GET', url='https://site.com/img.jpg', headers=new_headers)
    actions = CacheActions.from_request('key', request)
    actions.update_from_cached_response(cached_response, create_key=create_key)

    # If the headers don't match wrt. Vary, expect a new request to be sent (cache miss)
    assert actions.send_request is not expected_match


def test_update_from_cached_response__vary_mismatch_only_if_cached():
    """A Vary mismatch is a plain cache miss: with only_if_cached, expect a 504
    instead of sending a new request, even if the mismatched response would
    otherwise be usable (e.g., as a stale-if-error fallback)
    """
    cached_response = CachedResponse(
        headers={'Vary': 'Accept'},
        request=Request(
            method='GET',
            url='https://site.com/img.jpg',
            headers={'Accept': 'application/json'},
        ),
    )
    request = Request(method='GET', url='https://site.com/img.jpg', headers={'Accept': 'text/html'})
    settings = CacheSettings(only_if_cached=True, stale_if_error=True)
    actions = CacheActions.from_request('key', request, settings=settings)
    actions.update_from_cached_response(cached_response, create_key=create_key)

    assert actions.error_504 is True
    assert actions.send_request is False
    assert actions.resend_request is False


def test_update_from_cached_response__vary_mismatch_no_validation_headers():
    """A Vary mismatch must not add the mismatched response's validators to the
    new request, and must not inherit its stale-if-error directives
    """
    cached_response = CachedResponse(
        expires=utcnow() - timedelta(1),
        headers={'Vary': 'Accept', 'ETag': ETAG, 'Cache-Control': 'stale-if-error=60'},
        request=Request(
            method='GET',
            url='https://site.com/img.jpg',
            headers={'Accept': 'application/json'},
        ),
    )
    request = Request(method='GET', url='https://site.com/img.jpg', headers={'Accept': 'text/html'})
    settings = CacheSettings(cache_control=True)
    actions = CacheActions.from_request('key', request, settings=settings)
    actions.update_from_cached_response(cached_response, create_key=create_key)

    assert actions.send_request is True
    assert actions.resend_request is False
    assert actions._validation_headers == {}
    assert not actions._stale_if_error


@pytest.mark.parametrize(
    'vary, cached_headers, new_headers, expect_vary_key_set',
    [
        # Vary mismatch: secondary key should be set (and differ from base key)
        ({'Vary': 'Accept'}, {'Accept': 'application/json'}, {'Accept': 'text/html'}, True),
        # Vary match: no secondary key needed
        ({'Vary': 'Accept'}, {'Accept': 'application/json'}, {'Accept': 'application/json'}, False),
        # Vary: * always misses, but no secondary lookup is possible
        ({'Vary': '*'}, {'Accept': 'application/json'}, {'Accept': 'application/json'}, False),
        # No Vary header: no secondary key
        ({}, {}, {}, False),
        # Vary: Cookie with matching cookies: no secondary key (cookies match, so cache hit)
        ({'Vary': 'Cookie'}, {}, {}, False),
    ],
)
def test_vary_cache_key(vary, cached_headers, new_headers, expect_vary_key_set):
    cached_response = CachedResponse(
        headers=vary,
        request=Request(method='GET', url='https://site.com/img.jpg', headers=cached_headers),
    )
    request = Request(method='GET', url='https://site.com/img.jpg', headers=new_headers)
    actions = CacheActions.from_request('key', request)
    actions.update_from_cached_response(cached_response, create_key=create_key)

    if expect_vary_key_set:
        assert actions.vary_cache_key is not None
        assert actions.vary_cache_key != actions.cache_key
    else:
        assert actions.vary_cache_key is None


def test_vary_cache_key__merges_user_match_headers():
    """vary_cache_key should incorporate user match_headers along with Vary headers"""
    cached_response = CachedResponse(
        headers={'Vary': 'Accept'},
        request=Request(
            method='GET',
            url='https://site.com/img.jpg',
            headers={'Accept': 'application/json', 'Authorization': 'Bearer token1'},
        ),
    )
    request = Request(
        method='GET',
        url='https://site.com/img.jpg',
        headers={'Accept': 'text/html', 'Authorization': 'Bearer token2'},
    )
    settings = CacheSettings(match_headers=['Authorization'])
    actions = CacheActions.from_request('key', request, settings=settings)
    actions.update_from_cached_response(cached_response, create_key=create_key)

    assert actions.vary_cache_key is not None

    # The secondary key should differ from a key built with only Vary headers
    request_2 = Request(
        method='GET',
        url='https://site.com/img.jpg',
        headers={'Accept': 'text/html', 'Authorization': 'Bearer token_different'},
    )
    actions_2 = CacheActions.from_request('key', request_2, settings=settings)
    actions_2.update_from_cached_response(cached_response, create_key=create_key)
    assert actions_2.vary_cache_key != actions.vary_cache_key


def test_vary_cache_key__match_all():
    """vary_cache_key should be set when match_headers=True (match all headers)"""
    cached_response = CachedResponse(
        headers={'Vary': 'Accept'},
        request=Request(
            method='GET',
            url='https://site.com/img.jpg',
            headers={'Accept': 'application/json'},
        ),
    )
    request = Request(
        method='GET',
        url='https://site.com/img.jpg',
        headers={'Accept': 'text/html'},
    )
    settings = CacheSettings(match_headers=True)
    actions = CacheActions.from_request('key', request, settings=settings)
    actions.update_from_cached_response(cached_response, create_key=create_key)

    assert actions.vary_cache_key is not None
    assert actions.vary_cache_key != actions.cache_key


@pytest.mark.parametrize(
    'cached_cookies, new_cookies, expected_match',
    [
        ({'session': 'abc123'}, {'session': 'abc123'}, True),
        ({'session': 'abc123'}, {'session': 'xyz789'}, False),
        ({'session': 'abc', 'user': 'bob'}, {'session': 'abc', 'user': 'bob'}, True),
        ({'user': 'bob', 'session': 'abc'}, {'session': 'abc', 'user': 'bob'}, True),
        ({'session': 'abc', 'user': 'bob'}, {'session': 'abc', 'user': 'alice'}, False),
        ({}, {}, True),
        ({'session': 'abc123'}, {}, False),
        ({}, {'session': 'abc123'}, False),
    ],
)
def test_update_from_cached_response__vary_cookie(cached_cookies, new_cookies, expected_match):
    cached_cookiejar = RequestsCookieJar()
    cached_cookiejar.update(cached_cookies)
    new_cookiejar = RequestsCookieJar()
    new_cookiejar.update(new_cookies)

    # Cached response with cookies
    cached_request = CachedRequest(
        method='GET',
        url='https://site.com/page',
        cookies=cached_cookiejar,
    )
    cached_response = CachedResponse(
        headers={'Vary': 'Cookie'},
        request=cached_request,
    )

    # New request with cookies
    new_request = PreparedRequest()
    new_request.prepare(method='GET', url='https://site.com/page', cookies=new_cookiejar)

    actions = CacheActions.from_request('key', new_request)
    actions.update_from_cached_response(cached_response, create_key=create_key)

    # If cookies don't match, expect a new request (cache miss)
    assert actions.send_request is not expected_match


def test_update_from_cached_response__vary_cookie_and_headers():
    cached_cookiejar = RequestsCookieJar()
    cached_cookiejar.set('session', 'abc123')
    new_cookiejar = RequestsCookieJar()
    new_cookiejar.set('session', 'abc123')

    # Cached response with Vary: Cookie, Accept
    cached_request = CachedRequest(
        method='GET',
        url='https://site.com/page',
        headers={'Accept': 'application/json'},
        cookies=cached_cookiejar,
    )
    cached_response = CachedResponse(
        headers={'Vary': 'Cookie, Accept'},
        request=cached_request,
    )

    # New request with matching cookies but different Accept header
    new_request = PreparedRequest()
    new_request.prepare(
        method='GET',
        url='https://site.com/page',
        headers={'Accept': 'text/html'},
        cookies=new_cookiejar,
    )

    actions = CacheActions.from_request('key', new_request)
    actions.update_from_cached_response(cached_response, create_key=create_key)

    # Should be a cache miss because Accept header differs
    assert actions.send_request is True
    # Cookies match, so secondary key is set for the differing Accept header
    assert actions.vary_cache_key is not None


@pytest.mark.parametrize('max_stale, usable', [(5, False), (15, True)])
def test_is_usable__max_stale(max_stale, usable):
    """For a response that expired 10 seconds ago, it may be either accepted or rejected based on
    max-stale
    """
    request = Request(
        url='https://img.site.com/base/img.jpg',
        headers={'Cache-Control': f'max-stale={max_stale}'},
    )
    actions = CacheActions.from_request('key', request)
    cached_response = CachedResponse(expires=utcnow() - timedelta(seconds=10))
    assert actions.is_usable(cached_response) is usable


def test_is_usable__max_stale_without_value():
    """max-stale with no value accepts a stale response of any age (RFC 9111, 5.2.1.2)"""
    request = Request(
        url='https://img.site.com/base/img.jpg',
        headers={'Cache-Control': 'max-stale'},
    )
    actions = CacheActions.from_request('key', request)
    cached_response = CachedResponse(expires=utcnow() - timedelta(days=1))
    assert actions.is_usable(cached_response) is True


@pytest.mark.parametrize('min_fresh, usable', [(5, True), (15, False)])
def test_is_usable__min_fresh(min_fresh, usable):
    """For a response that expires in 10 seconds, it may be either accepted or rejected based on
    min-fresh
    """
    request = Request(
        url='https://img.site.com/base/img.jpg',
        headers={'Cache-Control': f'min-fresh={min_fresh}'},
    )
    actions = CacheActions.from_request('key', request)
    cached_response = CachedResponse(expires=utcnow() + timedelta(seconds=10))
    assert actions.is_usable(cached_response) is usable


def test_is_usable__expires_at_datetime_max():
    """A cached response expiring at datetime.max is usable (never-expires) when a freshness
    offset is applied, instead of raising OverflowError"""
    request = Request(
        url='https://img.site.com/base/img.jpg',
        headers={'Cache-Control': 'max-stale=3600'},
    )
    actions = CacheActions.from_request('key', request)
    cached_response = CachedResponse(expires=datetime.max.replace(tzinfo=timezone.utc))
    assert actions.is_usable(cached_response) is True


EXPIRED = utcnow() - timedelta(seconds=10)
FRESH = utcnow() + timedelta(hours=1)


@pytest.mark.parametrize(
    'cache_control, response_directive, expires, request_headers, settings_kwargs, error, usable',
    [
        # must-revalidate: a stale response can't be used, even if stale responses are allowed
        (True, 'must-revalidate', EXPIRED, {}, {'stale_if_error': True}, True, False),
        (True, 'must-revalidate', EXPIRED, {}, {'stale_while_revalidate': True}, False, False),
        (True, 'must-revalidate', EXPIRED, {'Cache-Control': 'max-stale'}, {}, False, False),
        # must-revalidate: a fresh response can still be used
        (True, 'must-revalidate', FRESH, {}, {}, False, True),
        (True, 'must-revalidate', FRESH, {}, {'stale_if_error': True}, True, True),
        # no-cache: a response can't be used without validation, whether stale or fresh
        (True, 'no-cache', FRESH, {}, {}, False, False),
        (True, 'no-cache', EXPIRED, {}, {'stale_if_error': True}, True, False),
        (True, 'no-cache', EXPIRED, {}, {'stale_while_revalidate': True}, False, False),
        # Response directives are ignored with cache_control=False
        (False, 'must-revalidate', EXPIRED, {}, {'stale_if_error': True}, True, True),
        (False, 'no-cache', EXPIRED, {}, {'stale_if_error': True}, True, True),
    ],
)
def test_is_usable__requires_validation(
    cache_control, response_directive, expires, request_headers, settings_kwargs, error, usable
):
    """With cache_control=True, must-revalidate (once stale) and no-cache in a cached response
    should prevent it from being used without validation, regardless of other settings that
    allow stale responses
    """
    request = Request(url='https://img.site.com/base/img.jpg', headers=request_headers)
    settings = CacheSettings(cache_control=cache_control, **settings_kwargs)
    actions = CacheActions.from_request('key', request, settings)
    cached_response = CachedResponse(headers={'Cache-Control': response_directive}, expires=expires)
    assert actions.is_usable(cached_response, error=error) is usable


def test_validate_expires_header__out_of_range():
    """An Expires date that parses but overflows when converted to UTC is treated as
    already expired, not an error for the whole request"""
    assert _validate_expires_header('Fri, 31 Dec 9999 23:59:59 -1200') == EXPIRE_IMMEDIATELY


@pytest.mark.parametrize(
    'stale_if_error, error, usable',
    [
        (5, True, False),
        (15, True, True),
        (15, False, False),
    ],
)
def test_is_usable__stale_if_error(stale_if_error, error, usable):
    """For a response that expired 10 seconds ago, if an error occurred while refreshing, it may be
    either accepted or rejected based on stale-if-error
    """
    request = Request(
        url='https://img.site.com/base/img.jpg',
        headers={'Cache-Control': f'stale-if-error={stale_if_error}'},
    )
    actions = CacheActions.from_request('key', request)
    cached_response = CachedResponse(expires=utcnow() - timedelta(seconds=10))
    assert actions.is_usable(cached_response, error=error) is usable


@pytest.mark.parametrize(
    'stale_while_revalidate, usable',
    [
        (5, False),
        (15, True),
    ],
)
def test_is_usable__stale_while_revalidate(stale_while_revalidate, usable):
    """For a response that expired 10 seconds ago, if an error occurred while refreshing, it may be
    either accepted or rejected based on stale-while-revalidate
    """
    request = Request(
        url='https://img.site.com/base/img.jpg',
        headers={'Cache-Control': f'stale-while-revalidate={stale_while_revalidate}'},
    )
    actions = CacheActions.from_request('key', request)
    cached_response = CachedResponse(expires=utcnow() - timedelta(seconds=10))
    assert actions.is_usable(cached_response=cached_response) is usable


@pytest.mark.parametrize(
    'headers, expected_expiration',
    [
        ({}, None),
        ({'Cache-Control': 'no-cache'}, None),  # Forces revalidation, but no effect on expiration
        ({'Cache-Control': 'max-age=0'}, 0),
        ({'Cache-Control': 'max-age=60'}, 60),
        ({'Cache-Control': 'public, max-age=60'}, 60),
        ({'Cache-Control': 'max-age=0'}, 0),
        ({'Cache-Control': 'immutable'}, -1),
        ({'Cache-Control': 'immutable, max-age=60'}, -1),  # Immutable should take precedence
        ({'Expires': HTTPDATE_STR, 'Cache-Control': 'max-age=60'}, 60),
        # An invalid Expires date is treated as already expired
        ({'Expires': 'garbage'}, 0),
        ({'Expires': ''}, 0),
        ({'Expires': 'Wed, 31 Feb 2099 07:28:00 GMT'}, 0),
        ({'Expires': 'garbage', 'Cache-Control': 'max-age=60'}, 60),
        # A negative max-age is invalid and is treated as already expired
        ({'Cache-Control': 'max-age=-1'}, 0),
        ({'Cache-Control': 'max-age=-5'}, 0),
        # Quoted-string form is accepted
        ({'Cache-Control': 'max-age="60"'}, 60),
        # A non-integer or missing max-age is invalid and is treated as already expired
        ({'Cache-Control': 'max-age=abc'}, 0),
        ({'Cache-Control': 'max-age'}, 0),
        ({'Cache-Control': 'max-age=abc', 'Expires': HTTPDATE_STR}, 0),
        # Repeated directives use the first occurrence
        ({'Cache-Control': 'max-age=60, max-age=0'}, 60),
    ],
)
def test_update_from_response(headers, expected_expiration):
    """Test with Cache-Control response headers"""
    actions = CacheActions.from_request('key', BASIC_REQUEST, CacheSettings(cache_control=True))
    actions.update_from_response(create_mock_response(headers=headers))

    assert actions.expire_after == expected_expiration
    assert actions.skip_write is (expected_expiration == EXPIRE_IMMEDIATELY)


def test_update_from_response__no_store():
    actions = CacheActions.from_request('key', BASIC_REQUEST, CacheSettings(cache_control=True))
    actions.update_from_response(create_mock_response(headers={'Cache-Control': 'no-store'}))
    assert actions.skip_write is True


def test_update_from_response__ignored():
    actions = CacheActions.from_request('key', BASIC_REQUEST, CacheSettings(cache_control=False))
    actions.update_from_response(create_mock_response(headers={'Cache-Control': 'max-age=5'}))
    assert actions.expire_after is None


@pytest.mark.parametrize(
    'cached_headers, response_headers, expected_expiration',
    [
        # 304 without freshness headers: use the cached response's freshness headers
        ({'Cache-Control': 'max-age=0'}, {}, 0),
        ({'Cache-Control': 'max-age=60'}, {}, 60),
        ({'Cache-Control': 'immutable'}, {}, -1),
        # 304 freshness headers replace the cached response's headers
        ({'Cache-Control': 'max-age=0'}, {'Cache-Control': 'max-age=60'}, 60),
        ({'Cache-Control': 'max-age=60'}, {'Cache-Control': 'max-age=0'}, 0),
        # Cached headers missing from the 304 are kept, so max-age still takes precedence
        ({'Cache-Control': 'max-age=0'}, {'Expires': HTTPDATE_STR}, 0),
        # Header names are case-insensitive
        ({'cache-control': 'max-age=0'}, {'Cache-Control': 'max-age=60'}, 60),
        # No freshness headers in either response
        ({}, {}, None),
    ],
)
def test_update_from_response__304(cached_headers, response_headers, expected_expiration):
    """For a 304 response, expiration should be based on the cached response's headers, updated
    with the 304's headers
    """
    actions = CacheActions.from_request('key', BASIC_REQUEST, CacheSettings(cache_control=True))
    cached_response = CachedResponse(headers={'ETag': ETAG, **cached_headers})
    response = create_mock_response(status_code=304, headers={'ETag': ETAG, **response_headers})
    actions.update_from_response(response, cached_response)

    assert actions.expire_after == expected_expiration


def test_update_from_response__cached_headers_ignored_for_non_304():
    """For a non-304 response, the cached response's headers should not affect expiration"""
    actions = CacheActions.from_request('key', BASIC_REQUEST, CacheSettings(cache_control=True))
    cached_response = CachedResponse(headers={'Cache-Control': 'max-age=0'})
    actions.update_from_response(create_mock_response(headers={}), cached_response)

    assert actions.expire_after is None


def _httpdate_headers(headers: dict, now: datetime) -> dict:
    """Convert any int values for Date and Expires headers to HTTP dates, as offsets in seconds from
    the given time
    """
    return {
        k: format_datetime(now + timedelta(seconds=v), usegmt=True)
        if k in ('Date', 'Expires') and isinstance(v, int)
        else v
        for k, v in headers.items()
    }


@pytest.mark.parametrize(
    'headers, elapsed, expected_seconds',
    [
        # Age reduces the remaining freshness lifetime
        ({'Cache-Control': 'max-age=100'}, 0, 100),
        ({'Cache-Control': 'max-age=100', 'Age': '90'}, 0, 10),
        ({'Cache-Control': 'max-age=100', 'Age': '150'}, 0, -50),
        # ...as does the time taken to receive the response
        ({'Cache-Control': 'max-age=100', 'Age': '90'}, 5, 5),
        ({'Cache-Control': 'max-age=100'}, 5, 95),
        # For a list of Age values, use the first one; ignore invalid values
        ({'Cache-Control': 'max-age=100', 'Age': '90, 10'}, 0, 10),
        ({'Cache-Control': 'max-age=100', 'Age': 'abc'}, 0, 100),
        ({'Cache-Control': 'max-age=100', 'Age': '-5'}, 0, 100),
        # An Age value too large to represent is clamped
        ({'Cache-Control': 'max-age=100', 'Age': '9' * 400}, 0, 100 - 2**31),
        # Expires is relative to Date, so a server clock an hour behind doesn't matter
        ({'Expires': -3600 + 100, 'Date': -3600}, 0, 100),
        ({'Expires': 3600 + 100, 'Date': 3600}, 0, 100),
        # ...or relative to the time received, if Date is missing or invalid
        ({'Expires': 100}, 0, 100),
        ({'Expires': 100, 'Date': 'garbage'}, 0, 100),
        ({'Expires': -100, 'Date': 0}, 0, -100),
        # Age also applies to Expires
        ({'Expires': -3600 + 100, 'Date': -3600, 'Age': '90'}, 0, 10),
        # max-age takes precedence over Expires
        ({'Cache-Control': 'max-age=100', 'Expires': 50, 'Date': 0, 'Age': '10'}, 0, 90),
    ],
)
def test_update_from_response__age_and_date(headers, elapsed, expected_seconds):
    """Expiration from response headers should account for the response's age when received, and
    for Expires relative to Date
    """
    now = utcnow()
    actions = CacheActions.from_request('key', BASIC_REQUEST, CacheSettings(cache_control=True))
    response = create_mock_response(
        headers=_httpdate_headers(headers, now), elapsed=timedelta(seconds=elapsed)
    )
    actions.update_from_response(response)

    # HTTP dates have a resolution of 1 second
    assert abs((actions.expires - now).total_seconds() - expected_seconds) < 2


def test_update_from_response__age_not_applied_to_settings():
    """Age should only affect an expiration given by max-age or Expires, not by settings"""
    now = utcnow()
    settings = CacheSettings(cache_control=True, expire_after=100)
    actions = CacheActions.from_request('key', BASIC_REQUEST, settings)
    actions.update_from_response(create_mock_response(headers={'Age': '90'}))

    assert abs((actions.expires - now).total_seconds() - 100) < 2


@pytest.mark.parametrize(
    'response_headers, expected_seconds',
    [
        # The cached response's Age is not used
        ({}, 100),
        ({'Age': '30'}, 70),
    ],
)
def test_update_from_response__304_age(response_headers, expected_seconds):
    """For a 304 response, the age of the 304 response should be used, not the cached response's"""
    now = utcnow()
    actions = CacheActions.from_request('key', BASIC_REQUEST, CacheSettings(cache_control=True))
    cached_response = CachedResponse(
        headers={'ETag': ETAG, 'Cache-Control': 'max-age=100', 'Age': '90'}
    )
    response = create_mock_response(status_code=304, headers={'ETag': ETAG, **response_headers})
    actions.update_from_response(response, cached_response)

    assert abs((actions.expires - now).total_seconds() - expected_seconds) < 2


@pytest.mark.parametrize('validator_headers', [{'ETag': ETAG}, {'Last-Modified': LAST_MODIFIED}])
@pytest.mark.parametrize(
    'cache_headers',
    [
        {'Cache-Control': 'max-age=0'},
        {'Cache-Control': 'max-age=-1'},
        {'Cache-Control': 'max-age=-5'},
        {'Expires': '0'},
    ],
)
@patch('requests_cache.expiration.utcnow')
def test_update_from_response__revalidate(mock_utcnow, cache_headers, validator_headers):
    """If expiration is 0 and there's a validator, the response should be cached, but with immediate
    expiration
    """
    actions = CacheActions.from_request('key', BASIC_REQUEST, CacheSettings(cache_control=True))
    response = create_mock_response(headers={**cache_headers, **validator_headers})
    actions.update_from_response(response)

    assert actions.expires == mock_utcnow()
    assert actions.skip_write is False


@pytest.mark.parametrize(
    'read_only, headers_changed, expected_skip_write',
    [
        (False, False, True),  # Nothing changed: skip_write should be True (optimization)
        (False, True, False),  # Headers changed, not read_only: should write
        (True, False, True),  # read_only: should remain True even if nothing changed
        (True, True, True),  # read_only + headers changed: skip_write must remain True
    ],
)
def test_update_revalidated_response__skip_write(read_only, headers_changed, expected_skip_write):
    """skip_write should be True when read_only=True or when nothing changed,
    and False when headers/expiration changed and read_only=False
    """
    actions = CacheActions.from_request(
        'key', BASIC_REQUEST, CacheSettings(cache_control=True, read_only=read_only)
    )
    cached_response = create_mock_response(headers={'ETag': ETAG})
    cached_response.expires = None
    new_headers = {'ETag': ETAG, 'X-Custom-Header': 'new'} if headers_changed else {'ETag': ETAG}
    new_response = create_mock_response(status_code=304, headers=new_headers)
    actions.update_revalidated_response(new_response, cached_response)
    assert actions.skip_write is expected_skip_write


@pytest.mark.parametrize('cache_control, expected_skip_write', [(True, True), (False, False)])
def test_update_revalidated_response__no_store(cache_control, expected_skip_write):
    """With cache_control=True, a 304 response with Cache-Control: no-store should not update the
    cached response
    """
    actions = CacheActions.from_request(
        'key', BASIC_REQUEST, CacheSettings(cache_control=cache_control)
    )
    cached_response = create_mock_response(headers={'ETag': ETAG})
    new_response = create_mock_response(
        status_code=304,
        headers={'ETag': ETAG, 'Cache-Control': 'no-store', 'X-Custom-Header': 'new'},
    )
    actions.update_revalidated_response(new_response, cached_response)
    assert actions.skip_write is expected_skip_write


def test_update_revalidated_response__created_at():
    """After revalidation, the cached response's creation time should be reset"""
    actions = CacheActions.from_request('key', BASIC_REQUEST, CacheSettings(cache_control=True))
    cached_response = CachedResponse(
        headers={'ETag': ETAG}, created_at=utcnow() - timedelta(days=1)
    )
    new_response = create_mock_response(status_code=304, headers={'ETag': ETAG})

    before = utcnow()
    cached_response = actions.update_revalidated_response(new_response, cached_response)
    assert before <= cached_response.created_at <= utcnow()


@pytest.mark.parametrize(
    'cached_headers, expected_content_length',
    [
        ({'Content-Length': '11'}, '11'),
        # Don't set both Content-Length and Transfer-Encoding
        ({'Transfer-Encoding': 'chunked'}, None),
    ],
)
@pytest.mark.parametrize('content_length_header', ['Content-Length', 'content-length'])
def test_update_revalidated_response__content_length(
    cached_headers, expected_content_length, content_length_header
):
    """When updating response headers after revalidating a cached response, the cached
    Content-Length should not be updated, and a different Content-Length alone should not
    cause the cached response to be re-saved
    """
    actions = CacheActions.from_request('key', BASIC_REQUEST, CacheSettings(cache_control=True))
    cached_response = CachedResponse(headers={'ETag': ETAG, **cached_headers})
    new_response = create_mock_response(
        status_code=304, headers={'ETag': ETAG, content_length_header: '0'}
    )
    cached_response = actions.update_revalidated_response(new_response, cached_response)

    assert cached_response.headers.get('Content-Length') == expected_content_length
    assert actions.skip_write is True


@pytest.mark.parametrize('directive', IGNORED_DIRECTIVES)
def test_ignored_headers(directive):
    """Ensure that currently unimplemented Cache-Control headers do not affect behavior"""
    request = Request(
        method='GET', url='https://img.site.com/base/img.jpg', headers={'Cache-Control': directive}
    ).prepare()
    settings = CacheSettings(expire_after=1, cache_control=True)
    actions = CacheActions.from_request('key', request, settings)

    assert actions.expire_after == 1
    assert actions.skip_read is False
    assert actions.skip_write is False
