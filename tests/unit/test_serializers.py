# Note: Almost all serializer logic is covered by parametrized integration tests.
# Any additional serializer-specific tests can go here.
import gzip
import pickle
import sys
from importlib import reload
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest
from cattrs import BaseConverter, GenConverter
from requests.structures import CaseInsensitiveDict
from requests.utils import get_encoding_from_headers

from requests_cache import (
    CachedResponse,
    CachedSession,
    CattrStage,
    SerializerPipeline,
    Stage,
    json_serializer,
    safe_pickle_serializer,
    utf8_encoder,
    init_serializer,
)
from tests.conftest import skip_missing_deps


@skip_missing_deps('orjson')
@skip_missing_deps('ujson')
def test_json_aliases():
    assert init_serializer('json', decode_content=True).name == 'json'
    assert init_serializer('orjson', decode_content=True).name == 'orjson'
    assert init_serializer('ujson', decode_content=True).name == 'ujson'


@skip_missing_deps('ujson')
@skip_missing_deps('orjson')
def test_json_explicit_lib():
    from requests_cache.serializers.preconf import (
        json_serializer,
        orjson_serializer,
        ujson_serializer,
    )

    response = CachedResponse(status_code=200)
    for obj in [json_serializer, ujson_serializer, orjson_serializer]:
        assert obj.loads(obj.dumps(response)) == response


def test_optional_dependencies():
    import requests_cache.serializers.preconf

    with patch.dict(
        sys.modules,
        {'bson': None, 'itsdangerous': None, 'yaml': None, 'orjson': None, 'ujson': None},
    ):
        reload(requests_cache.serializers.preconf)

        from requests_cache.serializers.preconf import (
            bson_serializer,
            orjson_serializer,
            safe_pickle_serializer,
            ujson_serializer,
            yaml_serializer,
        )

        for obj in [bson_serializer, yaml_serializer, orjson_serializer, ujson_serializer]:
            print(f'Testing serializer {obj.name}')
            with pytest.raises(ImportError):
                obj.dumps('')
            with pytest.raises(ImportError):
                obj.loads('')

        with pytest.raises(ImportError):
            safe_pickle_serializer('')

    reload(requests_cache.serializers.preconf)


@skip_missing_deps('itsdangerous')
def test_cache_signing(tempfile_path):
    from itsdangerous import Signer
    from itsdangerous.exc import BadSignature

    serializer = safe_pickle_serializer(secret_key=str(uuid4()))
    session = CachedSession(tempfile_path, serializer=serializer)
    assert isinstance(session.cache.responses.serializer.stages[-1].obj, Signer)

    # Simple serialize/deserialize round trip
    response = CachedResponse()
    session.cache.responses['key'] = response
    assert session.cache.responses['key'] == response

    # Without the same signing key, the item shouldn't be considered safe to deserialize
    serializer = safe_pickle_serializer(secret_key='a different key')
    session = CachedSession(tempfile_path, serializer=serializer)
    with pytest.raises(BadSignature):
        session.cache.responses['key']


def test_custom_serializer(tempfile_path):
    serializer = SerializerPipeline(
        [
            json_serializer,  # Serialize to a JSON string
            utf8_encoder,  # Encode to bytes
            Stage(dumps=gzip.compress, loads=gzip.decompress),  # Compress
        ]
    )
    session = CachedSession(tempfile_path, serializer=serializer)
    response = CachedResponse()
    session.cache.responses['key'] = response
    assert session.cache.responses['key'] == response


def test_plain_pickle(tempfile_path):
    """`requests.Response` modifies pickling behavior. If plain `pickle` is used as a serializer,
    serializing `CachedResponse` should still work as expected.
    """
    session = CachedSession(tempfile_path, serializer=pickle)

    response = CachedResponse()
    session.cache.responses['key'] = response
    assert session.cache.responses['key'] == response
    assert session.cache.responses['key'].expires is None


def test_cattrs_compat():
    """CattrStage should be compatible with BaseConverter, which doesn't support the omit_if_default
    keyword arg.
    """
    stage_1 = CattrStage()
    assert isinstance(stage_1.converter, GenConverter)

    stage_2 = CattrStage(factory=BaseConverter)
    assert isinstance(stage_2.converter, BaseConverter)


def test_copy():
    stage_1 = CattrStage()
    stage_2 = Stage(MagicMock())
    serializer_1 = SerializerPipeline([stage_1, stage_2], name='test_serializer', is_binary=True)
    serializer_2 = serializer_1.copy()
    serializer_1.set_decode_content(True)

    assert serializer_1.name == serializer_2.name
    assert serializer_1.is_binary == serializer_2.is_binary
    for stage in serializer_1.stages:
        print(stage)
    for stage in serializer_2.stages:
        print(stage)
    assert serializer_1.stages[0].decode_content is True
    assert serializer_2.stages[0].decode_content is False


@pytest.mark.parametrize(
    'content_type, body',
    [
        ('text/html', 'café – 日本'.encode('utf-8')),
        ('text/html; charset=utf-8', 'café – 日本'.encode('utf-8')),
        ('text/plain; charset=ISO-8859-1', 'café'.encode('latin-1')),
        ('text/plain; charset=utf-8', b'\xe9t\xe9'),
    ],
)
def test_decode_content__text_round_trip(content_type, body):
    """Text bodies saved with decode_content=True should come back unchanged"""
    headers = CaseInsensitiveDict({'Content-Type': content_type})
    # Same encoding requests would pick from the header
    encoding = get_encoding_from_headers(headers)
    response = CachedResponse(headers=headers, content=body, encoding=encoding)
    stage = CattrStage(decode_content=True)
    cached = stage.loads(stage.dumps(response))
    assert cached.content == body
    assert cached.encoding == response.encoding
    assert cached.text == response.text


def test_decode_content__text_from_older_version():
    """Text entries saved by older versions (``response.text`` with the original encoding) should
    load the same as before
    """
    response = CachedResponse(
        headers={'Content-Type': 'text/html'},
        content='café'.encode('utf-8'),
        encoding='ISO-8859-1',
    )
    stage = CattrStage(decode_content=True)
    old_entry = stage.dumps(response)
    old_entry.pop('_content', None)
    old_entry['_decoded_content'] = response.text

    cached = stage.loads(old_entry)
    assert cached.text == response.text


def test_decode_content__json_non_utf8():
    """JSON is re-encoded as UTF-8 on load, so the encoding should be UTF-8 too"""
    response = CachedResponse(
        headers={'Content-Type': 'application/json; charset=utf-16'},
        content='{"name":"café"}'.encode('utf-16'),
        encoding='utf-16',
    )
    stage = CattrStage(decode_content=True)
    cached = stage.loads(stage.dumps(response))
    assert cached.json() == {'name': 'café'}


@pytest.mark.parametrize('body', [b'null', b'false', b'0', b'""', b'[]', b'{}'])
@pytest.mark.parametrize('serializer', [CattrStage(), json_serializer])
def test_decode_content__json_falsy_values(serializer, body):
    """JSON bodies with falsy values (including null) should be preserved with decode_content=True"""
    response = CachedResponse(headers={'Content-Type': 'application/json'}, content=body)
    serializer = init_serializer(serializer, decode_content=True)
    cached = serializer.loads(serializer.dumps(response))
    assert cached.content == body
    assert cached.json() == response.json()


def test_decode_content__text_without_body():
    response = CachedResponse(headers={'Content-Type': 'text/plain'})
    stage = CattrStage(decode_content=True)
    cached = stage.loads(stage.dumps(response))
    assert cached.content == b''
