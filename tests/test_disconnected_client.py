"""Regressions for lost Telethon sender connections and delivery cooldowns."""
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.database.models import (
    Base,
    Campaign,
    CampaignMessage,
    CampaignTarget,
    DeliveryLog,
    DeliveryStatus,
    MessageType,
    SenderAccount,
    TargetChat,
)
from app.services.delivery_service import DeliveryService
from app.telegram import client_manager


@pytest.mark.asyncio
async def test_client_manager_reconnects_stale_cached_client(monkeypatch, tmp_path):
    made = []

    class FakeTelegramClient:
        def __init__(self, path, api_id, api_hash):
            self.connected = False
            self.connect_calls = 0
            self.authorized = True
            made.append(self)

        def is_connected(self):
            return self.connected

        async def connect(self):
            self.connect_calls += 1
            self.connected = True

        async def is_user_authorized(self):
            return self.authorized

        async def disconnect(self):
            self.connected = False

    monkeypatch.setattr(client_manager, "TelegramClient", FakeTelegramClient)
    manager = client_manager.ClientManager(123, "test", tmp_path)
    account = SimpleNamespace(id=7, session_name="sender")
    first = await manager.get(account)
    assert first.is_connected() and first.connect_calls == 1
    assert await manager.get(account) is first
    assert first.connect_calls == 1

    first.connected = False
    assert await manager.get(account) is first
    assert first.is_connected() and first.connect_calls == 2
    assert made == [first]
    await manager.close()


@pytest.mark.asyncio
async def test_client_manager_evicts_failed_reconnect(monkeypatch, tmp_path):
    made = []

    class FakeTelegramClient:
        def __init__(self, path, api_id, api_hash):
            self.connected = False
            self.fail = False
            made.append(self)

        def is_connected(self):
            return self.connected

        async def connect(self):
            if self.fail:
                raise ConnectionError("network unreachable")
            self.connected = True

        async def is_user_authorized(self):
            return True

        async def disconnect(self):
            self.connected = False

    monkeypatch.setattr(client_manager, "TelegramClient", FakeTelegramClient)
    manager = client_manager.ClientManager(123, "test", tmp_path)
    account = SimpleNamespace(id=7, session_name="sender")
    cached = await manager.get(account)
    cached.connected = False
    cached.fail = True
    with pytest.raises(ConnectionError):
        await manager.get(account)
    assert account.id not in manager._clients
    assert await manager.get(account) is made[-1]
    assert made[-1] is not cached
    await manager.close()


@pytest.fixture
async def sessions():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


async def _seed_two_targets(sessions):
    async with sessions() as session:
        account = SenderAccount(
            label="sender", telegram_user_id=123,
            display_name="Sender", session_name="sender", enabled=True,
        )
        session.add(account)
        await session.flush()
        chats = [
            TargetChat(
                sender_account_id=account.id, telegram_chat_id=-(i + 1),
                title=f"Group {i}", chat_type="group", enabled=True,
            )
            for i in range(2)
        ]
        campaign = Campaign(
            name="Connection recovery", sender_account_id=account.id,
            enabled=True, interval_seconds=3600, targets=chats,
        )
        campaign.messages.append(
            CampaignMessage(position=1, message_type=MessageType.TEXT, text="hello")
        )
        session.add(campaign)
        await session.flush()
        due = datetime.now(UTC) - timedelta(minutes=1)
        links = (await session.scalars(
            select(CampaignTarget).where(CampaignTarget.campaign_id == campaign.id)
        )).all()
        for link in links:
            link.next_run_at = due
        campaign.next_run_at = due
        await session.commit()
        return campaign.id


@pytest.mark.asyncio
async def test_scheduled_disconnect_stops_batch_and_defers_targets(sessions):
    campaign_id = await _seed_two_targets(sessions)

    class Client:
        calls = 0

        async def send_message(self, *args, **kwargs):
            self.calls += 1
            raise ConnectionError("Cannot send requests while disconnected")

    class Clients:
        def __init__(self):
            self.client = Client()

        async def get(self, account):
            return self.client

    clients = Clients()
    service = DeliveryService(sessions, clients, 0, 0)
    assert not await service.execute(campaign_id)
    assert clients.client.calls == 1  # no error flood across remaining groups
    async with sessions() as session:
        campaign = await session.get(Campaign, campaign_id)
        logs = (await session.scalars(
            select(DeliveryLog).where(DeliveryLog.campaign_id == campaign_id)
        )).all()
        links = (await session.scalars(
            select(CampaignTarget).where(CampaignTarget.campaign_id == campaign_id)
        )).all()
        assert len(logs) == 1 and logs[0].status == DeliveryStatus.RETRY
        assert campaign.rotation_index == 0
        assert campaign.execution_token is None
        assert campaign.enabled
        assert campaign.next_run_at.replace(tzinfo=UTC) > (
            datetime.now(UTC) + timedelta(minutes=4)
        )
        assert all(
            link.next_run_at.replace(tzinfo=UTC) > datetime.now(UTC) + timedelta(minutes=4)
            for link in links
        )


@pytest.mark.asyncio
async def test_manual_disconnect_preserves_cursor_without_duplicate_first_send(sessions):
    campaign_id = await _seed_two_targets(sessions)
    async with sessions() as session:
        campaign = await session.get(Campaign, campaign_id)
        campaign.next_run_at = datetime.now(UTC) + timedelta(hours=2)
        recurring = campaign.next_run_at
        await session.commit()

    class Client:
        calls = 0

        async def send_message(self, *args, **kwargs):
            self.calls += 1
            if self.calls == 2:
                raise ConnectionError("Cannot send requests while disconnected")
            return SimpleNamespace(id=400 + self.calls)

    class Clients:
        def __init__(self):
            self.client = Client()

        async def get(self, account):
            return self.client

    clients = Clients()
    assert not await DeliveryService(sessions, clients, 0, 0).execute(
        campaign_id, manual=True
    )
    assert clients.client.calls == 2
    async with sessions() as session:
        campaign = await session.get(Campaign, campaign_id)
        assert campaign.rotation_index == 0
        assert campaign.manual_delivery_cursor == 1
        assert campaign.manual_retry_at.replace(tzinfo=UTC) > datetime.now(UTC)
        assert campaign.next_run_at.replace(tzinfo=UTC) == recurring
        logs = (await session.scalars(
            select(DeliveryLog).where(DeliveryLog.campaign_id == campaign_id)
        )).all()
        assert [x.status for x in logs] == [DeliveryStatus.SUCCESS, DeliveryStatus.RETRY]
