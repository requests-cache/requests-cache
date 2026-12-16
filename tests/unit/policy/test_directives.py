import pytest

from requests_cache.policy.directives import CacheDirectives


@pytest.mark.parametrize(
    'cache_control, expected_max_age, expected_invalid',
    [
        ('max-age=60', 60, False),
        ('max-age="60"', 60, False),
        ('max-age = 60', 60, False),
        ('max-age=0', 0, False),
        ('max-age=-1', -1, False),
        # Repeated directives use the first occurrence
        ('max-age=60, max-age=0', 60, False),
        ('max-age=0, max-age=60', 0, False),
        # Non-integer or missing values are invalid
        ('max-age=abc', None, True),
        ('max-age="abc"', None, True),
        ('max-age=', None, True),
        ('max-age', None, True),
        ('max-age=abc, max-age=60', None, True),
        # Absent
        ('no-cache', None, False),
        ('', None, False),
    ],
)
def test_from_headers__max_age(cache_control, expected_max_age, expected_invalid):
    directives = CacheDirectives.from_headers({'Cache-Control': cache_control})
    assert directives.max_age == expected_max_age
    assert directives.invalid_max_age is expected_invalid


@pytest.mark.parametrize(
    'cache_control, expected',
    [
        ('max-stale="30"', 30),
        ('min-fresh="30"', 30),
        ('stale-if-error="30"', 30),
        ('stale-while-revalidate="30"', 30),
    ],
)
def test_from_headers__quoted_values(cache_control, expected):
    """Argument values may use either token or quoted-string form"""
    directives = CacheDirectives.from_headers({'Cache-Control': cache_control})
    key = cache_control.split('=')[0].replace('-', '_')
    assert getattr(directives, key) == expected


def test_from_headers__invalid_max_age_not_settable_by_header():
    """The internal invalid_max_age flag should not be settable via a Cache-Control directive"""
    directives = CacheDirectives.from_headers({'Cache-Control': 'invalid-max-age, max-age=60'})
    assert directives.invalid_max_age is False
