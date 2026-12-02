"""Offline regression tests for forum detection, selection and safe topic delivery."""
from types import SimpleNamespace

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from telethon import functions, types
from telethon.errors import PeerIdInvalidError

from app.bot.handlers import build_router
from app.campaigns.service import CampaignValidationError, validate_campaign_ready
from app.database.models import (
    Base,
    Campaign,
    CampaignMessage,
    CampaignTarget,
    MessageType,
    SenderAccount,
    TargetChat,
)
from app.database.session import initialize_database
from app.services.delivery_service import DeliveryService
from app.telegram.topics import list_forum_topics, select_forum_topic
from app.telegram.transport import forward_original


@pytest.fixture
async def sessions():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


def test_forum_selection_routes_registered():
    names = {
        handler.callback.__name__
        for observer in build_router(None).observers.values()
        for handler in observer.handlers
    }
    assert {
        "wizard_topic_pick", "test_topic_pick", "campaign_topic_save",
        "campaign_topic_chooser", "groups_topic_list",
    } <= names


@pytest.mark.asyncio
async def test_forum_topics_pagination_filters_closed():
    class Client:
        async def iter_dialogs(self):
            yield SimpleNamespace(id=-10042, input_entity="forum-peer")

        async def __call__(self, request):
            assert isinstance(request, functions.messages.GetForumTopicsRequest)
            assert request.peer == "forum-peer"
            if request.offset_topic == 0:
                return SimpleNamespace(
                    topics=[
                        SimpleNamespace(
                            id=1, title="General", date=123, top_message=1,
                            closed=False, hidden=False,
                        ),
                        SimpleNamespace(
                            id=20, title="Closed", date=122, top_message=21,
                            closed=True, hidden=False,
                        ),
                    ]
                )
            return SimpleNamespace(
                topics=[SimpleNamespace(
                    id=100, title="Offers", date=121, top_message=101,
                    closed=False, hidden=False,
                )] if request.offset_topic == 20 else []
            )

    client = Client()
    assert [(x.id, x.title) for x in await list_forum_topics(client, -10042)] == [
        (1, "General"), (100, "Offers"),
    ]
    assert (await select_forum_topic(client, -10042, 100)).title == "Offers"
    with pytest.raises(ValueError):
        await select_forum_topic(client, -10042, 20)


async def forum_campaign(sessions, *, selected_topic=None):
    async with sessions() as session:
        account = SenderAccount(
            label="forum", telegram_user_id=1234,
            display_name="Forum Test", session_name="forum", enabled=True,
        )
        session.add(account)
        await session.flush()
        target = TargetChat(
            sender_account_id=account.id, telegram_chat_id=-10042,
            title="Topic group", chat_type="group", is_forum=True, enabled=True,
        )
        campaign = Campaign(
            name="C", sender_account_id=account.id, enabled=True,
            interval_seconds=3600, targets=[target],
        )
        campaign.messages.append(CampaignMessage(
            position=1, message_type=MessageType.TEXT, text="topic message",
        ))
        session.add(campaign)
        await session.flush()
        link = await session.get(CampaignTarget, {
            "campaign_id": campaign.id, "target_chat_id": target.id
        })
        link.topic_id = selected_topic
        link.topic_title = "Offers" if selected_topic is not None else None
        await session.commit()
        return campaign.id


@pytest.mark.asyncio
async def test_campaign_cannot_activate_forum_without_topic(sessions):
    campaign_id = await forum_campaign(sessions)
    async with sessions() as session:
        campaign = await session.get(Campaign, campaign_id)
        with pytest.raises(CampaignValidationError, match="تاپیک"):
            await validate_campaign_ready(session, campaign)


@pytest.mark.asyncio
async def test_delivery_goes_to_selected_topic_not_general(sessions):
    campaign_id = await forum_campaign(sessions, selected_topic=100)
    calls = []

    class Client:
        async def iter_dialogs(self):
            yield SimpleNamespace(id=-10042, input_entity="forum-peer")

        async def send_message(self, entity, text, **kwargs):
            calls.append((entity, text, kwargs.get("reply_to")))
            return SimpleNamespace(id=9001)

    class Clients:
        async def get(self, account):
            return Client()

    assert await DeliveryService(sessions, Clients(), 0, 0).execute(
        campaign_id, manual=True,
    )
    assert calls == [("forum-peer", "topic message", 100)]


@pytest.mark.asyncio
async def test_forward_to_topic_checks_actual_destination():
    calls = []

    class Client:
        async def iter_dialogs(self):
            yield SimpleNamespace(id=-10042, input_entity="forum-peer")

        async def get_input_entity(self, ref):
            return "source-peer"

        async def get_messages(self, peer, ids):
            if peer == "source-peer":
                return SimpleNamespace(id=50, grouped_id=None)
            return [
                SimpleNamespace(
                    id=700,
                    reply_to=SimpleNamespace(reply_to_top_id=100, reply_to_msg_id=100),
                )
            ]

        async def __call__(self, request):
            calls.append(request)
            return SimpleNamespace(
                updates=[types.UpdateMessageID(id=700, random_id=123)]
            )

    assert await forward_original(
        Client(), -10042, "@channel", 50, topic_id=100,
    ) == 700
    request = calls[0]
    assert isinstance(request, functions.messages.ForwardMessagesRequest)
    assert request.top_msg_id == 100
    assert request.to_peer == "forum-peer"


@pytest.mark.asyncio
async def test_additive_sqlite_migration_preserves_existing_target_rows():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.exec_driver_sql(
            "CREATE TABLE target_chats (id INTEGER PRIMARY KEY, "
            "sender_account_id INTEGER, telegram_chat_id INTEGER, title TEXT, "
            "username TEXT, chat_type TEXT, enabled BOOLEAN, created_at DATETIME, "
            "last_verified_at DATETIME)"
        )
        await connection.exec_driver_sql(
            "INSERT INTO target_chats (id, telegram_chat_id, title) "
            "VALUES (5, -10042, 'Existing')"
        )
    await initialize_database(engine)
    async with engine.connect() as connection:
        columns = (await connection.exec_driver_sql(
            "PRAGMA table_info(target_chats)"
        )).all()
        assert "is_forum" in [row[1] for row in columns]
        row = (await connection.exec_driver_sql(
            "SELECT title, is_forum FROM target_chats WHERE id=5"
        )).one()
        assert row == ("Existing", 0)
    await engine.dispose()


@pytest.mark.asyncio
async def test_invalid_peer_forward_copies_only_into_selected_topic():
    calls = []

    class Client:
        async def iter_dialogs(self):
            yield SimpleNamespace(id=-10042, input_entity="forum-peer")

        async def get_input_entity(self, ref):
            return "source-peer"

        async def get_messages(self, peer, ids):
            if peer == "source-peer":
                return SimpleNamespace(
                    id=50, grouped_id=None, message="Announcement", noforwards=False
                )
            return [SimpleNamespace(
                id=900, reply_to=SimpleNamespace(reply_to_top_id=100)
            )]

        async def __call__(self, request):
            calls.append(request)
            raise PeerIdInvalidError(request=None)

        async def send_message(self, destination, message, **kwargs):
            calls.append(("copy", destination, message.message, kwargs))
            return SimpleNamespace(id=900)

        async def forward_messages(self, *args, **kwargs):
            raise AssertionError("Must not retry native forwarding into General!")

    assert await forward_original(Client(), -10042, "@channel", 50, topic_id=100) == 900
    assert isinstance(calls[0], functions.messages.ForwardMessagesRequest)
    assert calls[0].top_msg_id == 100
    assert calls[1] == ("copy", "forum-peer", "Announcement", {"reply_to": 100})


@pytest.mark.asyncio
async def test_protected_post_never_copied_after_native_rejection():
    class Client:
        async def iter_dialogs(self):
            yield SimpleNamespace(id=-10042, input_entity="forum-peer")

        async def get_input_entity(self, ref):
            return "source-peer"

        async def get_messages(self, peer, ids):
            return SimpleNamespace(id=50, grouped_id=None, noforwards=True)

        async def __call__(self, request):
            raise PeerIdInvalidError(request=None)

        async def send_message(self, *args, **kwargs):
            raise AssertionError("Protected content must not be copied")

    with pytest.raises(ValueError, match="محدود"):
        await forward_original(Client(), -10042, "@channel", 50, topic_id=100)


@pytest.mark.asyncio
async def test_misrouted_native_forward_is_deleted_before_topic_copy():
    events = []

    class Client:
        async def iter_dialogs(self):
            yield SimpleNamespace(id=-10042, input_entity="forum-peer")

        async def get_input_entity(self, ref):
            return "source-peer"

        async def get_messages(self, peer, ids):
            if peer == "source-peer":
                return SimpleNamespace(
                    id=50, grouped_id=None, message="Announcement", noforwards=False
                )
            if ids == [700]:
                return [SimpleNamespace(id=700, reply_to=None)]
            return [SimpleNamespace(
                id=900, reply_to=SimpleNamespace(reply_to_top_id=100)
            )]

        async def __call__(self, request):
            events.append("native")
            return SimpleNamespace(
                updates=[types.UpdateMessageID(id=700, random_id=123)]
            )

        async def delete_messages(self, peer, ids):
            events.append(("delete", ids))

        async def send_message(self, destination, message, **kwargs):
            events.append(("copy", kwargs["reply_to"]))
            return SimpleNamespace(id=900)

    assert await forward_original(Client(), -10042, "@channel", 50, topic_id=100) == 900
    assert events == ["native", ("delete", [700]), ("copy", 100)]


@pytest.mark.asyncio
async def test_forum_album_copy_preserves_media_order_and_captions():
    originals = [
        SimpleNamespace(
            id=i, grouped_id=77, media=f"media-{i}", message=f"caption-{i}",
            entities=[], noforwards=False,
        )
        for i in (50, 51, 52)
    ]
    calls = []

    class Client:
        async def iter_dialogs(self):
            yield SimpleNamespace(id=-10042, input_entity="forum-peer")

        async def get_input_entity(self, ref):
            return "source-peer"

        async def get_messages(self, peer, ids):
            if peer == "source-peer":
                if isinstance(ids, int):
                    return originals[1]
                return [x if x.id in ids else None for x in originals]
            return [
                SimpleNamespace(id=i, reply_to=SimpleNamespace(reply_to_top_id=100))
                for i in (900, 901, 902)
            ]

        async def __call__(self, request):
            raise PeerIdInvalidError(request=None)

        async def send_file(self, peer, files, **kwargs):
            calls.append((peer, files, kwargs))
            return [SimpleNamespace(id=i) for i in (900, 901, 902)]

    assert await forward_original(Client(), -10042, "@channel", 51, topic_id=100) == 900
    assert calls[0][0] == "forum-peer"
    assert calls[0][1] == ["media-50", "media-51", "media-52"]
    assert calls[0][2]["caption"] == ["caption-50", "caption-51", "caption-52"]
    assert calls[0][2]["reply_to"] == 100


@pytest.mark.asyncio
async def test_failed_delete_does_not_duplicate_misrouted_forward():
    class Client:
        async def iter_dialogs(self):
            yield SimpleNamespace(id=-10042, input_entity="forum-peer")

        async def get_input_entity(self, ref):
            return "source-peer"

        async def get_messages(self, peer, ids):
            if peer == "source-peer":
                return SimpleNamespace(
                    id=50, grouped_id=None, message="x", noforwards=False
                )
            return [SimpleNamespace(id=700, reply_to=None)]

        async def __call__(self, request):
            return SimpleNamespace(
                updates=[types.UpdateMessageID(id=700, random_id=123)]
            )

        async def delete_messages(self, peer, ids):
            raise ValueError("Deletion denied")

        async def send_message(self, *args, **kwargs):
            raise AssertionError("Must not copy if General cleanup failed")

    with pytest.raises(ValueError, match="حذف خودکار"):
        await forward_original(Client(), -10042, "@channel", 50, topic_id=100)


@pytest.mark.asyncio
async def test_failed_manual_delivery_does_not_report_success(sessions):
    campaign_id = await forum_campaign(sessions, selected_topic=100)

    class Client:
        async def iter_dialogs(self):
            yield SimpleNamespace(id=-10042, input_entity="forum-peer")

        async def send_message(self, entity, text, **kwargs):
            raise PeerIdInvalidError(request=None)

    class Clients:
        async def get(self, account):
            return Client()

    assert not await DeliveryService(sessions, Clients(), 0, 0).execute(
        campaign_id, manual=True,
    )
