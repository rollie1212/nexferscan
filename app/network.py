import logging
import random
import time
from collections.abc import Callable

import httpx

log = logging.getLogger(__name__)


class RemoteError(RuntimeError):
    def __init__(self, provider, status=None):
        self.status = status
        super().__init__(f"{provider} request failed ({status or 'transport error'})")


def request(
    client,
    method,
    path,
    *,
    provider,
    retries=2,
    before: Callable | None = None,
    **kwargs,
):
    for attempt in range(retries + 1):
        if before:
            before()
        try:
            response = client.request(method, path, **kwargs)
        except httpx.RequestError:
            error = RemoteError(provider)
            delay = 0
        else:
            if response.is_success:
                try:
                    return response.json()
                except ValueError:
                    raise RemoteError(provider, "invalid JSON") from None
            error = RemoteError(provider, response.status_code)
            if response.status_code not in {408, 429, 500, 502, 503, 504}:
                raise error
            retry_after = response.headers.get("Retry-After", "")
            delay = (
                int(retry_after)
                if retry_after.isascii() and retry_after.isdigit()
                else 0
            )
        if attempt == retries or delay > 60:
            raise error
        log.warning("Retrying %s request after status=%s", provider, error.status)
        time.sleep(max(delay, 2**attempt + random.random()))


def read_body(client, url, max_bytes):
    payload = bytearray()
    with client.stream("GET", url) as response:
        response.raise_for_status()
        for chunk in response.iter_bytes(chunk_size=65536):
            payload.extend(chunk)
            if len(payload) > max_bytes:
                raise ValueError("Response exceeds size limit")
    return bytes(payload)
