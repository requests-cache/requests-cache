"""Internal utilities for generating cache keys that are used for request matching

.. automodsumm:: requests_cache.cache_keys
   :functions-only:
   :nosignatures:
"""

from __future__ import annotations

import json
from contextlib import nullcontext
from hashlib import blake2b, sha256
from logging import getLogger
from typing import (
    TYPE_CHECKING,
    Any,
    Dict,
    Iterable,
    List,
    Mapping,
    Optional,
    Tuple,
    Union,
)
from urllib.parse import (
    parse_qsl,
    unquote_plus,
    urlencode,
    urlparse,
    urlsplit,
    urlunparse,
    urlunsplit,
)

from requests import Request, Session
from requests.structures import CaseInsensitiveDict
from url_normalize import url_normalize

from ._utils import decode, encode, patch_form_boundary, is_json_content_type

__all__ = [
    'create_key',
    'normalize_body',
    'normalize_headers',
    'normalize_request',
    'normalize_params',
    'normalize_url',
]
if TYPE_CHECKING:
    from .models import AnyPreparedRequest, AnyRequest, CachedRequest, CachedResponse

# Maximum JSON request body size that will be filtered and normalized
MAX_NORM_BODY_SIZE = 10 * 1024 * 1024

KVList = List[Tuple[str, str]]
ParamList = Optional[Iterable[str]]
RequestContent = Union[Mapping, str, bytes]

# Request headers that are excluded from matching with `match_headers=True`
CACHE_DIRECTIVE_HEADERS = {'cache-control', 'x-actual-no-cache'}

logger = getLogger(__name__)


def create_key(
    request: AnyRequest,
    ignored_parameters: ParamList = None,
    match_headers: Union[ParamList, bool] = False,
    serializer: Any = None,
    content_root_key: Optional[str] = None,
    **request_kwargs,
) -> str:
    """Create a normalized cache key based on a request object

    Args:
        request: Request object to generate a cache key from
        ignored_parameters: Request parameters, headers, and/or JSON body params to exclude
        match_headers: Match only the specified headers, or ``True`` to match all headers
        serializer: Serializer name or instance
        content_root_key: root element in the request body to apply ignored_parameters to
        request_kwargs: Additional keyword arguments for :py:func:`~requests.request`
    """
    # Normalize and gather all relevant request info to match against
    request = normalize_request(request, ignored_parameters, content_root_key)
    key_parts = [
        request.method or '',
        request.url,
        request.body or '',
        bool(request_kwargs.get('verify', True)),
        *get_matched_headers(request.headers, match_headers),
        str(serializer),
    ]

    # Generate a hash based on this info
    try:
        key = blake2b(digest_size=8)
    except (TypeError, ValueError):
        # OpenSSL 1.1.0 doesn't support the digest_size parameter for blake2b, resulting in a TypeError
        # On FIPS-compliant systems, blake2b is not compliant algorithm, resulting in a ValueError
        # In both cases, fallback to SHA-256
        key = sha256()
    for part in key_parts:
        key.update(encode(part))
    return key.hexdigest()


def get_matched_headers(
    headers: CaseInsensitiveDict, match_headers: Union[ParamList, bool]
) -> List[str]:
    """Get only the headers we should match against as a list of ``k=v`` strings, given an optional
    include list.
    """
    if not match_headers:
        return []
    # Cache directives control how the cache is used rather than which response is requested, and
    # are also set by per-request options like `force_refresh` and `expire_after`. Exclude them, so
    # those options apply to the same cache entry as a request without them.
    if match_headers is True:
        match_headers = [k for k in headers if k.lower() not in CACHE_DIRECTIVE_HEADERS]
    return [
        f'{k.lower()}={headers[k]}'
        for k in sorted(match_headers, key=lambda x: x.lower())
        if k in headers
    ]


def normalize_request(
    request: AnyRequest,
    ignored_parameters: ParamList = None,
    content_root_key: Optional[str] = None,
) -> AnyPreparedRequest:
    """Normalize and remove ignored parameters from request URL, body, and headers.
    This is used for both:

    * Increasing cache hits by generating more precise cache keys
    * Redacting potentially sensitive info from cached requests

    Args:
        request: Request object to normalize
        ignored_parameters: Request parameters, headers, and/or JSON body params to exclude
        content_root_key: root element in the request body to apply ignored_parameters to
    """
    if isinstance(request, Request):
        # For a multipart POST request that hasn't been prepared, we need to patch the form boundary
        # so the request body will have a consistent hash
        with patch_form_boundary() if request.files else nullcontext():
            norm_request: AnyPreparedRequest = Session().prepare_request(request)
    else:
        norm_request = request.copy()

    norm_request.method = (norm_request.method or '').upper()
    norm_request.url = normalize_url(norm_request.url or '', ignored_parameters)
    norm_request.headers = normalize_headers(norm_request.headers, ignored_parameters)
    norm_request.body = normalize_body(norm_request, ignored_parameters, content_root_key)
    return norm_request


def normalize_headers(
    headers: Mapping[str, Union[str, bytes]],
    ignored_parameters: ParamList = None,
) -> CaseInsensitiveDict:
    """Sort and filter request headers, and normalize minor variations in multi-value headers"""
    str_headers = {k: decode(v) for (k, v) in headers.items()}
    if ignored_parameters:
        str_headers = filter_sort_headers(str_headers, ignored_parameters)
    for k, v in str_headers.items():
        if ',' in v:
            values = [v.strip() for v in v.lower().split(',') if v.strip()]
            str_headers[k] = ', '.join(sorted(values))
    return CaseInsensitiveDict(str_headers)


def normalize_url(url: str, ignored_parameters: ParamList) -> str:
    """Normalize and filter a URL. This includes request parameters, IDN domains, scheme, host,
    port, etc.
    """
    url = filter_url(url, ignored_parameters)
    return url_normalize(url) or ''


def normalize_body(
    request: AnyPreparedRequest,
    ignored_parameters: ParamList,
    content_root_key: Optional[str] = None,
) -> bytes:
    """Normalize and filter a request body if possible, depending on Content-Type"""
    if not request.body:
        return b''

    norm_body: Union[str, bytes] = request.body  # ty: ignore[invalid-assignment]

    # Handle the case where the request body is a file-like object
    if hasattr(request.body, 'read'):
        norm_body = request.body.read() or b''  # ty: ignore[not-callable]
        try:
            request.body.seek(0)  # ty: ignore[missing-attribute]
        except AttributeError as e:
            logger.warning(f'Unable to reset original request body: {e}', exc_info=True)

    try:
        content_type = decode(request.headers['Content-Type']).split(';')[0].lower()
    except (AttributeError, KeyError):
        content_type = ''

    # Filter and sort params if possible
    if is_json_content_type(content_type):
        norm_body = normalize_json_body(norm_body, ignored_parameters, content_root_key)
    elif content_type == 'application/x-www-form-urlencoded':
        norm_body = normalize_params(norm_body, ignored_parameters)

    return encode(norm_body)


def normalize_json_body(
    original_body: Union[str, bytes],
    ignored_parameters: ParamList,
    content_root_key: Optional[str] = None,
) -> Union[str, bytes]:
    """Normalize and filter a request body with serialized JSON data"""
    if len(original_body) <= 2 or len(original_body) > MAX_NORM_BODY_SIZE:
        return original_body

    try:
        body = json.loads(decode(original_body))
        if content_root_key and isinstance(body, dict) and content_root_key in body:
            body[content_root_key] = filter_sort_json(body[content_root_key], ignored_parameters)
        else:
            body = filter_sort_json(body, ignored_parameters)
        return json.dumps(body)
    # If it's invalid JSON, then don't mess with it
    except (AttributeError, TypeError, ValueError):
        logger.debug('Invalid JSON body')
        return original_body


def normalize_params(value: Union[str, bytes], ignored_parameters: ParamList = None) -> str:
    """Normalize and filter urlencoded params from either a URL or request body with form data"""
    value = decode(value)
    # Keep params with an empty value (`?k=`), so they aren't conflated with a missing param.
    # Key-only params (`?k`) are handled separately below, so they stay distinct from `?k=`.
    kv_params = '&'.join(p for p in value.split('&') if '=' in p)
    params = parse_qsl(kv_params, keep_blank_values=True)
    params = filter_sort_multidict(params, ignored_parameters)
    query_str = urlencode(params)

    # parse_qsl doesn't handle key-only params, so add those here
    key_only_params = [k for k in value.split('&') if k and '=' not in k]
    if key_only_params:
        key_only_param_str = '&'.join(sorted(key_only_params))
        query_str = f'{query_str}&{key_only_param_str}' if query_str else key_only_param_str

    return query_str


def redact_response(
    response: CachedResponse,
    ignored_parameters: ParamList,
    content_root_key: Optional[str] = None,
) -> CachedResponse:
    """Redact any ignored parameters (potentially containing sensitive info) from a cached
    response, its request, the next request in a redirect chain (if any), and its redirect
    history (if any)
    """
    if not ignored_parameters:
        return response

    response.url = filter_url(response.url, ignored_parameters)
    response.headers = _redact_headers(response.headers, ignored_parameters)
    _redact_request(response.request, ignored_parameters, content_root_key)
    if response._next is not None:
        _redact_request(response._next, ignored_parameters, content_root_key)
    response.history = [
        redact_response(redirect, ignored_parameters, content_root_key)
        for redirect in response.history
    ]
    return response


def _redact_request(
    request: CachedRequest,
    ignored_parameters: ParamList,
    content_root_key: Optional[str] = None,
) -> None:
    """Redact ignored parameters from a request's URL, headers, and body, in place"""
    request.url = filter_url(request.url, ignored_parameters)
    request.headers = CaseInsensitiveDict(filter_sort_headers(request.headers, ignored_parameters))
    # content_root_key only limits which params affect the cache key; for redaction, redact
    # ignored params both at the top level of a JSON body and under content_root_key
    request.body = normalize_body(request, ignored_parameters)
    if content_root_key:
        request.body = normalize_body(request, ignored_parameters, content_root_key)


def _redact_headers(
    headers: Mapping[str, str],
    ignored_parameters: ParamList,
) -> CaseInsensitiveDict:
    """Redact ignored headers, and ignored params in a redirect ``Location`` URL"""
    redacted_headers = filter_sort_headers(headers, ignored_parameters)
    for k, v in redacted_headers.items():
        if k.lower() == 'location':
            redacted_headers[k] = _redact_url_params(v, ignored_parameters)
    return CaseInsensitiveDict(redacted_headers)


def _redact_url_params(url: str, ignored_parameters: ParamList) -> str:
    """Replace the values of ignored params in a URL, but otherwise leave it unchanged (unlike
    :py:func:`filter_url`, which also sorts and re-encodes params), so it can still be followed
    """
    url_tokens = urlsplit(url)
    ignored_parameters = set(ignored_parameters or [])
    params = []
    for param in url_tokens.query.split('&'):
        key, sep, _ = param.partition('=')
        params.append(
            f'{key}=REDACTED' if sep and unquote_plus(key) in ignored_parameters else param
        )
    return urlunsplit(url_tokens._replace(query='&'.join(params)))


def filter_sort_json(data: Union[List, Mapping], ignored_parameters: ParamList):
    if isinstance(data, Mapping):
        return filter_sort_dict(data, ignored_parameters)
    else:
        return filter_list(data, ignored_parameters)


def filter_sort_dict(
    data: Mapping[str, str],
    ignored_parameters: ParamList = None,
) -> Dict[str, str]:
    # Note: Any ignored_parameters present will have their values replaced instead of removing the
    # parameter, so the cache key will still match whether the parameter was present or not.
    ignored_parameters = set(ignored_parameters or [])
    return {k: ('REDACTED' if k in ignored_parameters else v) for k, v in sorted(data.items())}


def filter_sort_headers(
    data: Mapping[str, str],
    ignored_parameters: ParamList = None,
) -> Dict[str, str]:
    """Same as :py:func:`filter_sort_dict`, but matches header names case-insensitively, since
    HTTP header names are not case-sensitive (RFC 9110)
    """
    ignored_parameters = {k.lower() for k in (ignored_parameters or [])}
    return {
        k: ('REDACTED' if k.lower() in ignored_parameters else v) for k, v in sorted(data.items())
    }


def filter_sort_multidict(
    data: KVList,
    ignored_parameters: ParamList = None,
) -> KVList:
    ignored_parameters = set(ignored_parameters or [])
    return [(k, 'REDACTED' if k in ignored_parameters else v) for k, v in sorted(data)]


def filter_list(data: List, ignored_parameters: ParamList = None) -> List:
    if not ignored_parameters:
        return data
    return [k for k in data if k not in set(ignored_parameters)]


def filter_url(url: str, ignored_parameters: ParamList) -> str:
    """Filter ignored parameters out of a URL"""
    # Strip query params from URL, sort and filter, and reassemble into a complete URL
    url_tokens = urlparse(url)
    return urlunparse(
        (
            url_tokens.scheme,
            url_tokens.netloc,
            url_tokens.path,
            url_tokens.params,
            normalize_params(url_tokens.query, ignored_parameters),
            url_tokens.fragment,
        )
    )
