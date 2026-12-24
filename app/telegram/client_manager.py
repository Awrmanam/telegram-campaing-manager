"""Manage each sender's Telethon session and recover from disconnections."""
import asyncio
import logging
from pathlib import Path

from telethon import TelegramClient

from app.database.models import SenderAccount

logger = logging.getLogger(__name__)


class ClientManager:
    def __init__(self, api_id: int, api_hash: str, directory: Path):
        self.api_id, self.api_hash, self.directory = api_id, api_hash, directory
        self._clients: dict[int, TelegramClient] = {}
        self._lock = asyncio.Lock()

    async def get(self, account: SenderAccount) -> TelegramClient:
        async with self._lock:
            client = self._clients.get(account.id)
            if client is None:
                client = TelegramClient(
                    str(self.directory / account.session_name), self.api_id, self.api_hash
                )
            if not client.is_connected():
                # The cached TelegramClient can survive a TCP/MTProto disconnect.
                # A non-None cached instance does NOT imply an active connection.
                logger.warning("sender_connect_attempt account_id=%s", account.id)
                try:
                    await client.connect()
                    if not client.is_connected():
                        raise ConnectionError("Telegram client is still disconnected")
                    if not await client.is_user_authorized():
                        raise PermissionError("sender account authorization has expired")
                except (OSError, PermissionError):
                    if self._clients.get(account.id) is client:
                        self._clients.pop(account.id, None)
                    try:
                        await client.disconnect()
                    except OSError:
                        logger.exception(
                            "sender_disconnect_cleanup_failed account_id=%s", account.id
                        )
                    raise
                logger.info("sender_connected account_id=%s", account.id)
            self._clients[account.id] = client
            return client

    async def close(self) -> None:
        async with self._lock:
            await asyncio.gather(
                *(client.disconnect() for client in self._clients.values()),
                return_exceptions=True,
            )
            self._clients.clear()
