"""Uploads to pre-signed URLs for the SDK's signed-upload methods.

A signed-upload method calls an operation that answers with a pre-signed URL, sends a file to that
URL, then optionally confirms. The upload is deliberately *not* sent through the SDK client: the
client's requests carry its credentials (auth headers, query auth, cookies) and default headers, and
its `httpx` client may be one the caller configured with `auth=`, headers, cookies, params or event
hooks of its own. None of that may reach the upload host, which is usually a different host with the
authorization already signed into the URL. So each upload uses a fresh, short-lived `httpx` client
and sends exactly the file, `Content-Type`, and the headers the initiating response itself names.
Only the SDK client's timeout and retry budget are reused, and the transport of an `http_client`
the caller passed.

That transport is borrowed so the caller's proxy and TLS settings (`proxy=`, `mounts=`, `verify=`,
`cert=`, or the same given to an `httpx.HTTPTransport`) reach the upload: a corporate proxy or a
private CA would otherwise make every upload fail. Only the one transport the caller's client would
route the upload URL to is borrowed, and by default only when it is exactly httpx's own
`HTTPTransport` (or `AsyncHTTPTransport`), which sends a request as given. Any other transport
class sends the request itself and can add headers, credentials or cookies the SDK cannot see, so
with one the upload falls back to a fresh client of httpx's defaults, where proxy and CA settings
come from the environment (`HTTPS_PROXY`, `SSL_CERT_FILE`, ...) only.

`DefaultAioHttpClient`, the SDK's own aiohttp client, is the one class whose settings are read
rather than its transport borrowed: its aiohttp session keeps a cookie jar, so the upload never goes
through it, but the client notes the `proxy=`, `verify=`, `cert=` and `trust_env=` it was built with,
and the upload builds an `httpx.AsyncHTTPTransport` of its own from them (`_aiohttp_client_transport`).

A caller whose proxy or TLS setup lives only in a transport class of its own opts that transport in
by inheriting `SignedUploadTransport`. That is the caller's declaration, never a guess: the SDK
reads it off the routed transport itself, so a wrapper is lent only if it inherits the marker too.

The upload is never handed to the caller's client itself (`http_client.send`): that would run its
event hooks, whose request hooks can add headers (an `Authorization` meant for the API among them) and
whose response hooks can raise for a status the upload retries, and it would file the upload host's
cookies in the client's jar. On the fresh client none of that exists, so only the routing, proxy, TLS
and connection pool of the borrowed transport reach the upload host, and the request carries
nothing but what `_request_kwargs` names.

A client the SDK built itself, because the caller passed none, carries no such settings, so its
uploads keep a fresh client of httpx's defaults, which reads the environment at upload time and leaves
the client's connection pool alone. A borrowed transport is never closed here: the caller's client
owns it.
"""

from __future__ import annotations

import io
import os
import json
import stat
import time
import email.utils
import random
import pathlib
import tempfile
import threading
from typing import (
    TYPE_CHECKING,
    Any,
    Dict,
    List,
    Type,
    Tuple,
    Union,
    Mapping,
    Iterable,
    TypeVar,
    Callable,
    Iterator,
    Optional,
    Sequence,
    NamedTuple,
    AsyncIterator,
    Awaitable,
)
from typing_extensions import Literal, TypedDict

import anyio
import httpx

from ._types import NotGiven, FileTypes, not_given
from ._models import BaseModel
from ._constants import MAX_RETRY_DELAY, INITIAL_RETRY_DELAY
from ._exceptions import APITimeoutError, APIConnectionError, GumletError
from ._base_client import (
    DefaultAioHttpClient,
    SyncHttpxClientWrapper,
    AsyncHttpxClientWrapper,
    _AioHttpUploadConnection,
)
from ._base_client import _check_max_retries, _resolve_max_retries

if TYPE_CHECKING:
    from ._base_client import SyncAPIClient, AsyncAPIClient

__all__ = [
    "SignedUploadTransport",
    "SignedUploadFile",
    "SignedUploadSpec",
    "SignedUploadFilesSpec",
    "SignedUploadPartsSpec",
    "SignedUploadParts",
    "SignedUploadPartSteps",
    "SignedUploadResults",
    "signed_upload_parts",
    "read_signed_upload_files",
    "async_read_signed_upload_files",
    "signed_upload_keys",
    "upload_files_to_signed_urls",
    "async_upload_files_to_signed_urls",
    "read_signed_upload_file",
    "async_read_signed_upload_file",
    "read_signed_upload_field",
    "signed_upload_path_param",
    "close_signed_upload_file",
    "upload_to_signed_url",
    "async_upload_to_signed_url",
]

_DEFAULT_CONTENT_TYPE = "application/octet-stream"

# How much of the body goes out per write. httpx's write timeout covers one write, so this is the
# progress that restarts it: small enough that a slow link still gets a chunk out within the timeout.
_UPLOAD_CHUNK_BYTES = 16 * 1024

# How much of a streamed file is read from the disk at a time. Larger than a write, so the async client
# hops to a worker thread once per block rather than once per chunk; small enough that an upload holds
# only this much of the file in memory at once.
_FILE_READ_BYTES = 256 * 1024

# The exact file classes `open(path, "rb")` returns, whose `read` hands back the bytes on the disk. A
# subclass, or a wrapper such as `gzip.GzipFile` that also has a `fileno`, may read something other
# than the file its descriptor names, so its size could not be told up front; it is read into memory.
_RAW_FILE_TYPES = (io.BufferedReader, io.BufferedRandom, io.FileIO)


class SignedUploadSpec(TypedDict, total=False):
    """How a generated signed-upload method sends its file; fixed when the SDK is generated."""

    url_field: Sequence[str]
    """Wire-name path to the upload URL in the initiating response."""

    method: Literal["PUT", "POST"]

    body: Literal["binary", "multipart"]
    """`binary` sends the raw bytes; `multipart` sends `multipart/form-data` with the file as one part."""

    multipart_field: str
    """Form field the file is sent under, for a `multipart` upload."""

    content_type: str
    """Configured `Content-Type` of a `binary` upload."""

    headers_field: Sequence[str]
    """Wire-name path to a string map of headers the upload must carry, in the initiating response.

    For a multi-file upload, in each per-file item instead."""

    files: SignedUploadFilesSpec
    """Where a multi-file upload reads one upload URL per key; see `upload_files_to_signed_urls`."""


class SignedUploadFilesSpec(TypedDict):
    """Where a multi-file upload's initiating response lists its per-file items; fixed when the SDK is generated."""

    urls_field: Sequence[str]
    """Wire-name path to the array of per-file items."""

    key_field: Sequence[str]
    """Wire-name path, from one item, to the key it is for."""

    url_field: Sequence[str]
    """Wire-name path, from one item, to that file's upload URL."""


class SignedUploadPartsSpec(TypedDict):
    """How a signed upload sends a large file in parts; fixed when the SDK is generated (see `SignedUploadParts`)."""

    threshold: int
    part_size: int
    concurrency: int
    min_part_size: int
    max_part_size: int
    max_parts: int
    part_size_step: int
    min_concurrency: int
    max_concurrency: int
    max_single_upload_size: int
    etag_header: str
    part_method: str
    """The HTTP method each part is sent to its URL with."""
    url_field: Sequence[str]
    """Wire-name path to the part's upload URL in the part-signing response."""
    parts_field: str
    part_number_field: str
    etag_field: str


class SignedUploadTransport:
    """A marker a transport of your own inherits so the SDK's signed uploads go through it.

    By default a signed upload borrows only httpx's own `HTTPTransport` (or `AsyncHTTPTransport`)
    from a custom `http_client`, and any other transport class falls back to a fresh client of
    httpx's defaults, since a class of its own may add headers, credentials or cookies as it sends.
    (`DefaultAioHttpClient` itself is the exception: the upload builds an httpx transport of its own
    from the proxy and TLS settings that client was given.)
    Inheriting this marker declares that the transport sends a request as handed over: it adds no
    credentials, cookies or headers of its own, keeps no session or cookie jar that would, is bound
    to no Unix socket, follows no redirects, and honours the timeout httpx hands it with each request
    (`request.extensions["timeout"]`). The upload then goes through it, for a caller whose
    proxy or TLS setup lives only in that transport:

        class CorporateTransport(SignedUploadTransport, httpx.HTTPTransport): ...

    The SDK reads the marker off the transport the client routes the upload URL to, not off the client
    or anything it wraps, so a wrapper is lent only if it inherits the marker itself. The upload still
    carries only the file, its content type and the headers the API named, on a client with no auth,
    cookies or event hooks, and the `https:` rule, the retries and the redirect refusal still apply.
    The upload's timeout reaches the transport only as that request extension: by design the SDK runs
    no watchdog of its own around a marked transport, so honouring it is part of the declaration. The
    marker is checked, never what it promises: a marked transport that
    adds a credential sends it to the upload host, and one that ignores the timeout can hang the call.
    """


def read_signed_upload_field(value: object, path: Sequence[str]) -> object:
    """Reads a value out of a decoded response body by wire-name path, or `None` when a step is missing.

    A response the SDK already decoded into a model is read through its wire-name dump, because the
    path is spelled in wire names and a model's attributes may be spelled differently. One decoded as
    text, because the API labelled its JSON with another media type or with none, is parsed first.
    """
    current = _decoded_body(value)
    for segment in path:
        if not isinstance(current, Mapping):
            return None
        mapping: Mapping[Any, object] = current
        if segment not in mapping:
            return None
        current = mapping[segment]
    return current


def _decoded_body(value: object) -> object:
    """The initiating response as a plain value: a model's wire-name dump, or a raw body parsed as JSON.

    With a confirm step the initiating request hands back the raw `httpx.Response`, because the SDK
    decodes a body to text (or, under strict response validation, refuses it) when its `Content-Type`
    does not end in `json` — `text/plain`, `application/x-amz-json-1.1`, or none at all — which an API
    that issues upload URLs does not always get right. A body that is not JSON is returned as is and
    reads as a missing field.
    """
    if isinstance(value, BaseModel):
        return value.to_dict(use_api_names=True, exclude_unset=False)
    if isinstance(value, httpx.Response):
        value = value.content
    if isinstance(value, (str, bytes, bytearray)):
        try:
            decoded: object = json.loads(value)
        except ValueError:
            return value
        return decoded
    return value


class SignedUploadFile(NamedTuple):
    """The file a signed upload sends, opened once, before the initiating request.

    `content` is the bytes to send, a regular file the upload streams from the disk, or, for a method
    that sends a large file in parts, a stream read a part at a time (see `read_signed_upload_file`).
    """

    filename: Optional[str]
    content: Union[bytes, _FileSource, _StreamSource]
    content_type: Optional[str]
    headers: Mapping[str, str]
    """The headers a `(name, content, type, headers)` file tuple carries; empty for any other form."""


def read_signed_upload_file(file: FileTypes, *, parts: Optional[SignedUploadParts] = None) -> SignedUploadFile:
    """Opens the file a signed upload sends, before the initiating request is made.

    A file that cannot be read (a missing path, a text-mode handle, an unsupported type) then fails
    the call before the API has created an upload that would never receive its file.

    A regular file, given as a path or as a file `open(path, "rb")` returned, is not read into memory:
    its size is taken now and each upload attempt reads it from the disk (see `_FileSource`). Anything
    else (bytes, a pipe, standard input, a socket, any other file-like object) is read whole, once, so
    every retry sends the same bytes.

    For a method that sends a large file in parts (`parts`), a stream is not read whole: only its first
    part is read now, and the rest a part at a time as the parts go out (see `_StreamSource`), except an
    `io.BytesIO` holding less than the threshold, which is read whole for the single upload. A file
    too large for the most parts an upload may have is refused here, before the initiating request.
    """
    filename, content, content_type = _read_file(file, parts)
    upload = SignedUploadFile(filename, content, content_type, _file_headers(file))
    if parts is not None:
        parts.check_size(upload)
    return upload


async def async_read_signed_upload_file(
    file: FileTypes, *, parts: Optional[SignedUploadParts] = None
) -> SignedUploadFile:
    """The async twin of `read_signed_upload_file`, reading paths without blocking the event loop."""
    filename, content, content_type = await _async_read_file(file, parts)
    upload = SignedUploadFile(filename, content, content_type, _file_headers(file))
    if parts is not None:
        parts.check_size(upload)
    return upload


def signed_upload_path_param(value: object, path: Sequence[str]) -> str:
    """Reads a confirm-step path parameter off the initiating response.

    Raises rather than filling the path with `None`: a confirm request sent to `/files/None` would at
    best 404 and at worst act on a resource nobody named. A `.` or `..` segment is refused too: it would
    send the confirm to another endpoint. `path_template` refuses one only once the confirm is built,
    after the file is sent, so the call reads this before the upload.
    """
    found = read_signed_upload_field(value, path)
    if isinstance(found, str) and found:
        segment = next((part for part in found.split("/") if part in (".", "..")), None)
        if segment is not None:
            raise GumletError(
                f'The upload response\'s `{".".join(path)}` contains a "{segment}" segment, so the upload cannot be confirmed.'
            )
        return found
    if isinstance(found, int) and not isinstance(found, bool):
        return str(found)
    raise GumletError(
        f"Expected the upload response to carry a non-empty `{'.'.join(path)}` to confirm the upload with."
    )


def close_signed_upload_file(file: SignedUploadFile) -> None:
    """Closes a stream the SDK opened for `file` (a path to a pipe sent in parts) when the call fails before its upload.

    The upload itself closes it once it is over; a call that fails between reading the file and sending
    it (the initiating request, or a value read off its response) closes it here instead, so the pipe is
    not left open until it is garbage-collected.
    """
    _close_stream(file.content)


def upload_to_signed_url(
    client: SyncAPIClient,
    initiated: object,
    spec: SignedUploadSpec,
    file: SignedUploadFile,
    *,
    timeout: Union[float, httpx.Timeout, None, NotGiven],
    parts: Optional[SignedUploadPartSteps] = None,
    max_retries: Union[int, NotGiven] = not_given,
) -> Optional[httpx.Response]:
    """Sends `file` to the pre-signed URL in `initiated` and returns the upload host's success response.

    Retries connection errors (whatever a lent transport raises for one, as the base client does),
    timeouts, 408, 409, 429 and 5xx (or whatever `x-should-retry` says),
    waiting as `Retry-After`/`retry-after-ms` asks up to a minute and otherwise backing off
    exponentially, within `max_retries` (the count the caller resolved, the call's or the operation's,
    else the client's); safe because every attempt sends the same bytes:
    the ones read into memory, or a streamed file read again from the start, which fails the call
    rather than send other bytes when the file has changed (see `_FileReader`). A file that cannot be
    read while it goes out is not retried either. A redirect is not followed: it would re-send the file
    and the named headers to a host the API's response did not name.

    `timeout` (the client's when not given) bounds each phase rather than the whole upload: connecting,
    each chunk of the file going out, and each read of the answer. A slow upload that keeps moving is
    not cut off; a host that stops reading, or never answers, is. `None` means no timeout.

    Given `parts` (a plan with its API steps, `SignedUploadParts.with_steps`), a file at or above the threshold, or a stream that fills its first
    part, goes in parts instead (see `_upload_parts`) and `None` is returned. A file object of the
    caller's is sought back to where the upload began when the call fails, so a retry by the caller
    sends it whole.
    """
    effective_timeout = client.timeout if isinstance(timeout, NotGiven) else timeout
    # The count the caller resolved (the call's or the operation's), else the client's.
    retries = _resolve_max_retries(client, max_retries)
    try:
        if parts is not None and parts.plan.sends_in_parts(file):
            _upload_parts(client, parts, file.content, effective_timeout, retries)
            _seek_handle(file.content, at_end=True)
            return None
        url = _upload_url(initiated, spec)
        if parts is not None:
            parts.plan.check_single_upload(file)
        headers, body = _encode_request(spec, url, _request_kwargs(initiated, spec, file), _single_content(file))
        return _send_upload(
            client, spec.get("method", "PUT"), url, headers, body, effective_timeout, max_retries=retries
        )
    except BaseException:
        _seek_handle(file.content, at_end=False)
        raise
    finally:
        _close_stream(file.content)


async def async_upload_to_signed_url(
    client: AsyncAPIClient,
    initiated: object,
    spec: SignedUploadSpec,
    file: SignedUploadFile,
    *,
    timeout: Union[float, httpx.Timeout, None, NotGiven],
    parts: Optional[SignedUploadPartSteps] = None,
    max_retries: Union[int, NotGiven] = not_given,
) -> Optional[httpx.Response]:
    """The async twin of `upload_to_signed_url`."""
    effective_timeout = client.timeout if isinstance(timeout, NotGiven) else timeout
    retries = _resolve_max_retries(client, max_retries)
    try:
        if parts is not None and parts.plan.sends_in_parts(file):
            await _async_upload_parts(client, parts, file.content, effective_timeout, retries)
            _seek_handle(file.content, at_end=True)
            return None
        url = _upload_url(initiated, spec)
        if parts is not None:
            parts.plan.check_single_upload(file)
        headers, body = _encode_request(spec, url, _request_kwargs(initiated, spec, file), _single_content(file))
        return await _async_send_upload(
            client, spec.get("method", "PUT"), url, headers, body, effective_timeout, max_retries=retries
        )
    except BaseException:
        _seek_handle(file.content, at_end=False)
        raise
    finally:
        _close_stream(file.content)


def _origin(url: str) -> Tuple[str, str, Optional[int]]:
    """The scheme, host and port a URL is sent to, which pick the transport the caller's client routes it through."""
    parsed = httpx.URL(url)
    return (parsed.scheme, parsed.host, parsed.port)


def _single_content(file: SignedUploadFile) -> _BodyPart:
    """The content a single upload sends: never a stream read a part at a time, which only goes in parts."""
    content = file.content
    if isinstance(content, _StreamSource):
        # `read_signed_upload_file` makes one only for a method that sends large files in parts, and
        # `SignedUploadParts.sends_in_parts` always sends it so.
        raise GumletError("A stream read a part at a time cannot be sent as a single upload.")
    return content


def _send_upload(
    client: SyncAPIClient,
    method: str,
    url: str,
    headers: httpx.Headers,
    body: Sequence[_BodyPart],
    timeout: Union[float, httpx.Timeout, None],
    resign: Optional[Callable[[], str]] = None,
    sleep: Callable[[float], object] = time.sleep,
    first_attempt: int = 0,
    *,
    max_retries: int,
) -> httpx.Response:
    """Sends one upload request with the retry policy `upload_to_signed_url` describes.

    `resign`, given for a part, signs the part again before each retry, since its URL may have expired;
    the retried attempt goes to the URL it returns, routed afresh when that is on another host (counting
    on from `first_attempt`). `sleep` waits out a retry's delay: a parts upload passes one that ends
    early once the upload has stopped, so a stopped part does not sit out a long `Retry-After`.
    `max_retries` is the count `upload_to_signed_url` resolved: the call's or the operation's, else the
    client's.
    """
    with _upload_client(client._client, url, timeout) as http:
        attempt = first_attempt
        while True:
            remaining = max_retries - attempt
            # A call routed afresh for a moved part sends the URL it was handed first, unsigned again.
            if attempt > first_attempt and resign is not None:
                resigned = resign()
                if _origin(resigned) != _origin(url):
                    # Another host: sent through the transport the caller's client routes it to.
                    return _send_upload(
                        client,
                        method,
                        resigned,
                        headers,
                        body,
                        timeout,
                        resign,
                        sleep,
                        attempt,
                        max_retries=max_retries,
                    )
                url = resigned
            _check_files(body)
            chunks = _ChunkedBody(body)
            request = http.build_request(method, url, headers=headers, content=chunks)
            try:
                response = http.send(request, auth=_upload_auth(request))
            # Any failure of the send, as the base client treats one: a lent transport of the caller's
            # need not raise httpx's own errors for a dropped connection.
            except Exception as err:
                _raise_for_file_failure(chunks)
                if remaining > 0:
                    sleep(_retry_delay(attempt))
                    attempt += 1
                    continue
                if isinstance(err, httpx.TimeoutException):
                    raise APITimeoutError(request=request) from err
                raise APIConnectionError(request=request) from err
            finally:
                chunks.close()
            if chunks.failure is not None:
                response.close()
                _raise_for_file_failure(chunks)
            if response.is_success:
                return response
            if response.is_redirect:
                response.close()
                raise _redirect_error(response)
            if remaining > 0 and _should_retry(response):
                response.close()
                sleep(_retry_after(response.headers) or _retry_delay(attempt))
                attempt += 1
                continue
            response.read()
            raise client._make_status_error_from_response(response)


async def _async_send_upload(
    client: AsyncAPIClient,
    method: str,
    url: str,
    headers: httpx.Headers,
    body: Sequence[_BodyPart],
    timeout: Union[float, httpx.Timeout, None],
    resign: Optional[Callable[[], Awaitable[str]]] = None,
    first_attempt: int = 0,
    *,
    max_retries: int,
) -> httpx.Response:
    """The async twin of `_send_upload`; a stopped parts upload cancels its sleep instead."""
    # Only a streamed file needs the check before each attempt, so no other upload hops to a thread.
    streamed = any(isinstance(part, _FileSource) for part in body)
    async with _async_upload_client(client._client, url, timeout) as http:
        attempt = first_attempt
        while True:
            remaining = max_retries - attempt
            # A call routed afresh for a moved part sends the URL it was handed first, unsigned again.
            if attempt > first_attempt and resign is not None:
                resigned = await resign()
                if _origin(resigned) != _origin(url):
                    # Another host: sent through the transport the caller's client routes it to.
                    return await _async_send_upload(
                        client, method, resigned, headers, body, timeout, resign, attempt, max_retries=max_retries
                    )
                url = resigned
            if streamed:
                await anyio.to_thread.run_sync(_check_files, body)
            chunks = _AsyncChunkedBody(body)
            request = http.build_request(method, url, headers=headers, content=chunks)
            try:
                response = await http.send(request, auth=_upload_auth(request))
            # Any failure of the send, as the base client treats one: a lent transport of the caller's
            # need not raise httpx's own errors for a dropped connection.
            except Exception as err:
                _raise_for_file_failure(chunks)
                if remaining > 0:
                    await anyio.sleep(_retry_delay(attempt))
                    attempt += 1
                    continue
                if isinstance(err, httpx.TimeoutException):
                    raise APITimeoutError(request=request) from err
                raise APIConnectionError(request=request) from err
            finally:
                chunks.close()
            if chunks.failure is not None:
                await response.aclose()
                _raise_for_file_failure(chunks)
            if response.is_success:
                return response
            if response.is_redirect:
                await response.aclose()
                raise _redirect_error(response)
            if remaining > 0 and _should_retry(response):
                await response.aclose()
                await anyio.sleep(_retry_after(response.headers) or _retry_delay(attempt))
                attempt += 1
                continue
            await response.aread()
            raise client._make_status_error_from_response(response)


def _upload_client(source: httpx.Client, url: str, timeout: Union[float, httpx.Timeout, None]) -> httpx.Client:
    """A fresh client for one upload, on the caller's transport for `url` when that may be lent.

    The fresh client brings no auth, headers, cookies, params or event hooks, so none of the caller's
    client's own reaches the upload; `follow_redirects=False` keeps a redirect from re-sending the file
    to a host the API's response did not name. Given a transport, httpx skips its environment proxies:
    the borrowed transport already is the caller's routing for this URL, environment proxies included
    when the caller's client trusted them.
    """
    transport = _caller_transport(source, url, httpx.HTTPTransport, httpx.BaseTransport)
    if transport is None:
        return httpx.Client(timeout=timeout, follow_redirects=False)
    return httpx.Client(timeout=timeout, follow_redirects=False, transport=_BorrowedTransport(transport))


def _async_upload_client(
    source: httpx.AsyncClient, url: str, timeout: Union[float, httpx.Timeout, None]
) -> httpx.AsyncClient:
    """The async twin of `_upload_client`."""
    transport = _caller_transport(source, url, httpx.AsyncHTTPTransport, httpx.AsyncBaseTransport)
    if transport is None:
        rebuilt = _aiohttp_client_transport(source, url)
        if rebuilt is not None:
            # Built for this upload alone, so it closes with the upload's client, unlike a borrowed one.
            return httpx.AsyncClient(timeout=timeout, follow_redirects=False, transport=rebuilt)
    if transport is None:
        return httpx.AsyncClient(timeout=timeout, follow_redirects=False)
    return httpx.AsyncClient(timeout=timeout, follow_redirects=False, transport=_AsyncBorrowedTransport(transport))


_T = TypeVar("_T")
_B = TypeVar("_B")


def _caller_transport(source: object, url: str, httpx_type: Type[_T], base_type: Type[_B]) -> Optional[Union[_T, _B]]:
    """The transport the caller's client would send `url` through, when it may be lent to the upload.

    That is the client's mount for the URL (a `proxy=`, a `mounts=` entry, or an environment proxy
    the client picked up), else its default transport. It is lent when it is exactly `httpx_type`
    (an exact type check, not `isinstance`: a subclass can override `handle_request` to add headers,
    as any other transport class can, and those would reach the upload host) and bound to no Unix
    socket, or when it inherits `SignedUploadTransport` and is a `base_type`, the flavour the fresh
    upload client takes. A marked transport is lent as the caller declared, with nothing else checked:
    detecting what a transport does from its class would miss whatever a wrapper delegates to. httpx
    keeps the routing private (`_transport_for_url`, in every release the SDK supports), so a client
    without it gets `None` and the upload a fresh transport.

    So does the client the SDK built because the caller passed no `http_client` (the
    `HttpxClientWrapper` classes, which only the SDK creates). It holds no proxy or TLS setting of the
    caller's to honour, and borrowing it would only fix the environment's proxy and CA settings at
    client creation, take a slot in its pool, and send uploads on connections whose kernel buffers
    an earlier upload grew.
    """
    if type(source) is SyncHttpxClientWrapper or type(source) is AsyncHttpxClientWrapper:
        return None
    pick = getattr(source, "_transport_for_url", None)
    if not callable(pick):
        return None
    # `_upload_url` already parsed and checked `url`, so this cannot raise for it.
    transport: object = pick(httpx.URL(url))
    if isinstance(transport, SignedUploadTransport):
        return transport if isinstance(transport, base_type) else None
    # `isinstance` narrows the type; the exact check is the one that refuses a subclass.
    if not isinstance(transport, httpx_type) or type(transport) is not httpx_type:
        return None
    # Fails closed: a transport is borrowed only when its pool is there and says it is bound to no
    # Unix socket. An httpcore release that renamed `_pool` or `_uds` would otherwise read as "not
    # bound" and send the file to whatever socket the caller's transport was built for.
    pool = getattr(transport, "_pool", None)
    if pool is None or not hasattr(pool, "_uds") or getattr(pool, "_uds") is not None:
        return None
    return transport


def _aiohttp_client_transport(source: object, url: str) -> Optional[httpx.AsyncHTTPTransport]:
    """An `httpx.AsyncHTTPTransport` for `url` with the proxy and TLS settings `DefaultAioHttpClient` was built with.

    Only for that exact class, which the SDK defines and so knows notes nothing but those settings: a
    subclass can change what it builds or sends, and an aiohttp client built directly notes nothing, so
    both keep the fallback to httpx's defaults unless their routed transport is marked. The settings
    are those of the transport the client routes `url` to, so a proxy for another host, or a `NO_PROXY`
    match, applies here as it does to the API calls; a mount of the caller's own, which cannot be read,
    gives `None` (see `_AioHttpUploadConnection.upload_transport`).
    """
    if type(source) is not DefaultAioHttpClient:
        return None
    connection = getattr(source, "_signed_upload_connection", None)
    pick = getattr(source, "_transport_for_url", None)
    if not isinstance(connection, _AioHttpUploadConnection) or not callable(pick):
        return None
    return connection.upload_transport(pick(httpx.URL(url)))


class _BorrowedTransport(httpx.BaseTransport):
    """The caller's `httpx.HTTPTransport` or marked transport, lent to one upload client and left open when it closes."""

    def __init__(self, transport: httpx.BaseTransport) -> None:
        """Wraps `transport`, which stays the caller's to close."""
        self._transport = transport

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        """Sends `request` through the caller's transport: its proxy, TLS settings and connection pool."""
        return self._transport.handle_request(request)

    def close(self) -> None:
        """Leaves the transport open: the caller's client owns its connection pool and closes it."""


class _AsyncBorrowedTransport(httpx.AsyncBaseTransport):
    """The async twin of `_BorrowedTransport`, lending an `httpx.AsyncHTTPTransport` or a marked async transport."""

    def __init__(self, transport: httpx.AsyncBaseTransport) -> None:
        """Wraps `transport`, which stays the caller's to close."""
        self._transport = transport

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        """Sends `request` through the caller's transport: its proxy, TLS settings and connection pool."""
        return await self._transport.handle_async_request(request)

    async def aclose(self) -> None:
        """Leaves the transport open: the caller's client owns its connection pool and closes it."""


def _upload_url(initiated: object, spec: SignedUploadSpec) -> str:
    """Reads and validates the upload URL, refusing a missing value or one that is not https.

    The URL came from a response rather than from the caller, so a `file:` or `data:` URL is refused
    before any request is made, and so is plain `http:` to anything but a loopback host: it would send
    the file, the signature in the query and the named headers in cleartext, for anyone on the path
    to replay until the URL expires.
    """
    return _read_upload_url(initiated, spec.get("url_field", ()))


def _read_upload_url(response: object, path: Sequence[str]) -> str:
    """Reads the upload URL at `path` off a response, refusing one that is missing or not https (see `_upload_url`)."""
    value = read_signed_upload_field(response, path)
    if not isinstance(value, str) or not value:
        raise GumletError(f"Expected the upload response to carry an upload URL in `{'.'.join(path)}`.")
    try:
        parsed = httpx.URL(value)
    except Exception as err:
        raise GumletError(f"The upload URL in `{'.'.join(path)}` is not a valid URL.") from err
    if parsed.scheme not in ("http", "https") or not parsed.host:
        raise GumletError(f"Refusing to upload to `{'.'.join(path)}`: expected an absolute https: URL.")
    if parsed.scheme == "http" and not _is_loopback(parsed.host):
        raise GumletError(f"Refusing to upload to `{'.'.join(path)}` over plain http:; expected an https: URL.")
    return value


def _is_loopback(host: str) -> bool:
    """Whether `host` is this machine: exactly `localhost`, `127.0.0.1` or `::1`.

    The loopback hosts the CLI's OAuth runtime accepts plain `http:` for. A `*.localhost` name is not
    one: not every resolver sends it to loopback.
    """
    return host.lower().strip("[]") in ("localhost", "127.0.0.1", "::1")


def _upload_auth(request: httpx.Request) -> httpx.Auth:
    """The only auth an upload carries: Basic credentials the pre-signed URL itself names, else none.

    Passed on every send so httpx never chooses one: httpx < 0.24 (the dependency floor admits
    0.23) signs a request to any host listed in `~/.netrc` with that entry's password by default, so
    a fresh client would hand the caller's machine credentials to whatever host the API's response
    named. `trust_env` stays on so environment proxies still apply on a fallback client (see
    `_upload_client`); a borrowed transport already carries the caller's own proxy routing.
    """
    username, password = request.url.username, request.url.password
    if username or password:
        return httpx.BasicAuth(username=username, password=password)
    return httpx.Auth()


def _redirect_error(response: httpx.Response) -> GumletError:
    """The error a redirect from the upload host raises: it is not followed, since following it would
    re-send the file and the named headers to a host the API's response did not name."""
    return GumletError(f"The upload host answered with a redirect ({response.status_code}), which is not followed.")


def _request_kwargs(initiated: object, spec: SignedUploadSpec, file: SignedUploadFile) -> Dict[str, Any]:
    """The headers and body of the upload request: nothing from the SDK client, by construction.

    The headers are the ones the initiating response names, plus — for a `(name, content, type,
    headers)` file tuple — the caller's own: on the part itself in a multipart upload, on the request
    in a binary one, where a header the response names wins because the URL may be signed for it.
    """
    filename, content, file_content_type, file_headers = file
    headers: Dict[str, str] = {}
    headers_field = spec.get("headers_field")
    if headers_field is not None:
        named = read_signed_upload_field(initiated, headers_field)
        if isinstance(named, Mapping):
            named_headers: Mapping[Any, object] = named
            for name, value in named_headers.items():
                if isinstance(name, str) and isinstance(value, str):
                    headers[name] = value

    # A streamed file is encoded as an empty one here; `_encode_request` puts it back in its place.
    data = content if isinstance(content, bytes) else b""
    if spec.get("body", "binary") == "multipart":
        # httpx writes the multipart `Content-Type` with its boundary; a named one would break it.
        headers = {name: value for name, value in headers.items() if name.lower() != "content-type"}
        _check_headers(headers)
        _check_headers(file_headers)
        field = spec.get("multipart_field", "file")
        part: Tuple[Any, ...] = (filename or "file", data, file_content_type or _DEFAULT_CONTENT_TYPE)
        if file_headers:
            part = (*part, dict(file_headers))
        return {"headers": headers, "files": {field: part}}

    named_names = {name.lower() for name in headers}
    for name, value in file_headers.items():
        if name.lower() not in named_names:
            headers[name] = value
    # A header the initiating response names wins: a pre-signed URL can sign the type it was issued for.
    if not any(name.lower() == "content-type" for name in headers):
        headers["Content-Type"] = spec.get("content_type") or file_content_type or _DEFAULT_CONTENT_TYPE
    _check_headers(headers)
    return {"headers": headers, "content": data}


_BodyPart = Union[bytes, "_FileSource"]


def _encode_request(
    spec: SignedUploadSpec, url: str, request_kwargs: Dict[str, Any], content: _BodyPart
) -> Tuple[httpx.Headers, List[_BodyPart]]:
    """Encodes the upload once, into the headers and the parts of the body every attempt sends.

    The body is then sent in chunks (see `_ChunkedBody`), and httpx would send an iterated body with
    chunked transfer encoding, which object stores refuse. So `Content-Length` is set here, along
    with the multipart `Content-Type` and its boundary, which httpx only writes when it encodes.

    A streamed file was encoded as an empty one (`_request_kwargs`), so the encoded bytes are the whole
    body less the file: the file itself for a binary upload, and for a multipart one everything up to
    the part's data, then the `\r\n--<boundary>--\r\n` that closes the form. The file goes between
    the two, read from the disk on each attempt, and its size counts in `Content-Length`.
    """
    encoded = httpx.Request(spec.get("method", "PUT"), url, **request_kwargs)
    body = encoded.read()
    headers = httpx.Headers(request_kwargs["headers"])
    content_type = encoded.headers.get("Content-Type")
    if content_type is not None:
        headers.setdefault("Content-Type", content_type)
    parts: List[_BodyPart] = [body]
    if isinstance(content, _FileSource):
        if "files" not in request_kwargs:
            parts = [content]
        else:
            epilogue = _multipart_epilogue(encoded.headers.get("Content-Type"))
            if epilogue is not None and body.endswith(epilogue):
                parts = [body[: -len(epilogue)], content, epilogue]
            else:
                # Not the framing every supported httpx writes, so the file is not spliced into a form
                # httpx may lay out differently: it is read now and encoded by httpx itself, as before.
                files: Dict[str, Tuple[Any, ...]] = request_kwargs["files"]
                field, part = next(iter(files.items()))
                rebuilt = dict(request_kwargs, files={field: (part[0], content.read_all(), *part[2:])})
                return _encode_request(spec, url, rebuilt, b"")
    length = sum(len(part) if isinstance(part, bytes) else part.size for part in parts)
    headers.setdefault("Content-Length", str(length))
    return headers, parts


def _multipart_epilogue(content_type: Optional[str]) -> Optional[bytes]:
    """The bytes after a one-part form's data: the line break ending the part, then the closing boundary."""
    if content_type is None:
        return None
    for param in content_type.split(";")[1:]:
        name, _, value = param.strip().partition("=")
        if name.lower() == "boundary" and value:
            return b"\r\n--" + value.strip('"').encode("ascii") + b"--\r\n"
    return None


class _FileReadFailure(Exception):
    """A streamed file that no longer reads as the file that was opened: shorter, changed or replaced."""


class _FileSource:
    """A regular file an upload streams from the disk, read again from the start on every attempt.

    Either a path, opened anew for each attempt, or a file object of the caller's, sought back to where
    it stood when the upload began; the caller's object is never closed here. `size` is the number of
    bytes sent, taken when the file was opened, and `identity` what the file looked like then, so an
    attempt refuses a file that has since been replaced, truncated, grown or rewritten (see
    `_FileReader`) rather than send bytes other than the ones the first attempt sent.

    A part of a file sent in parts is a `_FileSource` too, a byte range of the whole one (`slice`).
    Several parts of one file object go out at once, so a part of the caller's file object is read at
    its offset (`positional`) rather than by moving the file's position, which the parts share.
    """

    __slots__ = ("path", "handle", "start", "size", "identity", "positional", "lock")

    def __init__(
        self,
        *,
        path: Optional[pathlib.Path],
        handle: Optional[Any],
        start: int,
        size: int,
        identity: Tuple[int, int, int, int],
        positional: bool = False,
        lock: Optional[threading.Lock] = None,
    ) -> None:
        """Records where the file is, how much of it is sent and what it looked like when opened."""
        self.path = path
        self.handle = handle
        self.start = start
        self.size = size
        self.identity = identity
        self.positional = positional
        self.lock = lock

    def read_all(self) -> bytes:
        """Reads the bytes this source sends into memory, once, for a body that cannot stream them."""
        reader = _FileReader(self)
        try:
            return b"".join(iter(reader.next_block, b""))
        finally:
            reader.close()

    def slice(self, offset: int, size: int) -> _FileSource:
        """The `size` bytes from `offset` (counted from where the upload began), as a source of their own.

        A slice of the caller's file object is read positionally, under one lock shared by every slice
        where the platform has no `os.pread`, so parts read at once never move each other's position.
        """
        if self.lock is None:
            self.lock = threading.Lock()
        return _FileSource(
            path=self.path,
            handle=self.handle,
            start=self.start + offset,
            size=size,
            identity=self.identity,
            positional=self.handle is not None,
            lock=self.lock,
        )


def _seek_handle(content: object, *, at_end: bool) -> None:
    """Seeks the caller's file object to where the upload began (a failed call), or to the end of what was sent.

    A failed call leaves it where it began, so a retry by the caller sends it whole. A finished one
    leaves it at its end, as a single upload's read of it does; parts read the file at their own offsets,
    which moves no position. Best effort: a file the caller closed meanwhile is left as it is.
    """
    if isinstance(content, _FileSource) and content.handle is not None:
        try:
            content.handle.seek(content.start + content.size if at_end else content.start)
        except (OSError, ValueError):
            pass


def _file_identity(status: os.stat_result) -> Tuple[int, int, int, int]:
    """What a regular file looks like at one moment: which file it is, its length and when it last changed."""
    return (status.st_dev, status.st_ino, status.st_size, status.st_mtime_ns)


class _FileReader:
    """One attempt's read of a `_FileSource`: opens or rewinds it, then reads it a block at a time.

    The file is checked against the `_FileSource`'s identity when the attempt starts and again before
    its last block goes out, so a file renamed over, truncated, appended to or rewritten since it was
    opened fails the call (`_FileReadFailure`) instead of sending a mix of old and new bytes, or bytes
    other than the ones an earlier attempt sent. What the check cannot see, a rewrite of the same
    length within the file system's timestamp resolution, is sent as it reads.
    """

    def __init__(self, file: _FileSource) -> None:
        """Opens the file's path, or seeks the caller's file object back to where the upload began."""
        self._file = file
        self._remaining = file.size
        self._owned = file.path is not None
        self._closed = False
        self._offset = file.start
        try:
            if file.path is not None:
                self._handle: Any = open(file.path, "rb")
                if file.start:
                    self._handle.seek(file.start)
            else:
                self._handle = file.handle
                if not file.positional:
                    self._handle.seek(file.start)
            self.check_unchanged()
        except BaseException:
            self.close()
            raise

    def next_block(self) -> bytes:
        """Reads the next `_FILE_READ_BYTES` of the file, or `b""` once its whole length has been read.

        Refuses a file that ends before the length it had when opened, and checks it is unchanged
        before handing back its last block, so that block never goes out from a changed file.
        """
        if self._remaining <= 0:
            return b""
        data = self._read(min(_FILE_READ_BYTES, self._remaining))
        if not isinstance(data, (bytes, bytearray)) or not data:
            raise _FileReadFailure("the file ended before the length it had when it was opened")
        self._remaining -= len(data)
        if self._remaining <= 0:
            self.check_unchanged()
        return bytes(data)

    def _read(self, size: int) -> object:
        """Reads the next `size` bytes: in turn from an opened path or a whole file object, at an offset from a part of one."""
        if not self._file.positional:
            return self._handle.read(size)
        pread = getattr(os, "pread", None)
        data: object
        if pread is not None:
            data = pread(self._handle.fileno(), size, self._offset)
        else:
            # No positional read on this platform: the slices of one file object take turns moving it.
            lock = self._file.lock
            assert lock is not None
            with lock:
                self._handle.seek(self._offset)
                data = self._handle.read(size)
        if isinstance(data, (bytes, bytearray)):
            self._offset += len(data)
        return data

    def check_unchanged(self) -> None:
        """Refuses a file that is no longer the one, or no longer as it was, when the upload opened it."""
        if _file_identity(os.fstat(self._handle.fileno())) != self._file.identity:
            raise _FileReadFailure("the file changed after the upload opened it")

    def close(self) -> None:
        """Closes a file this reader opened, once; a file object of the caller's stays open."""
        if self._owned and not self._closed and hasattr(self, "_handle"):
            self._handle.close()
        self._closed = True


class _BodyPasses:
    """What `_ChunkedBody` and `_AsyncChunkedBody` share: the body's parts, the files a pass has open,
    and the first failure to read one."""

    def __init__(self, parts: Sequence[_BodyPart]) -> None:
        """Holds the parts of the encoded body every pass sends."""
        self._parts = parts
        self._readers: List[_FileReader] = []
        self.failure: Optional[BaseException] = None

    def _release(self, reader: _FileReader) -> None:
        """Closes one pass's file, which `close` may already have closed when the attempt ended first."""
        if reader in self._readers:
            self._readers.remove(reader)
        reader.close()

    def close(self) -> None:
        """Closes the files a pass opened and did not finish, once the attempt is over."""
        for reader in self._readers:
            reader.close()
        self._readers.clear()


class _ChunkedBody(_BodyPasses):
    """The body, sent a chunk at a time, so the write timeout counts time without progress.

    httpx applies its write timeout to each write, and a body given whole is one write on some
    backends: a large file on a slow link would then time out while still going out. An iterable
    rather than a generator: httpx refuses to read a generator body twice (`StreamConsumed`), and a
    transport the caller lends, such as one that retries a request itself, may send the same request
    again, which would then fail on every attempt and never upload.

    A streamed file is read a block at a time as the body goes out. A failure to read it is kept in
    `failure` before it propagates, so the retry loop can tell it from a failed connection whatever the
    transport turns it into, and fail the call at once: another attempt would read the same file.
    `close` closes what a pass the transport abandoned left open.
    """

    def __iter__(self) -> Iterator[bytes]:
        """Yields the whole body again on every pass, `_UPLOAD_CHUNK_BYTES` at a time."""
        for part in self._parts:
            if isinstance(part, bytes):
                yield from _chunks_of(part)
                continue
            reader = self._guard(_FileReader, part)
            self._readers.append(reader)
            try:
                for block in iter(lambda: self._guard(reader.next_block), b""):
                    yield from _chunks_of(block)
            finally:
                self._release(reader)

    def _guard(self, read: Callable[..., _T], *args: Any) -> _T:
        """Runs one read of the file, keeping its failure in `failure` before it propagates."""
        try:
            return read(*args)
        except Exception as err:
            self.failure = err
            raise


class _AsyncChunkedBody(_BodyPasses):
    """The async twin of `_ChunkedBody`; only async-iterable, so httpx sends it on an `AsyncClient`.

    A streamed file is opened and read on a worker thread, a block at a time, so the disk never blocks
    the event loop. anyio's thread call, rather than `asyncio.to_thread`, waits for the read to finish
    when the send is cancelled, so `close` never closes a file while a worker is still reading it.
    """

    async def __aiter__(self) -> AsyncIterator[bytes]:
        """Yields the whole body again on every pass, as `_ChunkedBody` does."""
        for part in self._parts:
            if isinstance(part, bytes):
                for chunk in _chunks_of(part):
                    yield chunk
                continue
            reader = await self._guard(_FileReader, part)
            self._readers.append(reader)
            try:
                while True:
                    block = await self._guard(reader.next_block)
                    if not block:
                        break
                    for chunk in _chunks_of(block):
                        yield chunk
            finally:
                self._release(reader)

    async def _guard(self, read: Callable[..., _T], *args: Any) -> _T:
        """Runs one read of the file on a worker thread, keeping its failure in `failure` before it propagates."""
        try:
            return await anyio.to_thread.run_sync(read, *args)
        except Exception as err:
            self.failure = err
            raise


def _chunks_of(data: bytes) -> Iterator[bytes]:
    """Slices `data` into the `_UPLOAD_CHUNK_BYTES` writes the upload sends."""
    for start in range(0, len(data), _UPLOAD_CHUNK_BYTES):
        yield data[start : start + _UPLOAD_CHUNK_BYTES]


def _raise_for_file_failure(chunks: Union[_ChunkedBody, _AsyncChunkedBody]) -> None:
    """Fails the call as the SDK's own error when the attempt stopped because the file could not be read."""
    failure = chunks.failure
    if failure is not None:
        raise _file_failure_error(failure) from failure


def _check_files(parts: Sequence[_BodyPart]) -> None:
    """Refuses a streamed file that changed since it was opened before an attempt reaches the upload host.

    Checked again as the file goes out (`_FileReader`), but by then httpx has sent the request line and
    headers, so a file swapped or rewritten between attempts would still open a request it then cuts
    off. Checking first keeps that attempt from reaching the upload host at all.
    """
    for part in parts:
        if isinstance(part, _FileSource):
            try:
                _FileReader(part).close()
            except Exception as err:
                raise _file_failure_error(err) from err


def _file_failure_error(failure: BaseException) -> GumletError:
    """The SDK's own error for a streamed file that changed or could not be read."""
    if isinstance(failure, _FileReadFailure):
        return GumletError(f"The upload was stopped: {failure}.")
    return GumletError("The file could not be read while it was being uploaded.")


def _check_headers(headers: Mapping[str, str]) -> None:
    """Refuses a header no HTTP request can carry, once, rather than on every retried attempt.

    A CR, LF or NUL in a name or value would otherwise fail inside the transport, which reads as a
    connection error and is retried with backoff although every attempt fails the same way.
    """
    for name, value in headers.items():
        if not name or any(char in name for char in "\r\n\0:") or any(char in value for char in "\r\n\0"):
            raise GumletError(f"The upload header {name!r} is not a valid HTTP header.")


def _file_headers(file: FileTypes) -> Mapping[str, str]:
    """The headers a `(name, content, type, headers)` file tuple carries, or none for any other form."""
    if isinstance(file, tuple):
        parts: Tuple[Any, ...] = file
        if len(parts) > 3 and isinstance(parts[3], Mapping):
            given: Mapping[Any, Any] = parts[3]
            return {str(name): str(value) for name, value in given.items()}
    return {}


def _split_file(file: FileTypes) -> Tuple[Optional[str], object, Optional[str]]:
    """Splits the SDK's file input forms into filename, content and content type."""
    if isinstance(file, tuple):
        parts: Tuple[Any, ...] = file
        filename = parts[0] if len(parts) > 0 else None
        content = parts[1] if len(parts) > 1 else b""
        content_type = parts[2] if len(parts) > 2 else None
        return filename, content, content_type
    return None, file, None


def _read_file(
    file: FileTypes, parts: Optional[SignedUploadParts] = None
) -> Tuple[Optional[str], Union[_BodyPart, _StreamSource], Optional[str]]:
    """Opens the file once: a regular file to stream from the disk, anything else read whole.

    With `parts`, a stream is read only up to its first part (see `_stream_content`).
    """
    filename, content, content_type = _split_file(file)
    if isinstance(content, os.PathLike):
        path = pathlib.Path(content)
        return filename or path.name, _path_content(path, parts), content_type
    if isinstance(content, (bytes, bytearray)):
        return filename, bytes(content), content_type
    read = getattr(content, "read", None)
    if callable(read):
        name = getattr(content, "name", None)
        filename = filename or (os.path.basename(name) if isinstance(name, str) else None)
        source = _regular_file_source(content)
        if source is not None:
            return filename, source, content_type
        if parts is not None:
            remaining = _buffer_remaining(content)
            # A buffer known to be below the threshold takes the single upload, read whole like bytes.
            if remaining is None or remaining >= parts.spec["threshold"]:
                return filename, _stream_content(content, parts.part_size), content_type
        data = read()
        if not isinstance(data, (bytes, bytearray)):
            raise TypeError("Expected the file to be opened in binary mode")
        return filename, bytes(data), content_type
    raise TypeError(f"Expected a file path, bytes or a binary file object, got {type(content)}")


async def _async_read_file(
    file: FileTypes, parts: Optional[SignedUploadParts] = None
) -> Tuple[Optional[str], Union[_BodyPart, _StreamSource], Optional[str]]:
    """The async twin of `_read_file`, opening and reading the file without blocking the event loop.

    Every input is opened and read on a worker thread, not only a path: a pipe, a socket or a large
    in-memory read would otherwise block the event loop, and a regular file is flushed and inspected.
    The call awaits the thread, so the caller's file object is never used from two threads at once;
    one that must only be read on the event loop's thread is not something `upload` can take.
    """
    return await anyio.to_thread.run_sync(_read_file, file, parts)


def _buffer_remaining(content: object) -> Optional[int]:
    """The bytes an `io.BytesIO` holds past its position, known without reading it; `None` for any other stream.

    A method that sends large files in parts cannot tell a stream's size until it has read it, so it
    sends one that fills its first part in parts. A buffer's size is known, so one smaller than the
    threshold is not.
    """
    if not isinstance(content, io.BytesIO):
        return None
    try:
        with content.getbuffer() as view:
            return max(view.nbytes - content.tell(), 0)
    except ValueError:
        # A closed buffer: reading it fails the call as it would for any stream.
        return None


def _path_content(path: pathlib.Path, parts: Optional[SignedUploadParts] = None) -> Union[_BodyPart, _StreamSource]:
    """A path's file to stream when it is a regular file with a length, else its bytes read now.

    Opened here, before the initiating request, so a file that is missing or unreadable creates no
    upload. A FIFO, `/dev/stdin` or a character device would send nothing on a second attempt, and a
    `/proc` or sysfs file states a length it does not hold (0, or a page), so those are read whole, as
    before (see `_streams_from_disk`) — unless the method sends large files in parts (`parts`): then it
    is a stream like any other, read a part at a time, and stays open, owned by the upload, until the
    upload closes it (`_close_stream`).
    """
    handle = open(path, "rb")
    try:
        status = os.fstat(handle.fileno())
        if _streams_from_disk(status):
            handle.close()
            return _FileSource(path=path, handle=None, start=0, size=status.st_size, identity=_file_identity(status))
        if parts is None:
            with handle:
                return handle.read()
        content = _stream_content(handle, parts.part_size)
    except BaseException:
        handle.close()
        raise
    if isinstance(content, _StreamSource):
        content.owned = True
    else:
        handle.close()
    return content


def _streams_from_disk(status: os.stat_result) -> bool:
    """Whether a file's stated length can be trusted to stream it: a regular file with data on a disk.

    Pseudo-files are regular files too, but `/proc` states a length of 0 and sysfs a page (4096) for an
    attribute holding a few bytes; neither has a block allocated, so a file with none is read whole.
    A file that is entirely a hole is read whole as well, which only costs memory. Where the platform
    reports no block count (Windows), the length is trusted.
    """
    if not stat.S_ISREG(status.st_mode) or status.st_size == 0:
        return False
    return getattr(status, "st_blocks", 1) != 0


def _regular_file_source(content: object) -> Optional[_FileSource]:
    """The caller's open binary file to stream from where it stands, when it is a regular file on disk.

    Only the file classes `open(path, "rb")` returns (or a `tempfile` wrapper around one) qualify, and
    only over a regular file with a stated length, since the size sent is read off the descriptor: for
    a subclass, a decompressing wrapper or a pipe it would be wrong, and those are read whole as before.
    The upload sends from the current position to the end. A finished upload leaves the file at its
    end, as reading it did; a call that fails seeks it back to where the upload began. A text-mode file is refused
    here, before the initiating request, as reading it was.
    """
    if isinstance(content, io.TextIOBase):
        raise TypeError("Expected the file to be opened in binary mode")
    handle: Any = content
    # `tempfile.TemporaryFile` and friends hand back a wrapper whose `file` is the real file object.
    if isinstance(content, tempfile._TemporaryFileWrapper):  # pyright: ignore[reportPrivateUsage]
        handle = content.file
    if type(handle) not in _RAW_FILE_TYPES:
        return None
    # `io.BufferedReader(raw)` around a raw stream of the caller's own reads what that stream hands back,
    # which need not be the bytes its descriptor names, so only a buffer over the file's own `FileIO` is
    # read from the disk.
    if (
        isinstance(handle, (io.BufferedReader, io.BufferedRandom))
        and type(getattr(handle, "raw", None)) is not io.FileIO
    ):
        return None
    raw = handle
    try:
        if raw.closed or not raw.readable() or not raw.seekable():
            return None
        # Writes a read-write file still buffers reach the disk on the upload's first seek, which would
        # change the modification time the upload compares against, so they go out now.
        if raw.writable():
            raw.flush()
        status = os.fstat(raw.fileno())
        start = raw.tell()
    except (OSError, ValueError):
        return None
    if not _streams_from_disk(status):
        return None
    return _FileSource(
        path=None, handle=raw, start=start, size=max(status.st_size - start, 0), identity=_file_identity(status)
    )


class SignedUploadParts:
    """How one call of a method that sends a large file in parts sends it: the generated spec and the call's overrides.

    A file of at least `threshold` bytes, or a stream that fills its first part, goes in parts; anything
    smaller takes the single upload. The part size is the larger of `part_size` and the size that keeps
    the file to `max_parts` parts, rounded up to `part_size_step`; a stream is cut into `part_size` parts.
    Up to `concurrency` parts are in flight at once (see `_upload_parts`).
    """

    def __init__(self, spec: SignedUploadPartsSpec, part_size: int, concurrency: int) -> None:
        """Holds the generated spec and the part size and concurrency this call uses."""
        self.spec = spec
        self.part_size = part_size
        self.concurrency = concurrency

    def sends_in_parts(self, file: SignedUploadFile) -> bool:
        """Whether `file` goes in parts: a stream that filled its first part, or a file of at least `threshold` bytes."""
        size = _known_size(file.content)
        return size is None or size >= self.spec["threshold"]

    def check_size(self, file: SignedUploadFile) -> None:
        """Refuses a file larger than the most parts an upload may have can carry, before anything is sent."""
        size = _known_size(file.content)
        limit = self.spec["max_parts"] * self.spec["max_part_size"]
        if size is not None and size > limit:
            raise GumletError(
                f"The file is {size} bytes, more than the {limit} bytes an upload of at most "
                f"{self.spec['max_parts']} parts can carry."
            )

    def check_single_upload(self, file: SignedUploadFile) -> None:
        """Refuses a file a single upload would carry past the upload host's single-upload limit."""
        size = _known_size(file.content)
        limit = self.spec["max_single_upload_size"]
        if size is not None and size > limit:
            raise GumletError(f"The file is {size} bytes, more than the {limit} bytes a single upload can carry.")

    def part_size_for(self, size: Optional[int]) -> int:
        """The part size a file of `size` bytes is cut into: raised so it needs no more than `max_parts` parts."""
        if size is None:
            return self.part_size
        step = self.spec["part_size_step"]
        needed = -(-size // self.spec["max_parts"])
        return max(self.part_size, -(-needed // step) * step)

    def with_steps(
        self,
        sign_part: Callable[[int], Any],
        complete_parts: Callable[[Dict[str, object]], Any],
        abort_parts: Optional[Callable[[], Any]] = None,
    ) -> SignedUploadPartSteps:
        """This plan with the API steps a parts upload calls: each a request through the client (awaitable on the async one)."""
        return SignedUploadPartSteps(self, sign_part, complete_parts, abort_parts)

    def complete_body(self, etags: Mapping[int, str]) -> Dict[str, object]:
        """The complete step's body: every part's number and ETag, in part order."""
        return {
            self.spec["parts_field"]: [
                {self.spec["part_number_field"]: number, self.spec["etag_field"]: etags[number]}
                for number in sorted(etags)
            ]
        }


class SignedUploadPartSteps(NamedTuple):
    """A parts plan with the API steps that sign, complete and (when the API has one) abort the parts.

    On the async client each step returns an awaitable, so its fields are typed loosely.
    """

    plan: SignedUploadParts
    sign_part: Callable[[int], Any]
    complete_parts: Callable[[Dict[str, object]], Any]
    abort_parts: Optional[Callable[[], Any]]


def signed_upload_parts(
    spec: SignedUploadPartsSpec,
    *,
    part_size: Union[int, NotGiven] = not_given,
    part_concurrency: Union[int, NotGiven] = not_given,
) -> SignedUploadParts:
    """The parts plan of one call: the generated spec with the call's `part_size` and `part_concurrency`.

    An override outside the bounds the upload host holds parts to is refused before anything is sent.
    """
    size = _bounded_int(
        "part_size",
        spec["part_size"] if isinstance(part_size, NotGiven) else part_size,
        spec["min_part_size"],
        spec["max_part_size"],
    )
    concurrency = _bounded_int(
        "part_concurrency",
        spec["concurrency"] if isinstance(part_concurrency, NotGiven) else part_concurrency,
        spec["min_concurrency"],
        spec["max_concurrency"],
    )
    return SignedUploadParts(spec, size, concurrency)


def _bounded_int(name: str, value: object, low: int, high: int) -> int:
    """`value` when it is an integer from `low` to `high`; otherwise a `ValueError` naming the argument."""
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise ValueError(f"Expected `{name}` to be an integer from {low} to {high}, got {value!r}")
    return value


def _known_size(content: object) -> Optional[int]:
    """The number of bytes a file's content holds, or `None` for a stream whose length is not known."""
    if isinstance(content, bytes):
        return len(content)
    if isinstance(content, _FileSource):
        return content.size
    return None


class _StreamSource:
    """A stream sent in parts, read a part at a time as the parts go out.

    `head` is its first part, read before the initiating request (see `_stream_content`). Each later
    part is read once and held only while it goes out, so a stream sent in parts holds at most one part
    per part in flight; a part is buffered because a stream cannot be read again for a retry.
    """

    __slots__ = ("handle", "head", "owned")

    def __init__(self, handle: Any, head: bytes) -> None:
        """Holds the caller's stream and the first part already read from it."""
        self.handle = handle
        self.head: Optional[bytes] = head
        # Set when the SDK opened the stream itself (a path to a pipe), which the upload then closes.
        self.owned = False

    def read_part(self, size: int) -> bytes:
        """The next part: the first one read up front, then up to `size` bytes, `b""` once the stream has ended."""
        head = self.head
        if head is not None:
            self.head = None
            return head
        return _read_up_to(self.handle, size)


def _close_stream(content: object) -> None:
    """Closes a stream the SDK opened itself (a path to a pipe sent in parts) once its upload is over."""
    if isinstance(content, _StreamSource) and content.owned:
        content.handle.close()


def _read_up_to(handle: Any, size: int) -> bytes:
    """Reads `size` bytes of a stream, fewer only when it ends: a pipe can hand back less per read.

    A read that fills the part (a buffered file object's, a pipe opened from a path) is the part itself,
    with no copy. Only a stream whose reads come back short is put together from its pieces, which holds
    them and the joined part at once: one `size` more, for one part at a time, since parts are handed
    out under a lock.
    """
    first = handle.read(size)
    if not isinstance(first, (bytes, bytearray)):
        raise TypeError("Expected the file to be opened in binary mode")
    if len(first) >= size or not first:
        return bytes(first)
    chunks: List[bytes] = [bytes(first)]
    remaining = size - len(first)
    while remaining > 0:
        data = handle.read(remaining)
        if not isinstance(data, (bytes, bytearray)):
            raise TypeError("Expected the file to be opened in binary mode")
        if not data:
            break
        chunks.append(bytes(data))
        remaining -= len(data)
    return b"".join(chunks)


def _stream_content(handle: Any, part_size: int) -> Union[bytes, _StreamSource]:
    """A stream for a method that sends large files in parts: its first part is read before the initiating request.

    A stream that ends before filling it (an empty one included) is just those bytes, which take the
    single upload, since a complete call lists at least one part. Reading it now also refuses a
    text-mode stream before the API creates an upload.
    """
    head = _read_up_to(handle, part_size)
    if len(head) < part_size:
        return head
    return _StreamSource(handle, head)


class _PartIterator:
    """Hands out a file's parts in order, one at a time, to whichever worker asks next.

    A part of bytes in memory is a slice of them, a part of a file on disk a byte range read from the
    disk as it goes out (`_FileSource.slice`), and a part of a stream the next `part_size` bytes read
    from it now. Locked, so the workers take distinct parts and a stream is read in order.
    """

    def __init__(self, content: Union[_BodyPart, _StreamSource], part_size: int, max_parts: int) -> None:
        """Starts at part 1 of `content`, cut into `part_size` parts."""
        self._content = content
        self._part_size = part_size
        self._max_parts = max_parts
        self._number = 1
        self._offset = 0
        self._lock = threading.Lock()

    def next(self) -> Optional[Tuple[int, _BodyPart]]:
        """The next part's number and body, or `None` once every part has been handed out."""
        with self._lock:
            content = self._content
            body: _BodyPart
            if isinstance(content, _StreamSource):
                body = content.read_part(self._part_size)
                length = len(body)
                if length <= 0:
                    return None
            else:
                size = len(content) if isinstance(content, bytes) else content.size
                length = min(self._part_size, size - self._offset)
                if length <= 0:
                    return None
                body = (
                    content[self._offset : self._offset + length]
                    if isinstance(content, bytes)
                    else content.slice(self._offset, length)
                )
            if self._number > self._max_parts:
                raise GumletError(f"The stream needs more than the {self._max_parts} parts an upload may have.")
            number = self._number
            self._number += 1
            self._offset += length
            return number, body


def _part_etag(response: httpx.Response, header: str, number: int) -> str:
    """The ETag a part's upload answered with, as sent; a success without one fails the part.

    The upload client read the answer whole when it sent the part, so there is nothing left to close.
    """
    etag = response.headers.get(header)
    if not etag:
        raise GumletError(f"The upload host accepted part {number} without an `{header}` header to complete it with.")
    return etag


def _part_plan(parts: SignedUploadParts, content: Union[_BodyPart, _StreamSource]) -> Tuple[_PartIterator, int]:
    """Cuts `content` into parts: the iterator that hands them out, and how many go out at once.

    That is the plan's concurrency, or fewer when a file of known size has fewer parts.
    """
    size = _known_size(content)
    part_size = parts.part_size_for(size)
    workers = parts.concurrency if size is None else max(1, min(parts.concurrency, -(-size // part_size)))
    return _PartIterator(content, part_size, parts.spec["max_parts"]), workers


def _part_headers(body: _BodyPart) -> httpx.Headers:
    """The only header a part carries: its explicit `Content-Length` (a part is never a stream of unknown size)."""
    return httpx.Headers({"Content-Length": str(_known_size(body) or 0)})


class _PartsStopped(Exception):
    """A part not retried or signed again because the upload stopped: another part failed, or the call was interrupted."""


def _abort_parts(steps: SignedUploadPartSteps) -> Optional[BaseException]:
    """Discards the parts sent so far, when the API has an abort step, and returns that step's own error, if any."""
    if steps.abort_parts is None:
        return None
    try:
        steps.abort_parts()
    except Exception as err:
        return err
    return None


async def _async_abort_parts(steps: SignedUploadPartSteps) -> Optional[BaseException]:
    """The async twin of `_abort_parts`."""
    if steps.abort_parts is None:
        return None
    try:
        await steps.abort_parts()
    except Exception as err:
        return err
    return None


def _with_abort_error(error: BaseException, abort_error: Optional[BaseException]) -> BaseException:
    """The part's error, carrying the abort step's own error as `abort_error` (`None` when the abort succeeded or was not made)."""
    setattr(error, "abort_error", abort_error)
    return error


def _wait_for_parts(idle: threading.Event) -> None:
    """Waits until no part thread of a stopped upload is at work, so the abort that follows comes after each part in flight.

    It waits on the upload's own `idle` event rather than joining the threads: on Python 3.12 and older,
    a `Thread.join()` cut short by KeyboardInterrupt marks the thread finished while it is still
    running, so joining it again returns at once and the abort could go out before its part lands.
    A second interruption (another Ctrl-C) while it waits does not end the wait: the abort would then
    never be sent, or go out while a part can still land. The upload already raises the first one.
    """
    while True:
        try:
            idle.wait()
        except BaseException:
            continue
        break


def _upload_parts(
    client: SyncAPIClient,
    steps: SignedUploadPartSteps,
    content: Union[_BodyPart, _StreamSource],
    timeout: Union[float, httpx.Timeout, None],
    max_retries: int,
) -> None:
    """Sends a file in parts: up to `concurrency` at once, then completes them.

    Each part is signed (`sign_part`, an API request through the client), then sent to the URL it
    returns without the client's credentials, with an explicit `Content-Length` and no other header,
    under the single upload's retries and timeout, and signed again before each retry. Its ETag is kept
    as sent. The first part that fails stops new parts from starting; those in flight finish, the parts
    are discarded (`abort_parts`, when the API has an abort step) and the part's error is raised, with
    the abort's own error as its `abort_error`. A call interrupted from outside stops and discards them
    the same way. Once the upload has stopped, a part in flight finishes its current attempt but is not
    retried or signed again, so the abort comes after every part that can still arrive. An interrupted
    call therefore waits for the parts already in flight before it raises, a part stalled on a slow
    stream read included, and an interruption during that wait does not cut it short (see
    `_wait_for_parts`). Otherwise every part's number and ETag go to `complete_parts`, in part order.
    A failed complete is raised as it is, with no abort: the upload host may already have put the parts
    together before the error reached the SDK.
    """
    plan = steps.plan
    pending, workers = _part_plan(plan, content)
    etags: Dict[int, str] = {}
    failures: List[BaseException] = []
    guard = threading.Lock()
    stop = threading.Event()
    # The part threads at work, counted under `guard`; `idle` is set whenever none is.
    active = 0
    idle = threading.Event()
    idle.set()

    def send(number: int, body: _BodyPart) -> str:
        """Signs and sends one part, returning its ETag."""

        def resign() -> str:
            """Signs the part, for its first attempt and again before each retry, unless the upload has stopped."""
            if stop.is_set():
                raise _PartsStopped()
            return _read_upload_url(steps.sign_part(number), plan.spec["url_field"])

        response = _send_upload(
            client,
            plan.spec["part_method"],
            resign(),
            _part_headers(body),
            [body],
            timeout,
            resign=resign,
            sleep=stop.wait,
            max_retries=max_retries,
        )
        return _part_etag(response, plan.spec["etag_header"], number)

    def work() -> None:
        """Takes parts until none is left or one has failed."""
        nonlocal active
        # Counted at work before it first looks at `stop`, and `idle` stays clear while it is: so when a
        # stopped upload sees `idle` set, this thread has either finished or not counted itself yet, and
        # then it finds `stop` set and takes no part.
        with guard:
            active += 1
            idle.clear()
        try:
            while not stop.is_set():
                try:
                    item = pending.next()
                    # A part taken while another failed is not signed: the upload is about to be aborted.
                    if item is None or stop.is_set():
                        return
                    number, body = item
                    etag = send(number, body)
                except BaseException as err:
                    with guard:
                        failures.append(err)
                    stop.set()
                    return
                with guard:
                    etags[number] = etag
        finally:
            with guard:
                active -= 1
                if not active:
                    idle.set()

    threads = [threading.Thread(target=work, name=f"signed-upload-part-{index}") for index in range(workers)]
    # Plain threads counted by `work` itself, not a thread pool: an interruption that lands while one
    # starts cannot leave it running uncounted, as a pool's own bookkeeping can.
    try:
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
    except BaseException as interrupted:
        # Interrupted from outside (Ctrl-C, say): no new part starts and no part in flight is retried or
        # signed again; the attempts already going out finish, and only then are the parts discarded, so
        # none of them can land after the abort. A thread whose start the interruption cut short never
        # runs, is counted and waited for, or sees `stop` and takes no part (see `work`). The abort's own
        # error rides on the interruption.
        stop.set()
        _wait_for_parts(idle)
        _with_abort_error(interrupted, _abort_parts(steps))
        raise
    if failures:
        raise _with_abort_error(failures[0], _abort_parts(steps))
    steps.complete_parts(plan.complete_body(etags))


async def _async_upload_parts(
    client: AsyncAPIClient,
    steps: SignedUploadPartSteps,
    content: Union[_BodyPart, _StreamSource],
    timeout: Union[float, httpx.Timeout, None],
    max_retries: int,
) -> None:
    """The async twin of `_upload_parts`; the first part that fails cancels the parts in flight.

    So does a cancellation from outside, which then discards the parts too. A part cancelled in flight
    may already have reached the upload host, since its bytes can be out before the answer is read; the
    abort still runs, so the host discards it with the rest.
    """
    plan = steps.plan
    pending, workers = _part_plan(plan, content)
    # Only a stream's next part is read when it is handed out; a slice of bytes or of a file is not.
    reads_stream = isinstance(content, _StreamSource)
    etags: Dict[int, str] = {}
    failures: List[BaseException] = []

    async def send(number: int, body: _BodyPart) -> str:
        """Signs and sends one part, returning its ETag."""

        async def resign() -> str:
            """Signs the part, for its first attempt and again before each retry."""
            return _read_upload_url(await steps.sign_part(number), plan.spec["url_field"])

        response = await _async_send_upload(
            client,
            plan.spec["part_method"],
            await resign(),
            _part_headers(body),
            [body],
            timeout,
            resign=resign,
            max_retries=max_retries,
        )
        return _part_etag(response, plan.spec["etag_header"], number)

    async def work(scope: anyio.CancelScope) -> None:
        """Takes parts until none is left; the first failure cancels the other workers."""
        while True:
            try:
                # A stream's next part is read off the event loop.
                item = await anyio.to_thread.run_sync(pending.next) if reads_stream else pending.next()
                if item is None:
                    return
                number, body = item
                etag = await send(number, body)
            except Exception as err:
                failures.append(err)
                scope.cancel()
                return
            etags[number] = etag

    try:
        async with anyio.create_task_group() as group:
            for _ in range(workers):
                group.start_soon(work, group.cancel_scope)
    except BaseException as interrupted:
        # Cancelled from outside (a timeout around the call, say): the parts sent so far are discarded,
        # shielded so the cancellation that ended the upload does not cancel the abort too. The abort's
        # own error rides on the cancellation.
        with anyio.CancelScope(shield=True):
            _with_abort_error(interrupted, await _async_abort_parts(steps))
        raise
    if failures:
        raise _with_abort_error(failures[0], await _async_abort_parts(steps))
    await steps.complete_parts(plan.complete_body(etags))


class SignedUploadResults:
    """What a multi-file upload did with each key, in the caller's order, and the first upload that failed."""

    def __init__(self, sent: Dict[str, bool], error: Optional[BaseException]) -> None:
        """Holds each key's outcome (`False` for a file that failed or was not attempted) and the first error."""
        self.sent = sent
        self.error = error

    @property
    def failed_keys(self) -> List[str]:
        """The keys whose file did not arrive: the one that failed and every one not attempted after it."""
        return [key for key, ok in self.sent.items() if not ok]

    def confirm_body(self, field: str, key_field: str, status_field: str) -> Dict[str, object]:
        """The confirm step's body: one `{key_field: key, status_field: ok}` entry per key, in the caller's order."""
        return {field: [{key_field: key, status_field: ok} for key, ok in self.sent.items()]}

    def raise_for_failure(self, confirm_error: Optional[BaseException] = None) -> None:
        """Raises the first upload error, carrying `failed_keys` and the confirm step's own `confirm_error`; nothing when every file arrived."""
        error = self.error
        if error is None:
            return
        setattr(error, "failed_keys", self.failed_keys)
        setattr(error, "confirm_error", confirm_error)
        raise error


def read_signed_upload_files(files: Mapping[str, FileTypes]) -> List[Tuple[str, SignedUploadFile]]:
    """Opens every file of a multi-file upload, in the map's order, before the initiating request (see `read_signed_upload_file`)."""
    return [(key, read_signed_upload_file(file)) for key, file in _file_map(files)]


async def async_read_signed_upload_files(files: Mapping[str, FileTypes]) -> List[Tuple[str, SignedUploadFile]]:
    """The async twin of `read_signed_upload_files`, opening every file in one trip to a worker thread."""
    return await anyio.to_thread.run_sync(read_signed_upload_files, files)


def _file_map(files: Mapping[str, FileTypes]) -> List[Tuple[str, FileTypes]]:
    """The caller's map from key to file as pairs in its order, refusing anything that is not a map keyed by strings."""
    if not isinstance(files, Mapping):
        raise TypeError(f"Expected a mapping from key to file, got {type(files)}")
    pairs: List[Tuple[str, FileTypes]] = []
    for key, file in files.items():
        if not isinstance(key, str):
            raise TypeError(f"Expected every key of the files mapping to be a string, got {type(key)}")
        pairs.append((key, file))
    # An upload with no file to send would still be created and confirmed, so it is refused first.
    if not pairs:
        raise ValueError("Expected at least one file to upload")
    return pairs


def signed_upload_keys(files: Iterable[Tuple[str, SignedUploadFile]]) -> List[str]:
    """The keys of a multi-file upload, in the caller's order, which the initiating request sends."""
    return [key for key, _ in files]


def _file_items(initiated: object, spec: SignedUploadSpec, keys: Sequence[str]) -> Dict[str, object]:
    """Each key's item in the initiating response, refusing a response that misses, repeats or adds a key.

    Checked before any file is sent, so a response that does not answer exactly the keys the caller
    sent creates no upload at all.
    """
    files_spec = _files_spec(spec)
    path = files_spec["urls_field"]
    items = read_signed_upload_field(initiated, path)
    if not isinstance(items, list):
        raise GumletError(f"Expected the upload response to carry a list of upload URLs in `{'.'.join(path)}`.")
    listed: List[object] = items
    expected = set(keys)
    by_key: Dict[str, object] = {}
    for item in listed:
        key = read_signed_upload_field(item, files_spec["key_field"])
        if not isinstance(key, str):
            raise GumletError(
                f"Expected every item of `{'.'.join(path)}` to name its key in `{'.'.join(files_spec['key_field'])}`."
            )
        if key not in expected:
            raise GumletError(f"The upload response lists an upload URL for {key!r}, which no file was sent for.")
        if key in by_key:
            raise GumletError(f"The upload response lists more than one upload URL for {key!r}.")
        by_key[key] = item
    missing = [key for key in keys if key not in by_key]
    if missing:
        raise GumletError(f"The upload response lists no upload URL for {', '.join(repr(key) for key in missing)}.")
    return by_key


def _files_spec(spec: SignedUploadSpec) -> SignedUploadFilesSpec:
    """Where a multi-file upload's spec reads its per-file items; every generated multi-file method passes one."""
    files_spec = spec.get("files")
    if files_spec is None:
        raise GumletError("Expected a multi-file upload's spec to say where its upload URLs are.")
    return files_spec


def _file_spec(spec: SignedUploadSpec) -> SignedUploadSpec:
    """The single-upload spec each file of a multi-file upload is sent with, reading its URL off its own item."""
    single: SignedUploadSpec = {key: value for key, value in spec.items() if key != "files"}  # type: ignore[assignment]
    single["url_field"] = _files_spec(spec)["url_field"]
    return single


def _prepare_file_uploads(
    initiated: object, spec: SignedUploadSpec, files: Sequence[Tuple[str, SignedUploadFile]]
) -> Tuple[Dict[str, object], SignedUploadSpec]:
    """Each key's item and the spec each file is sent with, once the response and every URL in it pass.

    Checked before the first file goes out, so a response that would fail any file creates no upload.
    """
    by_key = _file_items(initiated, spec, signed_upload_keys(files))
    single = _file_spec(spec)
    for key, _ in files:
        _upload_url(by_key[key], single)
    return by_key, single


def upload_files_to_signed_urls(
    client: SyncAPIClient,
    initiated: object,
    spec: SignedUploadSpec,
    files: Sequence[Tuple[str, SignedUploadFile]],
    *,
    timeout: Union[float, httpx.Timeout, None, NotGiven],
    max_retries: Union[int, NotGiven] = not_given,
) -> SignedUploadResults:
    """Sends each file of a multi-file upload to its own URL, one at a time, in the caller's order.

    The response must list each key exactly once, and every URL must pass the single upload's rules,
    before the first file goes out. Each file then gets the single upload's retries and timeout
    (`upload_to_signed_url`). Once one fails, the rest are not attempted; every key's outcome and the
    first error come back for the confirm step to report, and `raise_for_failure` raises it after.
    """
    # Checked before any file goes out: the per-file errors are collected into the results, which
    # would turn a bad argument into every key reported as failed.
    _check_max_retries(max_retries)
    by_key, single = _prepare_file_uploads(initiated, spec, files)
    sent: Dict[str, bool] = {}
    error: Optional[BaseException] = None
    for key, file in files:
        if error is not None:
            sent[key] = False
            continue
        try:
            upload_to_signed_url(client, by_key[key], single, file, timeout=timeout, max_retries=max_retries)
            sent[key] = True
        except Exception as err:
            error = err
            sent[key] = False
    return SignedUploadResults(sent, error)


async def async_upload_files_to_signed_urls(
    client: AsyncAPIClient,
    initiated: object,
    spec: SignedUploadSpec,
    files: Sequence[Tuple[str, SignedUploadFile]],
    *,
    timeout: Union[float, httpx.Timeout, None, NotGiven],
    max_retries: Union[int, NotGiven] = not_given,
) -> SignedUploadResults:
    """The async twin of `upload_files_to_signed_urls`."""
    # Checked before any file goes out: the per-file errors are collected into the results, which
    # would turn a bad argument into every key reported as failed.
    _check_max_retries(max_retries)
    by_key, single = _prepare_file_uploads(initiated, spec, files)
    sent: Dict[str, bool] = {}
    error: Optional[BaseException] = None
    for key, file in files:
        if error is not None:
            sent[key] = False
            continue
        try:
            await async_upload_to_signed_url(
                client, by_key[key], single, file, timeout=timeout, max_retries=max_retries
            )
            sent[key] = True
        except Exception as err:
            error = err
            sent[key] = False
    return SignedUploadResults(sent, error)


def _should_retry(response: httpx.Response) -> bool:
    """Whether the SDK client itself would retry this response: `x-should-retry` first, then its statuses."""
    should_retry = response.headers.get("x-should-retry")
    if should_retry == "true":
        return True
    if should_retry == "false":
        return False
    return response.status_code in (408, 409, 429) or response.status_code >= 500


def _retry_after(headers: httpx.Headers) -> Optional[float]:
    """The wait in seconds a `retry-after-ms` or `Retry-After` header asks for, when it is a sane one (under a minute)."""
    try:
        millis = float(headers.get("retry-after-ms", ""))
        if 0 < millis < 60_000:
            return millis / 1000
    except ValueError:
        pass
    retry_after = headers.get("retry-after")
    if not retry_after:
        return None
    try:
        seconds = float(retry_after)
    except ValueError:
        parsed = email.utils.parsedate_tz(retry_after)
        if parsed is None:
            return None
        seconds = float(email.utils.mktime_tz(parsed) - time.time())
    return seconds if 0 < seconds < 60 else None


def _retry_delay(attempt: int) -> float:
    """Exponential backoff with jitter, capped at the client's ceiling."""
    delay: float = min(INITIAL_RETRY_DELAY * pow(2.0, min(attempt, 1000)), MAX_RETRY_DELAY)
    return delay * (1 - 0.25 * random.random())
