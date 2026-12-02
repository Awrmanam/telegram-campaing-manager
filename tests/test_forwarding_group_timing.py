"""Regression tests for source album forwarding and independent group schedules."""
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from telethon import types, utils

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.campaigns.per_target import active_links, aware
from app.campaigns.service import activate_campaign
from app.database.models import (
    Base,
    Campaign,
    CampaignMessage,
    CampaignTarget,
    MessageType,
    SenderAccount,
    TargetChat,
)
from app.telegram.transport import forward_original, resolve_peer


@pytest.mark.asyncio
async def test_forward_entire_album_and_preserve_source():
    group = SimpleNamespace(id=-10042, input_entity="input-target")
    messages = [
        SimpleNamespace(id=i, grouped_id=123) for i in (50, 51, 52)
    ]
    seen = {}

    class Client:
        async def iter_dialogs(self):
            yield group

        async def get_input_entity(self, reference):
            assert reference == "@source"
            return "input-source"

        async def get_messages(self, source, ids):
            assert source == "input-source"
            if isinstance(ids, int):
                return messages[1]
            return [m if m.id in ids else None for m in messages]

        async def forward_messages(self, destination, ids, from_peer):
            seen.update(destination=destination, ids=ids, from_peer=from_peer)
            return [SimpleNamespace(id=111)]

    client = Client()
    assert await resolve_peer(client, -10042) == "input-target"
    assert await forward_original(client, -10042, "@source", 51) == 111
    assert seen == {
        "destination": "input-target",
        "ids": [50, 51, 52],
        "from_peer": "input-source",
    }




@pytest.mark.asyncio
async def test_registered_peer_not_in_dialogs_resolves_from_session_cache():
    destination = types.InputPeerChannel(channel_id=42, access_hash=123456)
    chat_id = utils.get_peer_id(destination)
    calls = []

    class Client:
        async def iter_dialogs(self):
            if False:
                yield None

        async def get_input_entity(self, reference):
            calls.append(reference)
            if reference == chat_id:
                return destination
            raise ValueError("Unexpected peer")

    assert await resolve_peer(Client(), chat_id) == destination
    assert calls == [chat_id]


@pytest.mark.asyncio
async def test_registered_peer_can_use_verified_public_username():
    destination = types.InputPeerChannel(channel_id=42, access_hash=123456)
    chat_id = utils.get_peer_id(destination)
    calls = []

    class Client:
        async def iter_dialogs(self):
            if False:
                yield None

        async def get_input_entity(self, reference):
            calls.append(reference)
            if reference == "@publicgroup":
                return destination
            raise ValueError("Not cached")

    assert await resolve_peer(
        Client(), chat_id, username="publicgroup"
    ) == destination
    assert calls == [chat_id, "@publicgroup"]


@pytest.mark.asyncio
async def test_public_username_does_not_redirect_to_different_group():
    destination = types.InputPeerChannel(channel_id=42, access_hash=123456)
    old_chat = utils.get_peer_id(types.InputPeerChannel(channel_id=99, access_hash=0))

    class Client:
        async def iter_dialogs(self):
            if False:
                yield None

        async def get_input_entity(self, reference):
            if reference == "@publicgroup":
                return destination
            raise ValueError("Not cached")

    with pytest.raises(ValueError, match=str(old_chat)):
        await resolve_peer(Client(), old_chat, username="publicgroup")


@pytest.mark.asyncio
async def test_unavailable_private_group_is_not_guessed_or_auto_joined():
    chat_id = utils.get_peer_id(types.InputPeerChannel(channel_id=99, access_hash=0))
    calls = []

    class Client:
        async def iter_dialogs(self):
            if False:
                yield None

        async def get_input_entity(self, reference):
            calls.append(reference)
            raise ValueError("Not cached")

    with pytest.raises(ValueError, match="حساب ارسال کمپین"):
        await resolve_peer(Client(), chat_id)
    assert calls == [chat_id]

@pytest.mark.asyncio
async def test_group_intervals_create_independent_due_dates():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    now = datetime(2026, 11, 23, 12, tzinfo=UTC)
    async with sessions() as session:
        account = SenderAccount(
            label="test", telegram_user_id=111, display_name="Test",
            session_name="test", enabled=True,
        )
        session.add(account)
        await session.flush()
        t1 = TargetChat(
            sender_account_id=account.id, telegram_chat_id=-1, title="A",
            chat_type="group", enabled=True,
        )
        t2 = TargetChat(
            sender_account_id=account.id, telegram_chat_id=-2, title="B",
            chat_type="group", enabled=True,
        )
        campaign = Campaign(
            name="C", sender_account_id=account.id, interval_seconds=3600,
            targets=[t1, t2],
        )
        campaign.messages.append(CampaignMessage(
            position=1, message_type=MessageType.TEXT, text="hello",
        ))
        session.add(campaign)
        await session.flush()
        links = list((await session.scalars(select(CampaignTarget))).all())
        assert len(links) == 2
        links[0].interval_seconds = 3600
        links[1].interval_seconds = 7200
        await activate_campaign(session, campaign, now)
        assert aware(campaign.next_run_at) == now + timedelta(hours=1)
        upcoming = sorted(
            (aware(link.next_run_at) for link, _ in await active_links(session, campaign))
        )
        assert upcoming == [now + timedelta(hours=1), now + timedelta(hours=2)]
        await session.commit()
    await engine.dispose()
