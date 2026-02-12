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
    MutableMapping,
    Optional,
    Tuple,
    Union,
)
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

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

logger = getLogger(__name__)


def create_key(
    request: AnyRequest,
    ignored_parameters: ParamList = None,
    match_headers: Union[ParamList, bool] = False,
    serializer: Any = None,
    content_root_key: Optional[str] = None,
    hashed_parameters: ParamList = None,
    **request_kwargs,
) -> str:
    """Create a normalized cache key based on a request object

    Args:
        request: Request object to generate a cache key from
        ignored_parameters: Request parameters, headers, and/or JSON body params to exclude
        match_headers: Match only the specified headers, or ``True`` to match all headers
        serializer: Serializer name or instance
        content_root_key: root element in the request body to apply ignored_parameters to
        hashed_parameters: Request parameters and/or headers whose values should be hashed
            instead of redacted, for cache key differentiation
        request_kwargs: Additional keyword arguments for :py:func:`~requests.request`
    """
    # Auto-include hashed_parameters in match_headers so they contribute to the cache key
    if hashed_parameters and match_headers is not True:
        existing = list(match_headers) if match_headers else []
        merged = {h.lower() for h in existing} | {h.lower() for h in hashed_parameters}
        match_headers = sorted(merged)

    # Normalize and gather all relevant request info to match against
    request = normalize_request(request, ignored_parameters, content_root_key, hashed_parameters)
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
        key = sha256()  # type: ignore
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
    if match_headers is True:
        match_headers = headers
    return [
        f'{k.lower()}={headers[k]}'
        for k in sorted(match_headers, key=lambda x: x.lower())
        if k in headers
    ]


def normalize_request(
    request: AnyRequest,
    ignored_parameters: ParamList = None,
    content_root_key: Optional[str] = None,
    hashed_parameters: ParamList = None,
) -> AnyPreparedRequest:
    """Normalize and remove ignored parameters from request URL, body, and headers.
    This is used for both:

    * Increasing cache hits by generating more precise cache keys
    * Redacting potentially sensitive info from cached requests

    Args:
        request: Request object to normalize
        ignored_parameters: Request parameters, headers, and/or JSON body params to exclude
        content_root_key: root element in the request body to apply ignored_parameters to
        hashed_parameters: Request parameters and/or headers whose values should be hashed
            instead of redacted, for cache key differentiation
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
    norm_request.headers = normalize_headers(
        norm_request.headers, ignored_parameters, hashed_parameters
    )
    norm_request.body = normalize_body(norm_request, ignored_parameters, content_root_key)
    return norm_request


def normalize_headers(
    headers: MutableMapping[str, str],
    ignored_parameters: ParamList = None,
    hashed_parameters: ParamList = None,
) -> CaseInsensitiveDict:
    """Sort and filter request headers, and normalize minor variations in multi-value headers"""
    headers = {k: decode(v) for (k, v) in headers.items()}
    if ignored_parameters or hashed_parameters:
        headers = filter_sort_headers(headers, ignored_parameters, hashed_parameters)
    for k, v in headers.items():
        if ',' in v:
            values = [v.strip() for v in v.lower().split(',') if v.strip()]
            headers[k] = ', '.join(sorted(values))
    return CaseInsensitiveDict(headers)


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

    norm_body: Union[str, bytes] = request.body

    # Handle the case where the request body is a file-like object
    if hasattr(request.body, 'read'):
        norm_body = request.body.read() or b''
        try:
            request.body.seek(0)  # type: ignore[union-attr]
        except AttributeError as e:
            logger.warning(f'Unable to reset original request body: {e}', exc_info=True)

    try:
        content_type = request.headers['Content-Type'].split(';')[0].lower()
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
    params = parse_qsl(value)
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
    hashed_parameters: ParamList = None,
    content_root_key: Optional[str] = None,
) -> CachedResponse:
    """Redact any ignored and/or hashed parameters (potentially containing sensitive info) from a
    cached response, its request, the next request in a redirect chain (if any), and its redirect
    history (if any).

    Both ``ignored_parameters`` and ``hashed_parameters`` are redacted in stored responses;
    ``hashed_parameters`` are only hashed during cache key generation, not in stored data.
    """
    redact_parameters = sorted(set(ignored_parameters or []) | set(hashed_parameters or []))
    if not redact_parameters:
        return response

    response.url = filter_url(response.url, redact_parameters)
    response.headers = _redact_headers(response.headers, redact_parameters)
    _redact_request(response.request, redact_parameters, content_root_key)
    if response._next is not None:
        _redact_request(response._next, redact_parameters, content_root_key)
    response.history = [
        redact_response(redirect, redact_parameters, content_root_key=content_root_key)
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
    request.body = normalize_body(request, ignored_parameters, content_root_key)


def _redact_headers(
    headers: MutableMapping[str, str],
    ignored_parameters: ParamList,
) -> CaseInsensitiveDict:
    """Redact ignored headers, and strip ignored params from a redirect ``Location`` URL"""
    headers = filter_sort_headers(headers, ignored_parameters)
    for k, v in headers.items():
        if k.lower() == 'location':
            headers[k] = filter_url(v, ignored_parameters)
    return CaseInsensitiveDict(headers)


def filter_sort_json(data: Union[List, Mapping], ignored_parameters: ParamList):
    if isinstance(data, Mapping):
        return filter_sort_dict(data, ignored_parameters)
    else:
        return filter_sort_list(data, ignored_parameters)


def filter_sort_dict(
    data: Mapping[str, str],
    ignored_parameters: ParamList = None,
    hashed_parameters: ParamList = None,
) -> Dict[str, str]:
    # Note: Any ignored_parameters present will have their values replaced instead of removing the
    # parameter, so the cache key will still match whether the parameter was present or not.
    # hashed_parameters take precedence: values are replaced with a SHA-256 hash for cache key
    # differentiation, while still being redacted in stored responses (handled by redact_response).
    ignored_parameters = set(ignored_parameters or [])
    hashed_parameters = set(hashed_parameters or [])
    # hashed_parameters win over ignored_parameters
    ignored_parameters -= hashed_parameters

    def _transform_value(k: str, v: str) -> str:
        if k in hashed_parameters:
            return sha256(encode(v)).hexdigest()
        if k in ignored_parameters:
            return 'REDACTED'
        return v

    return {k: _transform_value(k, v) for k, v in sorted(data.items())}


def filter_sort_headers(
    data: Mapping[str, str],
    ignored_parameters: ParamList = None,
    hashed_parameters: ParamList = None,
) -> Dict[str, str]:
    """Same as :py:func:`filter_sort_dict`, but matches header names case-insensitively, since
    HTTP header names are not case-sensitive (RFC 9110)
    """
    ignored_parameters = {k.lower() for k in (ignored_parameters or [])}
    hashed_parameters = {k.lower() for k in (hashed_parameters or [])}
    ignored_parameters -= hashed_parameters

    def _transform_value(k: str, v: str) -> str:
        k = k.lower()
        if k in hashed_parameters:
            return sha256(encode(v)).hexdigest()
        if k in ignored_parameters:
            return 'REDACTED'
        return v

    return {k: _transform_value(k, v) for k, v in sorted(data.items())}


def filter_sort_multidict(
    data: KVList,
    ignored_parameters: ParamList = None,
    hashed_parameters: ParamList = None,
) -> KVList:
    ignored_parameters = set(ignored_parameters or [])
    hashed_parameters = set(hashed_parameters or [])
    ignored_parameters -= hashed_parameters

    def _transform_value(k: str, v: str) -> str:
        if k in hashed_parameters:
            return sha256(encode(v)).hexdigest()
        if k in ignored_parameters:
            return 'REDACTED'
        return v

    return [(k, _transform_value(k, v)) for k, v in sorted(data)]


def filter_sort_list(data: List, ignored_parameters: ParamList = None) -> List:
    if not ignored_parameters:
        return sorted(data)
    return [k for k in sorted(data) if k not in set(ignored_parameters)]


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
