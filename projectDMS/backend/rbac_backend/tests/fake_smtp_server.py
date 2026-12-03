"""A minimal in-process ESMTP server for delivery tests.

It speaks enough of the protocol for aiosmtplib (EHLO, AUTH PLAIN/LOGIN, MAIL,
RCPT, DATA, RSET, NOOP, QUIT) over a real socket, so tests exercise the real
client, connection reuse and failure handling without any external mail
service. Behaviour is scripted per test:

* ``accounts``: username -> password; a wrong password gets 535.
* ``drop_login_after``: once this many logins have succeeded, every further
  login is answered by closing the connection (what Gmail did on 2026-12-02).
* ``reject_rcpt``: recipients answered 550 (permanent).
* ``defer_rcpt``: recipients answered 451 (transient).
* ``drop_quit``: close the socket instead of answering QUIT.
* ``drop_after_messages``: close the connection silently after this many
  messages on it (a server ending an idle or long-lived session).
* ``drop_data_reply``: for this many messages, read the whole body, keep the
  message (the server has it) and close the connection before answering 250:
  the client cannot know whether it was accepted.
* ``stall_data_reply``: seconds to wait before answering the body.
* ``reject_body_rcpt``: messages to these recipients get 554 after the body.

Counters: connections, logins (successful), login_attempts, max_concurrent,
and ``messages`` (one entry per accepted message: auth user, recipients, raw).
"""

from __future__ import annotations

import asyncio
import base64
import email
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Set


@dataclass
class Accepted:
    user: Optional[str]
    recipients: List[str]
    subject: str
    raw: bytes


@dataclass
class FakeSmtpServer:
    accounts: Dict[str, str] = field(default_factory=lambda: {"mailer": "secret"})
    drop_login_after: Optional[int] = None
    reject_rcpt: Set[str] = field(default_factory=set)
    defer_rcpt: Set[str] = field(default_factory=set)
    drop_quit: bool = False
    drop_after_messages: Optional[int] = None
    drop_data_reply: int = 0
    stall_data_reply: float = 0.0
    reject_body_rcpt: Set[str] = field(default_factory=set)

    connections: int = 0
    open_connections: int = 0
    max_concurrent: int = 0
    logins: int = 0
    login_attempts: int = 0
    quits: int = 0
    messages: List[Accepted] = field(default_factory=list)

    _server: Optional[asyncio.base_events.Server] = None
    port: int = 0

    async def __aenter__(self) -> "FakeSmtpServer":
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        self.port = self._server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *exc) -> None:
        assert self._server is not None
        self._server.close()
        await self._server.wait_closed()

    def recipients(self) -> List[str]:
        return [rcpt for msg in self.messages for rcpt in msg.recipients]

    async def _handle(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        self.connections += 1
        self.open_connections += 1
        self.max_concurrent = max(self.max_concurrent, self.open_connections)
        user: Optional[str] = None
        rcpts: List[str] = []
        on_this_connection = 0

        async def reply(line: str) -> None:
            writer.write((line + "\r\n").encode())
            await writer.drain()

        try:
            await reply("220 fake.smtp.test ESMTP")
            while True:
                raw = await reader.readline()
                if not raw:
                    return
                line = raw.decode(errors="replace").rstrip("\r\n")
                verb = line.split(" ", 1)[0].upper()
                if verb in ("EHLO", "HELO"):
                    writer.write(
                        b"250-fake.smtp.test\r\n250-AUTH PLAIN LOGIN\r\n250 8BITMIME\r\n"
                    )
                    await writer.drain()
                elif verb == "AUTH":
                    self.login_attempts += 1
                    parts = line.split()
                    mech = parts[1].upper() if len(parts) > 1 else ""
                    if mech == "PLAIN":
                        if len(parts) > 2:
                            blob = parts[2]
                        else:
                            await reply("334 ")
                            blob = (await reader.readline()).decode().strip()
                        _, name, password = base64.b64decode(blob).decode().split("\0")
                    elif mech == "LOGIN":
                        await reply("334 " + base64.b64encode(b"Username:").decode())
                        name = base64.b64decode(
                            (await reader.readline()).strip()
                        ).decode()
                        await reply("334 " + base64.b64encode(b"Password:").decode())
                        password = base64.b64decode(
                            (await reader.readline()).strip()
                        ).decode()
                    else:
                        await reply("504 unsupported")
                        continue
                    if (
                        self.drop_login_after is not None
                        and self.logins >= self.drop_login_after
                    ):
                        return  # close without a reply code
                    if self.accounts.get(name) != password:
                        await reply("535 5.7.8 credentials rejected")
                        continue
                    self.logins += 1
                    user = name
                    await reply("235 2.7.0 accepted")
                elif verb == "MAIL":
                    rcpts = []
                    await reply("250 ok")
                elif verb == "RCPT":
                    addr = line.split(":", 1)[1].strip().strip("<>").split(">")[0]
                    if addr in self.reject_rcpt:
                        await reply("550 5.1.1 no such user")
                    elif addr in self.defer_rcpt:
                        await reply("451 4.3.0 try later")
                    else:
                        rcpts.append(addr)
                        await reply("250 ok")
                elif verb == "DATA":
                    if not rcpts:
                        await reply("554 no valid recipients")
                        continue
                    await reply("354 go ahead")
                    chunks = []
                    while True:
                        data = await reader.readline()
                        if data in (b".\r\n", b".\n") or not data:
                            break
                        chunks.append(data)
                    body = b"".join(chunks)
                    parsed = email.message_from_bytes(body)
                    if set(rcpts) & self.reject_body_rcpt:
                        rcpts = []
                        await reply("554 5.7.1 message refused")
                        continue
                    self.messages.append(
                        Accepted(
                            user, list(rcpts), str(parsed.get("Subject", "")), body
                        )
                    )
                    if self.drop_data_reply > 0:
                        self.drop_data_reply -= 1
                        return  # the server has the message; the client never hears 250
                    if self.stall_data_reply:
                        await asyncio.sleep(self.stall_data_reply)
                    on_this_connection += 1
                    rcpts = []
                    await reply("250 2.0.0 queued")
                    if (
                        self.drop_after_messages is not None
                        and on_this_connection >= self.drop_after_messages
                    ):
                        return
                elif verb == "RSET":
                    rcpts = []
                    await reply("250 ok")
                elif verb == "NOOP":
                    await reply("250 ok")
                elif verb == "QUIT":
                    self.quits += 1
                    if self.drop_quit:
                        return
                    await reply("221 bye")
                    return
                else:
                    await reply("502 not implemented")
        except (ConnectionError, asyncio.IncompleteReadError):
            return
        finally:
            self.open_connections -= 1
            try:
                writer.close()
            except Exception:  # noqa: BLE001
                pass
