"""`StoatReceiverService`: posts `StandardMessage`s into Stoat via masquerade.

Masquerade is a `send()` kwarg (`MessageMasquerade(name=, avatar=)`), not a
separate webhook-style API, so this reuses the already-connected sender
client for the same server rather than needing its own identity to post
through. The bot must have the `use_masquerade` permission in the target
channel.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time

import aiohttp

import stoat

# Imported as a module (not `from … import _CONTENT_LIMIT`) so a test patching
# `stoat_discord_bridge.services.stoat_service._CONTENT_LIMIT` is picked up by
# `receive()` at call time - the historical monkeypatch seam.
import stoat_discord_bridge.services.stoat_service as _stoat_pkg

from stoat_discord_bridge.channel_structure import clip_name
from stoat_discord_bridge.models import CustomEmoji, StandardEdit, StandardMessage
from stoat_discord_bridge.services.base import PartialRelayError, ReceiverService, RelayTargetGoneError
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
from stoat_discord_bridge.services.stoat_service.formatting import _download, _to_stoat_emoji
from stoat_discord_bridge.services.stoat_service.sender import StoatSenderService
from stoat_discord_bridge.storage.channel_mappings import ChannelMappingRepository
from stoat_discord_bridge.storage.emoji_mappings import EmojiMappingRepository
from stoat_discord_bridge.storage.role_mappings import RoleMappingRepository
from stoat_discord_bridge.storage.user_mappings import UserMappingRepository

logger = logging.getLogger(__name__)


class StoatReceiverService(ReceiverService):
    """Posts into Stoat "as" a remote (Discord/IRC) user via masquerade.

    Masquerade is a `send()` kwarg (`MessageMasquerade(name=, avatar=, color=)`),
    not a separate webhook-style API, so this reuses the already-connected
    sender client for the same server rather than needing its own identity
    to post through. The bot must have the `use_masquerade` permission in
    the target channel.
    """

    supports_reactions = True
    supports_emoji = True
    supports_pins = True
    supports_typing = True
    supports_edits = True
    supports_deletes = True
    supports_channel_rename = True
    supports_channel_delete = True
    supports_replies = True

    # How long a single relayed typing indicator lingers before it's ended,
    # unless `trigger_typing` is called again first. Stoat/Revolt keeps a
    # BeginTyping alive until an explicit EndTyping, so - unlike Discord's
    # self-lapsing indicator - the receiver has to run a small keep-alive
    # loop and stop it once the origin user stops typing.
    _TYPING_LINGER = 6.0
    _TYPING_REFRESH = 2.5

    def __init__(
        self,
        sender: StoatSenderService,
        user_mappings: UserMappingRepository | None = None,
        channel_mappings: ChannelMappingRepository | None = None,
        role_mappings: RoleMappingRepository | None = None,
        emoji_mappings: EmojiMappingRepository | None = None,
        source_forwarding: bool = True,
        pronoun_forwarding: bool = True,
        color_forwarding: bool = True,
        attachment_preferences: LinkPreviewPreferences | None = None,
    ) -> None:
        self.connector_id = sender.connector_id
        self._attachment_preferences = attachment_preferences
        self._sender = sender
        self._user_mappings = user_mappings
        self._channel_mappings = channel_mappings
        self._role_mappings = role_mappings
        self._emoji_mappings = emoji_mappings
        self._source_forwarding = source_forwarding
        self._pronoun_forwarding = pronoun_forwarding
        self._color_forwarding = color_forwarding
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
        channel = self._sender.get_channel(target_channel_id, partial=True)
        sender_name = message.sender_name
        avatar_url = message.sender_avatar_url
        if self._user_mappings is not None:
            local_user_id = await self._user_mappings.find_linked_user_id(
                message.origin_connector_id, message.sender_user_id, self.connector_id
            )
            if local_user_id is not None:
                identity = await self._sender.get_masquerade_identity(local_user_id)
                if identity is not None:
                    sender_name, avatar_url = identity
        # Stoat caps a masquerade name at 32 chars; decorate_sender_name drops
        # the "[Source, pronouns]" suffix whole when the decorated name won't
        # fit rather than slicing it mid-token.
        sender_name = decorate_sender_name(
            sender_name,
            source=message.source_label if self._source_forwarding else None,
            pronouns=message.sender_pronouns if self._pronoun_forwarding else None,
            max_len=32,
        )
        masquerade = stoat.MessageMasquerade(
            name=sender_name,
            avatar=avatar_url,
            # The origin sender's name color (issue #74). Setting it needs the
            # bot's `manage_roles` permission in the channel; a send rejected
            # for it is retried uncolored below rather than lost.
            color=message.sender_color if self._color_forwarding else None,
        )
        # Re-upload the message's attachments as native Stoat files rather
        # than pasting their (often short-lived, signed) CDN URLs into the
        # text - see issue #39. Anything too large or unfetchable falls back
        # to an inlined URL below so it's not lost. A link-preview attachment
        # an /attachments prefer rule hands to Stoat is dropped here and its
        # link left for Stoat to unfurl (issue #164).
        content_markdown, attachments = await partition_link_preview_attachments(
            message.content_markdown,
            message.attachments,
            my_kind="stoat",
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
            chunks = chunk_content(content, _stoat_pkg._CONTENT_LIMIT)
        else:
            # A file-only message needs an empty content, not the zero-width
            # sentinel; keep the sentinel only when there's nothing to send.
            chunks = [""] if files else ["​"]
        ids: list[str] = []
        for index, chunk in enumerate(chunks):
            attach = files if files and index == len(chunks) - 1 else None
            # Stoat uploads take a bare (filename, data) pair - it has no
            # alt-text field, so the description is dropped (issue #188).
            attach_kw = {"attachments": [(f.filename, f.data) for f in attach]} if attach else {}
            # Only the first post of a split relay carries the reply - a
            # multi-chunk message shouldn't reply N times (issue #101).
            # mention=False so a relayed reply doesn't re-ping the original
            # author on every bridge hop; fail_if_not_exists=False so a
            # since-deleted counterpart doesn't fail the send outright (the
            # except block below still retries without it as a backstop).
            reply_kw = (
                {"replies": [stoat.Reply(reply_to_target_message_id, mention=False, fail_if_not_exists=False)]}
                if reply_to_target_message_id and index == 0
                else {}
            )
            logger.debug(
                "[stoat:%s] sending masqueraded message to channel %s as %r (avatar=%r, color=%r, "
                "files=%d, reply_to=%r): %r",
                self.connector_id,
                target_channel_id,
                masquerade.name,
                masquerade.avatar,
                masquerade.color,
                len(attach) if attach else 0,
                reply_to_target_message_id if reply_kw else None,
                chunk,
            )
            try:
                sent = await channel.send(chunk, masquerade=masquerade, **attach_kw, **reply_kw)
            except Exception as exc:
                if not ids:  # once something's posted, PartialRelayError keeps its ids
                    await self._raise_if_channel_gone(target_channel_id, exc)
                sent = None
                if reply_kw:
                    # A rejected reply shouldn't sink the whole relay - retry
                    # without it before falling through to the color-retry/
                    # give-up path below.
                    try:
                        sent = await channel.send(chunk, masquerade=masquerade, **attach_kw)
                    except Exception:
                        sent = None
                if sent is None:
                    if masquerade.color is None:
                        raise PartialRelayError(ids, exc) from exc
                    # The color is the only part of the masquerade that needs an
                    # elevated permission (`manage_roles`); if a send failed with
                    # one set, retry without it before giving up so a bot lacking
                    # that permission still relays (uncolored, this chunk and the
                    # rest of the split) instead of dropping every message. A
                    # failure that wasn't about the color just resurfaces from
                    # the retry, carrying the original error.
                    masquerade = stoat.MessageMasquerade(name=masquerade.name, avatar=masquerade.avatar)
                    try:
                        sent = await channel.send(chunk, masquerade=masquerade, **attach_kw)
                    except Exception:
                        raise PartialRelayError(ids, exc) from exc
                    logger.warning(
                        "[stoat:%s] masqueraded send into %s succeeded only after dropping the name "
                        "color - the bot likely lacks manage_roles there",
                        self.connector_id,
                        target_channel_id,
                    )
            logger.debug("[stoat:%s] masqueraded message sent, id=%s", self.connector_id, sent.id)
            ids.append(str(sent.id))
        # Best-effort, never fatal to the relay: keep a thread Category's
        # parent channel grouped at its top (see the sender method's docstring).
        await self._sender.group_parent_channel_with_threads(target_channel_id)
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
                target_kind="stoat",
                user_mappings=self._user_mappings,
                mentioned_users=mentioned_users,
            )
        if self._channel_mappings is not None:
            content = await rewrite_channel_mentions(
                content,
                origin_connector_id=origin_connector_id,
                target_connector_id=self.connector_id,
                target_kind="stoat",
                channel_mappings=self._channel_mappings,
                mentioned_channels=mentioned_channels,
            )
        if self._role_mappings is not None:
            content = await rewrite_role_mentions(
                content,
                origin_connector_id=origin_connector_id,
                target_connector_id=self.connector_id,
                target_kind="stoat",
                role_mappings=self._role_mappings,
                mentioned_roles=mentioned_roles,
            )
        if self._emoji_mappings is not None:
            content = await rewrite_emoji(
                content,
                origin_connector_id=origin_connector_id,
                target_connector_id=self.connector_id,
                target_kind="stoat",
                emoji_mappings=self._emoji_mappings,
                mentioned_emoji=mentioned_emoji,
            )
        # always, unlike the rewrites above: no mapping gates a mass ping
        return neutralize_mass_pings(content)

    async def edit_message(
        self, *, target_channel_id: str, target_message_ids: list[str], edit: StandardEdit
    ) -> None:
        """Re-render the edited text and patch every masqueraded post the
        original relay produced in this channel (Stoat lets the bot edit its
        own messages, masqueraded ones included). A relay split across N posts
        is matched chunk-for-post; a shortened edit blanks the leftover posts
        (zero-width space); an edit that grew past the existing posts drops the
        overflow. Best-effort: a post that's since been deleted, or an edit the
        server rejects, is skipped.

        A late link preview (`edit.new_attachments`, issue #207) is kept and
        its link stripped unless a rule prefers Stoat's own unfurl, like in
        `receive()`. `Message.edit` can't add files, so each one goes on the
        last post as a media-only `SendableEmbed` (stoat.py uploads the
        `(filename, bytes)` pair itself); that replaces the post's existing
        embeds - normally just Stoat's own unfurl of the link being stripped.
        If nothing is left to add the posts are left as is."""
        if not target_message_ids:
            return
        content_markdown = edit.new_content_markdown
        files: list = []
        undownloadable: list = []
        if edit.new_attachments:
            content_markdown, kept = await partition_link_preview_attachments(
                content_markdown,
                edit.new_attachments,
                my_kind="stoat",
                preferences=self._attachment_preferences,
            )
            files, undownloadable = await download_attachments(kept)
            if not files:
                return
        channel = self._sender.get_channel(target_channel_id, partial=True)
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
        chunks = chunk_content(content, _stoat_pkg._CONTENT_LIMIT) if content else []
        last = len(target_message_ids) - 1
        checked = False
        for index, message_id in enumerate(target_message_ids):
            body = chunks[index] if index < len(chunks) else "​"
            embeds_kw = (
                {"embeds": [stoat.SendableEmbed(media=(f.filename, f.data)) for f in files]}
                if files and index == last
                else {}
            )
            try:
                message = await channel.fetch_message(message_id)
                await message.edit(content=body, **embeds_kw)
            except Exception as exc:
                if not checked and isinstance(exc, stoat.NotFound):
                    checked = True
                    await self._raise_if_channel_gone(target_channel_id, exc)
                logger.warning(
                    "[stoat:%s] couldn't edit relayed message %s in channel %s",
                    self.connector_id,
                    message_id,
                    target_channel_id,
                )

    async def delete_message(self, *, target_channel_id: str, target_message_ids: list[str]) -> None:
        """Delete every masqueraded post the original relay produced in this
        channel (Stoat lets the bot delete its own messages, masqueraded ones
        included). Best-effort per id - a post that's already gone, or a
        delete the server rejects, is skipped rather than stopping the rest
        of the batch."""
        if not target_message_ids:
            return
        channel = self._sender.get_channel(target_channel_id, partial=True)
        checked = False
        for message_id in target_message_ids:
            try:
                message = await channel.fetch_message(message_id)
                await message.delete()
            except Exception as exc:
                if not checked and isinstance(exc, stoat.NotFound):
                    checked = True
                    await self._raise_if_channel_gone(target_channel_id, exc)
                logger.warning(
                    "[stoat:%s] couldn't delete relayed message %s in channel %s",
                    self.connector_id,
                    message_id,
                    target_channel_id,
                )

    async def add_reaction(self, *, target_channel_id: str, target_message_id: str, emoji: str | CustomEmoji) -> None:
        """Idempotent: skips the API call if the bridge bot has already
        reacted with this emoji on the target message (a second origin user
        reacting with the same emoji must not double-add)."""
        native = _to_stoat_emoji(emoji)
        if await self._bot_already_reacted(target_channel_id, target_message_id, native):
            return
        channel = self._sender.get_channel(target_channel_id, partial=True)
        try:
            message = await channel.fetch_message(target_message_id)
        except Exception as exc:
            await self._raise_if_channel_gone(target_channel_id, exc)
            return  # message gone, or we can't see it - best-effort
        await message.react(native)

    async def remove_reaction(
        self, *, target_channel_id: str, target_message_id: str, emoji: str | CustomEmoji
    ) -> None:
        """Idempotent: skips the API call if the bridge bot isn't currently
        reacting with this emoji. `message.unreact(emoji)` with no `user=`
        removes only the caller's (bot's) own reaction."""
        native = _to_stoat_emoji(emoji)
        already = await self._bot_already_reacted(target_channel_id, target_message_id, native)
        if already is False:
            return
        channel = self._sender.get_channel(target_channel_id, partial=True)
        try:
            message = await channel.fetch_message(target_message_id)
        except Exception as exc:
            await self._raise_if_channel_gone(target_channel_id, exc)
            return  # message gone, or we can't see it - best-effort
        await message.unreact(native)

    async def _raise_if_channel_gone(self, channel_id: str, exc: BaseException) -> None:
        """Raise `RelayTargetGoneError` if `exc` is a 404 because `channel_id`
        itself was deleted (issue #217), confirmed by one fresh fetch made only
        on this error path. A 404 for just the message, or any other failure,
        returns so the caller handles it as before."""
        if isinstance(exc, stoat.NotFound) and await self._sender.channel_deleted(channel_id):
            raise RelayTargetGoneError(f"Stoat channel {channel_id} was deleted") from exc

    async def _bot_already_reacted(
        self, channel_id: str, message_id: str, native_emoji: str
    ) -> bool | None:
        """True/False if the bot's own reaction with `native_emoji` could be
        determined from a fresh fetch of the message, None if it couldn't
        (fetch failed / unknown self id) - callers treat None as "act anyway"."""
        self_id = self._sender.self_id
        if self_id is None:
            return None
        try:
            message = await self._sender.get_channel(channel_id, partial=True).fetch_message(message_id)
        except Exception:
            return None
        reactions = getattr(message, "reactions", None)
        if not isinstance(reactions, dict):
            return None
        return self_id in {str(u) for u in reactions.get(native_emoji, ())}

    async def set_pinned(self, *, target_channel_id: str, target_message_id: str, pinned: bool) -> None:
        channel = self._sender.get_channel(target_channel_id, partial=True)
        try:
            message = await channel.fetch_message(target_message_id)
        except Exception as exc:
            await self._raise_if_channel_gone(target_channel_id, exc)
            return  # message gone, or we can't see it - best-effort
        if getattr(message, "pinned", None) == pinned:
            return  # already in the desired state - avoids a needless API call and echo
        try:
            if pinned:
                await message.pin()
            else:
                await message.unpin()
        except stoat.HTTPException:
            logger.warning(
                "[stoat:%s] couldn't %s message %s in channel %s",
                self.connector_id,
                "pin" if pinned else "unpin",
                target_message_id,
                target_channel_id,
            )

    async def delete_channel(self, *, target_channel_id: str) -> bool:
        """Delete the server channel. A channel that is already gone counts as
        deleted. A delete that Stoat rejects (missing permission) is logged and
        returns False."""
        try:
            channel = await self._sender.client.fetch_channel(target_channel_id)
            await channel.delete()
        except stoat.NotFound:
            return True
        except Exception:
            logger.exception("[stoat:%s] channel delete sync: delete of %s failed", self.connector_id, target_channel_id)
            return False
        return True

    async def rename_channel(self, *, target_channel_id: str, new_name: str) -> str | None:
        """Idempotent - returns the current name without an edit if the
        channel already has it (issue #152). Clips `new_name` to Stoat's
        32-char limit and returns the name actually applied, so the caller's
        own bookkeeping can match reality rather than assume the raw
        requested name took effect verbatim. Best-effort: an uncached
        channel (a bare `PartialMessageable` with no `.name`/`.edit`) or an
        edit Stoat rejects is logged and returns `None` rather than raising,
        matching `rename_role`'s stance."""
        channel = self._sender.get_channel(target_channel_id, partial=True)
        new_name = clip_name(new_name, 32)
        if getattr(channel, "name", None) == new_name:
            return new_name
        try:
            await channel.edit(name=new_name)
        except Exception:
            logger.exception(
                "[stoat:%s] channel rename sync: rename of %s failed", self.connector_id, target_channel_id
            )
            return None
        return new_name

    async def trigger_typing(self, *, target_channel_id: str) -> None:
        """Show a typing indicator in the channel, attributed to the bridge
        bot (Stoat masquerade doesn't extend to typing). Extends the linger
        deadline and, if no keep-alive loop is running for this channel,
        starts one that re-sends BeginTyping until the deadline, then ends
        it. Best-effort: a bad channel / transient error just stops the loop."""
        self._typing_until[target_channel_id] = time.monotonic() + self._TYPING_LINGER
        task = self._typing_tasks.get(target_channel_id)
        if task is not None and not task.done():
            return
        self._typing_tasks[target_channel_id] = asyncio.ensure_future(
            self._keep_typing(target_channel_id)
        )

    async def stop_typing(self, *, target_channel_id: str) -> None:
        """End the typing indicator now (the origin user stopped typing before
        sending). Cancels the keep-alive loop and sends a final EndTyping.
        Best-effort: a bad channel / transient error is swallowed."""
        self._typing_until.pop(target_channel_id, None)
        task = self._typing_tasks.pop(target_channel_id, None)
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except BaseException:
                pass
        try:
            channel = self._sender.get_channel(target_channel_id, partial=True)
            await channel.end_typing()
        except Exception:
            pass

    async def _keep_typing(self, channel_id: str) -> None:
        channel = self._sender.get_channel(channel_id, partial=True)
        try:
            while time.monotonic() < self._typing_until.get(channel_id, 0.0):
                await channel.begin_typing()
                await asyncio.sleep(self._TYPING_REFRESH)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.debug("[stoat:%s] typing keep-alive for channel %s failed", self.connector_id, channel_id)
        finally:
            self._typing_until.pop(channel_id, None)
            self._typing_tasks.pop(channel_id, None)
            try:
                await channel.end_typing()
            except Exception:
                pass

    async def create_emoji(self, emoji: CustomEmoji) -> CustomEmoji | None:
        # Stoat emoji names may only contain lowercase ASCII letters, digits
        # and underscores (1-32 chars) - sanitise whatever the source platform
        # allowed down to that.
        name = re.sub(r"[^a-z0-9_]", "_", emoji.name.lower())[:32].strip("_") or "emoji"
        try:
            server = self._sender.get_server(self._sender.server_id, partial=True)
            image_bytes = await _download(emoji.image_url)
            upload = stoat.Upload.emoji(image_bytes, filename=f"{name}.png")
            created = await server.create_server_emoji(name, image=upload)
        except (stoat.HTTPException, aiohttp.ClientError) as exc:
            logger.warning("[stoat:%s] couldn't create emoji %r: %s", self.connector_id, emoji.name, exc)
            return None  # e.g. emoji slots full, name taken, image too large, network failure - skip this platform
        return CustomEmoji(
            native_id=str(created.id),
            name=created.name,
            image_url=created.image.url(),
            animated=getattr(created, "animated", emoji.animated),
        )
