"""CachedSession tests that use mocked responses only"""

import json
import pickle
import sys
from collections import UserDict, defaultdict
from datetime import datetime, timedelta
from email.utils import format_datetime
from logging import getLogger
from pathlib import Path
from pickle import PickleError
from time import sleep, time
from unittest.mock import patch
from urllib.parse import urlencode

import pytest
import requests
from requests import HTTPError, Request, RequestException, Session
from requests.structures import CaseInsensitiveDict

from requests_cache import ALL_METHODS, CachedSession
from requests_cache._utils import get_placeholder_class
from requests_cache.backends import BACKEND_CLASSES, BaseCache
from requests_cache.backends.base import DESERIALIZE_ERRORS
from requests_cache.models import CachedResponse
from requests_cache.policy import (
    DO_NOT_CACHE,
    NO_CACHE_HEADER,
    EXPIRE_IMMEDIATELY,
    NEVER_EXPIRE,
    CacheActions,
    utcnow,
)
from requests_cache.policy.actions import METHOD_OVERRIDE_HEADERS
from requests_cache.session import OriginalSession
from tests.conftest import (
    ETAG,
    MOCKED_URL,
    MOCKED_URL_200_404,
    MOCKED_URL_404,
    MOCKED_URL_500,
    MOCKED_URL_ETAG,
    MOCKED_URL_ETAG_200_404,
    MOCKED_URL_HTTPS,
    MOCKED_URL_JSON,
    MOCKED_URL_REDIRECT,
    MOCKED_URL_REDIRECT_TARGET,
    MOCKED_URL_VARY,
    MOCKED_URL_VARY_REDIRECT,
    MOCKED_URL_VARY_REDIRECT_TARGET,
    START_DT,
    assert_delta_approx_equal,
    mount_mock_adapter,
    patch_normalize_url,
    skip_pypy,
    time_travel,
)

logger = getLogger(__name__)

# Basic initialization
# -----------------------------------------------------


class MyCache(BaseCache):
    pass


def test_init_backend_instance():
    backend = MyCache()
    session = CachedSession(backend=backend)
    assert session.cache is backend


def test_init_unregistered_backend():
    with pytest.raises(ValueError):
        CachedSession(backend='nonexistent')


def test_init_cache_path_expansion():
    session = CachedSession('~', backend='filesystem')
    assert session.cache.cache_dir == Path('~').expanduser()


@patch.dict(BACKEND_CLASSES, {'mongodb': get_placeholder_class()})
def test_init_missing_backend_dependency():
    """Test that the correct error is thrown when a user does not have a dependency installed"""
    with pytest.raises(ImportError):
        CachedSession(backend='mongodb')


def test_wrap():
    vanilla_session = Session()
    vanilla_session.auth = ('user', 'pass')
    vanilla_session.cookies = {'user-id': '123'}
    vanilla_session.headers = {'Accept-Encoding': 'gzip'}
    vanilla_session.verify = False

    session = CachedSession.wrap(vanilla_session, expire_after=60)
    assert isinstance(session, CachedSession)
    assert session.auth == ('user', 'pass')
    assert session.cookies == {'user-id': '123'}
    assert session.headers == {'Accept-Encoding': 'gzip'}
    assert session.verify is False
    assert session.settings.expire_after == 60


def test_repr(mock_session):
    """Test session and cache string representations"""
    mock_session.settings.expire_after = 11
    mock_session.settings.cache_control = True

    assert mock_session.cache.cache_name in repr(mock_session)
    assert 'expire_after=11' in repr(mock_session)
    assert 'cache_control=True' in repr(mock_session)


def test_pickle__disabled():
    with pytest.raises(NotImplementedError):
        pickle.dumps(CachedSession(backend='memory'))


def test_response_defaults(mock_session):
    """Both cached and new responses should always have the following attributes"""
    mock_session.settings.expire_after = utcnow() + timedelta(days=1)
    # url-normalize 2.x (python < 3.10) normalizes custom URL schemes differently than 3.0.1+
    cache_key = '29de1c4491126e0b' if sys.version_info < (3, 10) else '045f15dceb1b8f75'

    response_1 = mock_session.get(MOCKED_URL)
    assert response_1.cache_key == cache_key
    assert isinstance(response_1.created_at, datetime)
    assert isinstance(response_1.expires, datetime)
    assert response_1.from_cache is False
    assert response_1.is_expired is False

    response_2 = mock_session.get(MOCKED_URL)
    assert isinstance(response_2.created_at, datetime)
    assert isinstance(response_2.expires, datetime)
    assert response_2.cache_key == cache_key

    response_3 = mock_session.get(MOCKED_URL)
    assert response_2.created_at == response_3.created_at
    assert response_2.expires == response_3.expires
    assert response_2.from_cache is response_3.from_cache is True
    assert response_2.is_expired is response_3.is_expired is False


# Main combinations of request methods and data fields
# -----------------------------------------------------


@pytest.mark.parametrize('method', ALL_METHODS)
@pytest.mark.parametrize('field', ['params', 'data', 'json'])
def test_all_methods(field, method, mock_session):
    """Test all relevant combinations of methods and data fields. Requests with different request
    params, data, or json should be cached under different keys.
    """
    for params in [{'param_1': 1}, {'param_1': 2}, {'param_2': 2}]:
        assert mock_session.request(method, MOCKED_URL, **{field: params}).from_cache is False
        assert mock_session.request(method, MOCKED_URL, **{field: params}).from_cache is True


@pytest.mark.parametrize('method', ALL_METHODS)
@pytest.mark.parametrize('field', ['params', 'headers', 'data', 'json'])
def test_all_methods__ignored_parameters__not_matched(field, method, mock_session):
    """Test all relevant combinations of methods and data fields. Requests with different request
    params, data, or json should not be cached under different keys based on an ignored param.
    """
    mock_session.settings.ignored_parameters = ['ignored']
    mock_session.settings.match_headers = True
    params_1 = {'ignored': 'value_1', 'param': 'value_1'}
    params_2 = {'ignored': 'value_2', 'param': 'value_1'}
    params_3 = {'ignored': 'value_2', 'param': 'value_2'}

    assert mock_session.request(method, MOCKED_URL, **{field: params_1}).from_cache is False
    assert mock_session.request(method, MOCKED_URL, **{field: params_1}).from_cache is True
    assert mock_session.request(method, MOCKED_URL, **{field: params_2}).from_cache is True
    mock_session.request(method, MOCKED_URL, params={'a': 'b'})
    assert mock_session.request(method, MOCKED_URL, **{field: params_3}).from_cache is False


@pytest.mark.parametrize('method', ALL_METHODS)
@pytest.mark.parametrize('field', ['params', 'headers', 'data', 'json'])
def test_all_methods__ignored_parameters__redacted(field, method, mock_session):
    """Test all relevant combinations of methods and data fields. Requests with ignored params
    should have those values redacted from the cached response.
    """
    mock_session.settings.ignored_parameters = ['ignored']
    params_1 = {'ignored': 'asdf', 'param': 'value_1'}

    mock_session.request(method, MOCKED_URL, **{field: params_1})
    cached_response = mock_session.request(method, MOCKED_URL, **{field: params_1})
    request_url = cached_response.request.url
    headers = cached_response.request.headers
    body = cached_response.request.body.decode('utf-8')

    assert 'ignored' not in cached_response.url or 'ignored=REDACTED' in cached_response.url
    assert 'ignored' not in request_url or 'ignored=REDACTED' in request_url
    assert 'ignored' not in headers or headers['ignored'] == 'REDACTED'
    if field == 'data':
        assert 'ignored=REDACTED' in body
    elif field == 'json':
        body = json.loads(body)
        assert body['ignored'] == 'REDACTED'


def test_ignored_parameters__headers_redacted_case_insensitive(mock_session):
    """Header names are case-insensitive, so a differently-cased header matching
    ignored_parameters should still be redacted"""
    mock_session.settings.ignored_parameters = ['Authorization']
    mock_session.get(MOCKED_URL, headers={'authorization': 'secret-token'})
    cached_response = mock_session.get(MOCKED_URL, headers={'authorization': 'secret-token'})

    assert cached_response.request.headers['Authorization'] == 'REDACTED'


def test_ignored_parameters__content_root_key_redacted(mock_session):
    """Ignored params nested under content_root_key in a JSON body should be redacted"""
    mock_session.settings.content_root_key = 'auth'
    mock_session.settings.ignored_parameters = ['api_key']

    mock_session.post(MOCKED_URL, json={'auth': {'api_key': 'secret-key'}, 'query': 'hello'})
    cached_response = mock_session.post(
        MOCKED_URL, json={'auth': {'api_key': 'secret-key'}, 'query': 'hello'}
    )

    body = json.loads(cached_response.request.body)
    assert body == {'auth': {'api_key': 'REDACTED'}, 'query': 'hello'}


# Variations of relevant request arguments
# -----------------------------------------------------


def test_params_positional_arg(mock_session):
    mock_session.request('GET', MOCKED_URL, {'param_1': 1})
    response = mock_session.request('GET', MOCKED_URL, {'param_1': 1})
    assert 'param_1=1' in response.url


def test_json(mock_session):
    assert mock_session.get(MOCKED_URL_JSON).from_cache is False
    response = mock_session.get(MOCKED_URL_JSON)
    assert response.from_cache is True
    assert response.json()['message'] == 'mock json response'


def test_https(mock_session):
    assert mock_session.get(MOCKED_URL_HTTPS, verify=True).from_cache is False
    assert mock_session.get(MOCKED_URL_HTTPS, verify=True).from_cache is True


def test_verify(mock_session):
    mock_session.get(MOCKED_URL)
    r1 = mock_session.get(MOCKED_URL, verify=True)
    r2 = mock_session.get(MOCKED_URL, verify='/path/to/cert')
    r3 = mock_session.get(MOCKED_URL, verify=False)

    assert r1.from_cache is True
    assert r2.from_cache is True
    assert r3.from_cache is False
    assert r1.cache_key == r2.cache_key


def test_response_history(mock_session):
    """When a request results in redirects:
    * An alias for the redirect should be added to 'redirects' table/collection
    * Both the original and target URLs should be retrievable from the cache
    * CachedResponse.history should be populated with CachedResponse objects
    """
    mock_session.get(MOCKED_URL_REDIRECT)
    r = mock_session.get(MOCKED_URL_REDIRECT_TARGET)

    assert r.from_cache is True
    assert len(mock_session.cache.redirects) == 1

    r2 = mock_session.get(MOCKED_URL_REDIRECT)
    assert isinstance(r2.history[0], CachedResponse)


def test_response_history__ignored_parameters_redacted(mock_session):
    """Ignored params/headers should be redacted from redirect history entries, and from the
    Location header pointing to the redirect target"""
    mock_session.settings.ignored_parameters = ['Authorization', 'api_key']
    mock_session.mock_adapter.register_uri(
        'GET',
        f'{MOCKED_URL_REDIRECT}?api_key=secret-start',
        headers={
            'Content-Type': 'text/plain',
            'Location': f'{MOCKED_URL_REDIRECT_TARGET}?api_key=secret-final',
        },
        status_code=302,
    )

    mock_session.get(
        MOCKED_URL_REDIRECT,
        params={'api_key': 'secret-start'},
        headers={'Authorization': 'secret-token'},
    )
    cached_response = mock_session.get(
        MOCKED_URL_REDIRECT,
        params={'api_key': 'secret-start'},
        headers={'Authorization': 'secret-token'},
    )

    hop = cached_response.history[0]
    assert 'secret-start' not in hop.url
    assert 'secret-start' not in hop.request.url
    assert 'secret-final' not in hop.headers['Location']
    assert hop.request.headers['Authorization'] == 'REDACTED'


@pytest.mark.parametrize(
    'target_origin, redirect_headers, cache_control',
    [
        ('http+mock://attacker.example', {}, False),
        ('http+mock://requests-cache.com', {'Cache-Control': 'no-store'}, True),
    ],
    ids=['cross_origin', 'no_store'],
)
def test_response_history__unsafe_redirect_not_aliased(
    mock_session, target_origin, redirect_headers, cache_control
):
    """A redirect must not be aliased (or otherwise cached under the pre-redirect URL) when it's
    unsafe to do so: either because it crosses origins, or because the redirect itself is marked
    `Cache-Control: no-store` (checked when `cache_control=True`). Regression test for a cache
    poisoning issue where a trusted URL that redirects unsafely would serve the redirect target's
    response from then on.
    """
    mock_session.settings.cache_control = cache_control
    source_url = 'http+mock://requests-cache.com/unsafe-redirect'
    target_url = f'{target_origin}/unsafe-redirect-target'
    mock_session.mock_adapter.register_uri(
        'GET', source_url, headers={**redirect_headers, 'Location': target_url}, status_code=302
    )
    mock_session.mock_adapter.register_uri(
        'GET', target_url, text='redirect target content', status_code=200
    )

    r = mock_session.get(source_url)

    assert mock_session.cache.contains(url=source_url) is False
    assert mock_session.cache.contains(url=target_url) is True
    # `response.cache_key` must reflect where the response was actually stored (the target
    # URL's key), not the pre-redirect source URL's key
    assert r.cache_key == mock_session.cache.create_key(Request('GET', target_url))

    # A second request for the source URL must hit the network again, rather than being served
    # (via a redirect alias) from the target's cache entry
    request_count = mock_session.mock_adapter.call_count
    mock_session.get(source_url)
    assert mock_session.mock_adapter.call_count > request_count
    assert mock_session.mock_adapter.request_history[-1].url == source_url


def test_response_history__cross_origin_redirect_target_expiration(mock_session):
    """A response reached via a cross-origin redirect must keep the expiration for its own URL,
    rather than inheriting the expiration matched by the pre-redirect URL
    """
    source_url = 'http+mock://requests-cache.com/expiring-redirect'
    target_url = 'http+mock://other.example/expiring-redirect-target'
    mock_session.mock_adapter.register_uri(
        'GET', source_url, headers={'Location': target_url}, status_code=302
    )
    mock_session.mock_adapter.register_uri('GET', target_url, text='target content')
    mock_session.settings.urls_expire_after = {'requests-cache.com': NEVER_EXPIRE, '*': 60}

    mock_session.get(source_url)

    cached = mock_session.cache.get_response(
        mock_session.cache.create_key(Request('GET', target_url))
    )
    assert cached.expires is not None


def test_response_history__redirect_back_to_same_origin(mock_session):
    """A redirect chain that passes through another origin and back (A/x -> B -> A/y) must not be
    aliased, even though A/x and A/y share an origin, since B chose where the chain led
    """
    source_url = 'http+mock://requests-cache.com/bounce-source'
    other_origin_url = 'http+mock://other.example/bounce'
    target_url = 'http+mock://requests-cache.com/bounce-target'
    mock_session.mock_adapter.register_uri(
        'GET', source_url, headers={'Location': other_origin_url}, status_code=302
    )
    mock_session.mock_adapter.register_uri(
        'GET', other_origin_url, headers={'Location': target_url}, status_code=302
    )
    mock_session.mock_adapter.register_uri('GET', target_url, text='target content')

    mock_session.get(source_url)

    assert mock_session.cache.contains(url=source_url) is False
    request_count = mock_session.mock_adapter.call_count
    mock_session.get(source_url)
    assert mock_session.mock_adapter.call_count > request_count


def test_response_history__stale_entry_removed_after_unsafe_redirect(mock_session):
    """If a URL was cached via a safe redirect and later redirects unsafely, its previous cache
    entry must be removed rather than continuing to be served or revalidated
    """
    source_url = 'http+mock://requests-cache.com/changing-redirect'
    safe_target_url = 'http+mock://requests-cache.com/changing-redirect-target'
    unsafe_target_url = 'http+mock://other.example/changing-redirect-target'
    mock_session.mock_adapter.register_uri(
        'GET', source_url, headers={'Location': safe_target_url}, status_code=302
    )
    mock_session.mock_adapter.register_uri('GET', safe_target_url, text='safe content')
    mock_session.mock_adapter.register_uri('GET', unsafe_target_url, text='other content')
    mock_session.get(source_url)
    assert mock_session.cache.contains(url=source_url) is True

    mock_session.mock_adapter.register_uri(
        'GET', source_url, headers={'Location': unsafe_target_url}, status_code=302
    )
    mock_session.get(source_url, force_refresh=True)

    assert mock_session.cache.contains(url=source_url) is False
    source_key = mock_session.cache.create_key(Request('GET', source_url))
    assert source_key not in mock_session.cache.redirects
    request_count = mock_session.mock_adapter.call_count
    mock_session.get(source_url)
    assert mock_session.mock_adapter.call_count > request_count


@skip_pypy  # time-machine doesn't work on PyPy
@pytest.mark.parametrize('cache_control', [True, False])
def test_response_history__redirect_to_cached_keeps_expiration(mock_session, cache_control):
    """A redirect to a cached response must not extend that response's expiration, whether it
    came from an Expires header (treated as an absolute time) or from expire_after
    """
    mock_session.settings.cache_control = cache_control
    mock_session.settings.expire_after = 3600
    mock_session.mock_adapter.register_uri(
        'GET',
        MOCKED_URL_REDIRECT_TARGET,
        text='target content',
        headers={
            'Date': format_datetime(START_DT, usegmt=True),
            'Expires': format_datetime(START_DT + timedelta(hours=1), usegmt=True),
        },
    )
    with time_travel(START_DT):
        target_response = mock_session.get(MOCKED_URL_REDIRECT_TARGET)

    with time_travel(START_DT + timedelta(minutes=50)):
        response = mock_session.get(MOCKED_URL_REDIRECT)

    assert response.from_cache is True
    source_response = mock_session.cache.get_response(
        mock_session.cache.create_key(Request('GET', MOCKED_URL_REDIRECT))
    )
    assert_delta_approx_equal(source_response.expires, target_response.expires, 0)


# Request matching
# -----------------------------------------------------


@pytest.mark.parametrize('method', ['POST', 'PUT'])
def test_raw_data(method, mock_session):
    """POST and PUT requests with different data (raw) should be cached under different keys"""
    assert mock_session.request(method, MOCKED_URL, data='raw data').from_cache is False
    assert mock_session.request(method, MOCKED_URL, data='raw data').from_cache is True
    assert (
        mock_session.request(method, MOCKED_URL, data='{"data": "new raw data"}').from_cache
        is False
    )


@pytest.mark.parametrize('field', ['params', 'data', 'json'])
def test_normalize_params(field, mock_session):
    """Test normalization with different combinations of data fields"""
    params = {'a': 'a', 'b': ['1', '2', '3'], 'c': '4'}
    reversed_params = dict(sorted(params.items(), reverse=True))

    assert mock_session.get(MOCKED_URL, **{field: params}).from_cache is False
    assert mock_session.get(MOCKED_URL, **{field: params}).from_cache is True
    assert mock_session.post(MOCKED_URL, **{field: params}).from_cache is False
    assert mock_session.post(MOCKED_URL, **{field: params}).from_cache is True
    assert mock_session.post(MOCKED_URL, **{field: reversed_params}).from_cache is True
    assert mock_session.post(MOCKED_URL, **{field: {'a': 'b'}}).from_cache is False


@pytest.mark.parametrize('mapping_class', [dict, UserDict, CaseInsensitiveDict])
def test_normalize_params__custom_dicts(mapping_class, mock_session):
    """Test normalization with different dict-like classes"""
    params = {'a': 'a', 'b': ['1', '2', '3'], 'c': '4'}
    params = mapping_class(params.items())

    assert mock_session.get(MOCKED_URL, params=params).from_cache is False
    assert mock_session.get(MOCKED_URL, params=params).from_cache is True
    assert mock_session.post(MOCKED_URL, params=params).from_cache is False
    assert mock_session.post(MOCKED_URL, params=params).from_cache is True


def test_normalize_params__serialized_body(mock_session):
    """Test normalization for serialized request body content"""
    headers = {'Content-Type': 'application/json'}
    params = {'a': 'a', 'b': ['1', '2', '3'], 'c': '4'}
    sorted_params = json.dumps(params)
    reversed_params = json.dumps(dict(sorted(params.items(), reverse=True)))

    assert mock_session.post(MOCKED_URL, headers=headers, data=sorted_params).from_cache is False
    assert mock_session.post(MOCKED_URL, headers=headers, data=sorted_params).from_cache is True
    assert mock_session.post(MOCKED_URL, headers=headers, data=reversed_params).from_cache is True


def test_normalize_params__urlencoded_body(mock_session):
    headers = {'Content-Type': 'application/x-www-form-urlencoded'}
    params = urlencode({'a': 'a', 'b': '!@#$%^&*()[]', 'c': '4'})

    assert mock_session.post(MOCKED_URL, headers=headers, data=params).from_cache is False
    assert mock_session.post(MOCKED_URL, headers=headers, data=params).from_cache is True
    assert mock_session.post(MOCKED_URL, headers=headers, data=params).from_cache is True


def test_normalize_params__non_json_body(mock_session):
    """For serialized request body content that isn't in JSON format, no normalization is expected"""
    assert mock_session.post(MOCKED_URL, data=b'key_1=value_1,key_2=value_2').from_cache is False
    assert mock_session.post(MOCKED_URL, data=b'key_1=value_1,key_2=value_2').from_cache is True
    assert mock_session.post(MOCKED_URL, data=b'key_2=value_2,key_1=value_1').from_cache is False


def test_normalize_params__url(mock_session):
    """Test URL variations that should all result in the same key"""
    urls = [
        'https://site.com?param_1=value_1&param_2=value_2',
        'https://site.com?param_2=value_2&param_1=value_1',
        'https://site.com:443?param_1=value_1&param_2=value_2',
        'HTTPS://site.com?param_1=value_1&param_2=value_2',
    ]

    def fetch_request(url):
        return mock_session.prepare_request(requests.Request('GET', url))

    keys = [mock_session.cache.create_key(fetch_request(url)) for url in urls]
    assert len(set(keys)) == 1


def test_match_headers(mock_session):
    """With match_headers, requests with different headers should have different cache keys"""
    mock_session.settings.match_headers = True
    headers_list = [
        {'Accept': 'application/json'},
        {'Accept': 'text/xml'},
        {'Accept': 'custom'},
        None,
    ]
    for headers in headers_list:
        assert mock_session.get(MOCKED_URL, headers=headers).from_cache is False
        assert mock_session.get(MOCKED_URL, headers=headers).from_cache is True


@pytest.mark.parametrize(
    'kwargs',
    [
        {'expire_after': 60},
        {'only_if_cached': True},
        {'headers': {'Cache-Control': 'max-stale=60'}},
    ],
)
def test_match_headers__cache_directives(mock_session, kwargs):
    """With match_headers=True, per-request cache options and Cache-Control request headers should
    use the same cache entry as a request without them
    """
    mock_session.settings.match_headers = True
    assert mock_session.get(MOCKED_URL).from_cache is False
    response = mock_session.get(MOCKED_URL, **kwargs)
    assert response.status_code == 200
    assert response.from_cache is True


@pytest.mark.parametrize('kwargs', [{'force_refresh': True}, {'expire_after': DO_NOT_CACHE}])
def test_match_headers__cache_directives__refresh(mock_session, kwargs):
    """With match_headers=True, a request that skips reading the cache should not add a separate
    cache entry, and a force refresh should replace the entry used by other requests
    """
    mock_session.settings.match_headers = True
    # Create the first response in the past, so a refreshed response has a later timestamp even
    # with a coarse system clock (e.g., ~15ms resolution on Windows)
    with time_travel(START_DT):
        response_1 = mock_session.get(MOCKED_URL)
    response_2 = mock_session.get(MOCKED_URL, **kwargs)
    response_3 = mock_session.get(MOCKED_URL)

    assert response_2.from_cache is False
    assert response_3.from_cache is True
    assert len(mock_session.cache.responses) == 1
    if kwargs.get('force_refresh'):
        assert response_2.cache_key == response_1.cache_key
        assert response_3.created_at > response_1.created_at


def test_match_headers__normalize(mock_session):
    """With match_headers, the same headers (in any order) should have the same cache key"""
    mock_session.settings.match_headers = True
    headers = {'Accept': 'application/json', 'Custom': 'abc'}
    reversed_headers = {'Custom': 'abc', 'Accept': 'application/json'}
    assert mock_session.get(MOCKED_URL, headers=headers).from_cache is False
    assert mock_session.get(MOCKED_URL, headers=reversed_headers).from_cache is True


def test_match_headers__list(mock_session):
    """match_headers can optionally be a list of specific headers to include"""
    mock_session.settings.match_headers = ['Accept']
    headers_1 = {'Accept': 'application/json', 'User-Agent': 'qutebrowser'}
    headers_2 = {'Accept': 'application/json', 'User-Agent': 'Firefox'}
    headers_3 = {'Accept': 'text/plain', 'User-Agent': 'qutebrowser'}

    assert mock_session.get(MOCKED_URL, headers=headers_1).from_cache is False
    assert mock_session.get(MOCKED_URL, headers=headers_1).from_cache is True
    assert mock_session.get(MOCKED_URL, headers=headers_2).from_cache is True
    assert mock_session.get(MOCKED_URL, headers=headers_3).from_cache is False


def test_match_headers__vary(mock_session):
    """Vary should be used to validate headers, if available.
    It should also override `match_headers` for the secondary cache key, if both are provided.
    """
    headers_1 = {'Accept': 'application/json', 'User-Agent': 'qutebrowser'}
    headers_2 = {'Accept': 'application/json', 'User-Agent': 'Firefox'}
    headers_3 = {'Accept': 'text/plain', 'User-Agent': 'qutebrowser'}
    mock_session.get(MOCKED_URL_VARY, headers=headers_1)

    assert mock_session.get(MOCKED_URL_VARY, headers=headers_1).from_cache is True
    assert mock_session.get(MOCKED_URL_VARY, headers=headers_2).from_cache is True
    # First request with mismatched Vary header is a cache miss
    assert mock_session.get(MOCKED_URL_VARY, headers=headers_3).from_cache is False
    # Second request with same mismatched headers should now be a cache hit
    # (stored under Vary-qualified key on the previous miss)
    assert mock_session.get(MOCKED_URL_VARY, headers=headers_3).from_cache is True


def test_match_headers__vary_alternating(mock_session):
    """Alternating between two Accept values should not cause endless cache misses.
    After the first round of requests, each variant should be cached under its own
    Vary-qualified key and served from cache on subsequent requests.
    """
    headers_json = {'Accept': 'application/json'}
    headers_html = {'Accept': 'text/html'}

    # First round: both are cache misses (populating the cache)
    assert mock_session.get(MOCKED_URL_VARY, headers=headers_json).from_cache is False
    assert mock_session.get(MOCKED_URL_VARY, headers=headers_html).from_cache is False

    # Second round: both should be cache hits
    assert mock_session.get(MOCKED_URL_VARY, headers=headers_json).from_cache is True
    assert mock_session.get(MOCKED_URL_VARY, headers=headers_html).from_cache is True

    # Third round: still cache hits
    assert mock_session.get(MOCKED_URL_VARY, headers=headers_json).from_cache is True
    assert mock_session.get(MOCKED_URL_VARY, headers=headers_html).from_cache is True


def test_vary_mismatch__only_if_cached(mock_session):
    """A cached response that fails the Vary check is a plain cache miss: a
    cache-only request for a different variant must return 504 instead of
    sending a new request
    """
    url = f'{MOCKED_URL}/vary-only-if-cached'
    mock_session.mock_adapter.register_uri(
        'GET', url, headers={'Vary': 'Accept-Language'}, text='English', status_code=200
    )
    mock_session.get(url, headers={'Accept-Language': 'en'})
    n_calls = mock_session.mock_adapter.call_count

    response = mock_session.get(url, headers={'Accept-Language': 'fr'}, only_if_cached=True)
    assert response.status_code == 504
    assert mock_session.mock_adapter.call_count == n_calls


def test_vary_mismatch__no_validation_headers(mock_session):
    """A request for a different variant must not carry the cached variant's
    validators, and a 304 response must not resurrect its body
    """
    url = f'{MOCKED_URL}/vary-validators'
    mock_session.settings.expire_after = 0
    mock_session.mock_adapter.register_uri(
        'GET',
        url,
        headers={'Vary': 'Accept-Language', 'ETag': '"en-variant"'},
        text='English',
        status_code=200,
    )
    mock_session.get(url, headers={'Accept-Language': 'en'})

    def respond(request, context):
        if request.headers.get('If-None-Match'):
            context.status_code = 304
            return ''
        return 'Français'

    mock_session.mock_adapter.register_uri('GET', url, text=respond)
    response = mock_session.get(url, headers={'Accept-Language': 'fr'})

    last_request = mock_session.mock_adapter.request_history[-1]
    assert 'If-None-Match' not in last_request.headers
    assert response.status_code == 200
    assert response.text == 'Français'


def test_vary_mismatch__filter_fn_deletes_primary_entry(mock_session):
    """If a Vary mismatch produces no secondary key (e.g. ``Vary: *``), the new
    response is addressed to the same primary key as the old mismatched entry.
    If ``filter_fn`` then rejects that response, the old entry must be deleted
    rather than left in the cache.
    """
    url = f'{MOCKED_URL}/vary-filter-star'
    mock_session.mock_adapter.register_uri(
        'GET', url, headers={'Vary': '*'}, text='Starred', status_code=200
    )
    mock_session.get(url, headers={'Accept-Language': 'en'})
    assert mock_session.cache.contains(url=url)

    mock_session.settings.filter_fn = lambda r: r.request.headers.get('Accept-Language') != 'fr'
    response = mock_session.get(url, headers={'Accept-Language': 'fr'})
    assert response.status_code == 200
    assert response.from_cache is False
    assert not mock_session.cache.contains(url=url)
    # A request for the original variant is a miss again (old entry is gone)
    assert mock_session.get(url, headers={'Accept-Language': 'en'}).from_cache is False


def test_vary_mismatch__filter_fn_no_delete_on_504(mock_session, monkeypatch):
    """With ``only_if_cached``, a Vary mismatch that produces a secondary key but
    misses on lookup returns a synthetic 504 without writing anything. If
    ``filter_fn`` rejects the 504 response, no delete must be attempted on the
    (never written) secondary key.
    """
    url = f'{MOCKED_URL}/vary-filter-504'
    mock_session.mock_adapter.register_uri(
        'GET', url, headers={'Vary': 'Accept-Language'}, text='English', status_code=200
    )
    mock_session.get(url, headers={'Accept-Language': 'en'})
    assert mock_session.cache.contains(url=url)

    deletes = []
    monkeypatch.setattr(mock_session.cache, 'delete', lambda *args, **kwargs: deletes.append(args))
    mock_session.settings.filter_fn = lambda r: r.request.headers.get('Accept-Language') != 'fr'
    n_calls = mock_session.mock_adapter.call_count

    response = mock_session.get(url, headers={'Accept-Language': 'fr'}, only_if_cached=True)
    assert response.status_code == 504
    assert mock_session.mock_adapter.call_count == n_calls
    assert deletes == []
    assert mock_session.cache.contains(url=url)


def test_match_headers__vary_authorization(mock_session):
    """When Vary headers overlaps with ignored_parameters and the header is present on the
    request, it's always a cache miss (prevents cross-user cache leakage).
    """
    url = f'{MOCKED_URL}/vary-auth'
    mock_session.mock_adapter.register_uri(
        'GET', url, headers={'Vary': 'Authorization'}, text='mock response', status_code=200
    )
    mock_session.settings.ignored_parameters = ['Authorization']

    # Header present: always a miss
    r1 = mock_session.get(url, headers={'Authorization': 'Bearer user-1-token'})
    r2 = mock_session.get(url, headers={'Authorization': 'Bearer user-1-token'})
    assert r1.from_cache is False
    assert r2.from_cache is False

    # Header missing: no collision risk, proceed as normal
    r3 = mock_session.get(url)
    r4 = mock_session.get(url)
    assert r3.from_cache is False
    assert r4.from_cache is True


@pytest.mark.parametrize(
    'headers, expected_from_cache',
    [
        ({'Accept': 'text/plain', 'Accept-Language': 'en-US'}, True),
        ({'Accept-Language': 'en-US'}, True),
        ({'Accept-Language': 'en-GB'}, False),
        ({'Accept': 'application/json'}, False),
        ({}, False),
    ],
)
def test_match_headers__vary_with_redirects(headers, expected_from_cache, mock_session):
    """With Vary + redirects, Vary should match against the last request in the redirect chain.
    * 1st response has `Vary: Accept` (shouldn't be matched)
    * 2nd response has `Vary: Accept-Language` (should be matched)
    """
    r = mock_session.get(
        MOCKED_URL_VARY_REDIRECT,
        headers={'Accept': 'text/plain', 'Accept-Language': 'en-US'},
    )
    assert r.url == MOCKED_URL_VARY_REDIRECT_TARGET

    r2 = mock_session.get(MOCKED_URL_VARY_REDIRECT, headers=headers)
    assert r2.from_cache is expected_from_cache


def test_match_headers__vary_alternating_with_redirects(mock_session):
    """Secondary Vary lookup should work correctly through redirect chains.
    Each Accept-Language variant should be cached under its own Vary-qualified key.
    """
    headers_en = {'Accept': 'text/plain', 'Accept-Language': 'en-US'}
    headers_gb = {'Accept': 'text/plain', 'Accept-Language': 'en-GB'}

    # First round: both are cache misses
    assert mock_session.get(MOCKED_URL_VARY_REDIRECT, headers=headers_en).from_cache is False
    assert mock_session.get(MOCKED_URL_VARY_REDIRECT, headers=headers_gb).from_cache is False

    # Second round: both should be cache hits
    assert mock_session.get(MOCKED_URL_VARY_REDIRECT, headers=headers_en).from_cache is True
    assert mock_session.get(MOCKED_URL_VARY_REDIRECT, headers=headers_gb).from_cache is True


def test_include_get_headers():
    """include_get_headers is aliased to match_headers for backwards-compatibility"""
    session = CachedSession(include_get_headers=True, backend='memory')
    assert session.settings.match_headers is True


# Error handling
# -----------------------------------------------------


@pytest.mark.parametrize('exception_cls', DESERIALIZE_ERRORS)
def test_cache_error(exception_cls, mock_session):
    """If there is an error while fetching a cached response, a new one should be fetched"""
    mock_session.get(MOCKED_URL)

    with patch.object(mock_session.cache.responses.serializer, 'loads', side_effect=exception_cls):
        assert mock_session.get(MOCKED_URL).from_cache is False


@skip_pypy
@pytest.mark.parametrize('url', [MOCKED_URL, MOCKED_URL_ETAG])
def test_expired_request_error(url, mock_session):
    """Without stale_if_error (default), if there is an error while re-fetching an expired
    response, the request should be re-raised
    """
    mock_session.settings.stale_if_error = False
    mock_session.settings.expire_after = 1

    with time_travel(START_DT):
        mock_session.get(url)

    with patch.object(mock_session.cache, 'save_response', side_effect=ValueError):
        with time_travel(START_DT + timedelta(seconds=1.1)):
            with pytest.raises(ValueError):
                mock_session.get(url)


@skip_pypy
@pytest.mark.parametrize('url', [MOCKED_URL, MOCKED_URL_ETAG])
def test_stale_if_error__exception(url, mock_session):
    """With stale_if_error, expect to get old cache data if there is an exception during a request"""
    mock_session.settings.stale_if_error = True
    mock_session.settings.expire_after = 1
    with time_travel(START_DT):
        assert mock_session.get(url).from_cache is False
        assert mock_session.get(url).from_cache is True

    with patch.object(mock_session.cache, 'save_response', side_effect=RequestException):
        with time_travel(START_DT + timedelta(seconds=1.1)):
            response = mock_session.get(url)
            assert response.from_cache is True and response.is_expired is True


@skip_pypy
@pytest.mark.parametrize('url', [MOCKED_URL_200_404, MOCKED_URL_ETAG_200_404])
def test_stale_if_error__error_code(url, mock_session):
    """With stale_if_error, expect to get old cache data if a response has an error status code,
    that is not in allowable_codes.
    """
    mock_session.settings.stale_if_error = True
    mock_session.settings.expire_after = 1
    mock_session.settings.allowable_codes = (200,)

    with time_travel(START_DT):
        assert mock_session.get(url).status_code == 200

    with time_travel(START_DT + timedelta(seconds=1.1)):
        response = mock_session.get(url)

        assert response.status_code == 200
        assert response.from_cache is True
        assert response.is_expired is True


@skip_pypy
@pytest.mark.parametrize('url', [MOCKED_URL_200_404, MOCKED_URL_ETAG_200_404])
def test_stale_if_error__error_code_in_allowable_codes(url, mock_session):
    """With stale_if_error, expect to get the failed response if a response has an error status code,
    that is in allowable_codes.
    """
    mock_session.settings.stale_if_error = True
    mock_session.settings.expire_after = 1
    mock_session.settings.allowable_codes = (200, 404)

    with time_travel(START_DT):
        assert mock_session.get(url).status_code == 200

    with time_travel(START_DT + timedelta(seconds=1.1)):
        response = mock_session.get(url)

        assert response.status_code == 404
        assert response.from_cache is False
        assert response.is_expired is False


@pytest.mark.parametrize('url', [MOCKED_URL_200_404, MOCKED_URL_ETAG_200_404])
def test_stale_if_error__max_stale(url, mock_session):
    """With stale_if_error as a time value, expect to get old cache data if a response has an error
    status code AND it is expired by less than the specified time
    """
    mock_session.settings.stale_if_error = timedelta(seconds=15)
    mock_session.settings.expire_after = utcnow() - timedelta(seconds=10)
    mock_session.settings.allowable_codes = (200,)
    mock_session.get(url)

    response = mock_session.get(url)
    assert response.from_cache is True
    assert response.is_expired is True

    mock_session.settings.stale_if_error = 5
    with pytest.raises(HTTPError):
        mock_session.get(url)


def test_stale_if_error__response_header(mock_session):
    """A `stale-if-error` response header (with `cache_control=True`) should be honored on a later
    failed refresh, even though it wasn't set via settings or on the later request. Regression test
    for issue #1189.
    """
    url = f'{MOCKED_URL}/response-stale-if-error'
    mock_session.settings.cache_control = True
    mock_session.mock_adapter.register_uri(
        'GET',
        url,
        text='original content',
        headers={'Cache-Control': 'max-age=0, stale-if-error=60', 'ETag': 'original'},
    )
    mock_session.get(url)

    mock_session.mock_adapter.register_uri('GET', url, status_code=500, text='server error')
    response = mock_session.get(url)

    assert response.status_code == 200
    assert response.from_cache is True
    assert response.text == 'original content'


def test_stale_if_error_is_scoped_to_matching_vary_response(mock_session):
    """A `stale-if-error` response header recovered from a cached response that doesn't match
    `Vary` must not apply to a different, matching variant that lacks that header.
    """
    url = f'{MOCKED_URL}/vary-stale-if-error'
    json_headers = {'Accept': 'application/json'}
    html_headers = {'Accept': 'text/html'}
    mock_session.settings.cache_control = True

    mock_session.mock_adapter.register_uri(
        'GET',
        url,
        text='json',
        headers={
            'Vary': 'Accept',
            'ETag': 'json',
            'Cache-Control': 'max-age=0, stale-if-error=60',
        },
    )
    assert mock_session.get(url, headers=json_headers).text == 'json'

    mock_session.mock_adapter.register_uri(
        'GET',
        url,
        text='html',
        headers={
            'Vary': 'Accept',
            'ETag': 'html',
            'Cache-Control': 'max-age=0',
        },
    )
    assert mock_session.get(url, headers=html_headers).text == 'html'

    mock_session.mock_adapter.register_uri('GET', url, status_code=500, text='server error')
    response = mock_session.get(url, headers=html_headers)

    assert response.status_code == 500
    assert response.from_cache is False


def test_old_data_on_error():
    """stale_if_error is aliased to old_data_on_error for backwards-compatibility"""
    session = CachedSession(old_data_on_error=True, backend='memory')
    assert session.settings.stale_if_error is True


def test_cache_disabled(mock_session):
    mock_session.get(MOCKED_URL)
    with mock_session.cache_disabled():
        for _ in range(2):
            assert mock_session.get(MOCKED_URL).from_cache is False
    assert mock_session.get(MOCKED_URL).from_cache is True


def test_cache_disabled__nested(mock_session):
    mock_session.get(MOCKED_URL)
    with mock_session.cache_disabled():
        mock_session.get(MOCKED_URL)
        with mock_session.cache_disabled():
            for _ in range(2):
                assert mock_session.get(MOCKED_URL).from_cache is False
    assert mock_session.get(MOCKED_URL).from_cache is True


@pytest.mark.parametrize('error', [PickleError, EOFError])
def test_unpickle_errors(mock_session, error):
    """If there is an error during deserialization, the request should be made again"""
    assert mock_session.get(MOCKED_URL_JSON).from_cache is False

    with patch.object(mock_session.cache.responses.serializer, 'loads', side_effect=error):
        resp = mock_session.get(MOCKED_URL_JSON)
        assert resp.from_cache is False
        assert resp.json()['message'] == 'mock json response'

    resp = mock_session.get(MOCKED_URL_JSON)
    assert resp.from_cache is True
    assert resp.json()['message'] == 'mock json response'


# Additional CachedSession settings and methods
# -----------------------------------------------------


def test_allowable_codes(mock_session):
    mock_session.settings.allowable_codes = (200, 404)

    # This request should be cached
    mock_session.get(MOCKED_URL_404)
    assert mock_session.cache.contains(url=MOCKED_URL_404)
    assert mock_session.get(MOCKED_URL_404).from_cache is True

    # This request should be filtered out on both read and write
    mock_session.get(MOCKED_URL_500)
    assert not mock_session.cache.contains(url=MOCKED_URL_500)
    assert mock_session.get(MOCKED_URL_500).from_cache is False


def test_allowable_methods(mock_session):
    mock_session.settings.allowable_methods = ['GET', 'OPTIONS']

    # This request should be cached
    mock_session.options(MOCKED_URL)
    assert mock_session.cache.contains(request=Request('OPTIONS', MOCKED_URL))
    assert mock_session.options(MOCKED_URL).from_cache is True

    # These requests should be filtered out on both read and write
    mock_session.put(MOCKED_URL)
    assert not mock_session.cache.contains(request=Request('PUT', MOCKED_URL))
    assert mock_session.put(MOCKED_URL).from_cache is False

    mock_session.patch(MOCKED_URL)
    assert not mock_session.cache.contains(request=Request('PATCH', MOCKED_URL))
    assert mock_session.patch(MOCKED_URL).from_cache is False

    mock_session.delete(MOCKED_URL)
    assert not mock_session.cache.contains(request=Request('DELETE', MOCKED_URL))
    assert mock_session.delete(MOCKED_URL).from_cache is False


@pytest.mark.parametrize('override_header', METHOD_OVERRIDE_HEADERS)
def test_allowable_methods__override_headers(override_header, mock_session):
    mock_session.settings.allowable_methods = ['GET']

    # In this case the request should not be cached, since POST is not allowed
    mock_session.post(MOCKED_URL)
    r = mock_session.post(MOCKED_URL)
    assert r.from_cache is False
    assert not mock_session.cache.contains(request=Request('POST', MOCKED_URL))

    # In this case the request should be cached, since the overridden method is GET
    mock_session.post(MOCKED_URL, headers={override_header: 'GET'})
    r = mock_session.post(MOCKED_URL, headers={override_header: 'GET'})
    assert r.from_cache is True
    assert mock_session.cache.contains(request=Request('POST', MOCKED_URL))


def test_always_revalidate(mock_session):
    """The session always_revalidate option should send a conditional request, if possible"""
    mock_session.settings.expire_after = 60
    response_1 = mock_session.get(MOCKED_URL_ETAG)
    response_2 = mock_session.get(MOCKED_URL_ETAG)
    mock_session.mock_adapter.register_uri('GET', MOCKED_URL_ETAG, status_code=304)

    mock_session.settings.always_revalidate = True
    response_3 = mock_session.get(MOCKED_URL_ETAG)
    response_4 = mock_session.get(MOCKED_URL_ETAG)

    assert response_1.from_cache is False
    assert response_2.from_cache is True
    assert response_3.from_cache is True and response_3.revalidated is True
    assert response_4.from_cache is True and response_4.revalidated is True

    # Expect expiration to get reset after revalidation
    assert response_2.expires < response_4.expires


def test_default_ignored_parameters(mock_session):
    """Common auth params and headers (for OAuth2, etc.) should be ignored by default"""
    mock_session.get(
        MOCKED_URL,
        params={'access_token': 'token'},
        headers={'Authorization': 'Bearer token'},
    )
    response = mock_session.get(
        MOCKED_URL,
        params={'access_token': 'token'},
        headers={'Authorization': 'Bearer token'},
    )
    assert response.from_cache is True

    unauthenticated_response = mock_session.get(MOCKED_URL)
    assert unauthenticated_response.from_cache is False

    assert 'access_token=REDACTED' in response.url
    assert 'access_token=REDACTED' in response.request.url
    assert response.request.headers['Authorization'] == 'REDACTED'


@patch_normalize_url
def test_filter_fn(mock_normalize_url, mock_session):
    mock_session.settings.filter_fn = lambda r: r.request.url != MOCKED_URL_JSON

    # This request should be cached
    mock_session.get(MOCKED_URL)
    assert mock_session.cache.contains(url=MOCKED_URL)
    assert mock_session.get(MOCKED_URL).from_cache is True

    # This request should be filtered out on both read and write
    mock_session.get(MOCKED_URL_JSON)
    assert not mock_session.cache.contains(url=MOCKED_URL_JSON)
    assert mock_session.get(MOCKED_URL_JSON).from_cache is False


@patch_normalize_url
def test_filter_fn__retroactive(mock_normalize_url, mock_session):
    """filter_fn should also apply to previously cached responses"""
    mock_session.get(MOCKED_URL_JSON)
    mock_session.settings.filter_fn = lambda r: r.request.url != MOCKED_URL_JSON
    mock_session.get(MOCKED_URL_JSON)
    assert not mock_session.cache.contains(url=MOCKED_URL_JSON)


def test_filter_fn__cross_origin_redirect(mock_session):
    """filter_fn must delete the cache entry for a response reached via a cross-origin redirect,
    which is stored under the target URL's key rather than the pre-redirect URL's
    """
    source_url = 'http+mock://requests-cache.com/filtered-cross-origin-redirect'
    target_url = 'http+mock://attacker.example/filtered-cross-origin-target'
    mock_session.mock_adapter.register_uri(
        'GET', source_url, headers={'Location': target_url}, status_code=302
    )
    mock_session.mock_adapter.register_uri(
        'GET', target_url, text='cross-origin content', status_code=200
    )
    mock_session.settings.filter_fn = lambda r: r.request.url != target_url

    mock_session.get(source_url)

    assert mock_session.cache.contains(url=target_url) is False


def test_key_fn(mock_session):
    def create_custom_key(request, **kwargs):
        """Create a key based on only the request URL (without params)"""
        return request.url.split('?')[0]

    mock_session.settings.key_fn = create_custom_key
    mock_session.get(MOCKED_URL)
    response = mock_session.get(MOCKED_URL, params={'k': 'v'})
    assert response.from_cache is True


def test_hooks(mock_session):
    state = defaultdict(int)
    mock_session.get(MOCKED_URL)

    for hook in ('response',):

        def hook_func(r, *args, **kwargs):
            state[hook] += 1
            assert r.from_cache is True
            return r

        for _ in range(5):
            mock_session.get(MOCKED_URL, hooks={hook: hook_func})
        assert state[hook] == 5


@pytest.mark.parametrize(
    'cached_url, url, expected_calls',
    [
        (None, MOCKED_URL, {MOCKED_URL: 1}),
        (MOCKED_URL, MOCKED_URL, {MOCKED_URL: 1}),
        (None, MOCKED_URL_REDIRECT, {MOCKED_URL_REDIRECT: 1, MOCKED_URL_REDIRECT_TARGET: 1}),
        (
            MOCKED_URL_REDIRECT_TARGET,
            MOCKED_URL_REDIRECT,
            {MOCKED_URL_REDIRECT: 1, MOCKED_URL_REDIRECT_TARGET: 1},
        ),
    ],
    ids=['miss', 'hit', 'redirect', 'redirect to cached'],
)
def test_hooks__called_once_per_response(mock_session, cached_url, url, expected_calls):
    """Response hooks should be called exactly once per response, including cached responses
    and each response in a redirect chain
    """
    if cached_url:
        mock_session.get(cached_url)
    calls = defaultdict(int)

    def hook_func(r, *args, **kwargs):
        calls[r.url] += 1
        return r

    mock_session.get(url, hooks={'response': hook_func})
    assert calls == expected_calls


def test_hooks__revalidated_response(mock_session):
    """Response hooks should be called for the cached response returned after a 304 response,
    not just for the 304 response itself
    """
    mock_session.settings.always_revalidate = True
    mock_session.get(MOCKED_URL_ETAG)
    mock_session.mock_adapter.register_uri('GET', MOCKED_URL_ETAG, status_code=304)
    hooked_responses = []

    def hook_func(r, *args, **kwargs):
        hooked_responses.append(r)
        return r

    response = mock_session.get(MOCKED_URL_ETAG, hooks={'response': hook_func})
    assert response.revalidated is True
    assert any(r is response for r in hooked_responses)


def test_expire_after_alias(mock_session):
    """CachedSession has an `expire_after` property for backwards-compatibility"""
    mock_session.expire_after = 60
    assert mock_session.expire_after == mock_session.settings.expire_after == 60


def test_do_not_cache(mock_session):
    """DO_NOT_CACHE should bypass the cache on both read and write"""
    mock_session.get(MOCKED_URL)
    assert mock_session.cache.contains(url=MOCKED_URL)

    # Skip read
    response = mock_session.get(MOCKED_URL, expire_after=DO_NOT_CACHE)
    assert response.from_cache is False
    # Internal value only; should not be sent to server
    assert 'Cache-Control' not in response.request.headers
    assert NO_CACHE_HEADER not in response.request.headers
    assert NO_CACHE_HEADER not in mock_session.mock_adapter.last_request.headers

    # Skip write
    mock_session.settings.expire_after = DO_NOT_CACHE
    mock_session.get(MOCKED_URL_JSON)
    assert not mock_session.cache.contains(url=MOCKED_URL_JSON)


@pytest.mark.parametrize('url', [MOCKED_URL, MOCKED_URL_REDIRECT])
def test_do_not_cache__per_request__skip_write(mock_session, url):
    """A per-request DO_NOT_CACHE should skip writing to the cache, including for redirects"""
    response = mock_session.get(url, expire_after=DO_NOT_CACHE)
    assert response.from_cache is False
    assert response.cache_key is None
    assert len(mock_session.cache.responses) == 0
    assert len(mock_session.cache.redirects) == 0


def test_do_not_cache__redirect(mock_session):
    """With DO_NOT_CACHE, the internal header should not be sent for any redirect hop, and the
    redirect target should also skip reading from the cache
    """
    mock_session.get(MOCKED_URL_REDIRECT_TARGET)
    response = mock_session.get(MOCKED_URL_REDIRECT, expire_after=DO_NOT_CACHE)

    assert response.from_cache is False
    assert response.url == MOCKED_URL_REDIRECT_TARGET
    sent_requests = mock_session.mock_adapter.request_history[-2:]
    assert [r.url for r in sent_requests] == [MOCKED_URL_REDIRECT, MOCKED_URL_REDIRECT_TARGET]
    for request in sent_requests:
        assert NO_CACHE_HEADER not in request.headers


def test_expire_immediately(mock_session):
    """EXPIRE_IMMEDIATELY should save a response only if it has a validator"""
    # Without validator
    mock_session.settings.expire_after = EXPIRE_IMMEDIATELY
    mock_session.get(MOCKED_URL)
    response = mock_session.get(MOCKED_URL)
    assert not mock_session.cache.contains(url=MOCKED_URL)
    assert response.from_cache is False

    # With validator
    mock_session.get(MOCKED_URL_ETAG)
    response = mock_session.get(MOCKED_URL_ETAG)


@pytest.mark.parametrize(
    'response_code, cache_hit, cache_expired, expected_from_cache',
    [
        # For 200 responses, never return stale cache data
        (200, False, False, False),
        (200, True, False, True),
        (200, True, True, False),
        # For 304 responses, return stale cache data
        (304, False, False, False),
        (304, True, False, True),
        (304, True, True, True),
    ],
)
def test_304_not_modified(
    response_code, cache_hit, cache_expired, expected_from_cache, mock_session
):
    url = f'{MOCKED_URL}/endpoint_2'
    if cache_expired:
        mock_session.settings.expire_after = utcnow() - timedelta(1)
    if cache_hit:
        mock_session.mock_adapter.register_uri('GET', url, status_code=200)
        mock_session.get(url)
    mock_session.mock_adapter.register_uri('GET', url, status_code=response_code)

    response = mock_session.get(url)
    assert response.from_cache is expected_from_cache


def test_has_content_changed__without_new_content(mock_session):
    initial_response = mock_session.get(MOCKED_URL)
    cached_response = mock_session.get(MOCKED_URL)

    mock_session.get(MOCKED_URL_ETAG)
    mock_session.mock_adapter.register_uri('GET', MOCKED_URL_ETAG, status_code=304)
    revalidated_response = mock_session.get(MOCKED_URL_ETAG, refresh=True)

    assert initial_response.has_content_changed is None
    assert cached_response.has_content_changed is None
    assert revalidated_response.has_content_changed is False


@pytest.mark.parametrize(
    'refreshed_content, expected_change',
    [('original content', False), ('updated content', True)],
)
def test_has_content_changed__refreshed_response(refreshed_content, expected_change, mock_session):
    url = f'{MOCKED_URL}/content-change'
    mock_session.settings.expire_after = utcnow() - timedelta(1)
    mock_session.mock_adapter.register_uri('GET', url, text='original content')
    initial_response = mock_session.get(url)

    mock_session.mock_adapter.register_uri('GET', url, text=refreshed_content)
    refreshed_response = mock_session.get(url)

    assert initial_response.has_content_changed is None
    assert refreshed_response.from_cache is False
    assert refreshed_response.has_content_changed is expected_change


@pytest.mark.parametrize(
    'vary, initial_headers, refreshed_headers',
    [
        ('Accept', {'Accept': 'application/json'}, {'Accept': 'text/html'}),
        ('*', {}, {}),
    ],
)
def test_has_content_changed__vary_miss(vary, initial_headers, refreshed_headers, mock_session):
    url = f'{MOCKED_URL}/content-change-vary'
    mock_session.settings.expire_after = utcnow() - timedelta(1)
    mock_session.mock_adapter.register_uri(
        'GET', url, headers={'ETag': 'initial', 'Vary': vary}, text='initial content'
    )
    mock_session.get(url, headers=initial_headers)

    mock_session.mock_adapter.register_uri(
        'GET', url, headers={'ETag': 'refreshed', 'Vary': vary}, text='refreshed content'
    )
    response = mock_session.get(url, headers=refreshed_headers)

    assert response.has_content_changed is None


@pytest.mark.parametrize(
    'original, refreshed, changed',
    [
        ('{"enabled":true}', '{"enabled":1}', True),
        ('{"count":0}', '{"count":false}', True),
        ('[true,{"enabled":false}]', '[1,{"enabled":0}]', True),
        ('true', '1', True),
        ('{"value":1}', '{"value":1.0}', True),
        ('{"value":1.0}', '{"value":1e0}', False),
        ('{"a":1,"b":2}', '{ "b": 2, "a": 1 }', False),
    ],
)
@pytest.mark.parametrize(
    'content_type',
    ['application/json', 'Application/JSON', 'APPLICATION/VND.API+JSON; charset=UTF-8'],
    ids=['lowercase', 'mixed-case', 'uppercase-vendor'],
)
def test_has_content_changed__json_types(original, refreshed, changed, content_type, mock_session):
    url = f'{MOCKED_URL}/json-types'
    mock_session.settings.expire_after = utcnow() - timedelta(1)
    mock_session.mock_adapter.register_uri(
        'GET', url, text=original, headers={'Content-Type': content_type}
    )
    mock_session.get(url)
    mock_session.mock_adapter.register_uri(
        'GET', url, text=refreshed, headers={'Content-Type': content_type}
    )

    response = mock_session.get(url, refresh=True)

    assert response.from_cache is False
    assert response.has_content_changed is changed


@pytest.mark.parametrize(
    'content, content_type',
    [
        (b'\xe9', 'text/plain; charset=iso-8859-1'),
        (b'{\n  "key": 1\n}', 'application/json'),
        (b'not json', 'application/json'),
    ],
)
def test_has_content_changed__decoded_content(content, content_type, tmp_path):
    session = mount_mock_adapter(
        CachedSession(
            cache_name=tmp_path,
            backend='filesystem',
            expire_after=utcnow() - timedelta(1),
        )
    )
    url = f'{MOCKED_URL}/content-change-encoding'
    response_kwargs = {
        'content': content,
        'headers': {'Content-Type': content_type},
    }
    session.mock_adapter.register_uri('GET', url, **response_kwargs)
    session.get(url)

    session.mock_adapter.register_uri('GET', url, **response_kwargs)
    response = session.get(url)

    assert response.has_content_changed is False


@pytest.mark.parametrize('read_only', [True, False])
def test_has_content_changed__unbuffered_refresh(read_only, mock_session):
    url = f'{MOCKED_URL}/streaming-content-change'
    mock_session.settings.expire_after = utcnow() - timedelta(1)
    mock_session.mock_adapter.register_uri('GET', url, text='original content')
    mock_session.get(url)

    mock_session.settings.read_only = read_only
    mock_session.settings.cache_control = True
    headers = {} if read_only else {'Cache-Control': 'no-store'}
    mock_session.mock_adapter.register_uri('GET', url, text='updated content', headers=headers)
    response = mock_session.get(url, stream=True)

    assert response._content_consumed is False
    assert response.has_content_changed is None
    assert b''.join(response.iter_content()) == b'updated content'


def test_has_content_changed__background_refresh(mock_session):
    url = f'{MOCKED_URL}/background-content-change'
    mock_session.settings.stale_while_revalidate = True
    mock_session.settings.expire_after = utcnow() - timedelta(1)
    mock_session.mock_adapter.register_uri('GET', url, text='original content')
    mock_session.get(url)

    mock_session.settings.expire_after = 60
    mock_session.mock_adapter.register_uri('GET', url, text='updated content')
    with patch.object(mock_session, '_resend_async', side_effect=mock_session._send_and_cache):
        stale_response = mock_session.get(url)
    cached_response = mock_session.get(url)

    assert stale_response.text == 'original content'
    assert cached_response.text == 'updated content'
    assert stale_response.has_content_changed is None
    assert cached_response.has_content_changed is None


def test_has_content_changed__stale_if_error(mock_session):
    url = f'{MOCKED_URL}/failed-content-change'
    mock_session.settings.expire_after = utcnow() - timedelta(1)
    mock_session.settings.stale_if_error = True
    mock_session.mock_adapter.register_uri('GET', url, text='original content')
    mock_session.get(url)
    mock_session.mock_adapter.register_uri('GET', url, exc=RequestException)

    response = mock_session.get(url)

    assert response.text == 'original content'
    assert response.has_content_changed is None


def test_has_content_changed__force_refresh(mock_session):
    url = f'{MOCKED_URL}/forced-content-change'
    mock_session.mock_adapter.register_uri('GET', url, text='original content')
    mock_session.get(url)
    mock_session.mock_adapter.register_uri('GET', url, text='updated content')

    response = mock_session.get(url, force_refresh=True)

    assert response.text == 'updated content'
    assert response.has_content_changed is None


@pytest.mark.parametrize('backend', ['memory', 'sqlite'])
@pytest.mark.parametrize('background', [False, True])
@pytest.mark.parametrize('read_only', [False, True])
def test_has_content_changed__304_is_not_stored(backend, background, read_only, tmp_path):
    session = mount_mock_adapter(CachedSession(tmp_path / 'cache', backend=backend))
    session.settings.expire_after = utcnow() - timedelta(1)
    initial = session.get(MOCKED_URL_ETAG)
    session.settings.expire_after = 60
    session.settings.read_only = read_only
    session.settings.stale_while_revalidate = background
    session.mock_adapter.register_uri('GET', MOCKED_URL_ETAG, status_code=304)

    with patch.object(session, '_resend_async', side_effect=session._send_and_cache):
        response = session.get(MOCKED_URL_ETAG)

    assert response.text == initial.text
    assert response.cache_key == initial.cache_key
    assert response.has_content_changed is (None if background else False)
    assert session.cache.get_response(initial.cache_key).has_content_changed is None


def test_url_allowlist(mock_session):
    """If the default is 0, only URLs matching patterns in urls_expire_after should be cached"""
    mock_session.settings.urls_expire_after = {
        MOCKED_URL_JSON: 60,
        '*': DO_NOT_CACHE,
    }
    mock_session.get(MOCKED_URL_JSON)
    assert mock_session.get(MOCKED_URL_JSON).from_cache is True
    mock_session.get(MOCKED_URL)
    assert mock_session.get(MOCKED_URL).from_cache is False
    assert not mock_session.cache.contains(url=MOCKED_URL)


def test_invalid_expiration(mock_session):
    mock_session.settings.expire_after = 'tomorrow'
    with pytest.raises(ValueError):
        mock_session.get(MOCKED_URL)

    mock_session.settings.expire_after = object()
    with pytest.raises(TypeError):
        mock_session.get(MOCKED_URL)

    mock_session.settings.expire_after = None
    mock_session.settings.urls_expire_after = {'*': 'tomorrow'}
    with pytest.raises(ValueError):
        mock_session.get(MOCKED_URL)


def test_stale_while_revalidate(mock_session):
    # Start with expired responses
    mocked_url_2 = f'{MOCKED_URL_ETAG}?k=v'
    mock_session.settings.stale_while_revalidate = True
    mock_session.get(MOCKED_URL_ETAG, expire_after=timedelta(seconds=-2))
    mock_session.get(mocked_url_2, expire_after=timedelta(seconds=-2))
    assert mock_session.cache.contains(url=MOCKED_URL_ETAG)

    # First, check that the correct method is called
    mock_session.mock_adapter.register_uri('GET', MOCKED_URL_ETAG, status_code=304)
    with patch.object(CachedSession, '_resend_async') as mock_send:
        response = mock_session.get(MOCKED_URL_ETAG)
        mock_send.assert_called_once()

    def slow_request(*args, **kwargs):
        sleep(0.1)
        return mock_session._send_and_cache(*args, **kwargs)

    # Next, test that the revalidation request is non-blocking
    start = time()
    with patch.object(CachedSession, '_send_and_cache', side_effect=slow_request) as mock_send:
        response = mock_session.get(mocked_url_2, expire_after=60)
        assert response.from_cache is True and response.is_expired is True
        assert time() - start < 0.1  # Response should be returned immediately; request takes 0.1s
        sleep(1)  # Background thread may be slow on CI runner
        mock_send.assert_called()

    # An extra sleep AFTER patching magically fixes this test on pypy, and I have no idea why
    sleep(1)

    # Finally, check that the cached response has been refreshed
    response = mock_session.get(mocked_url_2)
    assert response.from_cache is True and response.is_expired is False


def test_stale_while_revalidate__time(mock_session):
    """stale_while_revalidate should also accept a time value (max acceptable staleness)"""
    mocked_url_2 = f'{MOCKED_URL_ETAG}?k=v'
    mock_session.settings.stale_while_revalidate = timedelta(seconds=3)
    mock_session.get(MOCKED_URL_ETAG, expire_after=timedelta(seconds=-2))
    response = mock_session.get(mocked_url_2, expire_after=timedelta(seconds=-4))

    # stale_while_revalidate should apply to this response (expired 2 seconds ago)
    response = mock_session.get(MOCKED_URL_ETAG)
    assert response.from_cache is True and response.is_expired is True

    # but not this response (expired 4 seconds ago)
    response = mock_session.get(mocked_url_2)
    assert response.from_cache is False and response.is_expired is False


def test_stale_while_revalidate__refresh(mock_session):
    """stale_while_revalidate should also apply to normal refresh requests"""
    mock_session.settings.stale_while_revalidate = True
    mock_session.get(MOCKED_URL, expire_after=1)
    sleep(1)  # An expired response without a validator won't be cached, so need to sleep

    response = mock_session.get(MOCKED_URL)
    assert response.from_cache is True and response.is_expired is True

    sleep(0.2)
    response = mock_session.get(MOCKED_URL)
    assert response.from_cache is True and response.is_expired is False


def test_response_stale_while_revalidate_respects_only_if_cached(mock_session):
    """only_if_cached should return a stale cached response as-is, without sending a background
    request to revalidate it, per the documented only_if_cached contract"""
    url = f'{MOCKED_URL}/stale-while-revalidate-only-if-cached'
    mock_session.settings.cache_control = True
    mock_session.mock_adapter.register_uri(
        'GET',
        url,
        text='cached content',
        headers={
            'ETag': 'original',
            'Cache-Control': 'max-age=0, stale-while-revalidate=60',
        },
    )
    mock_session.get(url)
    request_count = mock_session.mock_adapter.call_count

    with patch.object(mock_session, '_resend_async') as resend_async:
        response = mock_session.get(url, only_if_cached=True)

    assert response.from_cache is True
    resend_async.assert_not_called()
    assert mock_session.mock_adapter.call_count == request_count


# Additional request() and send() options
# -----------------------------------------------------


@skip_pypy  # time-machine doesn't work on PyPy
def test_request_expire_after__enable_expiration(mock_session):
    """No per-session expiration is set, but then overridden for a single request"""
    mock_session.settings.expire_after = None
    with time_travel(START_DT):
        response = mock_session.get(MOCKED_URL, expire_after=1)
        assert response.from_cache is False
        assert mock_session.get(MOCKED_URL).from_cache is True

    with time_travel(START_DT + timedelta(seconds=1.1)):
        response = mock_session.get(MOCKED_URL)
        assert response.from_cache is False


def test_request_expire_after__disable_expiration(mock_session):
    """A per-session expiration is set, but then disabled for a single request"""
    mock_session.settings.expire_after = 60
    response = mock_session.get(MOCKED_URL, expire_after=NEVER_EXPIRE)
    response = mock_session.get(MOCKED_URL, expire_after=NEVER_EXPIRE)
    assert response.from_cache is True
    assert response.expires is None


@skip_pypy
def test_request_expire_after__prepared_request(mock_session):
    """Pre-request expiration should also work for PreparedRequests with CachedSession.send()"""
    mock_session.settings.expire_after = None
    with time_travel(START_DT):
        request = Request('GET', MOCKED_URL, headers={}, data=None).prepare()
        response = mock_session.send(request, expire_after=1)
        assert response.from_cache is False
        assert mock_session.send(request).from_cache is True

    with time_travel(START_DT + timedelta(seconds=1.1)):
        response = mock_session.get(MOCKED_URL)
        assert response.from_cache is False


def test_request_only_if_cached__cached(mock_session):
    """only_if_cached has no effect if the response is already cached"""
    mock_session.get(MOCKED_URL)
    response = mock_session.get(MOCKED_URL, only_if_cached=True)
    assert response.from_cache is True
    assert response.is_expired is False


def test_request_only_if_cached__uncached(mock_session):
    """only_if_cached should return a 504 response if it is not already cached"""
    response = mock_session.get(MOCKED_URL, only_if_cached=True)
    assert response.status_code == 504
    with pytest.raises(HTTPError):
        response.raise_for_status()


@skip_pypy
def test_request_only_if_cached__expired(mock_session):
    """By default, only_if_cached will not return an expired response"""
    with time_travel(START_DT):
        mock_session.get(MOCKED_URL, expire_after=1)

    with time_travel(START_DT + timedelta(seconds=1.1)):
        response = mock_session.get(MOCKED_URL, only_if_cached=True)
    assert response.status_code == 504


def test_request_no_store(mock_session):
    """Request no-store should prevent caching a new response, but still allow using a response
    that's already cached
    """
    headers = {'Cache-Control': 'no-store'}
    assert mock_session.get(MOCKED_URL_JSON, headers=headers).from_cache is False
    assert not mock_session.cache.contains(url=MOCKED_URL_JSON)

    mock_session.get(MOCKED_URL)
    assert mock_session.get(MOCKED_URL, headers=headers).from_cache is True


def test_read_only(mock_session):
    """In read-only mode, cached responses should be returned, but no new responses should be cached"""
    mock_session.get(MOCKED_URL)
    mock_session.settings.read_only = True
    assert mock_session.get(MOCKED_URL).from_cache is True

    mock_session.get(MOCKED_URL_JSON)
    assert not mock_session.cache.contains(url=MOCKED_URL_JSON)
    assert mock_session.get(MOCKED_URL_JSON).from_cache is False


def test_read_only__force_refresh(mock_session):
    """force_refresh skips cache read, but read_only still prevents write"""
    mock_session.get(MOCKED_URL)
    mock_session.settings.read_only = True

    response = mock_session.get(MOCKED_URL, force_refresh=True)
    assert response.from_cache is False
    assert mock_session.cache.contains(url=MOCKED_URL)


@skip_pypy
def test_read_only__expired_response(mock_session):
    """In read-only mode, expired responses trigger re-fetch but don't update cache"""
    with time_travel(START_DT):
        initial_response = mock_session.get(MOCKED_URL, expire_after=1)

    mock_session.settings.read_only = True
    with time_travel(START_DT + timedelta(seconds=1.1)):
        response = mock_session.get(MOCKED_URL)
        assert response.from_cache is False
        # Verify cache still has the old expired entry, not the new one
        old_response = mock_session.cache.get_response(initial_response.cache_key)
        assert old_response and old_response.is_expired is True


@skip_pypy
def test_request_only_if_cached__stale_if_error__expired(mock_session):
    """only_if_cached *will* return an expired response if stale_if_error is also set"""
    with time_travel(START_DT):
        mock_session.get(MOCKED_URL, expire_after=1)

    with time_travel(START_DT + timedelta(seconds=1.1)):
        mock_session.settings.stale_if_error = True
        response = mock_session.get(MOCKED_URL, only_if_cached=True)
    assert response.status_code == 200
    assert response.from_cache is True
    assert response.is_expired is True


def test_request_only_if_cached__skips_revalidate(mock_session):
    """only_if_cached should skip other revalidation conditions if the response isn't expired.
    This includes taking precedence over refresh=True.
    """
    mock_session.get(MOCKED_URL)
    response = mock_session.get(MOCKED_URL, only_if_cached=True, refresh=True)
    assert response.from_cache is True
    assert response.is_expired is False


def test_request_only_if_cached__prepared_request(mock_session):
    """The only_if_cached option should also work for PreparedRequests with CachedSession.send()"""
    request = Request('GET', MOCKED_URL, headers={}).prepare()
    response = mock_session.send(request, only_if_cached=True)
    assert response.status_code == 504
    with pytest.raises(HTTPError):
        response.raise_for_status()


def test_revalidation__skip_update(mock_session):
    """After a revalidation request, the response should not be updated in the cache if expiration
    and headers are unchanged.
    """
    # With no expiration (NEVER_EXPIRE), the expiration value in the cache will not change.
    mock_session.settings.expire_after = NEVER_EXPIRE
    response_1 = mock_session.get(MOCKED_URL_ETAG)
    mock_session.mock_adapter.register_uri('GET', MOCKED_URL_ETAG, status_code=304)

    with patch.object(mock_session.cache, 'save_response') as mock_save:
        response_2 = mock_session.get(MOCKED_URL_ETAG, refresh=True)
        mock_save.assert_not_called()

    assert response_2.from_cache is True and response_2.revalidated is True
    assert response_1.expires == response_2.expires


def test_revalidation__update_cache(mock_session):
    """After a revalidation request, the response should be updated in the cache with new expiration
    and/or headers (if either changed).
    """
    mock_session.settings.expire_after = -1
    response_1 = mock_session.get(MOCKED_URL_ETAG)
    assert response_1.expires is None
    mock_session.mock_adapter.register_uri('GET', MOCKED_URL_ETAG, status_code=304)

    # Expiration has changed
    with patch.object(mock_session.cache, 'save_response') as mock_save:
        response_2 = mock_session.get(MOCKED_URL_ETAG, refresh=True, expire_after=60)
        mock_save.assert_called()
    assert response_2.expires is not None

    # Headers have changed
    mock_session.mock_adapter.register_uri(
        'GET', MOCKED_URL_ETAG, headers={'new_header': 'true'}, status_code=304
    )
    with patch.object(mock_session.cache, 'save_response') as mock_save:
        response_3 = mock_session.get(MOCKED_URL_ETAG, refresh=True, expire_after=60)
        mock_save.assert_called()
    assert response_3.headers['new_header'] == 'true'


def test_revalidation__304_in_allowable_codes(mock_session):
    """If 304 is in allowable_codes, a 304 response to a revalidation request should still update
    the cached response, not replace it
    """
    mock_session.settings.allowable_codes = (200, 304)
    response_1 = mock_session.get(MOCKED_URL_ETAG)
    mock_session.mock_adapter.register_uri(
        'GET', MOCKED_URL_ETAG, headers={'new_header': 'true'}, status_code=304
    )

    response_2 = mock_session.get(MOCKED_URL_ETAG, refresh=True)
    response_3 = mock_session.get(MOCKED_URL_ETAG)

    for response in [response_2, response_3]:
        assert response.from_cache is True
        assert response.status_code == 200
        assert response.content == response_1.content
    assert response_3.headers['new_header'] == 'true'


def test_revalidation__304_without_freshness_headers(mock_session):
    """With cache_control=True, if a 304 response has no freshness headers, the revalidated
    response should keep the expiration given by the cached response's headers, instead of
    falling back to the default (never expire)
    """
    mock_session.settings.cache_control = True
    mock_session.mock_adapter.register_uri(
        'GET',
        MOCKED_URL_ETAG,
        [
            {'text': 'content', 'headers': {'Cache-Control': 'max-age=0', 'ETag': ETAG}},
            {'status_code': 304, 'headers': {'ETag': ETAG}},
            {'status_code': 304, 'headers': {'ETag': ETAG}},
        ],
    )
    mock_session.get(MOCKED_URL_ETAG)
    response_2 = mock_session.get(MOCKED_URL_ETAG)
    response_3 = mock_session.get(MOCKED_URL_ETAG)

    assert response_2.from_cache is True and response_2.revalidated is True
    # Still expired, so the next request should be revalidated again
    assert response_3.from_cache is True and response_3.revalidated is True
    assert mock_session.mock_adapter.call_count == 3


@skip_pypy
def test_revalidation__created_at(mock_session):
    """After a revalidation request, the cached response's creation time should be reset, so it's
    not treated as old
    """
    with time_travel(START_DT):
        mock_session.get(MOCKED_URL_ETAG, expire_after=60)

    mock_session.mock_adapter.register_uri('GET', MOCKED_URL_ETAG, status_code=304)
    with time_travel(START_DT + timedelta(hours=1)):
        response = mock_session.get(MOCKED_URL_ETAG, expire_after=60)
        assert response.from_cache is True and response.revalidated is True
        assert response.created_at >= START_DT + timedelta(hours=1)

        mock_session.cache.delete(older_than=timedelta(minutes=30))
        assert mock_session.cache.contains(url=MOCKED_URL_ETAG)


def test_cache_control__age(mock_session):
    """With cache_control=True, a response's Age header should reduce its freshness lifetime"""
    mock_session.settings.cache_control = True
    mock_session.mock_adapter.register_uri(
        'GET', MOCKED_URL, text='content', headers={'Cache-Control': 'max-age=100', 'Age': '90'}
    )
    response = mock_session.get(MOCKED_URL)

    assert_delta_approx_equal(utcnow(), response.expires, 10)


def test_revalidation__304_content_length(mock_session):
    """After a 304 response, the cached response's Content-Length should not be updated"""
    mock_session.mock_adapter.register_uri(
        'GET',
        MOCKED_URL_ETAG,
        [
            {
                'text': 'hello world',
                'headers': {'ETag': ETAG, 'Content-Length': '11'},
            },
            {'status_code': 304, 'headers': {'ETag': ETAG, 'Content-Length': '0'}},
        ],
    )
    mock_session.get(MOCKED_URL_ETAG)
    response = mock_session.get(MOCKED_URL_ETAG, refresh=True)

    assert response.from_cache is True and response.revalidated is True
    assert response.headers['Content-Length'] == '11'
    assert response.content == b'hello world'


def test_revalidation__304_no_store(mock_session):
    """With cache_control=True, a 304 response with Cache-Control: no-store should not update the
    cached response, but should still be used to return the revalidated response
    """
    mock_session.settings.cache_control = True
    mock_session.mock_adapter.register_uri(
        'GET',
        MOCKED_URL_ETAG,
        [
            {'text': 'content', 'headers': {'ETag': ETAG, 'Cache-Control': 'max-age=0'}},
            {
                'status_code': 304,
                'headers': {'ETag': ETAG, 'Cache-Control': 'no-store', 'X-New': 'true'},
            },
        ],
    )
    mock_session.get(MOCKED_URL_ETAG)
    response = mock_session.get(MOCKED_URL_ETAG)
    assert response.from_cache is True and response.revalidated is True
    assert response.headers['X-New'] == 'true'

    cached_response = mock_session.cache.get_response(response.cache_key)
    assert 'X-New' not in cached_response.headers
    assert cached_response.headers['Cache-Control'] == 'max-age=0'


def test_must_revalidate__fresh_response(mock_session):
    """With cache_control=True, a fresh response with must-revalidate should be reused without
    revalidation
    """
    mock_session.settings.cache_control = True
    mock_session.mock_adapter.register_uri(
        'GET',
        MOCKED_URL_ETAG,
        text='content',
        headers={'Cache-Control': 'max-age=3600, must-revalidate', 'ETag': ETAG},
    )
    mock_session.get(MOCKED_URL_ETAG)
    response_2 = mock_session.get(MOCKED_URL_ETAG)

    assert response_2.from_cache is True and response_2.revalidated is False
    assert mock_session.mock_adapter.call_count == 1


@pytest.mark.parametrize('cache_control', ['max-age=0, must-revalidate', 'no-cache'])
def test_stale_if_error__requires_validation(mock_session, cache_control):
    """With cache_control=True, stale_if_error should not return a cached response with
    must-revalidate (once stale) or no-cache if revalidation fails
    """
    mock_session.settings.cache_control = True
    mock_session.settings.stale_if_error = True
    mock_session.mock_adapter.register_uri(
        'GET',
        MOCKED_URL_ETAG,
        [
            {'text': 'content', 'headers': {'Cache-Control': cache_control, 'ETag': ETAG}},
            {'exc': RequestException},
        ],
    )
    mock_session.get(MOCKED_URL_ETAG)
    with pytest.raises(RequestException):
        mock_session.get(MOCKED_URL_ETAG)


@pytest.mark.parametrize('cache_control', ['max-age=0, must-revalidate', 'no-cache'])
def test_only_if_cached__requires_validation(mock_session, cache_control):
    """With cache_control=True, only_if_cached should return a 504 instead of a cached response
    with must-revalidate (once stale) or no-cache, even if stale_if_error is set
    """
    mock_session.settings.cache_control = True
    mock_session.settings.stale_if_error = True
    mock_session.mock_adapter.register_uri(
        'GET',
        MOCKED_URL_ETAG,
        text='content',
        headers={'Cache-Control': cache_control, 'ETag': ETAG},
    )
    mock_session.get(MOCKED_URL_ETAG)
    response = mock_session.get(MOCKED_URL_ETAG, only_if_cached=True)
    assert response.status_code == 504


def test_request_refresh(mock_session):
    """The refresh option should send a conditional request, if possible"""
    response_1 = mock_session.get(MOCKED_URL_ETAG, expire_after=60)
    response_2 = mock_session.get(MOCKED_URL_ETAG)
    mock_session.mock_adapter.register_uri('GET', MOCKED_URL_ETAG, status_code=304)

    response_3 = mock_session.get(MOCKED_URL_ETAG, refresh=True, expire_after=60)
    response_4 = mock_session.get(MOCKED_URL_ETAG)

    assert response_1.from_cache is False
    assert response_2.from_cache is True
    assert response_3.from_cache is True and response_3.revalidated is True
    assert response_4.from_cache is True and response_4.revalidated is False

    # Expect expiration to get reset after revalidation
    assert response_2.expires < response_4.expires


def test_request_refresh__no_validator(mock_session):
    """The refresh option should result in a new (unconditional) request if the cached response has
    no validator
    """
    response_1 = mock_session.get(MOCKED_URL, expire_after=60)
    response_2 = mock_session.get(MOCKED_URL)
    mock_session.mock_adapter.register_uri('GET', MOCKED_URL, text='refreshed')

    response_3 = mock_session.get(MOCKED_URL, refresh=True, expire_after=60)
    response_4 = mock_session.get(MOCKED_URL)

    assert response_1.from_cache is False
    assert response_2.from_cache is True
    assert response_3.from_cache is False
    assert 'If-None-Match' not in response_3.request.headers
    assert response_4.from_cache is True and response_4.text == 'refreshed'
    assert response_4.expires > response_2.expires


@pytest.mark.parametrize('cache_control', ['max-age=0', 'must-revalidate'])
def test_request_refresh__no_validator__request_headers(mock_session, cache_control):
    """A request with Cache-Control: max-age=0 or must-revalidate should not be served a cached
    response with no validator without sending a new request
    """
    mock_session.get(MOCKED_URL)
    mock_session.mock_adapter.register_uri('GET', MOCKED_URL, text='refreshed')

    response = mock_session.get(MOCKED_URL, headers={'Cache-Control': cache_control})
    assert response.from_cache is False
    assert response.text == 'refreshed'


def test_request_refresh__no_validator__stale_if_error(mock_session):
    """If a refresh request fails, a cached response may still be used with stale_if_error"""
    mock_session.settings.stale_if_error = True
    response_1 = mock_session.get(MOCKED_URL)
    mock_session.mock_adapter.register_uri('GET', MOCKED_URL, exc=RequestException)

    response_2 = mock_session.get(MOCKED_URL, refresh=True)
    assert response_2.from_cache is True
    assert response_2.text == response_1.text


def test_request_refresh__prepared_request(mock_session):
    """The refresh option should also work for PreparedRequests with CachedSession.send()"""
    mock_session.settings.expire_after = 60
    request = Request('GET', MOCKED_URL_ETAG, headers={}, data=None).prepare()
    response_1 = mock_session.send(request)
    response_2 = mock_session.send(request)
    mock_session.mock_adapter.register_uri('GET', MOCKED_URL_ETAG, status_code=304)

    response_3 = mock_session.send(request, refresh=True)
    response_4 = mock_session.send(request)

    assert response_1.from_cache is False
    assert response_2.from_cache is True
    assert response_3.from_cache is True

    # Expect expiration to get reset after revalidation
    assert response_2.expires < response_4.expires


def test_request_force_refresh(mock_session):
    """The force_refresh option should send and cache a new request. Any expire_after value provided
    should overwrite the previous value."""
    response_1 = mock_session.get(MOCKED_URL, expire_after=NEVER_EXPIRE)
    response_2 = mock_session.get(MOCKED_URL, expire_after=360, force_refresh=True)
    response_3 = mock_session.get(MOCKED_URL)

    assert response_1.from_cache is False
    assert response_2.from_cache is False
    assert response_3.from_cache is True
    assert response_3.expires is not None


def test_request_force_refresh__prepared_request(mock_session):
    """The force_refresh option should also work for PreparedRequests with CachedSession.send()"""
    mock_session.settings.expire_after = 60
    request = Request('GET', MOCKED_URL, headers={}, data=None)
    response_1 = mock_session.send(request.prepare())
    response_2 = mock_session.send(request.prepare(), force_refresh=True)
    response_3 = mock_session.send(request.prepare())

    assert response_1.from_cache is False
    assert response_2.from_cache is False
    assert response_3.from_cache is True
    assert response_3.expires is not None


@patch.object(OriginalSession, 'send')
def test_send_and_cache__already_cached(mock_send, mock_session):
    """If _send_and_cache() receives a cached response after re-sending an updated request,
    it should be returned as-is
    """
    r1 = CachedResponse()
    mock_send.return_value = r1
    r2 = mock_session._send_and_cache(
        Request('GET', MOCKED_URL).prepare(),
        CacheActions(settings=mock_session.settings),
        CachedResponse(),
    )
    assert r1 is r2


def test_close(mock_session):
    """By default, backend connections should be closed when the session closes"""
    with patch.object(mock_session.cache, 'close') as mock_close:
        mock_session.close()
        mock_close.assert_called_once()


def test_close__autoclose_off(mock_session):
    """With autoclose=False, backend connections should NOT be closed when the session closes"""
    mock_session.settings.autoclose = False
    with patch.object(mock_session.cache, 'close') as mock_close:
        mock_session.close()
        mock_close.assert_not_called()
