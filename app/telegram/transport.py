"""MTProto entity resolution and native forwarding of source posts/albums."""
from __future__ import annotations

import logging
from secrets import randbits

from telethon import functions, types, utils
from telethon.errors import PeerIdInvalidError, RPCError

logger = logging.getLogger(__name__)


async def resolve_peer(client, reference: str | int, *, username: str | None = None):
    """Resolve a saved chat against the sender's own dialogs, session, or username.

    Numeric IDs alone cannot create a missing channel access hash. Never join
    another chat, guess a hash, or silently redirect to a username with a
    different Telegram ID than the explicitly registered destination.
    """
    if isinstance(reference, str) and reference.lstrip("-").isdigit():
        reference = int(reference)
    if isinstance(reference, int):
        # Some minimal test clients have no Telethon entity-discovery surface.
        if not hasattr(client, "iter_dialogs"):
            return reference
        async for dialog in client.iter_dialogs():
            if dialog.id == reference:
                return dialog.input_entity
        # The group may be absent from dialogs yet known to the session cache.
        if hasattr(client, "get_input_entity"):
            try:
                cached = await client.get_input_entity(reference)
                if utils.get_peer_id(cached) == reference:
                    return cached
            except (ValueError, RPCError):
                logger.debug("registered_peer_not_in_session_cache chat_id=%s", reference)
            # Resolving @username may work even when the numeric ID is not in
            # this session. Verify the resulting ID before using the peer.
            if username:
                try:
                    candidate = await client.get_input_entity("@" + username.lstrip("@"))
                    if utils.get_peer_id(candidate) == reference:
                        return candidate
                    logger.warning(
                        "registered_peer_username_mismatch chat_id=%s username=%s",
                        reference, username,
                    )
                except (ValueError, RPCError):
                    logger.debug("registered_peer_username_unresolved chat_id=%s", reference)
        raise ValueError(
            f"گروه با شناسه {reference} برای این اکانت قابل شناسایی نیست. "
            "حساب ارسال کمپین را بررسی کنید و گروه را از «👥 گروه‌ها → دریافت گروه‌های اکانت» "
            "با همان حساب دوباره پیدا کنید. اگر شناسه گروه عوض شده، مقصد کمپین باید اصلاح شود."
        )
    if not isinstance(reference, str) or not reference:
        raise ValueError("منبع فوروارد معتبر نیست.")
    try:
        return await client.get_input_entity(reference)
    except (ValueError, RPCError) as exc:
        raise ValueError("اکانت به کانال مبدأ دسترسی ندارد یا لینک منبع معتبر نیست.") from exc


async def _verify_topic_delivery(client, dest_peer, message_ids: list[int], topic_id: int) -> bool:
    """Check server-side placement, deleting messages sent to a different topic."""
    received = await client.get_messages(dest_peer, ids=message_ids)
    received = received if isinstance(received, list) else [received]
    correct = len(received) == len(message_ids) and all(
        msg and getattr(msg, "reply_to", None)
        and (
            getattr(msg.reply_to, "reply_to_top_id", None) == topic_id
            or getattr(msg.reply_to, "reply_to_msg_id", None) == topic_id
        )
        for msg in received
    )
    if correct:
        return True
    try:
        await client.delete_messages(dest_peer, message_ids)
    except (RPCError, OSError, ValueError) as exc:
        logger.exception("failed_to_delete_wrong_topic_message")
        raise ValueError(
            "تلگرام پیام را به تاپیک اشتباه فرستاد و حذف خودکار هم ناموفق بود. "
            "قبل از تلاش دوباره، گروه را دستی بررسی کنید."
        ) from exc
    return False


async def _copy_to_forum_topic(client, dest_peer, source_messages, topic_id: int) -> int:
    """Resend an accessible post into a forum when native forwarding is rejected.

    The copy keeps the text/media, but does not have Telegram's 'Forwarded from'
    attribution. Never attempt this fallback for a protected source message.
    """
    if any(getattr(msg, "noforwards", False) for msg in source_messages):
        raise ValueError("منبع این پست ارسال مجدد را محدود کرده است؛ کپی انجام نمی‌شود.")
    if len(source_messages) > 1:
        if any(getattr(msg, "media", None) is None for msg in source_messages):
            raise ValueError("آلبوم مبدأ برای ارسال مجدد در تاپیک ناقص است.")
        sent = await client.send_file(
            dest_peer,
            [msg.media for msg in source_messages],
            caption=[getattr(msg, "message", "") or "" for msg in source_messages],
            formatting_entities=[getattr(msg, "entities", None) or []
                                 for msg in source_messages],
            reply_to=topic_id,
        )
    else:
        sent = await client.send_message(
            dest_peer, source_messages[0], reply_to=topic_id
        )
    sent = sent if isinstance(sent, list) else [sent]
    sent_ids = [msg.id for msg in sent if msg and getattr(msg, "id", None)]
    if not sent_ids or len(sent_ids) != len(source_messages):
        raise ValueError("کپی پست انجام شد اما شناسه‌های کافی برای تأیید تاپیک دریافت نشد.")
    if not await _verify_topic_delivery(client, dest_peer, sent_ids, topic_id):
        raise ValueError("کپی پست نیز به تاپیک انتخابی نرسید؛ پیام اشتباه حذف شد.")
    logger.info(
        "forum_forward_copied_without_forward_header topic_id=%s message_count=%d",
        topic_id, len(source_messages),
    )
    return sent_ids[0]


async def forward_original(
    client, destination: str | int, source: str | int, message_id: int,
    *, topic_id: int | None = None, destination_username: str | None = None,
) -> int:
    """Forward a Telegram post/album; use a safe forum copy as a last resort.

    Native forwarding is preferred to preserve attribution. Some Telegram
    servers reject top_msg_id or route it into General. For non-protected
    messages only, retry with reply_to=topic_id as a copy and verify placement.
    """
    dest_peer = await resolve_peer(client, destination, username=destination_username)
    src_peer = await resolve_peer(client, source)
    original = await client.get_messages(src_peer, ids=message_id)
    if not original or getattr(original, "id", None) is None:
        raise ValueError("پست مبدأ حذف شده یا برای این اکانت قابل مشاهده نیست.")
    source_messages = [original]
    if original.grouped_id:
        lo = max(1, original.id - 20)
        hi = original.id + 21
        nearby = await client.get_messages(src_peer, ids=list(range(lo, hi)))
        grouped = sorted(
            (msg for msg in nearby if msg and
             getattr(msg, "grouped_id", None) == original.grouped_id),
            key=lambda msg: msg.id,
        )
        if grouped:
            source_messages = grouped
    ids = [msg.id for msg in source_messages]
    if topic_id is not None and topic_id != 1:
        if topic_id <= 0:
            raise ValueError("شناسه تاپیک معتبر نیست.")
        # Native MTProto top_msg_id sometimes fails or routes into General.
        # Never retry in General, and never leave misrouted messages behind.
        try:
            updates = await client(
                functions.messages.ForwardMessagesRequest(
                    from_peer=src_peer,
                    id=ids,
                    random_id=[randbits(63) for _ in ids],
                    to_peer=dest_peer,
                    top_msg_id=topic_id,
                )
            )
        except PeerIdInvalidError:
            logger.warning(
                "forum_native_forward_rejected source_peer_type=%s "
                "destination_peer_type=%s topic_id=%s message_count=%d",
                type(src_peer).__name__, type(dest_peer).__name__, topic_id, len(ids),
            )
            return await _copy_to_forum_topic(
                client, dest_peer, source_messages, topic_id
            )
        sent_ids = [
            update.id for update in getattr(updates, "updates", [])
            if isinstance(update, types.UpdateMessageID)
        ]
        if not sent_ids:
            raise ValueError(
                "فوروارد ثبت شد اما شناسه پیام برای بررسی تاپیک دریافت نشد؛ "
                "گروه را بررسی کنید."
            )
        if await _verify_topic_delivery(client, dest_peer, sent_ids, topic_id):
            return sent_ids[0]
        logger.warning(
            "forum_native_forward_misrouted_and_removed topic_id=%s count=%d",
            topic_id, len(sent_ids),
        )
        return await _copy_to_forum_topic(
            client, dest_peer, source_messages, topic_id
        )
    sent = await client.forward_messages(dest_peer, ids, from_peer=src_peer)
    if not sent:
        raise ValueError("تلگرام فوروارد را انجام نداد.")
    return sent[0].id if isinstance(sent, list) else sent.id
