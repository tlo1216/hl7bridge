"""``hl7bridge probe``: a health check for an MLLP listener, on loopback only."""

from __future__ import annotations

import asyncio
import json
import socket
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager

from hl7bridge import cli
from hl7bridge.errors import EXIT_CONNECTION, EXIT_FINDINGS, EXIT_OK
from hl7bridge.ingest.mllp import decode_frames, encode_mllp

Handler = Callable[[asyncio.StreamReader, asyncio.StreamWriter], "asyncio.Future[None]"]


def _ack(frame: bytes, code: str = "AA") -> bytes:
    control_id = frame.split(b"\r")[0].split(b"|")[9].decode()
    return (
        f"MSH|^~\\&|LISTENER|FAC|||20000101000000||ACK^A01|ACK1|P|2.5\rMSA|{code}|{control_id}\r"
    ).encode()


async def _ack_handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    async for item in decode_frames(reader):
        writer.write(encode_mllp(_ack(item.payload)))  # type: ignore[union-attr]
        await writer.drain()
        break
    writer.close()


async def _junk_handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    await reader.read(1)
    writer.write(b"not mllp at all\r\n")
    await writer.drain()
    writer.close()


async def _mute_handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    await asyncio.sleep(30)


@contextmanager
def listener(handler: Handler) -> Iterator[int]:
    """A listener on 127.0.0.1, port 0, in its own thread."""
    ready = threading.Event()
    state: dict[str, object] = {}

    def run() -> None:
        async def main() -> None:
            server = await asyncio.start_server(handler, "127.0.0.1", 0)
            state["port"] = server.sockets[0].getsockname()[1]
            state["stop"] = stop = asyncio.Event()
            state["loop"] = asyncio.get_running_loop()
            ready.set()
            await stop.wait()
            server.close()

        asyncio.run(main())

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    assert ready.wait(5)
    try:
        yield int(state["port"])  # type: ignore[call-overload]
    finally:
        state["loop"].call_soon_threadsafe(state["stop"].set)  # type: ignore[attr-defined]
        thread.join(5)


def _closed_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def test_connect_only_is_ok(capsys):
    with listener(_ack_handler) as port:
        assert cli.main(["probe", "--port", str(port)]) == EXIT_OK
    out = capsys.readouterr().out
    assert out.startswith("probe: OK 127.0.0.1:") and "connected" in out


def test_ack_mode_ok_and_json(capsys):
    with listener(_ack_handler) as port:
        assert cli.main(["probe", "--port", str(port), "--ack", "--json"]) == EXIT_OK
    doc = json.loads(capsys.readouterr().out)
    assert doc["ok"] is True and doc["ack"] == "AA"
    assert doc["verdict"].startswith("probe: OK")


def test_nothing_listening_is_connection_exit(capsys):
    assert cli.main(["probe", "--port", str(_closed_port()), "--timeout", "2"]) == EXIT_CONNECTION
    assert capsys.readouterr().out.startswith("probe: CANNOT CONNECT")


def test_reply_that_is_not_an_ack_is_unhealthy(capsys):
    with listener(_junk_handler) as port:
        assert cli.main(["probe", "--port", str(port), "--ack"]) == EXIT_FINDINGS
    assert capsys.readouterr().out.startswith("probe: UNHEALTHY")


def test_silent_listener_times_out(capsys):
    with listener(_mute_handler) as port:
        code = cli.main(["probe", "--port", str(port), "--ack", "--timeout", "0.5"])
    assert code == EXIT_CONNECTION
    assert capsys.readouterr().out.startswith("probe: CANNOT CONNECT")


def test_empty_host_is_a_usage_error(capsys):
    assert cli.main(["probe", "--host", " "]) != EXIT_OK
