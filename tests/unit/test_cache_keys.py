"""The cache_keys module is mostly covered indirectly via other tests.
This just contains tests for some extra edge cases not covered elsewhere.
"""

from importlib.metadata import version
from io import BytesIO
import json

import pytest
from requests import Request, Response
from urllib3 import HTTPResponse
from unittest.mock import patch

from requests_cache.cache_keys import (
    MAX_NORM_BODY_SIZE,
    create_key,
    normalize_headers,
    normalize_request,
    redact_response,
)

CACHE_KEY = 'e25f7e6326966e82'

# url-normalize<3 (the latest available for python<3.10) rewrites `?k=` to `?k`
OLD_URL_NORMALIZE = int(version('url-normalize').split('.')[0]) < 3


@pytest.mark.parametrize(
    'url, params',
    [
        ('https://example.com?foo=bar&param=1', None),
        ('https://example.com?foo=bar&param=1', {}),
        ('https://example.com/?foo=bar&param=1', {}),
        ('https://example.com?foo=bar&param=1&', {}),
        ('https://example.com?param=1&foo=bar', {}),
        ('https://example.com?param=1', {'foo': 'bar'}),
        ('https://example.com?foo=bar', {'param': '1'}),
        ('https://example.com', {'foo': 'bar', 'param': '1'}),
        ('https://example.com', {'param': '1', 'foo': 'bar'}),
        ('https://example.com', {'foo': 'bar', 'param': 1}),
        ('https://example.com?', {'foo': 'bar', 'param': '1'}),
    ],
)
def test_create_key__normalize_url_params(url, params):
    """All of the above variations should produce the same cache key"""
    request = Request(
        method='GET',
        url=url,
        params=params,
    )
    assert create_key(request) == CACHE_KEY


def test_create_key__normalize_key_only_params():
    request_1 = Request(method='GET', url='https://img.site.com/base/img.jpg?param_1')
    request_2 = Request(method='GET', url='https://img.site.com/base/img.jpg?param_2')
    assert create_key(request_1) != create_key(request_2)

    request_1 = Request(method='GET', url='https://img.site.com/base/img.jpg?k=v&param_1')
    request_2 = Request(method='GET', url='https://img.site.com/base/img.jpg?param_1&k=v')
    assert create_key(request_1) == create_key(request_2)


@pytest.mark.parametrize(
    'url_1, url_2',
    [
        ('https://example.com?q=', 'https://example.com'),
        ('https://example.com?k=v&q=', 'https://example.com?k=v'),
        pytest.param(
            'https://example.com?q=',
            'https://example.com?q',
            marks=pytest.mark.xfail(
                OLD_URL_NORMALIZE, reason='url-normalize<3 drops the trailing = in ?k=', strict=True
            ),
        ),
        ('https://example.com?q=', 'https://example.com?q=v'),
    ],
)
def test_create_key__empty_param_value(url_1, url_2):
    """A param with an empty value should not match a missing param, key-only param, or a
    param with a value
    """
    assert create_key(Request('GET', url_1)) != create_key(Request('GET', url_2))


def test_create_key__empty_param_value__normalized():
    """Params with empty values should still be sorted, and match the same params from a dict"""
    request_1 = Request('GET', 'https://example.com?q=&k=v')
    request_2 = Request('GET', 'https://example.com', params={'k': 'v', 'q': ''})
    assert create_key(request_1) == create_key(request_2)


def test_create_key__empty_param_value__form_body():
    """A form field with an empty value should not match a missing field"""
    request_1 = Request('POST', 'https://example.com', data={'k': 'v', 'q': ''})
    request_2 = Request('POST', 'https://example.com', data={'k': 'v'})
    assert create_key(request_1) != create_key(request_2)


def test_create_key__normalize_duplicate_params():
    request_1 = Request(method='GET', url='https://img.site.com/base/img.jpg?param_1=a&param_1=b')
    request_2 = Request(method='GET', url='https://img.site.com/base/img.jpg?param_1=a')
    request_3 = Request(method='GET', url='https://img.site.com/base/img.jpg?param_1=b')
    assert create_key(request_1) != create_key(request_2) != create_key(request_3)

    request_1 = Request(
        method='GET', url='https://img.site.com/base/img.jpg?param_1=a&param_1=b&k=v'
    )
    request_2 = Request(
        method='GET',
        url='https://img.site.com/base/img.jpg?param_1=b&param_1=a',
        params={'k': 'v'},
    )
    assert create_key(request_1) == create_key(request_2)


def test_create_key__fips_hash_fallback():
    """Test that if blake2b fails due to FIPS mode, it creates a valid key using a different
    hash function. Fallback on TypeError and ValueError - both are possible in FIPS mode.
    """
    request = Request(method='GET', url='https://example.com')
    key_1 = create_key(request)

    with patch('requests_cache.cache_keys.blake2b') as mock_blake2b:
        mock_blake2b.side_effect = TypeError
        key_2 = create_key(request)
        mock_blake2b.side_effect = ValueError
        key_3 = create_key(request)

    assert key_1 != key_2
    assert key_2 == key_3  # Fallback to the same algorithm


def test_redact_response__escaped_params():
    """Test that redact_response() handles urlescaped request parameters"""
    url = 'https://img.site.com/base/img.jpg?where=code%3D123'
    request = Request(method='GET', url=url).prepare()
    response = Response()
    response.url = url
    response.request = request
    response.raw = HTTPResponse(request_url=url)
    redacted_response = redact_response(response, [])
    assert redacted_response.url == 'https://img.site.com/base/img.jpg?where=code%3D123'
    assert redacted_response.request.url == 'https://img.site.com/base/img.jpg?where=code%3D123'
    assert redacted_response.request.path_url == '/base/img.jpg?where=code%3D123'
    assert (
        redacted_response.raw._request_url == 'https://img.site.com/base/img.jpg?where=code%3D123'
    )
    if hasattr(redacted_response.raw, 'url'):
        assert redacted_response.raw.url == 'https://img.site.com/base/img.jpg?where=code%3D123'


@pytest.mark.parametrize('header_name', ['Authorization', 'authorization', 'AUTHORIZATION'])
def test_redact_response__header_name_case(header_name):
    """redact_response() should redact headers matching ignored_parameters regardless of the
    case used for the header name, since HTTP header names are case-insensitive (RFC 9110)"""
    url = 'https://img.site.com/base/img.jpg'
    request = Request(method='GET', url=url, headers={header_name: 'secret-token'}).prepare()
    response = Response()
    response.url = url
    response.request = request
    response.headers = {header_name: 'secret-token'}
    response.raw = HTTPResponse(request_url=url)

    redacted_response = redact_response(response, ['Authorization'])

    assert redacted_response.request.headers[header_name] == 'REDACTED'
    assert redacted_response.headers[header_name] == 'REDACTED'


@pytest.mark.parametrize(
    'content_type',
    [
        'application/json',
        'application/json; charset=utf-8',
        'application/vnd.api+json; charset=utf-8',
        'application/any_string+json',
    ],
)
@pytest.mark.parametrize(
    'data',
    [
        b'{"param_1": "value_1", "param_2": "value_2"}',
        b'["param_3", "param_2", "param_1"',
    ],
)
def test_normalize_request__json_body(data, content_type):
    request = Request(
        method='GET',
        url='https://img.site.com/base/img.jpg',
        data=b'{"param_1": "value_1", "param_2": "value_2"}',
        headers={'Content-Type': content_type},
    )
    norm_request = normalize_request(request, ignored_parameters=['param_2'])
    assert norm_request.body == b'{"param_1": "value_1", "param_2": "REDACTED"}'


def test_normalize_request__json_body_list_filtered():
    request = Request(
        method='GET',
        url='https://img.site.com/base/img.jpg',
        data=b'["param_3", "param_2", "param_1"]',
        headers={'Content-Type': 'application/json'},
    )
    norm_request = normalize_request(request, ignored_parameters=['param_2', 'param_1'])
    assert norm_request.body == b'["param_3"]'


@pytest.mark.parametrize(
    'body_1, body_2, content_root_key',
    [
        ('["home", "work"]', '["work", "home"]', None),
        ('[10, 20]', '[20, 10]', None),
        ('{"input": ["b", "a"]}', '{"input": ["a", "b"]}', 'input'),
    ],
)
def test_create_key__json_body_list_order(body_1, body_2, content_root_key):
    """JSON arrays are ordered, so bodies that differ only in array order should not match"""
    headers = {'Content-Type': 'application/json'}
    request_1 = Request('POST', 'https://img.site.com/base/img.jpg', data=body_1, headers=headers)
    request_2 = Request('POST', 'https://img.site.com/base/img.jpg', data=body_2, headers=headers)
    assert create_key(request_1, content_root_key=content_root_key) != create_key(
        request_2, content_root_key=content_root_key
    )


def test_normalize_request__json_body_invalid():
    request = Request(
        method='GET',
        url='https://img.site.com/base/img.jpg',
        data=b'invalid JSON!',
        headers={'Content-Type': 'application/json'},
    )
    assert normalize_request(request, ignored_parameters=['param_2']).body == b'invalid JSON!'


def test_normalize_request__json_body_empty():
    request = Request(
        method='GET',
        url='https://img.site.com/base/img.jpg',
        data=b'{}',
        headers={'Content-Type': 'application/json'},
    )
    assert normalize_request(request, ignored_parameters=['param_2']).body == b'{}'


@pytest.mark.parametrize(
    'content_type',
    ['application/octet-stream', None],
)
def test_normalize_request__binary_body(content_type):
    request = Request(
        method='GET',
        url='https://img.site.com/base/img.jpg',
        data=b'some bytes',
        headers={'Content-Type': content_type},
    )
    assert normalize_request(request, ignored_parameters=['param']).body == request.data


def test_normalize_request__oversized_body():
    body = {'param': '1', 'content': '0' * MAX_NORM_BODY_SIZE}
    encoded_body = json.dumps(body).encode('utf-8')

    request = Request(
        method='GET',
        url='https://img.site.com/base/img.jpg',
        json=body,
        headers={'Content-Type': 'application/octet-stream'},
    )
    assert normalize_request(request, ignored_parameters=['param']).body == encoded_body


def test_normalize_request__file_like_body():
    original_body = BytesIO(b'some bytes')
    request = Request(
        method='GET',
        url='https://img.site.com/base/img.jpg',
        data=original_body,
        headers={'Content-Type': 'application/json'},
    )
    assert normalize_request(request).body == b'some bytes'
    assert original_body.read() == b'some bytes'


def test_normalize_request__file_like_reset_fails():
    """Test a request body with a file-like class that doesn't support seek()"""

    class CustomBytesIO:
        def __init__(self, content):
            self.content = content

        def __len__(self):
            return len(self.content)

        def read(self):
            return self.content

    original_body = CustomBytesIO(b'some bytes')
    request = Request(
        method='GET',
        url='https://img.site.com/base/img.jpg',
        data=original_body,
        headers={'Content-Type': 'application/json'},
    )
    assert normalize_request(request).body == b'some bytes'
    assert original_body.read() == b'some bytes'


def test_normalize_headers__single_header_value_as_bytes():
    norm_headers = normalize_headers({'Accept': b'gzip'})
    assert norm_headers == {'Accept': 'gzip'}


def test_normalize_headers__multiple_header_values_as_bytes():
    headers = {'Accept': b'gzip,  deflate,Venmo,  PayPal, '}
    norm_headers = normalize_headers(headers)
    assert norm_headers == {'Accept': 'deflate, gzip, paypal, venmo'}


def test_normalize_headers__single_header_value_as_string():
    norm_headers = normalize_headers({'Accept': 'gzip'})
    assert norm_headers == {'Accept': 'gzip'}


def test_normalize_headers__multiple_header_values_as_string():
    headers = {'Accept': 'gzip,  deflate,Venmo,  PayPal, '}
    norm_headers = normalize_headers(headers)
    assert norm_headers == {'Accept': 'deflate, gzip, paypal, venmo'}


def test_remove_ignored_headers__empty():
    request = Request(
        method='GET',
        url='https://img.site.com/base/img.jpg',
        headers={'foo': 'bar'},
    )
    assert normalize_request(request.prepare(), ignored_parameters=None).headers == request.headers


def test_normalize_headers__case_insensitive_match():
    """Header names are case-insensitive, so a differently-cased header matching
    ignored_parameters should still be redacted"""
    norm_headers = normalize_headers(
        {'X-API-KEY': 'secret', 'authorization': 'Bearer secret'},
        ignored_parameters=['X-Api-Key', 'Authorization'],
    )
    assert norm_headers == {'X-API-KEY': 'REDACTED', 'authorization': 'REDACTED'}


def test_redact_response__next_request():
    """redact_response() should redact the next request in a redirect chain (CachedResponse._next)"""
    url = 'https://img.site.com/base/img.jpg?api_key=secret'
    request = Request(method='GET', url=url, headers={'Authorization': 'secret-token'}).prepare()
    response = Response()
    response.url = url
    response.request = request
    response.raw = HTTPResponse(request_url=url)
    response._next = Request(
        method='GET', url=url, headers={'Authorization': 'secret-token'}
    ).prepare()

    redacted_response = redact_response(response, ['Authorization', 'api_key'])

    assert 'secret' not in redacted_response._next.url
    assert redacted_response._next.headers['Authorization'] == 'REDACTED'


def test_redact_response__history():
    """redact_response() should recursively redact redirect history entries"""
    url = 'https://img.site.com/base/img.jpg?api_key=secret'
    request = Request(method='GET', url=url, headers={'Authorization': 'secret-token'}).prepare()

    redirect = Response()
    redirect.url = url
    redirect.request = request
    redirect.raw = HTTPResponse(request_url=url)
    redirect.headers = {'Location': url}

    response = Response()
    response.url = 'https://img.site.com/base/final.jpg'
    response.request = Request(method='GET', url=response.url).prepare()
    response.raw = HTTPResponse(request_url=response.url)
    response.history = [redirect]

    redacted_response = redact_response(response, ['Authorization', 'api_key'])
    hop = redacted_response.history[0]

    assert 'secret' not in hop.url
    assert 'secret' not in hop.request.url
    assert 'secret' not in hop.headers['Location']
    assert hop.request.headers['Authorization'] == 'REDACTED'


def test_redact_response__content_root_key():
    """redact_response() should redact ignored params in a JSON request body both under
    content_root_key and at the top level"""
    url = 'https://img.site.com/base/img.jpg'
    request = Request(
        method='POST',
        url=url,
        json={'api_key': 'secret', 'auth': {'api_key': 'secret'}, 'query': 'hello'},
        headers={'Content-Type': 'application/json'},
    ).prepare()
    response = Response()
    response.url = url
    response.request = request
    response.raw = HTTPResponse(request_url=url)

    redacted_response = redact_response(response, ['api_key'], content_root_key='auth')

    assert json.loads(redacted_response.request.body) == {
        'api_key': 'REDACTED',
        'auth': {'api_key': 'REDACTED'},
        'query': 'hello',
    }


@pytest.mark.parametrize(
    'location, expected',
    [
        (
            '/next?b=2&a=&sig=a%2Fb&api_key=secret#frag',
            '/next?b=2&a=&sig=a%2Fb&api_key=REDACTED#frag',
        ),
        ('https://site.com/next?api%5Fkey=secret&b', 'https://site.com/next?api%5Fkey=REDACTED&b'),
        ('https://site.com/next?b=2&a=1', 'https://site.com/next?b=2&a=1'),
        ('https://site.com/next', 'https://site.com/next'),
    ],
)
def test_redact_response__location(location, expected):
    """redact_response() should redact ignored params in a Location header without otherwise
    changing the URL, so it can still be followed"""
    url = 'https://img.site.com/base/img.jpg'
    response = Response()
    response.url = url
    response.request = Request(method='GET', url=url).prepare()
    response.raw = HTTPResponse(request_url=url)
    response.headers = {'Location': location}

    redacted_response = redact_response(response, ['api_key'])

    assert redacted_response.headers['Location'] == expected
