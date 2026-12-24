import asyncio
import logging
import random
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import async_sessionmaker
from telethon.errors import (
    ChannelPrivateError,
    ChatWriteForbiddenError,
    FloodWaitError,
    RPCError,
    SlowModeWaitError,
    UserBannedInChannelError,
)

from app.campaigns.per_target import active_links, aware, sync_next_run
from app.campaigns.rotation import select_message
from app.campaigns.service import (
    CampaignValidationError,
    calculate_next_run,
    pause_campaign,
    validate_campaign_ready,
)
from app.database.models import Campaign, DeliveryLog, DeliveryStatus, MessageType, SenderAccount
from app.telegram.client_manager import ClientManager
from app.telegram.transport import forward_original, resolve_peer

logger = logging.getLogger(__name__)


class DeliveryService:
    def __init__(
        self,
        sessions: async_sessionmaker,
        clients: ClientManager,
        min_delay: float = 3,
        max_delay: float = 8,
        alerts=None,
    ):
        self.sessions, self.clients = sessions, clients
        self.min_delay, self.max_delay = min_delay, max_delay
        self.alerts = alerts

    async def _claim(self, campaign_id: int, *, require_enabled: bool = True) -> str | None:
        token, stale = uuid4().hex, datetime.now(UTC) - timedelta(hours=1)
        async with self.sessions() as session:
            conditions = [Campaign.id == campaign_id]
            if require_enabled:
                conditions.append(Campaign.enabled.is_(True))
            result = await session.execute(
                update(Campaign)
                .where(
                    *conditions,
                    (Campaign.execution_token.is_(None)) | (Campaign.execution_started_at < stale),
                )
                .values(execution_token=token, execution_started_at=datetime.now(UTC))
            )
            await session.commit()
            return token if result.rowcount == 1 else None

    async def execute(self, campaign_id: int, *, manual: bool = False) -> bool:
        token = await self._claim(campaign_id, require_enabled=not manual)
        if not token:
            return False
        async with self.sessions() as session:
            campaign = await session.scalar(select(Campaign).where(Campaign.id == campaign_id))
            try:
                await validate_campaign_ready(session, campaign)
            except CampaignValidationError as exc:
                logger.warning("campaign_not_ready campaign_id=%s reason=%s", campaign_id, exc)
                pause_campaign(campaign)
                campaign.execution_token = campaign.execution_started_at = None
                campaign.failure_count += 1
                await session.commit()
                if self.alerts:
                    await self.alerts.send(f"campaign:{campaign_id}:not_ready", str(exc))
                return False
            await session.refresh(campaign, ["messages", "targets"])
            account = await session.get(SenderAccount, campaign.sender_account_id)
            now = datetime.now(UTC)
            if manual and campaign.manual_retry_at:
                retry_at = campaign.manual_retry_at
                if retry_at.tzinfo is None:
                    retry_at = retry_at.replace(tzinfo=UTC)
                if retry_at > now:
                    campaign.execution_token = campaign.execution_started_at = None
                    await session.commit()
                    return False
            if not account:
                campaign.execution_token = campaign.execution_started_at = None
                await session.commit()
                return False
            message, next_index = select_message(campaign.messages, campaign.rotation_index)
            links = {chat.id: link for link, chat in await active_links(session, campaign)}
            targets = [
                t for t in campaign.targets if t.id in links
                and (
                    manual or links[t.id].next_run_at is None
                    or aware(links[t.id].next_run_at) <= now
                )
            ]
            targets.sort(key=lambda target: target.id)
            stored_cursor = campaign.manual_delivery_cursor if manual else campaign.delivery_cursor
            cursor = min(stored_cursor, len(targets))
            try:
                client = await self.clients.get(account)
            except (PermissionError, OSError, RPCError) as exc:
                if self.alerts:
                    await self.alerts.send(
                        f"sender:{account.id}:connection",
                        f"اتصال حساب {account.label} برای کمپین {campaign.name} برقرار نشد ({type(exc).__name__}).",
                    )
                # Cool down instead of hammering a disconnected sender. Preserve
                # the current campaign message; no target was attempted.
                retry_at = now + timedelta(minutes=5)
                if manual:
                    campaign.manual_retry_at = retry_at
                else:
                    for link, _ in await active_links(session, campaign):
                        if link.next_run_at is None or aware(link.next_run_at) <= now:
                            link.next_run_at = retry_at
                await self._finish(session, campaign, token, failed=True, manual=manual)
                return False
            had_failure = False
            rate_limited_until = None
            remaining_targets = targets[cursor:]
            for position, target in enumerate(remaining_targets, start=cursor):
                log = DeliveryLog(
                    campaign_id=campaign.id,
                    campaign_message_id=message.id,
                    sender_account_id=account.id,
                    target_chat_id=target.id,
                    topic_id=links[target.id].topic_id,
                    status=DeliveryStatus.FAILED,
                )
                session.add(log)
                try:
                    link = links[target.id]
                    topic_id = link.topic_id
                    if target.is_forum and topic_id is None:
                        raise ValueError(
                            f"برای گروه تاپیک‌دار «{target.title}» تاپیک مقصد انتخاب نشده است."
                        )
                    if not target.is_forum and topic_id is not None:
                        raise ValueError("گروه دیگر Forum نیست؛ مقصد تاپیک نامعتبر است.")
                    reply_to = topic_id if topic_id and topic_id != 1 else None
                    if message.message_type == MessageType.FORWARD:
                        sent_id = await forward_original(
                            client, target.telegram_chat_id,
                            message.forward_chat_ref, message.forward_message_id,
                            topic_id=topic_id, destination_username=target.username,
                        )
                    else:
                        peer = await resolve_peer(
                            client, target.telegram_chat_id, username=target.username
                        )
                        if message.message_type == MessageType.PHOTO:
                            sent = await client.send_file(
                                peer, message.media_path,
                                caption=message.text, parse_mode=message.parse_mode,
                                reply_to=reply_to,
                            )
                        else:
                            sent = await client.send_message(
                                peer, message.text or "", parse_mode=message.parse_mode,
                                reply_to=reply_to,
                            )
                        sent_id = sent.id
                    log.status, log.telegram_message_id = DeliveryStatus.SUCCESS, sent_id
                except (FloodWaitError, SlowModeWaitError) as exc:
                    log.status, log.error_type, log.error_message = (
                        DeliveryStatus.RETRY,
                        type(exc).__name__,
                        str(exc)[:1000],
                    )
                    had_failure = True
                    rate_limited_until = datetime.now(UTC) + timedelta(seconds=exc.seconds)
                    if manual:
                        campaign.manual_delivery_cursor = position
                    else:
                        campaign.delivery_cursor = position
                    log.completed_at = datetime.now(UTC)
                    await session.commit()
                    if self.alerts:
                        await self.alerts.send(
                            f"sender:{account.id}:rate_limit",
                            f"تلگرام برای حساب {account.label} توقف {exc.seconds} ثانیه‌ای اعلام کرد. کمپین زودتر از پایان آن اجرا نمی‌شود.",
                        )
                    break
                except ConnectionError as exc:
                    # This error commonly occurs *before* Telegram accepts a
                    # request. Stop this batch; attempting the remaining groups
                    # with the same disconnected client only creates more errors.
                    #
                    # Never retry immediately inside the send call: if a different
                    # connection failure happened after submission, an immediate
                    # retry could duplicate a post.
                    log.status = DeliveryStatus.RETRY
                    log.error_type = type(exc).__name__
                    log.error_message = str(exc)[:1000]
                    log.completed_at = datetime.now(UTC)
                    retry_at = datetime.now(UTC) + timedelta(minutes=5)
                    if manual:
                        campaign.manual_delivery_cursor = position
                        campaign.manual_retry_at = retry_at
                    else:
                        # Successful targets earlier in this run already have
                        # their next_due advanced. Defer only not-yet-completed
                        # targets, preserving the current rotated message.
                        for pending in targets[position:]:
                            links[pending.id].next_run_at = retry_at
                        campaign.delivery_cursor = 0
                        await sync_next_run(session, campaign, now=retry_at)
                        campaign.next_run_at = max(
                            aware(campaign.next_run_at), retry_at
                        )
                    campaign.execution_token = campaign.execution_started_at = None
                    campaign.failure_count += 1
                    await session.commit()
                    logger.warning(
                        "sender_disconnected_during_campaign account_id=%s "
                        "campaign_id=%s target_id=%s",
                        account.id, campaign.id, target.id,
                    )
                    if self.alerts:
                        await self.alerts.send(
                            f"sender:{account.id}:disconnected",
                            f"اتصال حساب {account.label} در کمپین {campaign.name} قطع شد. "
                            "ارسال‌های باقی‌مانده فعلاً متوقف و برای ۵ دقیقه بعد "
                            "زمان‌بندی شدند؛ لطفاً اتصال سرور به تلگرام را بررسی کنید.",
                        )
                    return False
                except (
                    ChatWriteForbiddenError,
                    UserBannedInChannelError,
                    ChannelPrivateError,
                    RPCError,
                    OSError,
                    ValueError,
                ) as exc:
                    log.error_type, log.error_message, had_failure = (
                        type(exc).__name__,
                        str(exc)[:1000],
                        True,
                    )
                log.completed_at = datetime.now(UTC)
                if not manual:
                    link = links[target.id]
                    base_due = aware(link.next_run_at) if link.next_run_at else now
                    link.next_run_at = calculate_next_run(
                        base_due, link.interval_seconds or campaign.interval_seconds,
                        datetime.now(UTC)
                    )
                await session.commit()
                if position + 1 < len(targets):
                    await asyncio.sleep(random.uniform(self.min_delay, self.max_delay))
            # A rate-limited run is incomplete: retain the message and schedule one clear retry.
            # Successful/ordinary-failure runs advance normally and never retry forever.
            if rate_limited_until:
                if manual:
                    campaign.manual_retry_at = rate_limited_until
                else:
                    campaign.next_run_at = rate_limited_until
                campaign.execution_token = campaign.execution_started_at = None
                campaign.failure_count += 1
                await session.commit()
                return False
            if had_failure and self.alerts:
                await self.alerts.send(
                    f"campaign:{campaign.id}:delivery_failures",
                    f"یک یا چند ارسال کمپین {campaign.name} ناموفق بود. گزارش تحویل را بررسی کنید.",
                )
            campaign.rotation_index = next_index
            if manual:
                campaign.manual_delivery_cursor = 0
                campaign.manual_retry_at = None
            else:
                campaign.delivery_cursor = 0
            await self._finish(session, campaign, token, failed=had_failure, manual=manual)
            return not had_failure

    async def _finish(self, session, campaign, token: str, *, failed: bool, manual: bool) -> None:
        now = datetime.now(UTC)
        campaign.failure_count = campaign.failure_count + 1 if failed else 0
        campaign.last_run_at = now
        if not manual:
            await sync_next_run(session, campaign, now=now)
            if campaign.next_run_at is None:
                pause_campaign(campaign)
        campaign.execution_token = campaign.execution_started_at = None
        await session.commit()
