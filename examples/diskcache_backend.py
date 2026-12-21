"""
An example of a {ref}`custom backend <custom-backends>` that uses
[python-diskcache](https://github.com/grantjenks/python-diskcache) for storage.
"""

from pathlib import Path
from typing import Iterable, Iterator, Optional, Union

from diskcache import Cache

from requests_cache import CachedSession
from requests_cache.backends import BaseCache, BaseStorage
from requests_cache.serializers import SerializerType, pickle_serializer

DEFAULT_TTL_OFFSET = 3600


class DiskCache(BaseCache):
    def __init__(
        self,
        cache_dir: Union[str, Path] = 'http_cache',
        serializer: Optional[SerializerType] = pickle_serializer,
        ttl: bool = True,
        ttl_offset: int = DEFAULT_TTL_OFFSET,
        **settings,
    ):
        super().__init__(cache_name=str(cache_dir))
        self.cache_dir = Path(cache_dir).expanduser().absolute()
        self.responses = DiskCacheDict(
            self.cache_dir / 'responses',
            serializer=serializer,
            ttl=ttl,
            ttl_offset=ttl_offset,
            **settings,
        )
        self.redirects = DiskCacheDict(self.cache_dir / 'redirects', serializer=None, ttl=False)


class DiskCacheDict(BaseStorage):
    """A dictionary-like interface for a single :py:class:`diskcache.Cache` directory"""

    def __init__(
        self,
        directory: Path,
        serializer: Optional[SerializerType] = pickle_serializer,
        ttl: bool = True,
        ttl_offset: int = DEFAULT_TTL_OFFSET,
        **settings,
    ):
        super().__init__(serializer=serializer)
        self.cache = Cache(str(directory), **settings)
        self.ttl = ttl
        self.ttl_offset = ttl_offset

    def __getitem__(self, key: str):
        return self.deserialize(key, self.cache[key])

    def __setitem__(self, key: str, value):
        self.cache.set(key, self.serialize(value), expire=self._get_expiration(value))

    def __delitem__(self, key: str):
        del self.cache[key]

    def __contains__(self, key) -> bool:
        return key in self.cache

    def __iter__(self) -> Iterator[str]:
        yield from self.cache.iterkeys()

    def __len__(self) -> int:
        return len(self.cache)

    def _get_expiration(self, value) -> Optional[float]:
        """Get the number of seconds until diskcache should delete this item, if any"""
        expires_delta = getattr(value, 'expires_delta', None)
        if not self.ttl or expires_delta is None:
            return None
        ttl_seconds = expires_delta + self.ttl_offset
        # A response that already expired (beyond the offset) may still be used for revalidation
        return ttl_seconds if ttl_seconds > 0 else None

    def bulk_delete(self, keys: Iterable[str]):
        """Delete multiple keys in a single transaction, ignoring any missing keys"""
        with self.cache.transact():
            for key in keys:
                self.cache.delete(key)

    def clear(self):
        self.cache.clear()

    def close(self):
        self.cache.close()
