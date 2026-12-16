(headers)=
# {fas}`file-code` Cache Headers
Requests-cache supports most common HTTP caching headers, including
[ETags](https://developer.mozilla.org/en-US/docs/Web/HTTP/Headers/ETag),
[Cache-Control](https://developer.mozilla.org/en-US/docs/Web/HTTP/Headers/Cache-Control),
and several extensions.

(conditional-requests)=
## Conditional Requests
[Conditional requests](https://developer.mozilla.org/en-US/docs/Web/HTTP/Conditional_requests) are
automatically sent for any servers that support them. Once a cached response expires, it will only
be updated if the remote content has changed.

Here's an example using the [GitHub API](https://docs.github.com/en/rest) to get info about the
requests-cache repo:
```python
>>> # Cache a response that will expire immediately
>>> url = 'https://api.github.com/repos/requests-cache/requests-cache'
>>> session = CachedSession(expire_after=1)
>>> session.get(url)
>>> time.sleep(1)

>>> # The cached response will still be used until the remote content actually changes
>>> response = session.get(url)
>>> print(response.from_cache)
True
```

This works because a response that expires immediately is still cached if it has a validator
(`ETag` or `Last-Modified`), so it can be revalidated on its next use.

When the server responds with `304 Not Modified`:
* The cached response's headers are updated with the headers from the `304` response (except for
  `Content-Length`, which describes the stored content)
* Its expiration is recalculated based on the merged headers
* Its age is reset, since a response's age is measured from when it was last validated

```{note}
Also see {ref}`stale-while-revalidate` for a variation of this behavior, and {ref}`refresh` for
options to manually revalidate or refresh a cached response.
```

(cache-control)=
## Cache-Control
`Cache-Control` **request** headers will always be used if present. This is mainly useful if you are
adding requests-cache to an existing application or library that already sends requests with cache
headers.

`Cache-Control` **response** headers are an opt-in feature. If enabled, these will take priority over
any other `expire_after` values. See {ref}`precedence` for the full order of precedence.
To enable this behavior, use the `cache_control` option:
```python
>>> session = CachedSession(cache_control=True)
```

## Supported Headers
Requests-cache implements the majority of private cache behaviors specified by the following RFCs,
with some minor variations:
* [RFC 9111](https://datatracker.ietf.org/doc/html/rfc9111): HTTP Caching
* [RFC 5861](https://datatracker.ietf.org/doc/html/rfc5861): `stale-if-error` and `stale-while-revalidate`
* [RFC 8246](https://datatracker.ietf.org/doc/html/rfc8246): `immutable`
* [RFC 7234](https://datatracker.ietf.org/doc/html/rfc7234) and
  [RFC 2616](https://datatracker.ietf.org/doc/html/rfc2616): Older versions of the HTTP caching
  spec, replaced by RFC 9111

The following headers are currently supported:

**Request headers:**
- `Cache-Control: max-age`: Used as the expiration time in seconds. `max-age=0` will revalidate
  (or refresh) a cached response, equivalent to the `refresh` option.
- `Cache-Control: max-stale`: Accept responses that have been expired for up to this many seconds.
  If no value is given, accept a stale response of any age.
- `Cache-Control: min-fresh`: Don't accept responses if they will expire within this many seconds
- `Cache-Control: no-cache`: Skip reading from the cache and send a new (unconditional) request.
  The new response will still be written to the cache.
- `Cache-Control: no-store`: Skip writing to the cache. A response that's already cached may still
  be used.
- `Cache-Control: only-if-cached`: Only return results from the cache. If not cached, return a 504
  response instead of sending a new request. Expired responses will also return a 504, unless
  allowed by `max-stale` or `stale-if-error`.
- `Cache-Control: stale-if-error`: If an error occurs while refreshing a cached response, use it
  if it expired by no more than this many seconds ago
- `If-None-Match`: Automatically added for revalidation, if an `ETag` is available
- `If-Modified-Since`: Automatically added for revalidation, if `Last-Modified` is available

**Response headers:**
- `Cache-Control: immutable`: Cache the response with no expiration
- `Cache-Control: max-age`: Used as the expiration time in seconds. Takes precedence over
  `Expires` if both are present. A negative, missing, or non-integer value is treated as already
  expired.
- `Cache-Control: must-revalidate`: Revalidate with the server once the response has expired. An
  expired response will not be used, even if otherwise allowed by `max-stale`, `stale-if-error`, or
  `stale-while-revalidate`.
- `Cache-Control: no-cache`: Revalidate with the server before using a cached response. If the
  response has no validator (`ETag` or `Last-Modified`), it will be re-fetched every time.
- `Cache-Control: no-store`: Skip writing to the cache
- `Cache-Control: stale-if-error`: Same behavior as request header
- `Cache-Control: stale-while-revalidate`: If expired by less than this many seconds, return the stale response immediately and send an asynchronous revalidation request
- `Age`: Subtracted from the freshness lifetime given by `max-age` or `Expires`, along with the
  time taken to receive the response (for example, a response from a CDN with `max-age=100` and
  `Age: 90` will expire in about 10 seconds)
- `Date`: Used with `Expires` to calculate the freshness lifetime
- `Expires`: Used as the expiration datetime, relative to the `Date` header (if available) to
  account for differences between the client and server clocks. An invalid date (or a value like
  `0`) is treated as already expired.
- `ETag`: Validator used for conditional requests
- `Last-Modified`: Validator used for conditional requests
- `Vary`: Used to indicate which request headers to match. `Vary: *` never matches, so it's always
  treated as a cache miss. See {ref}`matching-headers` for details.

If a `Cache-Control` directive is repeated, the first occurrence is used. Directive values may
optionally be quoted (for example, `max-age="60"`).
