"""Reaction / emoji / role / channel-permission sync handlers for Discord.

The `_DiscordClient` gateway callbacks for member/role/channel/emoji/reaction
events land here, turning a native discord.py event into the bridge's
`Standard*` shape, plus the receiver-facing hooks the `RoleSyncCoordinator`
calls back in (`grant_role`, `rename_role`, `set_channel_role_permission`,
…). Composed into `DiscordSenderService`.
"""

from __future__ import annotations

import logging
import time

import discord

from stoat_discord_bridge.models import (
    CustomEmoji,
    StandardEmojiCreated,
    StandardEmojiDeleted,
    StandardMessage,
)
from stoat_discord_bridge.services.discord_service.formatting import (
    _MAPPED_DISCORD_PERM_ATTRS,
    _discord_reaction_matches,
    _to_standard_reaction,
)
from stoat_discord_bridge.services.role_sync import (
    discord_overwrite_to_neutral,
    neutral_to_discord_pair,
)

logger = logging.getLogger(__name__)


class DiscordSyncMixin:
    """Sync-event half of `DiscordSenderService`."""

    async def _handle_member_update(self, before: discord.Member, after: discord.Member) -> None:
        """A guild member changed - if their role set changed and a callback
        is wired, report (added, removed) role ids for role auto-grant. Needs
        the privileged members intent (see _DiscordClient.__init__)."""
        if self._on_member_roles_changed is None or after.guild.id != self._config.guild_id:
            return
        before_ids = {str(r.id) for r in before.roles}
        after_ids = {str(r.id) for r in after.roles}
        added = after_ids - before_ids
        removed = before_ids - after_ids
        if not added and not removed:
            return
        await self._on_member_roles_changed(self.connector_id, str(after.id), added, removed)

    async def _handle_voice_state_update(
        self, member: discord.Member, before: discord.VoiceState, after: discord.VoiceState
    ) -> None:
        """A member's voice-channel connection changed (join, leave, or move
        between channels) - pushed straight to `VoiceBridgeCoordinator.
        on_voice_presence` (issue #113); the coordinator itself decides
        whether either channel is part of a voice-bridgeable group. A move
        reports as a leave of the old channel followed by a join of the new
        one, so the coordinator's per-(group, connector) occupant sets never
        see a channel id that isn't its own."""
        if self._on_voice_presence is None:
            return
        if before.channel is not None and before.channel != after.channel:
            await self._on_voice_presence(
                self.connector_id, str(before.channel.id), str(member.id), present=False, is_bot=member.bot
            )
        if after.channel is not None and before.channel != after.channel:
            await self._on_voice_presence(
                self.connector_id, str(after.channel.id), str(member.id), present=True, is_bot=member.bot
            )
            if not member.bot and self._is_call_start(member, after.channel):
                await self._relay_call_started_notice(member, after.channel)

    def _is_call_start(self, member: discord.Member, channel: discord.abc.GuildChannel) -> bool:
        """Whether `member` just joined `channel` from an empty state - the
        first non-bot occupant, i.e. the one who "started the call" (issue
        #154). Excludes `member` from the occupancy count by id rather than
        assuming they're already reflected in `channel.members` by dispatch
        time - true for a real gateway event, but not guaranteed by every
        code path or test double, so checking it this way is correct
        either way."""
        return not any(not m.bot and m.id != member.id for m in channel.members)

    async def _relay_call_started_notice(
        self, member: discord.Member, channel: discord.abc.GuildChannel
    ) -> None:
        """Post a bot-authored "<user> started a call in <service>" notice
        when `member` starts a call (issue #154) - the Discord-origin
        counterpart of Stoat's own call_started system event. Discord has no
        system message of its own for a voice join to suppress (a join
        produces no text-channel message at all), so this is synthesized
        outright. The real user is embedded as a `<@id>` mention plus a
        `mentioned_users` entry (the same "system notification" shape used
        elsewhere, issue #152) so rewrite_mentions resolves it to a
        /link-user-linked identity on the target, or falls back to the
        plain display name carried here."""
        bot_user = self._client.user
        await self._on_message(
            StandardMessage(
                origin_connector_id=self.connector_id,
                origin_channel_id=str(channel.id),
                channel_name=getattr(channel, "name", str(channel.id)),
                sender_name=bot_user.display_name if bot_user is not None else "Bridge",
                sender_avatar_url=(
                    str(bot_user.display_avatar.url) if bot_user is not None and bot_user.display_avatar else None
                ),
                sender_user_id=str(bot_user.id) if bot_user is not None else "",
                content_markdown=f"<@{member.id}> started a call in {self._config.label}",
                # No natural per-event id exists for a voice join (unlike
                # Stoat's system-event message id) - a channel can start
                # fresh calls repeatedly, so a static per-channel id would
                # collide across occurrences in MessageSyncRepository's
                # insert_one-based bookkeeping.
                message_id=f"call-started:{channel.id}:{int(time.time() * 1000)}",
                mentioned_users={str(member.id): member.display_name},
            )
        )

    async def _handle_role_update(self, before: discord.Role, after: discord.Role) -> None:
        """A guild role changed - propagate a rename to linked copies."""
        if self._on_role_renamed is None or after.guild.id != self._config.guild_id:
            return
        if before.name == after.name:
            return
        await self._on_role_renamed(self.connector_id, str(after.id), after.name)

    async def _handle_role_delete(self, role: discord.Role) -> None:
        if self._on_role_deleted is None or role.guild.id != self._config.guild_id:
            return
        await self._on_role_deleted(self.connector_id, str(role.id))

    async def _handle_channel_update(
        self, before: discord.abc.GuildChannel, after: discord.abc.GuildChannel
    ) -> None:
        """A channel (or category) was edited - if a role's permission
        overwrite changed and the callback is wired, report the new
        override for permission mirroring. This event fires for many
        unrelated edits, so it diffs the overwrites and no-ops fast."""
        if self._on_channel_role_permission_changed is None or getattr(after, "guild", None) is None:
            return
        if after.guild.id != self._config.guild_id:
            return
        before_ov = {t: o for t, o in before.overwrites.items() if isinstance(t, discord.Role)}
        after_ov = {t: o for t, o in after.overwrites.items() if isinstance(t, discord.Role)}
        changed = set(before_ov) | set(after_ov)
        is_category = isinstance(after, discord.CategoryChannel)
        for role in changed:
            b = before_ov.get(role)
            a = after_ov.get(role)
            if b == a:
                continue
            allow, deny = (a.pair() if a is not None else discord.PermissionOverwrite().pair())
            override = discord_overwrite_to_neutral(allow, deny)
            await self._on_channel_role_permission_changed(
                self.connector_id, str(after.id), str(role.id), override, is_category=is_category
            )

    async def get_channel_role_permission(self, channel_id: str, role_id: str):
        guild = self._guild_or_none()
        if guild is None:
            return None
        try:
            channel = guild.get_channel(int(channel_id))
            role = guild.get_role(int(role_id))
        except ValueError:
            return None
        if channel is None or role is None:
            return None
        allow, deny = channel.overwrites_for(role).pair()
        return discord_overwrite_to_neutral(allow, deny)

    async def set_channel_role_permission(self, channel_id: str, role_id: str, override) -> None:
        """Idempotent - skips the API call if the overwrite already matches."""
        guild = self._guild_or_none()
        if guild is None:
            return
        try:
            channel = guild.get_channel(int(channel_id))
            role = guild.get_role(int(role_id))
        except ValueError:
            return
        if channel is None or role is None:
            return
        current = channel.overwrites_for(role)
        cur_allow, cur_deny = current.pair()
        if discord_overwrite_to_neutral(cur_allow, cur_deny) == override:
            return
        allow, deny = neutral_to_discord_pair(override, discord.Permissions)
        new = discord.PermissionOverwrite.from_pair(allow, deny)
        # keep every unmapped bit exactly as the current overwrite had it -
        # mirroring only ever touches the shared NEUTRAL_PERMISSIONS subset.
        for name, value in current:
            if name not in _MAPPED_DISCORD_PERM_ATTRS:
                setattr(new, name, value)
        try:
            await channel.set_permissions(role, overwrite=new, reason="bridge role permission sync")
        except Exception:
            logger.exception("[discord:%s] perm sync: set on channel %s role %s failed", self.connector_id, channel_id, role_id)

    async def rename_role(self, role_id: str, new_name: str) -> None:
        """Idempotent - skips the API call if the role already has that name,
        so the rename echo doesn't loop. Best-effort."""
        guild = self._guild_or_none()
        if guild is None:
            return
        try:
            role = guild.get_role(int(role_id))
        except ValueError:
            return
        if role is None or role.name == new_name:
            return
        try:
            await role.edit(name=new_name, reason="bridge role sync")
        except Exception:
            logger.exception("[discord:%s] role sync: rename of %s failed", self.connector_id, role_id)

    async def grant_role(self, user_id: str, role_id: str) -> None:
        """Idempotent - no-op (no API call) if the member already has the
        role, so the role-grant echo doesn't loop. Best-effort; logs and
        swallows failures (missing member/role, hierarchy, permissions)."""
        await self._edit_member_role(user_id, role_id, add=True)

    async def revoke_role(self, user_id: str, role_id: str) -> None:
        await self._edit_member_role(user_id, role_id, add=False)

    async def _edit_member_role(self, user_id: str, role_id: str, *, add: bool) -> None:
        guild = self._guild_or_none()
        if guild is None:
            return
        try:
            member = guild.get_member(int(user_id)) or await guild.fetch_member(int(user_id))
            role = guild.get_role(int(role_id))
        except Exception:
            logger.warning("[discord:%s] role sync: couldn't resolve member %s / role %s", self.connector_id, user_id, role_id)
            return
        if role is None or member is None:
            return
        has = role in member.roles
        if has == add:
            return
        try:
            if add:
                await member.add_roles(role, reason="bridge role sync")
            else:
                await member.remove_roles(role, reason="bridge role sync")
        except Exception:
            logger.exception("[discord:%s] role sync: %s role %s for %s failed", self.connector_id, "add" if add else "remove", role_id, user_id)

    async def _handle_channel_delete(self, guild_id: int | None, channel_id: int) -> None:
        """`on_guild_channel_delete` / `on_raw_thread_delete`: a channel or thread
        of this guild was deleted. Report it, so the bridge deletes the copies
        that it created from it. Best-effort: a failure is logged."""
        if self._on_channel_deleted is None or guild_id != self._config.guild_id:
            return
        try:
            await self._on_channel_deleted(self.connector_id, str(channel_id))
        except Exception:
            logger.exception("[discord:%s] channel delete sync for %s failed", self.connector_id, channel_id)

    async def _handle_channel_create(self, channel: discord.abc.GuildChannel) -> None:
        """A new channel appeared in this guild - if it landed inside a
        Category that's linked via /link-category, auto-sync it onto the
        other connectors' own linked Categories (CategoryLinker.sync_new_channel).
        No-op for a channel outside any Category, or one whose Category was
        never linked - see that method's own no-op behavior."""
        if self._category_linker is None or channel.guild.id != self._config.guild_id:
            return
        # A ForumChannel created inside a linked Category is auto-mirrored too
        # (issue #100). `sync_new_channel` -> `ChannelLinker.mirror_channel`
        # redirects it into the Category flow, so it lands as a *top-level*
        # Stoat Category (Stoat Categories don't nest), not a child of the
        # mirrored parent Category - an accepted limitation (see CLAUDE.md).
        if not isinstance(channel, (discord.TextChannel, discord.VoiceChannel, discord.ForumChannel)):
            return
        category = getattr(channel, "category", None)
        if category is None:
            return
        try:
            await self._category_linker.sync_new_channel(
                local_connector=self.connector_id,
                local_category_id=str(category.id),
                channel_id=str(channel.id),
                channel_name=channel.name,
            )
        except Exception:
            logger.exception("[discord:%s] failed to auto-sync new channel %s", self.connector_id, channel.id)

    async def _handle_raw_reaction(self, payload: discord.RawReactionActionEvent, *, added: bool) -> None:
        if self._on_reaction is None or payload.guild_id != self._config.guild_id:
            return
        if payload.user_id == getattr(self._client.user, "id", None):
            return  # the bridge's own mirrored reaction landing back here - drop it, don't re-relay
        if self._is_other_bot(payload) and not await self._bot_is_whitelisted(str(payload.user_id)):
            return
        count = await self._reactor_count(payload)
        await self._on_reaction(_to_standard_reaction(payload, self.connector_id, added=added, reactor_count=count))

    async def _reactor_count(self, payload: discord.RawReactionActionEvent) -> int | None:
        """How many users hold `payload.emoji` on the message after this
        event. `RawReactionActionEvent` doesn't carry it, so fetch the
        message; a fetch failure returns None and the coordinator acts
        best-effort."""
        try:
            channel = self._client.get_channel(payload.channel_id) or await self._client.fetch_channel(
                payload.channel_id
            )
            message = await channel.fetch_message(payload.message_id)
        except Exception:
            return None
        for reaction in message.reactions:
            if _discord_reaction_matches(reaction.emoji, payload.emoji):
                return reaction.count
        return 0

    def _is_other_bot(self, payload: discord.RawReactionActionEvent) -> bool:
        # `payload.member` is only ever populated for REACTION_ADD - discord.py
        # leaves it None for REACTION_REMOVE - so that check alone silently
        # never filters bot reaction removals. Fall back to the client's user
        # cache there; best-effort (a cache miss lets the removal through),
        # but still symmetric with the add path in the common case.
        if payload.member is not None:
            return payload.member.bot
        user = self._client.get_user(payload.user_id)
        return user is not None and user.bot

    async def _handle_guild_emojis_update(
        self, guild: discord.Guild, before: "list[discord.Emoji]", after: "list[discord.Emoji]"
    ) -> None:
        if guild.id != self._config.guild_id:
            return
        before_by_id = {e.id: e for e in before}
        after_ids = {e.id for e in after}

        if self._on_emoji_created is not None:
            for emoji in after:
                if emoji.id in before_by_id:
                    continue
                if emoji.user is not None and emoji.user.bot:
                    continue  # the bridge's own mirrored emoji landing back here - drop it, don't re-mirror
                await self._on_emoji_created(
                    StandardEmojiCreated(
                        origin_connector_id=self.connector_id,
                        emoji=CustomEmoji(
                            native_id=str(emoji.id), name=emoji.name, image_url=str(emoji.url), animated=emoji.animated
                        ),
                    )
                )

        if self._on_emoji_deleted is not None:
            for emoji in before:
                if emoji.id in after_ids:
                    continue
                await self._on_emoji_deleted(
                    StandardEmojiDeleted(origin_connector_id=self.connector_id, native_id=str(emoji.id))
                )

        if self._on_emoji_renamed is not None:
            for emoji in after:
                previous = before_by_id.get(emoji.id)
                if previous is None or previous.name == emoji.name:
                    continue
                await self._on_emoji_renamed(self.connector_id, str(emoji.id), emoji.name)
