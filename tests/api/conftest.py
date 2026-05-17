"""Patch mcp.client.streamable_http to fully close its per-session streams.

Upstream `mcp.client.streamable_http.streamable_http_client` creates two
`anyio.create_memory_object_stream` pairs (four stream objects total) and on
exit only closes two of them — `read_stream_writer` and `write_stream`. The
two receive ends (`read_stream` yielded to the consumer and
`write_stream_reader` passed to the internal `post_writer` task) are never
explicitly closed, so anyio's `MemoryObjectReceiveStream.__del__` fires
`ResourceWarning: Unclosed <MemoryObjectReceiveStream>` whenever Python
garbage-collects them. With our `filterwarnings = ["error::ResourceWarning"]`
config those reach pytest as PytestUnraisableExceptionWarning, GC-attributed
to whichever test happens to be running.

The wrapper below is the upstream function with the two missing `aclose`
calls added. Scoped to `tests/api/` (the only directory that drives the
FastMCP client) so unrelated tests do not import mcp.client just to load
the patch.
"""

from __future__ import annotations

import contextlib
import gc
import logging
from collections.abc import AsyncGenerator

import anyio
import httpx
from anyio.streams.memory import MemoryObjectReceiveStream
from mcp.client import streamable_http as _mcp_streamable
from mcp.shared.message import SessionMessage

logger = logging.getLogger(__name__)


@contextlib.asynccontextmanager
async def _streamable_http_client_with_full_cleanup(
    url: str,
    *,
    http_client: httpx.AsyncClient | None = None,
    terminate_on_close: bool = True,
) -> AsyncGenerator[
    tuple[
        anyio.streams.memory.MemoryObjectReceiveStream[SessionMessage | Exception],
        anyio.streams.memory.MemoryObjectSendStream[SessionMessage],
        _mcp_streamable.GetSessionIdCallback,
    ]
]:
    read_stream_writer, read_stream = anyio.create_memory_object_stream[SessionMessage | Exception](
        0
    )
    write_stream, write_stream_reader = anyio.create_memory_object_stream[SessionMessage](0)

    client_provided = http_client is not None
    client = http_client
    if client is None:
        client = _mcp_streamable.create_mcp_http_client()

    transport = _mcp_streamable.StreamableHTTPTransport(url)

    async with anyio.create_task_group() as tg:
        try:
            async with contextlib.AsyncExitStack() as stack:
                if not client_provided:
                    await stack.enter_async_context(client)

                def start_get_stream() -> None:
                    tg.start_soon(transport.handle_get_stream, client, read_stream_writer)

                tg.start_soon(
                    transport.post_writer,
                    client,
                    write_stream_reader,
                    read_stream_writer,
                    write_stream,
                    start_get_stream,
                    tg,
                )

                try:
                    yield (read_stream, write_stream, transport.get_session_id)
                finally:
                    if transport.session_id and terminate_on_close:
                        await transport.terminate_session(client)
                    tg.cancel_scope.cancel()
        finally:
            # Upstream closes only these two; the two `aclose` calls below
            # are the patch — closing the receive ends so anyio doesn't warn
            # at GC.
            await read_stream_writer.aclose()
            await write_stream.aclose()
            await read_stream.aclose()
            await write_stream_reader.aclose()


# Patch both the canonical reference and FastMCP's already-bound import.
_mcp_streamable.streamable_http_client = _streamable_http_client_with_full_cleanup
try:
    from fastmcp.client.transports import http as _fastmcp_http

    _fastmcp_http.streamable_http_client = _streamable_http_client_with_full_cleanup
except ImportError:
    pass


def close_orphan_mcp_streams() -> None:
    """Close server-side SSE receive streams the MCP server forgot to close.

    `mcp.server.streamable_http._handle_post_request` (line 584) and
    `_handle_get_request` (line 709) each create a
    `(sse_stream_writer, sse_stream_reader)` pair, hand the reader to
    `sse_starlette.EventSourceResponse(content=…)`, and close only the
    writer side. After the response finishes the reader becomes
    unreachable; the next GC pass calls
    `MemoryObjectReceiveStream.__del__`, which fires
    `ResourceWarning: Unclosed …` because nothing ever called `.close()`.
    Anyio routes the warning through `sys.unraisablehook`, pytest stashes
    it, and `collect_unraisable` (at the end of `pytest_runtest_call`)
    promotes it to `PytestUnraisableExceptionWarning` — a test failure
    under our `filterwarnings = error::…` config.

    The fix is to finish the close sequence the upstream handlers skipped:
    walk `gc.get_objects()` (which does NOT trigger collection) for
    `MemoryObjectReceiveStream`s whose write end is already closed
    (`open_send_channels == 0`) and call `close()` on them. Then a
    `gc.collect()` reclaims the now-cleanly-closed receivers without
    warning.

    Must be invoked from inside the test body — pytest's
    `collect_unraisable` runs as a trylast hook of `pytest_runtest_call`,
    so an autouse fixture's teardown executes too late to suppress the
    warning the unraisable hook will emit.
    """
    for obj in gc.get_objects():
        if (
            isinstance(obj, MemoryObjectReceiveStream)
            and not obj._closed
            and obj._state.open_send_channels == 0
        ):
            obj.close()
    gc.collect()
