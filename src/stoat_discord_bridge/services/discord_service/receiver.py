"""`DiscordReceiverService`: posts `StandardMessage`s into Discord via webhook.

Posts "as" the originating Stoat/IRC user through a per-channel Discord
webhook (username + avatar override) rather than the bridge bot's own
identity. `target_channel_id` is a real Discord channel id; the receiver
creates that channel's webhook itself (cached per channel), so `/link
channel` never needs an admin to already have a webhook URL in hand.

Webhook secrets rotate on restart. When the bot connects, it deletes every
webhook that it owns anywhere in the guild, including channels that never get
a relay. The first relay into a channel then creates a new webhook. A leaked
webhook URL stops working at the next restart. A message that an older
webhook posted can no longer be edited through the new one; the edit is
logged and skipped.
"""

from __future__ import annotations

import asyncio
import logging
import time
from io import BytesIO

import aiohttp
import discord

# Imported as a module (not `from … import _CONTENT_LIMIT`) so a test patching
# `stoat_discord_bridge.services.discord_service._CONTENT_LIMIT` is picked up
# by `receive()` at call time - the historical monkeypatch seam.
import stoat_discord_bridge.services.discord_service as _discord_pkg
from stoat_discord_bridge.channel_structure import clip_name
from stoat_discord_bridge.models import CustomEmoji, StandardEdit, StandardMessage
from stoat_discord_bridge.services.base import (
    PartialRelayError,
    RelayTargetGoneError,
    ReceiverService,
    UnsupportedRelayTargetError,
)
from stoat_discord_bridge.services.discord_service.formatting import (
    _USERNAME_LIMIT,
    _discord_reaction_matches,
    _sanitize_emoji_name,
    _sanitize_username,
    _to_discord_emoji,
)
from stoat_discord_bridge.services.formatting import (
    LinkPreviewPreferences,
    chunk_content,
    decorate_sender_name,
    download_attachments,
    inline_attachment_urls,
    partition_link_preview_attachments,
)
from stoat_discord_bridge.services.mentions import (
    neutralize_mass_pings,
    rewrite_channel_mentions,
    rewrite_emoji,
    rewrite_mentions,
    rewrite_role_mentions,
)
from stoat_discord_bridge.storage.channel_mappings import ChannelMappingRepository
from stoat_discord_bridge.storage.emoji_mappings import EmojiMappingRepository
from stoat_discord_bridge.storage.role_mappings import RoleMappingRepository
from stoat_discord_bridge.storage.user_mappings import UserMappingRepository

logger = logging.getLogger(__name__)

# A cached webhook that no relay used for this long is deleted (seconds).
_WEBHOOK_IDLE_TTL = 24 * 60 * 60
# How often the idle check runs (seconds).
_WEBHOOK_IDLE_SWEEP_INTERVAL = 60 * 60

# Discord JSON error code for "Unknown Webhook" (a deleted webhook).
_UNKNOWN_WEBHOOK = 10015


class DiscordReceiverService(ReceiverService):
    supports_reactions = True
    supports_emoji = True
    supports_pins = True
    supports_typing = True
    supports_edits = True
    supports_deletes = True
    supports_channel_rename = True
    supports_channel_delete = True
    supports_emoji_rename = True

    def __init__(
        self,
        client: discord.Client,
        guild_id: int,
        connector_id: str,
        user_mappings: UserMappingRepository | None = None,
        enable_local_user_masquerade: bool = True,
        channel_mappings: ChannelMappingRepository | None = None,
        role_mappings: RoleMappingRepository | None = None,
        emoji_mappings: EmojiMappingRepository | None = None,
        source_forwarding: bool = True,
        pronoun_forwarding: bool = True,
        attachment_preferences: LinkPreviewPreferences | None = None,
    ) -> None:
        self._client = client
        self._attachment_preferences = attachment_preferences
        self._guild_id = guild_id
        self.connector_id = connector_id
        self._user_mappings = user_mappings
        self._channel_mappings = channel_mappings
        self._role_mappings = role_mappings
        self._emoji_mappings = emoji_mappings
        self._enable_local_user_masquerade = enable_local_user_masquerade
        self._source_forwarding = source_forwarding
        self._pronoun_forwarding = pronoun_forwarding
        self._session: aiohttp.ClientSession | None = None
        # Webhook channel id -> the webhook created for it in this process.
        self._webhooks: dict[str, discord.Webhook] = {}
        # Webhook channel id -> lock, so two relays racing on a channel's first
        # use cannot rotate the webhook twice.
        self._webhook_locks: dict[str, asyncio.Lock] = {}
        # Webhook channel id -> monotonic time of the last relay that used it,
        # and the background task that deletes webhooks idle for a day.
        self._webhook_last_used: dict[str, float] = {}
        self._idle_reaper: asyncio.Task | None = None
        self._avatar_bytes: bytes | None = None
        # The startup purge of the bot's webhooks runs once per process.
        self._purge_lock = asyncio.Lock()
        self._purged = False
        # target_channel_id -> monotonic deadline the keep-alive loop stops at,
        # and the loop task itself (one per channel currently "typing").
        self._typing_until: dict[str, float] = {}
        self._typing_tasks: dict[str, asyncio.Task] = {}

    async def receive(
        self,
        message: StandardMessage,
        *,
        target_channel_id: str,
        reply_to_target_message_id: str | None = None,
    ) -> list[str]:
        # A relay posts through the channel's webhook (Execute Webhook), whose
        # API has no `message_reference` field - a webhook message can't be a
        # native Discord reply, so this is accepted for interface
        # compatibility and ignored (issue #101). `supports_replies` stays
        # False, so the coordinator never resolves a value for this anyway.
        del reply_to_target_message_id
        webhook, thread = await self._get_or_create_webhook(target_channel_id)
        sender_name = message.sender_name
        avatar_url = message.sender_avatar_url
        if self._user_mappings is not None and self._enable_local_user_masquerade:
            local_identity = await self._resolve_local_identity(message)
            if local_identity is not None:
                sender_name, avatar_url = local_identity
        elif self._user_mappings is not None:
            logger.debug(
                "[discord:%s] local user masquerade disabled (enable_local_user_masquerade=false), "
                "not resolving local identity for sender %s",
                self.connector_id,
                message.sender_user_id,
            )
        # Cap to the webhook-username limit here (dropping the "[Source,
        # pronouns]" suffix whole rather than mid-token) so _sanitize_username's
        # own hard slice never bisects the bracket.
        sender_name = decorate_sender_name(
            sender_name,
            source=message.source_label if self._source_forwarding else None,
            pronouns=message.sender_pronouns if self._pronoun_forwarding else None,
            max_len=_USERNAME_LIMIT,
        )
        username = _sanitize_username(sender_name)
        # Re-upload the message's attachments as native Discord files rather
        # than pasting their (often short-lived, signed) CDN URLs into the
        # text - see issue #39. Anything too large or unfetchable falls back
        # to an inlined URL below so it's not lost. A link-preview attachment
        # an /attachments prefer rule hands to Discord is dropped here and its
        # link left for Discord to unfurl (issue #164).
        content_markdown, attachments = await partition_link_preview_attachments(
            message.content_markdown,
            message.attachments,
            my_kind="discord",
            preferences=self._attachment_preferences,
        )
        files, undownloadable = await download_attachments(attachments)
        content = await self._rewrite_content(
            origin_connector_id=message.origin_connector_id,
            content_markdown=content_markdown,
            mentioned_users=message.mentioned_users,
            mentioned_roles=message.mentioned_roles,
            mentioned_channels=message.mentioned_channels,
            mentioned_emoji=message.mentioned_emoji,
        )
        if undownloadable:
            content = inline_attachment_urls(content, undownloadable)
        if content:
            chunks = chunk_content(content, _discord_pkg._CONTENT_LIMIT)
        else:
            # A file-only message needs an empty content, not the zero-width
            # sentinel; keep the sentinel only when there's nothing to send.
            chunks = [""] if files else ["​"]
        discord_files = [
            discord.File(BytesIO(f.data), filename=f.filename, description=f.description) for f in files
        ]
        ids: list[str] = []
        for index, chunk in enumerate(chunks):
            attach = discord_files if discord_files and index == len(chunks) - 1 else None
            logger.debug(
                "[discord:%s] sending webhook message to channel %s as %r (avatar_url=%r, files=%d): %r",
                self.connector_id,
                target_channel_id,
                username,
                avatar_url,
                len(attach) if attach else 0,
                chunk,
            )
            for attempt in (1, 2):
                try:
                    sent = await webhook.send(
                        content=chunk,
                        username=username,
                        avatar_url=avatar_url,
                        wait=True,
                        **({"thread": thread} if thread is not None else {}),
                        **({"files": attach} if attach else {}),
                    )
                    break
                except discord.NotFound as exc:
                    if attempt == 1 and self._forget_if_unknown_webhook(webhook, exc):
                        # Someone deleted the webhook by hand. Create a new
                        # one and retry this chunk once.
                        logger.warning(
                            "[discord:%s] webhook for channel %s was deleted, recreating it",
                            self.connector_id,
                            target_channel_id,
                        )
                        try:
                            webhook, thread = await self._get_or_create_webhook(target_channel_id)
                        except Exception as recreate_exc:
                            raise PartialRelayError(ids, recreate_exc) from recreate_exc
                        for file in attach or []:
                            file.reset()
                        continue
                    raise PartialRelayError(ids, exc) from exc
                except Exception as exc:
                    raise PartialRelayError(ids, exc) from exc
            logger.debug("[discord:%s] webhook message sent, id=%s", self.connector_id, sent.id)
            ids.append(str(sent.id))
        return ids

    async def _rewrite_content(
        self,
        *,
        origin_connector_id: str,
        content_markdown: str | None,
        mentioned_users: dict[str, str],
        mentioned_roles: dict[str, str] | None = None,
        mentioned_channels: dict[str, str] | None = None,
        mentioned_emoji: dict[str, str] | None = None,
    ) -> str:
        """Run the shared user / channel / role / emoji mention rewrites over a
        relayed message's text - used by `receive()` for the first post and by
        `edit_message()` to re-render it when the source is edited. Attachments
        are handled by the callers."""
        content = content_markdown or ""
        if self._user_mappings is not None:
            content = await rewrite_mentions(
                content,
                origin_connector_id=origin_connector_id,
                target_connector_id=self.connector_id,
                target_kind="discord",
                user_mappings=self._user_mappings,
                mentioned_users=mentioned_users,
            )
        if self._channel_mappings is not None:
            content = await rewrite_channel_mentions(
                content,
                origin_connector_id=origin_connector_id,
                target_connector_id=self.connector_id,
                target_kind="discord",
                channel_mappings=self._channel_mappings,
                mentioned_channels=mentioned_channels,
            )
        if self._role_mappings is not None:
            content = await rewrite_role_mentions(
                content,
                origin_connector_id=origin_connector_id,
                target_connector_id=self.connector_id,
                target_kind="discord",
                role_mappings=self._role_mappings,
                mentioned_roles=mentioned_roles,
            )
        if self._emoji_mappings is not None:
            content = await rewrite_emoji(
                content,
                origin_connector_id=origin_connector_id,
                target_connector_id=self.connector_id,
                target_kind="discord",
                emoji_mappings=self._emoji_mappings,
                mentioned_emoji=mentioned_emoji,
            )
        # always, unlike the rewrites above: no mapping gates a mass ping
        return neutralize_mass_pings(content)

    async def edit_message(
        self, *, target_channel_id: str, target_message_ids: list[str], edit: StandardEdit
    ) -> None:
        """Re-render the edited text and patch every webhook post the original
        relay produced in this channel. A relay split across N posts is matched
        chunk-for-post; a shortened edit that no longer fills every post blanks
        the leftovers (zero-width space - the webhook API rejects a truly empty
        edit). An edit that *grew* past what the existing posts hold drops the
        overflow rather than posting new messages mid-channel out of order -
        rare, and the earlier posts still update. Best-effort: a post that's
        since been deleted, or that a webhook from before the last restart
        posted, just fails its one `edit_message` and is skipped.

        A late link preview (`edit.new_attachments`, issue #207) is handled
        like `receive()` handles one - kept and its link stripped unless a
        rule prefers Discord's own unfurl - and added to the last post
        alongside whatever it already carries. If nothing is left to add (a
        rule, or the media couldn't be fetched) the posts are left as is."""
        if not target_message_ids:
            return
        content_markdown = edit.new_content_markdown
        files: list = []
        undownloadable: list = []
        if edit.new_attachments:
            content_markdown, kept = await partition_link_preview_attachments(
                content_markdown,
                edit.new_attachments,
                my_kind="discord",
                preferences=self._attachment_preferences,
            )
            files, undownloadable = await download_attachments(kept)
            if not files:
                return
        webhook, thread = await self._get_or_create_webhook(target_channel_id)
        content = await self._rewrite_content(
            origin_connector_id=edit.origin_connector_id,
            content_markdown=content_markdown,
            mentioned_users=edit.mentioned_users,
            mentioned_roles=edit.mentioned_roles,
            mentioned_channels=edit.mentioned_channels,
            mentioned_emoji=edit.mentioned_emoji,
        )
        if undownloadable:
            content = inline_attachment_urls(content, undownloadable)
        chunks = chunk_content(content, _discord_pkg._CONTENT_LIMIT) if content else []
        thread_kwarg = {"thread": thread} if thread is not None else {}
        last = len(target_message_ids) - 1
        for index, message_id in enumerate(target_message_ids):
            attach = files and index == last
            body = chunks[index] if index < len(chunks) else ("" if attach else "\u200b")
            try:
                if attach:
                    existing = await webhook.fetch_message(int(message_id), **thread_kwarg)
                    new_files = [
                        discord.File(BytesIO(f.data), filename=f.filename, description=f.description)
                        for f in files
                    ]
                    await webhook.edit_message(
                        int(message_id),
                        content=body,
                        attachments=[*existing.attachments, *new_files],
                        **thread_kwarg,
                    )
                else:
                    await webhook.edit_message(int(message_id), content=body, **thread_kwarg)
            except discord.HTTPException as exc:
                self._forget_if_unknown_webhook(webhook, exc)
                logger.warning(
                    "[discord:%s] couldn't edit relayed message %s in channel %s",
                    self.connector_id,
                    message_id,
                    target_channel_id,
                )

    async def delete_message(self, *, target_channel_id: str, target_message_ids: list[str]) -> None:
        """Delete every webhook post the original relay produced in this
        channel. Each post is deleted through the current webhook first. A
        post from a webhook that a restart rotated away is deleted by the bot
        itself, which needs Manage Messages. Best-effort per id - a post that's
        already gone (`discord.NotFound`, or any other `discord.HTTPException`)
        is skipped rather than stopping the rest of the batch."""
        if not target_message_ids:
            return
        webhook, thread = await self._get_or_create_webhook(target_channel_id)
        thread_kwarg = {"thread": thread} if thread is not None else {}
        for message_id in target_message_ids:
            try:
                await webhook.delete_message(int(message_id), **thread_kwarg)
                continue
            except discord.HTTPException as exc:
                self._forget_if_unknown_webhook(webhook, exc)
            try:
                message = await self._get_partial_message(target_channel_id, message_id)
                await message.delete()
            except discord.HTTPException:
                logger.warning(
                    "[discord:%s] couldn't delete relayed message %s in channel %s",
                    self.connector_id,
                    message_id,
                    target_channel_id,
                )

    async def add_reaction(self, *, target_channel_id: str, target_message_id: str, emoji: str | CustomEmoji) -> None:
        """Idempotent: skips the API call if the bridge bot has already
        reacted with this emoji (a second origin user reacting with the same
        emoji must not double-add)."""
        if await self._bot_has_reaction(target_channel_id, target_message_id, emoji) is True:
            return
        message = await self._get_partial_message(target_channel_id, target_message_id)
        await message.add_reaction(self._discord_emoji(emoji))

    async def remove_reaction(
        self, *, target_channel_id: str, target_message_id: str, emoji: str | CustomEmoji
    ) -> None:
        """Idempotent: skips the API call if the bridge bot isn't currently
        reacting with this emoji."""
        if await self._bot_has_reaction(target_channel_id, target_message_id, emoji) is False:
            return
        message = await self._get_partial_message(target_channel_id, target_message_id)
        await message.remove_reaction(self._discord_emoji(emoji), self._client.user)

    async def set_pinned(self, *, target_channel_id: str, target_message_id: str, pinned: bool) -> None:
        channel = await self._resolve_channel(target_channel_id)
        try:
            message = await channel.fetch_message(int(target_message_id))
        except discord.HTTPException:
            return  # message gone, or we can't see it - best-effort
        if message.pinned == pinned:
            return  # already in the desired state - avoids a needless API call and echo
        try:
            if pinned:
                await message.pin(reason="bridge pin sync")
            else:
                await message.unpin(reason="bridge pin sync")
        except discord.HTTPException:
            logger.warning(
                "[discord:%s] couldn't %s message %s in channel %s",
                self.connector_id,
                "pin" if pinned else "unpin",
                target_message_id,
                target_channel_id,
            )

    async def delete_channel(self, *, target_channel_id: str) -> bool:
        """Delete the channel or thread. A channel that is already gone counts
        as deleted. A delete that Discord rejects (missing permission) is logged
        and returns False."""
        try:
            channel = self._client.get_channel(int(target_channel_id)) or await self._client.fetch_channel(
                int(target_channel_id)
            )
        except discord.NotFound:
            return True
        except discord.HTTPException:
            logger.warning("[discord:%s] couldn't resolve channel %s to delete it", self.connector_id, target_channel_id)
            return False
        try:
            await channel.delete(reason="bridge channel delete sync")
        except discord.NotFound:
            return True
        except discord.HTTPException:
            logger.warning("[discord:%s] couldn't delete channel %s", self.connector_id, target_channel_id)
            return False
        return True

    async def rename_channel(self, *, target_channel_id: str, new_name: str) -> str | None:
        """Idempotent - returns the current name without an API call if the
        channel already has it (issue #152). Clips `new_name` to Discord's
        100-char limit and returns the name actually applied, so the caller's
        own bookkeeping can match reality rather than assume the raw
        requested name took effect verbatim. Best-effort: an unresolvable
        channel or a rename Discord rejects (missing permission, rate limit,
        etc.) is logged and returns `None` rather than raising, matching
        `set_pinned`'s stance."""
        try:
            channel = self._client.get_channel(int(target_channel_id)) or await self._client.fetch_channel(
                int(target_channel_id)
            )
        except discord.HTTPException:
            logger.warning(
                "[discord:%s] couldn't resolve channel %s to rename it", self.connector_id, target_channel_id
            )
            return None
        new_name = clip_name(new_name, 100)
        if channel.name == new_name:
            return new_name
        try:
            await channel.edit(name=new_name, reason="bridge channel rename sync")
        except discord.HTTPException:
            logger.warning(
                "[discord:%s] couldn't rename channel %s to %r",
                self.connector_id,
                target_channel_id,
                new_name,
            )
            return None
        return new_name

    # Discord shows a typing indicator for ~10s per call and has no API to
    # clear one early, so the best we can do on an explicit stop is quit
    # re-arming it. While the origin user keeps typing we refresh well inside
    # the ~10s window so the indicator never visibly flickers; `_TYPING_LINGER`
    # is the grace period we keep refreshing for after the last event, in case
    # a `stop_typing` never arrives (e.g. the origin is another Discord, which
    # emits no stop event).
    _TYPING_REFRESH = 2.0
    _TYPING_LINGER = 3.0

    async def trigger_typing(self, *, target_channel_id: str) -> None:
        """Show a typing indicator in the channel, attributed to the bridge bot
        (Discord can't show a webhook identity as typing). Extends the linger
        deadline and, if no keep-alive loop is running for this channel, starts
        one that re-sends the indicator every `_TYPING_REFRESH`s until the
        deadline (or an explicit `stop_typing`). Best-effort: a missing channel
        or transient API error just stops the loop."""
        self._typing_until[target_channel_id] = time.monotonic() + self._TYPING_LINGER
        task = self._typing_tasks.get(target_channel_id)
        if task is not None and not task.done():
            return
        self._typing_tasks[target_channel_id] = asyncio.ensure_future(
            self._keep_typing(target_channel_id)
        )

    async def stop_typing(self, *, target_channel_id: str) -> None:
        """The origin user stopped typing before sending. Discord has no
        clear-typing API, so all we can do is stop re-arming the indicator and
        let Discord's own ~10s timeout lapse it."""
        self._typing_until.pop(target_channel_id, None)
        task = self._typing_tasks.pop(target_channel_id, None)
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except BaseException:
                pass

    async def _keep_typing(self, channel_id: str) -> None:
        try:
            channel = self._client.get_channel(int(channel_id)) or await self._client.fetch_channel(
                int(channel_id)
            )
            while time.monotonic() < self._typing_until.get(channel_id, 0.0):
                await channel.typing()
                await asyncio.sleep(self._TYPING_REFRESH)
        except asyncio.CancelledError:
            raise
        except (discord.HTTPException, ValueError):
            logger.debug("[discord:%s] typing keep-alive for channel %s failed", self.connector_id, channel_id)
        finally:
            self._typing_until.pop(channel_id, None)
            self._typing_tasks.pop(channel_id, None)

    def _discord_emoji(self, emoji: str | CustomEmoji) -> str | discord.Emoji | discord.PartialEmoji:
        """Like the module-level `_to_discord_emoji`, but resolves a custom
        emoji against the client cache first: the real `discord.Emoji` carries
        the authoritative `name`/`animated`, and Discord's reaction endpoint
        rejects a `name:id` pair whose name is blank or whose animated prefix
        is wrong with "Unknown Emoji"."""
        if isinstance(emoji, CustomEmoji):
            getter = getattr(self._client, "get_emoji", None)
            resolved = getter(int(emoji.native_id)) if getter is not None else None
            if resolved is not None:
                return resolved
        return _to_discord_emoji(emoji)

    async def _bot_has_reaction(
        self, channel_id: str, message_id: str, emoji: str | CustomEmoji
    ) -> bool | None:
        """True/False if the bot's own reaction with `emoji` on that message
        could be determined from a fresh fetch, None if it couldn't - callers
        treat None as "act anyway"."""
        try:
            channel = self._client.get_channel(int(channel_id)) or await self._client.fetch_channel(int(channel_id))
            message = await channel.fetch_message(int(message_id))
        except Exception:
            return None
        want = self._discord_emoji(emoji)
        for reaction in message.reactions:
            if _discord_reaction_matches(reaction.emoji, want):
                return bool(reaction.me)
        return False

    async def rename_emoji(self, *, target_emoji_id: str, new_name: str) -> str | None:
        """Sanitized the same way `create_emoji` names a new emoji. Best-effort:
        an unknown emoji or a rejected edit is logged and returns `None`."""
        try:
            emoji = self._client.get_emoji(int(target_emoji_id))
        except ValueError:
            emoji = None
        if emoji is None:
            logger.warning("[discord:%s] couldn't resolve emoji %s to rename it", self.connector_id, target_emoji_id)
            return None
        new_name = _sanitize_emoji_name(new_name)
        if emoji.name == new_name:
            return new_name
        try:
            await emoji.edit(name=new_name, reason="bridge emote rename sync")
        except discord.HTTPException:
            logger.warning(
                "[discord:%s] couldn't rename emoji %s to %r", self.connector_id, target_emoji_id, new_name
            )
            return None
        return new_name

    async def create_emoji(self, emoji: CustomEmoji) -> CustomEmoji | None:
        guild = self._client.get_guild(self._guild_id)
        if guild is None:
            return None
        if self._session is None:
            self._session = aiohttp.ClientSession()
        try:
            async with self._session.get(emoji.image_url) as resp:
                resp.raise_for_status()
                image_bytes = await resp.read()
            created = await guild.create_custom_emoji(name=_sanitize_emoji_name(emoji.name), image=image_bytes)
        except (discord.HTTPException, aiohttp.ClientError) as exc:
            logger.warning(
                "[discord:%s] couldn't create emoji %r in guild %s: %s", self.connector_id, emoji.name, guild.id, exc
            )
            return None  # emoji slots full, name taken, image too large, etc. - skip this platform
        return CustomEmoji(
            native_id=str(created.id), name=created.name, image_url=str(created.url), animated=created.animated
        )

    async def _resolve_local_identity(self, message: StandardMessage) -> tuple[str, str | None] | None:
        """If `message`'s sender is linked (via /link-user) to a Discord
        identity on this connector, return that identity's (display_name,
        avatar_url) to masquerade as instead of the remote sender's own -
        None if unlinked or the linked id can't be resolved at all. Prefers
        the guild Member (whose server nickname/avatar override is what
        `_to_standard_message` uses for a *native* Discord message's own
        sender_name/avatar) over the global User, which only has an
        account-wide username/avatar - using the User here would show a
        linked user's username instead of their nickname in this guild."""
        local_user_id = await self._user_mappings.find_linked_user_id(
            message.origin_connector_id, message.sender_user_id, self.connector_id
        )
        if local_user_id is None:
            return None
        identity = await self._fetch_member(local_user_id) or await self._fetch_user(local_user_id)
        if identity is None:
            logger.warning(
                "[discord:%s] local user masquerade failed: linked user %s couldn't be resolved to a "
                "guild member or a global user",
                self.connector_id,
                local_user_id,
            )
            return None
        name = getattr(identity, "display_name", None)
        if not name:
            logger.warning(
                "[discord:%s] local user masquerade failed: linked user %s resolved but has no usable display name",
                self.connector_id,
                local_user_id,
            )
            return None
        avatar = getattr(identity, "display_avatar", None)
        avatar_url = str(avatar.url) if avatar else None
        logger.debug(
            "[discord:%s] resolved local user masquerade identity for %s: name=%r avatar_url=%r",
            self.connector_id,
            local_user_id,
            name,
            avatar_url,
        )
        return name, avatar_url

    async def _fetch_member(self, user_id: str) -> discord.Member | None:
        guild = self._client.get_guild(self._guild_id)
        if guild is None:
            return None
        try:
            return guild.get_member(int(user_id)) or await guild.fetch_member(int(user_id))
        except (discord.HTTPException, discord.NotFound, ValueError):
            return None

    async def _fetch_user(self, user_id: str) -> discord.User | None:
        try:
            return self._client.get_user(int(user_id)) or await self._client.fetch_user(int(user_id))
        except (discord.HTTPException, discord.NotFound, ValueError):
            return None

    async def _resolve_webhook_target(
        self, channel_id: str
    ) -> tuple[discord.abc.GuildChannel, discord.Thread | None]:
        """The channel that owns the webhook for `channel_id`, plus the thread
        to post into (or None)."""
        # Threads have no webhooks of their own - a webhook belongs to (and
        # is created on) the thread's parent channel, and posting into the
        # thread itself is done by passing thread= to Webhook.send().
        channel = await self._resolve_channel(channel_id)
        thread = channel if isinstance(channel, discord.Thread) else None
        # A forum/media channel has no top-level message stream - every post has
        # to open a new thread (thread_name/thread_id), which the webhook API
        # enforces with a 400 (error 220001). The bridge has no mapping for
        # "which thread", so relaying into one is unsupported outright (issue
        # #69). Since issue #100 a forum is expected to be linked as a
        # *Category* (`/link channel` / `/mirror channel` on a forum redirect
        # there), its posts routed in individually - so a flat mapping that
        # still points a forum id at a relay target is a leftover
        # misconfiguration, and this guard is the backstop. A *post within* a
        # forum (a discord.Thread whose parent is the ForumChannel) is fine -
        # that's the `thread is not None` path.
        if thread is None and isinstance(channel, discord.ForumChannel):
            raise UnsupportedRelayTargetError(
                f"Discord channel {channel.id} is a forum/media channel - the bridge can't relay into one"
            )
        return (channel.parent if thread is not None else channel), thread

    async def _get_or_create_webhook(self, channel_id: str) -> tuple[discord.Webhook, discord.Thread | None]:
        """The webhook to relay into `channel_id` with, plus the thread to post
        into (or None). The first call per channel in this process rotates the
        webhook: it deletes every webhook that the bot owns in the channel and
        creates a new one. Later calls return that cached webhook."""
        # A relay can arrive before the ready hook runs the purge; the purge
        # must finish first, or it would delete the webhook created below.
        await self.purge_bot_webhooks()
        webhook_channel, thread = await self._resolve_webhook_target(channel_id)
        key = str(webhook_channel.id)
        self._webhook_last_used[key] = time.monotonic()
        webhook = self._webhooks.get(key)
        if webhook is not None:
            return webhook, thread
        lock = self._webhook_locks.setdefault(key, asyncio.Lock())
        async with lock:
            webhook = self._webhooks.get(key)
            if webhook is None:
                webhook = await self._rotate_webhook(webhook_channel)
                self._webhooks[key] = webhook
                self._webhook_last_used[key] = time.monotonic()
        if self._idle_reaper is None or self._idle_reaper.done():
            self._idle_reaper = asyncio.create_task(self._reap_idle_webhooks_forever())
        return webhook, thread

    async def _reap_idle_webhooks_forever(self) -> None:
        while True:
            await asyncio.sleep(_WEBHOOK_IDLE_SWEEP_INTERVAL)
            try:
                await self._reap_idle_webhooks()
            except Exception:
                logger.exception("[discord:%s] idle webhook cleanup failed", self.connector_id)

    async def _reap_idle_webhooks(self, now: float | None = None) -> int:
        """Delete every cached webhook that no relay used for
        `_WEBHOOK_IDLE_TTL` seconds, and return how many. The next relay into
        that channel creates a new webhook."""
        now = time.monotonic() if now is None else now
        reaped = 0
        for key in list(self._webhooks):
            if now - self._webhook_last_used.get(key, now) < _WEBHOOK_IDLE_TTL:
                continue
            async with self._webhook_locks.setdefault(key, asyncio.Lock()):
                webhook = self._webhooks.get(key)
                # Check again under the lock: a relay may have used it meanwhile.
                if webhook is None or now - self._webhook_last_used.get(key, now) < _WEBHOOK_IDLE_TTL:
                    continue
                del self._webhooks[key]
                self._webhook_last_used.pop(key, None)
            await self._delete_webhook(webhook, key)
            reaped += 1
            logger.info("[discord:%s] deleted idle bridge webhook in channel %s", self.connector_id, key)
        return reaped

    def _forget_if_unknown_webhook(self, webhook: discord.Webhook, exc: discord.HTTPException) -> bool:
        """If `exc` says that `webhook` no longer exists (Discord error 10015),
        drop it from the cache so the next use creates a new one. Returns
        whether it did."""
        if not isinstance(exc, discord.NotFound) or exc.code != _UNKNOWN_WEBHOOK:
            return False
        for key, cached in list(self._webhooks.items()):
            if cached is webhook:
                del self._webhooks[key]
        return True

    async def purge_bot_webhooks(self) -> None:
        """Delete every webhook that the bot owns in the guild, once per
        process. Runs when the bot connects, so a channel with no relays is
        covered too. A later call waits for a purge in progress, then returns.
        A failure is logged as an error and not retried: the per-channel
        rotation in `_rotate_webhook` stays as a fallback."""
        async with self._purge_lock:
            if self._purged:
                return
            self._purged = True
            try:
                guild = self._client.get_guild(self._guild_id) or await self._client.fetch_guild(self._guild_id)
                webhooks = await guild.webhooks()
            except discord.HTTPException:
                logger.error(
                    "[discord:%s] couldn't list guild webhooks, so old bridge webhooks were NOT rotated at startup "
                    "(the bot needs Manage Webhooks)",
                    self.connector_id,
                    exc_info=True,
                )
                return
            owned = [w for w in webhooks if w.user == self._client.user]
            for webhook in owned:
                await self._delete_webhook(webhook, "guild")
            logger.info("[discord:%s] deleted %d old bridge webhook(s) at startup", self.connector_id, len(owned))

    async def _rotate_webhook(self, webhook_channel: discord.abc.GuildChannel) -> discord.Webhook:
        key = str(webhook_channel.id)
        for old in await webhook_channel.webhooks():
            if old.user == self._client.user:
                await self._delete_webhook(old, key)
        if self._avatar_bytes is None:
            # Discord falls back to the webhook's own avatar when a relay has
            # no avatar_url - give it the bot's, rather than Discord's blank
            # default.
            self._avatar_bytes = await self._client.user.display_avatar.read()
        webhook = await webhook_channel.create_webhook(name="Bridge", avatar=self._avatar_bytes)
        logger.info("[discord:%s] rotated bridge webhook in channel %s", self.connector_id, key)
        return webhook

    async def _delete_webhook(self, webhook: discord.Webhook, channel_key: str) -> None:
        try:
            await webhook.delete()
        except discord.HTTPException:
            logger.warning(
                "[discord:%s] couldn't delete old webhook %s in channel %s",
                self.connector_id,
                webhook.id,
                channel_key,
            )

    async def _get_partial_message(self, target_channel_id: str, target_message_id: str) -> discord.PartialMessage:
        channel = await self._resolve_channel(target_channel_id)
        return channel.get_partial_message(int(target_message_id))

    async def _resolve_channel(self, channel_id: str):
        """The relay target channel, from cache or a fetch. A 404 means it was
        deleted, so it's raised as `RelayTargetGoneError` and the stale link
        dropped (issue #217); a Forbidden or any other failure passes through
        unchanged. The cache needs no check of its own - discord.py drops a
        deleted channel from it."""
        try:
            return self._client.get_channel(int(channel_id)) or await self._client.fetch_channel(int(channel_id))
        except discord.NotFound as exc:
            raise RelayTargetGoneError(f"Discord channel {channel_id} was deleted") from exc

    async def close(self) -> None:
        if self._session is not None:
            await self._session.close()
            self._session = None
