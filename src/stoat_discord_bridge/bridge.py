"""Wires each connector's sender service (listens, emits StandardMessages) to
every other connector's receiver service (posts into that platform), and
records what got relayed where via MongoDB for sync tracking.

Nothing links automatically: `ChannelMappingRepository` rows only come from
the `/link channel` and `/mirror channel` admin commands (see the
admin_commands package and each services/*.py module's command handler).
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import TYPE_CHECKING

from stoat_discord_bridge.admin_commands import (
    BotWhitelistManager,
    CategoryLinker,
    ChannelLinker,
    ConnectorInfo,
    EmoteLinker,
    MirrorGuard,
    RoleLinker,
    UserLinker,
    entity_gone,
)
from stoat_discord_bridge.config import BridgeConfig
from stoat_discord_bridge.health_server import start_health_server
from stoat_discord_bridge.models import (
    CustomEmoji,
    StandardDelete,
    StandardEdit,
    StandardEmojiCreated,
    StandardEmojiDeleted,
    StandardMessage,
    StandardPin,
    StandardReaction,
    StandardTyping,
)
from stoat_discord_bridge.services.base import (
    PartialRelayError,
    ReceiverService,
    RelayTargetGoneError,
    UnsupportedRelayTargetError,
)
from stoat_discord_bridge.services.discord_service import (
    DiscordReceiverService,
    DiscordSenderService,
)
from stoat_discord_bridge.services.discord_service.voice import DiscordVoiceConnector
from stoat_discord_bridge.services.irc_service import (
    IrcReceiverService,
    IrcSenderService,
)
from stoat_discord_bridge.services.irc_service.formatting import RFC_CHANNEL_NAME_LIMIT
from stoat_discord_bridge.services.stoat_service import (
    StoatReceiverService,
    StoatSenderService,
)
from stoat_discord_bridge.services.stoat_service.voice import StoatVoiceConnector
from stoat_discord_bridge.services.voice import VoiceBridgeCoordinator, VoiceConnector
from stoat_discord_bridge.status import HealthTracker
from stoat_discord_bridge.storage.bot_whitelist import BotWhitelistRepository
from stoat_discord_bridge.storage.category_mappings import CategoryMappingRepository, ThreadCategoryRepository
from stoat_discord_bridge.storage.channel_mappings import (
    ChannelMapping,
    ChannelMappingRepository,
)
from stoat_discord_bridge.storage.emoji_mappings import EmojiMappingRepository, EmojiRef
from stoat_discord_bridge.storage.message_sync import MessageRef, MessageSyncRepository
from stoat_discord_bridge.storage.mongo import MongoStore
from stoat_discord_bridge.storage.role_mappings import RoleMapping, RoleMappingRepository
from stoat_discord_bridge.storage.user_mappings import UserMappingRepository

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from stoat_discord_bridge.services.role_sync import RolePermissionOverride

logger = logging.getLogger(__name__)

_PIN_SUPPRESS_TTL = 10.0
_EDIT_SUPPRESS_TTL = 10.0
# Pause between each history-backfill relay (issue #122), on top of (not
# instead of) each connector's own HTTP-level rate-limit handling - keeps a
# large backfill from front-loading a burst of create-message calls.
_HISTORY_BACKFILL_PACING = 0.35
_DELETE_SUPPRESS_TTL = _EDIT_SUPPRESS_TTL
_CHANNEL_RENAME_SUPPRESS_TTL = 10.0
_CHANNEL_DELETE_SUPPRESS_TTL = 10.0
_EMOJI_RENAME_SUPPRESS_TTL = 10.0
# How long an edit waits for its origin message's relay to finish before
# giving up (issue #207) - covers re-uploading a large attachment.
_RELAY_WAIT_TIMEOUT = 30.0


class BridgeCoordinator:
    """Routes an incoming StandardMessage to every other connector's channel
    mapped into the same bridge group, via that connector's ReceiverService."""

    def __init__(
        self,
        channel_mappings: ChannelMappingRepository,
        message_sync: MessageSyncRepository,
        emoji_mappings: EmojiMappingRepository,
        health: HealthTracker,
        connectors: dict[str, ConnectorInfo] | None = None,
    ) -> None:
        self._receivers: dict[str, ReceiverService] = {}
        self._channel_mappings = channel_mappings
        self._message_sync = message_sync
        self._emoji_mappings = emoji_mappings
        self._health = health
        # The shared ConnectorInfo hooks, for dropping links to entities
        # deleted on their platform (issue #217).
        self._connectors = connectors if connectors is not None else {}
        # A ~10s record of pin writes we just issued, keyed
        # (connector_id, channel_id, message_id, pinned), so the pin/unpin
        # event our own set_pinned() triggers is dropped rather than fanned
        # back out - same two-layer loop guard (idempotent hook + short-TTL
        # record) RoleSyncCoordinator uses.
        self._recent_pins: dict[tuple[str, str, str, bool], float] = {}
        # A ~10s record of edit writes we just issued, keyed
        # (connector_id, channel_id, message_id), so the message-update event
        # our own edit_message() triggers is dropped rather than fanned back
        # out. Same two-layer loop guard the pin/role sync use - the bot-author
        # filter in each sender's edit handler is the first layer, this the
        # backstop for when the echoed event arrives without a resolvable author.
        self._recent_edits: dict[tuple[str, str, str], float] = {}
        # A ~10s record of delete writes we just issued, keyed
        # (connector_id, channel_id, message_id), so the resulting delete
        # event echoing back from that connector is dropped rather than
        # (harmlessly, but noisily) re-processed. Same two-layer loop guard
        # as edit/pin sync.
        self._recent_deletes: dict[tuple[str, str, str], float] = {}
        # A ~10s record of channel-rename writes we just issued, keyed
        # (connector_id, channel_id, new_name), so the resulting rename event
        # echoing back from that connector is dropped rather than fanned back
        # out - same two-layer loop guard pin/edit/delete sync use (issue #152).
        self._recent_channel_renames: dict[tuple[str, str, str], float] = {}
        self._recent_channel_deletes: dict[tuple[str, str], float] = {}
        # Same echo guard for emote renames, keyed (connector_id, emoji_id,
        # applied_name) (issue #175).
        self._recent_emoji_renames: dict[tuple[str, str, str], float] = {}
        # Origin messages still being relayed, keyed (connector_id,
        # channel_id, message_id); set once the relay is recorded, so an edit
        # that arrives first can wait for it (issue #207).
        self._relays_in_flight: dict[tuple[str, str, str], asyncio.Event] = {}

    def register_receiver(self, receiver: ReceiverService) -> None:
        """Every bridged connector's receiver must be registered before any
        sender's start() begins emitting messages into handle_incoming()."""
        self._receivers[receiver.connector_id] = receiver

    async def handle_incoming(self, message: StandardMessage) -> None:
        key = (message.origin_connector_id, message.origin_channel_id, message.message_id)
        done = self._relays_in_flight[key] = asyncio.Event()
        try:
            await self._relay_incoming(message)
        finally:
            done.set()
            if self._relays_in_flight.get(key) is done:
                del self._relays_in_flight[key]

    async def _relay_incoming(self, message: StandardMessage) -> None:
        bridge_group = await self._channel_mappings.get_bridge_group(
            message.origin_connector_id, message.origin_channel_id
        )
        if bridge_group is None:
            return  # this channel isn't bridged

        targets = await self._channel_mappings.get_mapped_channels(bridge_group)
        per_target = await asyncio.gather(
            *(
                self._relay_to(message, target)
                for target in targets
                if target.connector_id != message.origin_connector_id
            )
        )
        relayed = [ref for refs in per_target for ref in refs]

        if relayed:
            origin = MessageRef(
                connector_id=message.origin_connector_id,
                channel_id=message.origin_channel_id,
                message_id=message.message_id,
            )
            await self._message_sync.record(bridge_group, origin, relayed)

    async def _relay_to(self, message: StandardMessage, target: ChannelMapping) -> list[MessageRef]:
        receiver = self._receivers.get(target.connector_id)
        if receiver is None:
            logger.warning("no receiver registered for %s, dropping relay", target.connector_id)
            return []
        reply_to_target_message_id = await self._resolve_reply_target(message, target)
        try:
            native_ids = await receiver.receive(
                message,
                target_channel_id=target.channel_id,
                reply_to_target_message_id=reply_to_target_message_id,
            )
        except PartialRelayError as exc:
            logger.warning(
                "relay from %s to %s partially failed: %s",
                message.origin_connector_id,
                target.connector_id,
                exc.cause,
                exc_info=exc.cause,
            )
            self._health.record_error(target.connector_id)
            native_ids = exc.partial_ids
        except UnsupportedRelayTargetError as exc:
            # A misconfigured link (e.g. a Discord forum channel) - never going
            # to succeed, so log a single concise line rather than a traceback
            # per relayed message (issue #69).
            logger.warning(
                "relay from %s to %s dropped: %s",
                message.origin_connector_id,
                target.connector_id,
                exc,
            )
            self._health.record_error(target.connector_id)
            return []
        except RelayTargetGoneError as exc:
            self._health.record_error(target.connector_id)
            await self._drop_gone_channel(target.connector_id, target.channel_id, exc)
            return []
        except Exception:
            logger.exception("relay from %s to %s failed", message.origin_connector_id, target.connector_id)
            self._health.record_error(target.connector_id)
            return []
        else:
            self._health.record_success(target.connector_id)
            logger.debug(
                "relayed message %s from %s to %s (channel %s)",
                message.message_id,
                message.origin_connector_id,
                target.connector_id,
                target.channel_id,
            )
        return [
            MessageRef(connector_id=target.connector_id, channel_id=target.channel_id, message_id=native_id)
            for native_id in native_ids
        ]

    async def _drop_gone_channel(self, connector_id: str, channel_id: str, exc: RelayTargetGoneError) -> None:
        """Drop the link to a channel deleted on its platform without
        `/unlink` (issue #217), so later messages don't fail the same way. A
        group left with one member is dissolved, like `/unlink channel` does,
        and the survivor told (IRC PARTs). The group is re-read after the
        delete so two targets gone in the same fan-out still dissolve it."""
        logger.warning("%s channel %s was deleted - dropping its stale link (%s)", connector_id, channel_id, exc)
        await self._forget_channel(connector_id, channel_id)

    async def _forget_channel(self, connector_id: str, channel_id: str) -> None:
        """Remove a deleted channel's mapping. Dissolve the group if one member
        is left, and tell that member."""
        bridge_group = await self._channel_mappings.get_bridge_group(connector_id, channel_id)
        if bridge_group is None:
            return  # already dropped
        mapped = await self._channel_mappings.get_mapped_channels(bridge_group)
        gone = next((m for m in mapped if (m.connector_id, m.channel_id) == (connector_id, channel_id)), None)
        if gone is None:
            return
        await self._channel_mappings.delete_mapping(connector_id, channel_id)
        survivors = await self._channel_mappings.get_mapped_channels(bridge_group)
        if len(survivors) > 1:
            return
        info = self._connectors.get(connector_id)
        unlinked_from = f"{info.label if info else connector_id} '{gone.channel_name}'"
        for m in survivors:
            await self._channel_mappings.delete_mapping(m.connector_id, m.channel_id)
            survivor_info = self._connectors.get(m.connector_id)
            if survivor_info is not None and survivor_info.on_channel_unlinked is not None:
                try:
                    await survivor_info.on_channel_unlinked(m.channel_id, unlinked_from)
                except Exception:
                    logger.exception("on_channel_unlinked(%s) failed on %s", m.channel_id, m.connector_id)

    async def _resolve_reply_target(self, message: StandardMessage, target: ChannelMapping) -> str | None:
        """Resolve `message.reply_to_message_id` (the origin connector's own
        id of the replied-to message) to `target`'s counterpart id, via
        `MessageSyncRepository`. None if the message isn't a reply, or the
        replied-to message was never relayed to `target` (not bridged at the
        time, sent before the bridge existed, or itself still unsynced) -
        both expected, not errors (issue #101)."""
        if message.reply_to_message_id is None:
            return None
        group = await self._message_sync.find_group(
            message.origin_connector_id, message.origin_channel_id, message.reply_to_message_id
        )
        if group is None:
            return None
        for ref in group:
            if ref.connector_id == target.connector_id and ref.channel_id == target.channel_id:
                return ref.message_id
        return None

    async def backfill_history(
        self,
        *,
        fetch_history: Callable[..., Awaitable[list[StandardMessage]]],
        source_channel_id: str,
        destination_connector: str,
        destination_channel_id: str,
        limit: int | None,
        include_relayed: bool = False,
    ) -> str:
        """`/mirror channel with history`'s (issue #122) orchestration step:
        fetch `source_channel_id`'s history via `fetch_history` (already
        oldest-first `StandardMessage`s) and relay each one, in order, onto
        `destination_channel_id` on `destination_connector` -
        `ChannelLinker.mirror_channel` calls this once its own create/link
        logic has already run, since the linker itself has no reference to
        receivers, only `ConnectorInfo` hooks.

        Deliberately never `handle_incoming`: that fans a message out to
        every member of a bridge group, but a history replay for a
        freshly-linked pair must land on the *one new* destination only - if
        the source channel already had other bridge members before this
        `with history` mirror ran, fanning out would re-post the whole
        backfill into those pre-existing links too. Sequential (not
        `asyncio.gather`), with a small pacing delay between sends on top of
        (not instead of) each connector's own HTTP-level rate-limit handling,
        so a large backfill doesn't front-load a burst of requests. Backfilled
        messages aren't recorded in `MessageSyncRepository`, so an edit/
        reaction/pin on one of them won't sync forward - a known v1
        limitation (issue #122), not an oversight.

        Best-effort per message: a `PartialRelayError` (some posts of a split
        message got through) or any other raising `receive()` just counts as
        skipped, matching `_relay_to`'s own tolerance for one bad message.
        Stops early on `UnsupportedRelayTargetError` - a structurally broken
        target (e.g. a Discord forum channel) fails identically on every
        remaining message, so there's no point retrying the rest one at a
        time - and reports how much got through before that.

        `include_relayed` (issue #161's `/import` / `/export`) asks
        `fetch_history` for the *full* history, including posts the bridge
        relayed into the source channel and posts from bots. Only passed on
        when set, so a `fetch_history` that predates it still works for
        `/mirror channel with history`. The single-destination rule above is
        what keeps a transfer from echoing across the destination's own
        linked channels: every post it makes is the bridge's own (webhook /
        masquerade / bridge nick), which each sender's loop guard drops."""
        receiver = self._receivers.get(destination_connector)
        if receiver is None:
            logger.warning("history backfill: no receiver registered for %s", destination_connector)
            return f"no receiver registered for {destination_connector} - nothing backfilled."
        try:
            if include_relayed:
                messages = await fetch_history(source_channel_id, limit, include_relayed=True)
            else:
                messages = await fetch_history(source_channel_id, limit)
        except Exception:
            logger.exception("history backfill: fetching channel %s failed", source_channel_id)
            return "history backfill failed while fetching the source channel's history."
        if not messages:
            return "No history to preserve."
        relayed = 0
        partial = 0
        skipped = 0
        for index, message in enumerate(messages):
            if index:
                await asyncio.sleep(_HISTORY_BACKFILL_PACING)
            try:
                await receiver.receive(message, target_channel_id=destination_channel_id)
            except PartialRelayError:
                # Some (not all) of a split message's posts got through -
                # counted separately from a full success, not folded into it.
                partial += 1
            except (UnsupportedRelayTargetError, RelayTargetGoneError) as exc:
                logger.warning("history backfill to %s dropped: %s", destination_connector, exc)
                return (
                    f"history backfill stopped after {relayed} message(s): "
                    f"{destination_connector} can't receive relays there."
                )
            except Exception:
                logger.exception("history backfill: relaying a message to %s failed", destination_connector)
                skipped += 1
            else:
                relayed += 1
        summary = f"history backfill: relayed {relayed} message(s)"
        if partial:
            summary += f", {partial} partially relayed"
        if skipped:
            summary += f", {skipped} skipped"
        return summary + "."

    async def handle_typing(self, typing: StandardTyping) -> None:
        """Relay a "someone is typing" / "stopped typing" indicator onto every
        other connector's channel mapped into the same bridge group.
        Fire-and-forget: nothing is recorded and no echo guard is needed - the
        bridge posts via webhook/masquerade, which don't themselves emit typing
        events, and each sender already drops typing from its own bot user. A
        `typing.active == False` event (an explicit stop, Stoat only) routes to
        `stop_typing` instead of `trigger_typing`. Silently does nothing if the
        origin channel isn't bridged or a target doesn't advertise
        `supports_typing` (IRC)."""
        bridge_group = await self._channel_mappings.get_bridge_group(
            typing.origin_connector_id, typing.origin_channel_id
        )
        if bridge_group is None:
            return  # this channel isn't bridged

        targets = await self._channel_mappings.get_mapped_channels(bridge_group)
        for target in targets:
            if target.connector_id == typing.origin_connector_id:
                continue
            receiver = self._receivers.get(target.connector_id)
            if receiver is None or not receiver.supports_typing:
                continue
            try:
                if typing.active:
                    await receiver.trigger_typing(target_channel_id=target.channel_id)
                else:
                    await receiver.stop_typing(target_channel_id=target.channel_id)
            except Exception:
                logger.exception(
                    "typing relay from %s to %s failed", typing.origin_connector_id, target.connector_id
                )

    async def handle_reaction(self, reaction: StandardReaction) -> None:
        """Relay a reaction add/remove onto every other connector's copy of
        the same message, translating custom emoji IDs along the way.
        Silently does nothing if the message was never bridged, or a given
        target never got a matching copy of the emoji - both are expected,
        not error conditions."""
        group = await self._message_sync.find_group(
            reaction.origin_connector_id, reaction.origin_channel_id, reaction.origin_message_id
        )
        if group is None:
            return  # this message isn't tracked as bridged

        if reaction.added and reaction.origin_reactor_count is not None and reaction.origin_reactor_count > 1:
            return  # someone already reacted with this on the origin - the bridge mirrored it then
        if not reaction.added and reaction.origin_reactor_count:
            return  # other origin users still hold this reaction - keep the mirror until the last one goes

        for ref in group:
            if ref.connector_id == reaction.origin_connector_id:
                continue
            receiver = self._receivers.get(ref.connector_id)
            if receiver is None or not receiver.supports_reactions:
                continue
            emoji = await self._translate_emoji(reaction.origin_connector_id, reaction.emoji, ref.connector_id)
            if emoji is None:
                continue  # custom emoji missing on this connector - ignore per spec
            try:
                if reaction.added:
                    await receiver.add_reaction(
                        target_channel_id=ref.channel_id, target_message_id=ref.message_id, emoji=emoji
                    )
                else:
                    await receiver.remove_reaction(
                        target_channel_id=ref.channel_id, target_message_id=ref.message_id, emoji=emoji
                    )
            except RelayTargetGoneError as exc:
                await self._drop_gone_channel(ref.connector_id, ref.channel_id, exc)
            except Exception:
                logger.exception("reaction relay from %s to %s failed", reaction.origin_connector_id, ref.connector_id)

    async def handle_pin(self, pin: StandardPin) -> None:
        """Relay a pin/unpin onto every other connector's copy of the same
        message - but only when it was performed on the sync group's
        recorded *origin*; a pin/unpin on a relayed copy stays local to that
        platform and isn't mirrored back to the origin or across to other
        copies (issue #134). Silently does nothing if the message was never
        bridged, was itself a relayed copy, or a target connector doesn't
        advertise `supports_pins` (IRC) - all expected, not errors.
        Loop-safe: a `set_pinned` we issued is recorded briefly so the
        resulting echo event is dropped here."""
        now = time.monotonic()
        self._recent_pins = {k: v for k, v in self._recent_pins.items() if now - v < _PIN_SUPPRESS_TTL}
        if (
            self._recent_pins.pop(
                (pin.origin_connector_id, pin.origin_channel_id, pin.origin_message_id, pin.pinned), None
            )
            is not None
        ):
            return  # our own write echoing back

        group = await self._message_sync.find_group_if_origin(
            pin.origin_connector_id, pin.origin_channel_id, pin.origin_message_id
        )
        if group is None:
            return  # untracked, or this was a relayed copy rather than the origin

        for ref in group:
            if ref.connector_id == pin.origin_connector_id:
                continue
            receiver = self._receivers.get(ref.connector_id)
            if receiver is None or not receiver.supports_pins:
                continue
            self._recent_pins[(ref.connector_id, ref.channel_id, ref.message_id, pin.pinned)] = time.monotonic()
            try:
                await receiver.set_pinned(
                    target_channel_id=ref.channel_id, target_message_id=ref.message_id, pinned=pin.pinned
                )
            except RelayTargetGoneError as exc:
                await self._drop_gone_channel(ref.connector_id, ref.channel_id, exc)
            except Exception:
                logger.exception("pin relay from %s to %s failed", pin.origin_connector_id, ref.connector_id)

    async def handle_edit(self, edit: StandardEdit) -> None:
        """Relay a message content edit onto every other connector's copy of
        the same message. Silently does nothing if the message was never
        bridged, or a target connector doesn't advertise `supports_edits`
        (IRC) - both are expected, not errors. Loop-safe: an `edit_message`
        we issued is recorded briefly so the resulting message-update echo is
        dropped here."""
        now = time.monotonic()
        self._recent_edits = {k: v for k, v in self._recent_edits.items() if now - v < _EDIT_SUPPRESS_TTL}
        if (
            self._recent_edits.pop(
                (edit.origin_connector_id, edit.origin_channel_id, edit.origin_message_id), None
            )
            is not None
        ):
            return  # our own edit echoing back

        # An update that lands while the original is still relaying (a late
        # link-preview unfurl, issue #207) would otherwise find no group yet.
        in_flight = self._relays_in_flight.get(
            (edit.origin_connector_id, edit.origin_channel_id, edit.origin_message_id)
        )
        if in_flight is not None:
            try:
                await asyncio.wait_for(in_flight.wait(), _RELAY_WAIT_TIMEOUT)
            except asyncio.TimeoutError:
                pass

        group = await self._message_sync.find_group(
            edit.origin_connector_id, edit.origin_channel_id, edit.origin_message_id
        )
        if group is None:
            return  # this message isn't tracked as bridged

        # A relay may have been split into several native posts in one channel;
        # collect them per (connector, channel) in the order they were posted.
        by_channel: dict[tuple[str, str], list[str]] = {}
        for ref in group:
            if ref.connector_id == edit.origin_connector_id:
                continue
            by_channel.setdefault((ref.connector_id, ref.channel_id), []).append(ref.message_id)

        for (connector_id, channel_id), message_ids in by_channel.items():
            receiver = self._receivers.get(connector_id)
            if receiver is None or not receiver.supports_edits:
                continue
            for message_id in message_ids:
                self._recent_edits[(connector_id, channel_id, message_id)] = time.monotonic()
            try:
                await receiver.edit_message(
                    target_channel_id=channel_id, target_message_ids=message_ids, edit=edit
                )
            except UnsupportedRelayTargetError as exc:
                logger.warning(
                    "edit relay from %s to %s dropped: %s", edit.origin_connector_id, connector_id, exc
                )
            except RelayTargetGoneError as exc:
                await self._drop_gone_channel(connector_id, channel_id, exc)
            except Exception:
                logger.exception("edit relay from %s to %s failed", edit.origin_connector_id, connector_id)

    async def handle_delete(self, delete: StandardDelete) -> None:
        """Relay a message deletion onto every other connector's copy of the
        same message - but only when it was reported for the sync group's
        recorded *origin*; a delete of a relayed copy (e.g. a moderator
        deleting the bridge's own post) must not cascade back to the source
        or other mirrors. Silently does nothing if the message was never
        bridged, was itself a relayed copy, or a target connector doesn't
        advertise `supports_deletes` (IRC) - all expected, not errors.
        Loop-safe: a `delete_message` we issued is recorded briefly so the
        resulting delete echo is dropped here."""
        now = time.monotonic()
        self._recent_deletes = {k: v for k, v in self._recent_deletes.items() if now - v < _DELETE_SUPPRESS_TTL}
        if (
            self._recent_deletes.pop(
                (delete.origin_connector_id, delete.origin_channel_id, delete.origin_message_id), None
            )
            is not None
        ):
            return  # our own delete echoing back

        group = await self._message_sync.find_group_if_origin(
            delete.origin_connector_id, delete.origin_channel_id, delete.origin_message_id
        )
        if group is None:
            return  # untracked, or this was a relayed copy rather than the origin

        # A relay may have been split into several native posts in one channel;
        # collect them per (connector, channel) in the order they were posted.
        by_channel: dict[tuple[str, str], list[str]] = {}
        for ref in group[1:]:  # skip the origin itself
            by_channel.setdefault((ref.connector_id, ref.channel_id), []).append(ref.message_id)

        for (connector_id, channel_id), message_ids in by_channel.items():
            receiver = self._receivers.get(connector_id)
            if receiver is None or not receiver.supports_deletes:
                continue
            for message_id in message_ids:
                self._recent_deletes[(connector_id, channel_id, message_id)] = time.monotonic()
            try:
                await receiver.delete_message(target_channel_id=channel_id, target_message_ids=message_ids)
            except UnsupportedRelayTargetError as exc:
                logger.warning(
                    "delete relay from %s to %s dropped: %s", delete.origin_connector_id, connector_id, exc
                )
            except RelayTargetGoneError as exc:
                await self._drop_gone_channel(connector_id, channel_id, exc)
            except Exception:
                logger.exception("delete relay from %s to %s failed", delete.origin_connector_id, connector_id)

    async def handle_channel_deleted(self, origin_connector_id: str, channel_id: str) -> None:
        """A channel or thread was deleted on `origin_connector_id`. Delete
        every copy that the bridge created from it (`/mirror channel`), then
        the copies of those copies. A channel that was only linked with
        `/link channel`, or that already existed when it was mirrored, is
        never deleted. Deleting a copy never deletes its origin. A connector
        that cannot delete channels (IRC) keeps its copy linked or, if it is
        the last member, unlinked. Best-effort: a failed delete is logged.
        Loop-safe: each delete that the bridge issues is recorded for a short
        time, so the delete event that echoes back is dropped."""
        now = time.monotonic()
        self._recent_channel_deletes = {
            k: v for k, v in self._recent_channel_deletes.items() if now - v < _CHANNEL_DELETE_SUPPRESS_TTL
        }
        if self._recent_channel_deletes.pop((origin_connector_id, channel_id), None) is not None:
            return  # our own delete echoing back
        pending = [(origin_connector_id, channel_id)]
        seen = set(pending)
        deleted_copies: list[tuple[str, str]] = []
        while pending:
            connector_id, source_id = pending.pop()
            for copy in await self._channel_mappings.get_copies_of(connector_id, source_id):
                key = (copy.connector_id, copy.channel_id)
                if key in seen:
                    continue
                seen.add(key)
                receiver = self._receivers.get(copy.connector_id)
                if receiver is None or not receiver.supports_channel_delete:
                    continue
                self._recent_channel_deletes[key] = time.monotonic()
                try:
                    deleted = await receiver.delete_channel(target_channel_id=copy.channel_id)
                except Exception:
                    logger.exception("channel delete from %s to %s failed", origin_connector_id, copy.connector_id)
                    deleted = False
                if not deleted:
                    self._recent_channel_deletes.pop(key, None)
                    continue
                pending.append(key)
                deleted_copies.append(key)
        # Every deleted channel leaves its group. Forget the copies first, so
        # the last survivor, if any, is told once.
        for connector_id, deleted_id in deleted_copies:
            await self._forget_channel(connector_id, deleted_id)
        await self._forget_channel(origin_connector_id, channel_id)

    async def handle_channel_renamed(self, origin_connector_id: str, channel_id: str, new_name: str) -> None:
        """A channel was renamed on `origin_connector_id` (issue #152 -
        currently Discord threads/forum posts only). If it's bridged, rename
        every other connector's mapped copy to match and refresh the stored
        `channel_name` - but only to whatever `rename_channel` reports it
        actually applied there (which may be a clipped/truncated version of
        `new_name` - each connector has its own name-length limit), and only
        once that connector's own rename actually succeeds (or for the
        origin itself, which already renamed natively to the real `new_name`
        before this ran): a connector whose receiver doesn't advertise
        `supports_channel_rename` (IRC - a channel's id there *is* its name,
        so an in-place rename isn't meaningful) never gets a `rename_channel`
        call and keeps its stored name untouched rather than the DB claiming
        a rename that never happened there; likewise a `rename_channel` that
        returns `None` (or raises, as a defensive backstop) leaves the stored
        name as the old value, so a later rename to the same name isn't
        skipped as a no-op - it retries instead of silently masking the
        earlier failure. No-op if the channel isn't bridged. Loop-safe: a
        `rename_channel` write we issued is recorded (keyed by the name it
        actually applied, so a future echo carrying that same clipped name
        matches) only once it succeeds, so a failed attempt never leaves a
        stale suppress entry that could wrongly drop a later genuine rename -
        same two-layer guard pin/edit/delete sync use (idempotent hook +
        short-TTL record)."""
        now = time.monotonic()
        self._recent_channel_renames = {
            k: v for k, v in self._recent_channel_renames.items() if now - v < _CHANNEL_RENAME_SUPPRESS_TTL
        }
        if self._recent_channel_renames.pop((origin_connector_id, channel_id, new_name), None) is not None:
            return  # our own rename echoing back
        bridge_group = await self._channel_mappings.get_bridge_group(origin_connector_id, channel_id)
        if bridge_group is None:
            return
        mapped = await self._channel_mappings.get_mapped_channels(bridge_group)
        for m in mapped:
            if m.channel_name == new_name:
                continue
            applied_name = new_name
            if m.connector_id != origin_connector_id:
                receiver = self._receivers.get(m.connector_id)
                if receiver is None or not receiver.supports_channel_rename:
                    continue  # can't rename here - leave the stored name alone, it still matches reality
                try:
                    applied_name = await receiver.rename_channel(target_channel_id=m.channel_id, new_name=new_name)
                except Exception:
                    logger.exception(
                        "channel rename relay from %s to %s failed", origin_connector_id, m.connector_id
                    )
                    continue  # rename didn't actually take - don't claim otherwise in the mapping
                if applied_name is None:
                    continue  # receiver couldn't apply it either - same reasoning
                self._recent_channel_renames[(m.connector_id, m.channel_id, applied_name)] = time.monotonic()
            await self._channel_mappings.upsert(
                ChannelMapping(
                    bridge_group=bridge_group,
                    connector_id=m.connector_id,
                    channel_id=m.channel_id,
                    channel_name=applied_name,
                )
            )

    async def _translate_emoji(
        self, origin_connector_id: str, emoji: str | CustomEmoji, target_connector_id: str
    ) -> str | CustomEmoji | None:
        if isinstance(emoji, str):
            return emoji  # unicode emoji is universal, no translation needed
        ref = await self._emoji_mappings.find_equivalent_ref(
            origin_connector_id, emoji.native_id, target_connector_id
        )
        if ref is None:
            return None  # never mirrored to this connector (or mirroring failed) - caller should skip
        if await self._forget_if_emoji_gone(ref):
            return None
        # Use the target ref's own stored name, not the origin emoji's: a
        # reaction event's emoji often carries no name (Stoat's `_parse_stoat_emoji`
        # leaves it blank), and a target that needs `name:id` (Discord) rejects
        # a blank name with "Unknown Emoji".
        return CustomEmoji(
            native_id=ref.emoji_id,
            name=ref.name or emoji.name,
            image_url=emoji.image_url,
            animated=emoji.animated,
        )

    async def _forget_if_emoji_gone(self, ref: EmojiRef) -> bool:
        """Whether linked emoji copy `ref` was deleted on its connector - a
        delete event the bridge missed (issue #217). If so it's forgotten the
        way `handle_emoji_deleted` would have, and the caller skips it."""
        if not await entity_gone(self._connectors, ref.connector_id, "emoji", ref.emoji_id):
            return False
        logger.warning("emoji %s on %s was deleted - dropping its stale link", ref.emoji_id, ref.connector_id)
        await self._emoji_mappings.forget(ref.connector_id, ref.emoji_id)
        return True

    async def handle_emoji_created(self, created: StandardEmojiCreated) -> None:
        """Mirror a newly created custom emoji onto every other connector
        that supports custom emoji, skipping (not failing) any connector that
        can't create it - full emoji slots, a rejected name, etc.

        Guarded to run at most once per (origin_connector_id, native_id) via
        an atomic reserve rather than a check-then-act exists()-then-record()
        pair: a sender's own self-echo filtering isn't fully trustworthy
        (e.g. Discord's is based on `emoji.user`, which the gateway payload
        doesn't reliably populate), and two such duplicate events arriving
        close together could otherwise both pass a plain existence check
        before either recorded its result, mirroring the same emoji twice."""
        origin = EmojiRef(
            connector_id=created.origin_connector_id, emoji_id=created.emoji.native_id, name=created.emoji.name
        )
        group_id = await self._emoji_mappings.try_reserve(origin)
        if group_id is None:
            return  # already known, or a concurrent call just won the race

        mirrored_refs: list[EmojiRef] = []
        for connector_id, receiver in self._receivers.items():
            if connector_id == created.origin_connector_id or not receiver.supports_emoji:
                continue
            try:
                mirrored = await receiver.create_emoji(created.emoji)
            except Exception:
                logger.exception(
                    "emoji mirror of %s from %s to %s failed",
                    created.emoji.name,
                    created.origin_connector_id,
                    connector_id,
                )
                continue
            if mirrored is None:
                continue  # this connector couldn't create it - skip per spec
            mirrored_refs.append(EmojiRef(connector_id=connector_id, emoji_id=mirrored.native_id, name=mirrored.name))

        if mirrored_refs:
            await self._emoji_mappings.add_refs(group_id, mirrored_refs)
        else:
            await self._emoji_mappings.release(group_id)

    async def handle_emoji_deleted(self, deleted: StandardEmojiDeleted) -> None:
        """A custom emoji was removed on one connector. Never mirror the
        deletion onto other connectors - a copy still in use elsewhere should
        keep working there. Just drop this connector's entry from the mapping
        group; EmojiMappingRepository.forget() only deletes the whole group
        once every connector's copy is gone."""
        await self._emoji_mappings.forget(deleted.origin_connector_id, deleted.native_id)

    async def handle_emoji_renamed(self, origin_connector_id: str, emoji_id: str, new_name: str) -> None:
        """A custom emoji was renamed on `origin_connector_id` (issue #175). If
        it's linked, rename every other copy whose receiver advertises
        `supports_emoji_rename` and refresh the stored names - the emoji
        counterpart of `handle_channel_renamed`, with the same rules: a copy
        that can't be renamed (Stoat has no emoji-rename API) or whose rename
        fails keeps its old stored name, and a rename we issued is recorded
        briefly so its echo is dropped."""
        now = time.monotonic()
        self._recent_emoji_renames = {
            k: v for k, v in self._recent_emoji_renames.items() if now - v < _EMOJI_RENAME_SUPPRESS_TTL
        }
        if self._recent_emoji_renames.pop((origin_connector_id, emoji_id, new_name), None) is not None:
            return  # our own rename echoing back
        group_id = await self._emoji_mappings.get_group_id(origin_connector_id, emoji_id)
        if group_id is None:
            return
        for ref in await self._emoji_mappings.get_refs(group_id):
            if ref.name == new_name:
                continue
            applied_name: str | None = new_name
            if (ref.connector_id, ref.emoji_id) != (origin_connector_id, emoji_id):
                receiver = self._receivers.get(ref.connector_id)
                if receiver is None or not receiver.supports_emoji_rename:
                    continue
                if await self._forget_if_emoji_gone(ref):
                    continue
                try:
                    applied_name = await receiver.rename_emoji(target_emoji_id=ref.emoji_id, new_name=new_name)
                except Exception:
                    logger.exception("emote rename relay from %s to %s failed", origin_connector_id, ref.connector_id)
                    continue
                if applied_name is None:
                    continue
                self._recent_emoji_renames[(ref.connector_id, ref.emoji_id, applied_name)] = time.monotonic()
            await self._emoji_mappings.rename_ref(ref.connector_id, ref.emoji_id, applied_name)


class RoleSyncCoordinator:
    """Keeps cross-connector-linked roles coherent after they're linked:

    - **auto-grant** (`handle`): a linked user gaining/losing a linked role
      on one connector has the linked role granted/revoked for their linked
      identity on every other connector.
    - **rename** (`handle_role_renamed`): a linked role renamed on one
      connector is renamed to match on every other connector's linked copy,
      and the stored `role_name` is refreshed.
    - **delete** (`handle_role_deleted`): a linked role deleted on one
      connector drops just that connector's mapping entry (the counterpart
      roles stay - they may still be in use); a group left with one member
      or none is dissolved.
    - **permissions** (`handle_channel_role_permission`): a linked role's
      permission override on a bridge-linked channel/category changing on
      one connector is mirrored onto the linked channel's copy for the
      linked role on every other connector - only the small subset of
      permission bits that mean the same thing on both platforms
      (services/role_sync.NEUTRAL_PERMISSIONS), spliced onto the target's
      existing override so unmapped bits are left alone.

    Best-effort and silent: an unlinked user/role, a target connector
    without the relevant hook, or a hook that raises are all skipped, not
    surfaced - matching the reaction/emoji sync stance.

    Loop prevention has two layers: (1) every hook is idempotent (no-op if
    already in the desired state), so the echo event this write triggers
    diffs to nothing; (2) a short-TTL record of writes just issued, so an
    echo that still carries a delta is dropped before it fans back out.
    """

    _SUPPRESS_TTL = 10.0

    def __init__(
        self,
        role_mappings: RoleMappingRepository,
        user_mappings: UserMappingRepository,
        connectors: dict[str, ConnectorInfo],
        channel_mappings: ChannelMappingRepository | None = None,
        category_mappings: CategoryMappingRepository | None = None,
    ) -> None:
        self._role_mappings = role_mappings
        self._user_mappings = user_mappings
        self._connectors = connectors
        self._channel_mappings = channel_mappings
        self._category_mappings = category_mappings
        self._recent: dict[tuple[str, str, str, bool], float] = {}
        self._recent_renames: dict[tuple[str, str, str], float] = {}
        self._recent_perms: dict[tuple[str, str, str], float] = {}

    async def handle_channel_role_permission(
        self,
        origin_connector_id: str,
        channel_id: str,
        role_id: str,
        override: "RolePermissionOverride",
        *,
        is_category: bool = False,
    ) -> None:
        """A linked role's permission override on a bridge-linked channel (or
        category, `is_category=True`) changed. Mirror the mapped bits onto
        every other connector's linked channel for the linked role. No-op if
        the channel/category or the role isn't linked to that connector, or
        the target already matches."""
        now = time.monotonic()
        self._recent_perms = {k: v for k, v in self._recent_perms.items() if now - v < self._SUPPRESS_TTL}
        if self._recent_perms.pop((origin_connector_id, channel_id, role_id), None) is not None:
            return  # our own write echoing back
        repo = self._category_mappings if is_category else self._channel_mappings
        if repo is None:
            return
        bridge_group = await repo.get_bridge_group(origin_connector_id, channel_id)
        if bridge_group is None:
            return
        members = (
            await repo.get_mapped_categories(bridge_group)
            if is_category
            else await repo.get_mapped_channels(bridge_group)
        )
        for m in members:
            if m.connector_id == origin_connector_id:
                continue
            info = self._connectors.get(m.connector_id)
            if info is None or info.set_channel_role_permission is None:
                continue
            target_channel_id = m.category_id if is_category else m.channel_id
            target_role_id = await self._role_mappings.find_linked_role_id(
                origin_connector_id, role_id, m.connector_id
            )
            if target_role_id is None or await self._drop_if_role_gone(m.connector_id, target_role_id):
                continue
            current = None
            if info.get_channel_role_permission is not None:
                try:
                    current = await info.get_channel_role_permission(target_channel_id, target_role_id)
                except Exception:
                    current = None
            spliced = override.splice_onto(current)
            if spliced == current:
                continue
            self._recent_perms[(m.connector_id, target_channel_id, target_role_id)] = time.monotonic()
            try:
                await info.set_channel_role_permission(target_channel_id, target_role_id, spliced)
            except Exception:
                logger.exception(
                    "[role-sync] mirroring perms for role %s on %s channel %s failed",
                    target_role_id,
                    m.connector_id,
                    target_channel_id,
                )
            else:
                logger.info(
                    "[role-sync] mirrored perms for role %s onto %s channel %s (from %s)",
                    target_role_id,
                    m.connector_id,
                    target_channel_id,
                    origin_connector_id,
                )

    async def handle_role_renamed(self, origin_connector_id: str, role_id: str, new_name: str) -> None:
        """A role was renamed on `origin_connector_id`. If it's linked,
        rename every other connector's linked copy to match and refresh the
        stored names. No-op if the role isn't linked or the stored name
        already matches everywhere (which is how the rename echo terminates)."""
        now = time.monotonic()
        self._recent_renames = {k: v for k, v in self._recent_renames.items() if now - v < self._SUPPRESS_TTL}
        if self._recent_renames.pop((origin_connector_id, role_id, new_name), None) is not None:
            return  # our own rename echoing back
        bridge_group = await self._role_mappings.get_bridge_group(origin_connector_id, role_id)
        if bridge_group is None:
            return
        mapped = await self._role_mappings.get_mapped_roles(bridge_group)
        # Drop deleted copies before renaming any, so a dissolve isn't undone
        # by a later upsert into the same group.
        dropped = False
        for m in mapped:
            if m.connector_id != origin_connector_id:
                dropped = await self._drop_if_role_gone(m.connector_id, m.role_id) or dropped
        if dropped:
            mapped = await self._role_mappings.get_mapped_roles(bridge_group)
        for m in mapped:
            if m.role_name == new_name:
                continue
            await self._role_mappings.upsert(
                RoleMapping(
                    bridge_group=bridge_group,
                    connector_id=m.connector_id,
                    role_id=m.role_id,
                    role_name=new_name,
                )
            )
            if m.connector_id == origin_connector_id:
                continue
            info = self._connectors.get(m.connector_id)
            if info is None or info.rename_role is None:
                continue
            self._recent_renames[(m.connector_id, m.role_id, new_name)] = time.monotonic()
            try:
                await info.rename_role(m.role_id, new_name)
            except Exception:
                logger.exception("[role-sync] renaming role %s on %s failed", m.role_id, m.connector_id)
            else:
                logger.info("[role-sync] renamed role %s -> %r on %s (from %s)", m.role_id, new_name, m.connector_id, origin_connector_id)

    async def handle_role_deleted(self, origin_connector_id: str, role_id: str) -> None:
        """A role was deleted on `origin_connector_id`. Drop just its mapping
        entry; never touch the counterpart roles. Dissolve a group left with
        <= 1 member."""
        bridge_group = await self._role_mappings.get_bridge_group(origin_connector_id, role_id)
        if bridge_group is None:
            return
        mapped = await self._role_mappings.get_mapped_roles(bridge_group)
        await self._role_mappings.delete_mapping(origin_connector_id, role_id)
        survivors = [m for m in mapped if m.connector_id != origin_connector_id]
        if len(survivors) <= 1:
            for m in survivors:
                await self._role_mappings.delete_mapping(m.connector_id, m.role_id)
        logger.info("[role-sync] role %s deleted on %s - dropped from its bridge group", role_id, origin_connector_id)

    async def _drop_if_role_gone(self, connector_id: str, role_id: str) -> bool:
        """Whether linked role `role_id` was deleted on `connector_id` without
        `/unlink role` - a delete event the bridge missed (issue #217). If so,
        it's dropped the way `handle_role_deleted` would have, and the caller
        skips it."""
        if not await entity_gone(self._connectors, connector_id, "role", role_id):
            return False
        logger.warning("[role-sync] role %s on %s was deleted - dropping its stale link", role_id, connector_id)
        await self.handle_role_deleted(connector_id, role_id)
        return True

    async def handle(
        self,
        origin_connector_id: str,
        user_id: str,
        added_role_ids: set[str],
        removed_role_ids: set[str],
    ) -> None:
        for role_id in set(added_role_ids):
            await self._propagate(origin_connector_id, user_id, role_id, added=True)
        for role_id in set(removed_role_ids):
            await self._propagate(origin_connector_id, user_id, role_id, added=False)

    async def _propagate(self, origin: str, user_id: str, role_id: str, *, added: bool) -> None:
        if self._consume_recent(origin, user_id, role_id, added):
            return  # this is our own write echoing back
        for target_id, info in self._connectors.items():
            if target_id == origin:
                continue
            hook = info.grant_role if added else info.revoke_role
            if hook is None:
                continue
            target_user_id = await self._user_mappings.find_linked_user_id(origin, user_id, target_id)
            if target_user_id is None:
                continue
            target_role_id = await self._role_mappings.find_linked_role_id(origin, role_id, target_id)
            if target_role_id is None:
                continue
            if await self._drop_if_role_gone(target_id, target_role_id):
                continue
            if await entity_gone(self._connectors, target_id, "user", target_user_id):
                # Unlike roles, a user link group keeps a lone survivor.
                logger.warning(
                    "[role-grant] user %s on %s was deleted - dropping its stale link", target_user_id, target_id
                )
                await self._user_mappings.delete_mapping(target_id, target_user_id)
                continue
            self._remember(target_id, target_user_id, target_role_id, added)
            try:
                await hook(target_user_id, target_role_id)
            except Exception:
                logger.exception(
                    "[role-grant] %s %s's role %s on %s failed",
                    "granting" if added else "revoking",
                    target_user_id,
                    target_role_id,
                    target_id,
                )
            else:
                logger.info(
                    "[role-grant] %s role %s %s %s on %s (from %s)",
                    target_role_id,
                    "->" if added else "<-",
                    target_user_id,
                    "granted" if added else "revoked",
                    target_id,
                    origin,
                )

    def _remember(self, connector_id: str, user_id: str, role_id: str, added: bool) -> None:
        self._recent[(connector_id, user_id, role_id, added)] = time.monotonic()

    def _consume_recent(self, connector_id: str, user_id: str, role_id: str, added: bool) -> bool:
        now = time.monotonic()
        self._recent = {k: v for k, v in self._recent.items() if now - v < self._SUPPRESS_TTL}
        return self._recent.pop((connector_id, user_id, role_id, added), None) is not None


async def run(config: BridgeConfig) -> None:
    mongo = MongoStore(config.mongo)
    channel_mappings = ChannelMappingRepository(mongo.db)
    message_sync = MessageSyncRepository(mongo.db)
    emoji_mappings = EmojiMappingRepository(mongo.db)
    await emoji_mappings.ensure_indexes()
    user_mappings = UserMappingRepository(mongo.db)
    category_mappings = CategoryMappingRepository(mongo.db)
    thread_categories = ThreadCategoryRepository(mongo.db)
    role_mappings = RoleMappingRepository(mongo.db)
    bot_whitelist_repo = BotWhitelistRepository(mongo.db)
    await bot_whitelist_repo.ensure_indexes()

    all_connectors = (*config.discord, *config.stoat, *config.irc)
    logger.info(
        "starting bridge with %d connector(s): %s",
        len(all_connectors),
        ", ".join(f"{c.id} ({c.label})" for c in all_connectors) or "none",
    )
    health = HealthTracker({c.id: c.label for c in all_connectors})

    # Populated in place as each sender/receiver below is constructed;
    # ChannelLinker and BridgeCoordinator only read this once a command or
    # event fires (well after `run()` finishes wiring), so construction order
    # doesn't matter.
    connector_infos: dict[str, ConnectorInfo] = {}
    coordinator = BridgeCoordinator(channel_mappings, message_sync, emoji_mappings, health, connector_infos)
    # One guard shared by every linker so concurrent `/mirror` runs and bulk
    # unlinks touching the same connector are serialized (issues #79, #197).
    mirror_guard = MirrorGuard()
    linker = ChannelLinker(
        channel_mappings,
        connector_infos,
        category_mappings,
        guard=mirror_guard,
        backfill_history=coordinator.backfill_history,
    )
    emote_linker = EmoteLinker(emoji_mappings, connector_infos, guard=mirror_guard)
    user_linker = UserLinker(user_mappings, connector_infos, guard=mirror_guard)
    category_linker = CategoryLinker(
        category_mappings, thread_categories, linker, connector_infos, guard=mirror_guard
    )
    role_linker = RoleLinker(role_mappings, connector_infos, guard=mirror_guard)
    bot_whitelist = BotWhitelistManager(
        bot_whitelist_repo, user_mappings, connector_infos, seed=frozenset(config.whitelisted_bots)
    )
    role_grants = RoleSyncCoordinator(
        role_mappings, user_mappings, connector_infos, channel_mappings, category_mappings
    )
    # N-way voice bridging (issue #113) - always constructed so per-connector
    # wiring below doesn't need to special-case it, but only started (and
    # only fed presence pushes) when config.voice.enabled. voice_connectors
    # is populated in place as each Discord/Stoat sender below is
    # constructed, same pattern as connector_infos above - VoiceBridgeCoordinator
    # only reads from it once a session actually needs to join (well after
    # this loop finishes), so construction order doesn't matter here either.
    voice_connectors: dict[str, VoiceConnector] = {}
    voice_coordinator = VoiceBridgeCoordinator(
        channel_mappings,
        connector_infos,
        voice_connectors=voice_connectors,
        follow_on_empty=config.voice.follow_on_empty,
        jitter_buffer_frames=config.voice.jitter_buffer_frames,
    )

    senders: list = []
    closables: list = []

    for dc in config.discord:
        sender = DiscordSenderService(
            dc,
            on_message=coordinator.handle_incoming,
            health=health,
            on_reaction=coordinator.handle_reaction,
            on_emoji_created=coordinator.handle_emoji_created,
            on_emoji_deleted=coordinator.handle_emoji_deleted,
            on_pin=coordinator.handle_pin,
            on_typing=coordinator.handle_typing,
            on_edit=coordinator.handle_edit,
            on_delete=coordinator.handle_delete,
            on_voice_presence=voice_coordinator.on_voice_presence if config.voice.enabled else None,
            on_voice_connector_lost=voice_coordinator.connector_disconnected if config.voice.enabled else None,
            linker=linker,
            emote_linker=emote_linker,
            user_linker=user_linker,
            category_linker=category_linker,
            role_linker=role_linker,
            bot_whitelist=bot_whitelist,
            on_member_roles_changed=role_grants.handle,
            on_role_renamed=role_grants.handle_role_renamed,
            on_role_deleted=role_grants.handle_role_deleted,
            on_channel_role_permission_changed=role_grants.handle_channel_role_permission,
            on_channel_renamed=coordinator.handle_channel_renamed,
            on_channel_deleted=coordinator.handle_channel_deleted,
            on_emoji_renamed=coordinator.handle_emoji_renamed,
        )
        receiver = DiscordReceiverService(
            client=sender.client,
            guild_id=dc.guild_id,
            connector_id=dc.id,
            user_mappings=user_mappings,
            enable_local_user_masquerade=dc.enable_local_user_masquerade,
            channel_mappings=channel_mappings,
            role_mappings=role_mappings,
            emoji_mappings=emoji_mappings,
            source_forwarding=dc.source_forwarding,
            pronoun_forwarding=dc.pronoun_forwarding,
        )
        coordinator.register_receiver(receiver)
        # Rotate webhook secrets: delete the bot's old guild webhooks on every
        # connect, before any relay creates one.
        sender.add_ready_hook(receiver.purge_bot_webhooks)
        # A connector counts toward voice-bridging eligibility only if both
        # the bridge-wide switch and this connector's own opt-out allow it
        # (issue #113) - otherwise its channels are never reported as voice.
        discord_voice_capable = config.voice.enabled and dc.voice_bridging
        connector_infos[dc.id] = ConnectorInfo(
            id=dc.id,
            label=dc.label,
            # Discord caps channel/category/role names at 100 chars (issue #99).
            channel_name_limit=100,
            category_name_limit=100,
            role_name_limit=100,
            resolve_channel_name=sender.get_channel_name,
            resolve_channel_id_by_name=sender.resolve_channel_id_by_name,
            resolve_channel_category=sender.get_channel_category,
            resolve_thread_parent=sender.get_thread_parent,
            threads_in_channel=sender.threads_in_channel,
            is_forum_channel=sender.is_forum_channel,
            describe_channel=sender.describe_channel,
            ensure_channel=sender.ensure_channel,
            apply_channel_metadata=sender.apply_channel_metadata,
            can_view_channel=sender.can_view_channel,
            resolve_user_name=sender.get_user_name,
            resolve_user_id_by_name=sender.resolve_user_id_by_name,
            resolve_category_name=sender.get_category_name,
            resolve_category_id_by_name=sender.resolve_category_id_by_name,
            ensure_category=sender.ensure_category,
            channels_in_category=sender.channels_in_category,
            move_channel_to_category=sender.move_channel_to_category,
            resolve_role_name=sender.get_role_name,
            resolve_role_id_by_name=sender.resolve_role_id_by_name,
            create_role=sender.create_role,
            describe_role=sender.describe_role,
            apply_role_metadata=sender.apply_role_metadata,
            reorder_roles=sender.reorder_roles,
            grant_role=sender.grant_role,
            revoke_role=sender.revoke_role,
            rename_role=sender.rename_role,
            get_channel_role_permission=sender.get_channel_role_permission,
            set_channel_role_permission=sender.set_channel_role_permission,
            resolve_emoji_name=sender.get_emoji_name,
            resolve_emoji_id_by_name=sender.resolve_emoji_id_by_name,
            resolve_emoji=sender.resolve_emoji,
            ensure_emoji=receiver.create_emoji,
            emoji_capacity=sender.emoji_capacity,
            list_channels=sender.list_channels,
            list_categories=sender.list_categories,
            list_roles=sender.list_roles,
            list_users=sender.list_users,
            list_emotes=sender.list_emotes,
            self_user_id=lambda sender=sender: (str(sender.client.user.id) if sender.client.user else None),
            channel_is_voice=sender.channel_is_voice if discord_voice_capable else None,
            voice_occupants=sender.voice_occupants if discord_voice_capable else None,
            fetch_history=sender.fetch_history,
            entity_exists=sender.entity_exists,
        )
        if discord_voice_capable:
            voice_connectors[dc.id] = DiscordVoiceConnector(dc.id, sender.client, voice_bridging=dc.voice_bridging)
        senders.append(sender)
        closables.extend([receiver, sender])

    for sc in config.stoat:
        sender = StoatSenderService(
            sc,
            on_message=coordinator.handle_incoming,
            health=health,
            on_reaction=coordinator.handle_reaction,
            on_emoji_created=coordinator.handle_emoji_created,
            on_emoji_deleted=coordinator.handle_emoji_deleted,
            on_pin=coordinator.handle_pin,
            on_typing=coordinator.handle_typing,
            on_edit=coordinator.handle_edit,
            on_delete=coordinator.handle_delete,
            on_voice_presence=voice_coordinator.on_voice_presence if config.voice.enabled else None,
            linker=linker,
            emote_linker=emote_linker,
            user_linker=user_linker,
            category_linker=category_linker,
            role_linker=role_linker,
            bot_whitelist=bot_whitelist,
            on_member_roles_changed=role_grants.handle,
            on_role_renamed=role_grants.handle_role_renamed,
            on_role_deleted=role_grants.handle_role_deleted,
            on_channel_role_permission_changed=role_grants.handle_channel_role_permission,
            on_channel_deleted=coordinator.handle_channel_deleted,
        )
        receiver = StoatReceiverService(
            sender,
            user_mappings=user_mappings,
            channel_mappings=channel_mappings,
            role_mappings=role_mappings,
            emoji_mappings=emoji_mappings,
            source_forwarding=sc.source_forwarding,
            pronoun_forwarding=sc.pronoun_forwarding,
            color_forwarding=sc.color_forwarding,
        )
        coordinator.register_receiver(receiver)
        stoat_voice_capable = config.voice.enabled and sc.voice_bridging
        connector_infos[sc.id] = ConnectorInfo(
            id=sc.id,
            label=sc.label,
            # Stoat caps channel/category/role names at 32 chars (issue #99).
            channel_name_limit=32,
            category_name_limit=32,
            role_name_limit=32,
            resolve_channel_name=sender.get_channel_name,
            resolve_channel_id_by_name=sender.resolve_channel_id_by_name,
            resolve_channel_category=sender.get_channel_category,
            describe_channel=sender.describe_channel,
            apply_channel_metadata=sender.apply_channel_metadata,
            can_view_channel=sender.can_view_channel,
            ensure_channel=sender.ensure_channel,
            resolve_user_name=sender.get_user_name,
            resolve_user_id_by_name=sender.resolve_user_id_by_name,
            resolve_category_name=sender.get_category_name,
            resolve_category_id_by_name=sender.resolve_category_id_by_name,
            ensure_category=sender.ensure_category,
            channels_in_category=sender.channels_in_category,
            move_channel_to_category=sender.move_channel_to_category,
            resolve_role_name=sender.get_role_name,
            resolve_role_id_by_name=sender.resolve_role_id_by_name,
            create_role=sender.create_role,
            describe_role=sender.describe_role,
            apply_role_metadata=sender.apply_role_metadata,
            reorder_roles=sender.reorder_roles,
            grant_role=sender.grant_role,
            revoke_role=sender.revoke_role,
            rename_role=sender.rename_role,
            get_channel_role_permission=sender.get_channel_role_permission,
            set_channel_role_permission=sender.set_channel_role_permission,
            resolve_emoji_name=sender.get_emoji_name,
            resolve_emoji_id_by_name=sender.resolve_emoji_id_by_name,
            resolve_emoji=sender.resolve_emoji,
            ensure_emoji=receiver.create_emoji,
            list_channels=sender.list_channels,
            list_categories=sender.list_categories,
            list_roles=sender.list_roles,
            list_users=sender.list_users,
            list_emotes=sender.list_emotes,
            # stoat.py's cached Server drifts (it's refreshed from only a few
            # gateway events, Categories from none - issue #66), so `/mirror`
            # forces a full re-fetch first (issue #81). Discord/IRC keep their
            # caches live and leave this unset.
            refresh=sender.refresh,
            self_user_id=lambda sender=sender: sender.self_id,
            channel_is_voice=sender.channel_is_voice if stoat_voice_capable else None,
            voice_occupants=sender.voice_occupants if stoat_voice_capable else None,
            fetch_history=sender.fetch_history,
            entity_exists=sender.entity_exists,
        )
        if stoat_voice_capable:
            voice_connectors[sc.id] = StoatVoiceConnector(
                sc.id, sender.client, voice_bridging=sc.voice_bridging, voice_node=sc.voice_node
            )
        senders.append(sender)
        closables.append(sender)

    for ic in config.irc:
        boot_channels = [m.channel_id for m in await channel_mappings.get_all_for_connector(ic.id)]
        sender = IrcSenderService(
            ic,
            boot_channels,
            on_message=coordinator.handle_incoming,
            health=health,
            linker=linker,
            user_linker=user_linker,
        )
        coordinator.register_receiver(
            IrcReceiverService(
                sender,
                user_mappings=user_mappings,
                enable_local_user_masquerade=ic.enable_local_user_masquerade,
                channel_mappings=channel_mappings,
                role_mappings=role_mappings,
                emoji_mappings=emoji_mappings,
                source_forwarding=ic.source_forwarding,
                pronoun_forwarding=ic.pronoun_forwarding,
            )
        )
        connector_infos[ic.id] = ConnectorInfo(
            id=ic.id,
            label=ic.label,
            # A conservative RFC-2812-derived default; the live server-advertised
            # CHANNELLEN (tighter on some networks) is applied as a backstop in
            # IrcSenderService.ensure_channel / normalize_channel_name. IRC has
            # no category or role concept (issue #99).
            channel_name_limit=RFC_CHANNEL_NAME_LIMIT,
            on_channel_linked=sender.join_channel,
            on_channel_unlinked=sender.part_channel,
            ensure_channel=sender.ensure_channel,
            resolve_channel_id_by_name=sender.resolve_channel_id_by_name,
            normalize_channel_name=sender.normalize_channel_name,
            list_channels=sender.list_channels,
            # `/mirror channel with history` (issue #141): IRC as both a
            # source (fetch_history's PART+re-JOIN capture) and a
            # destination (supports_history_destination's config-level
            # chanhistory check, gating a backfill *into* this connector).
            fetch_history=sender.fetch_history,
            supports_history_destination=sender.chanhistory_configured,
        )
        senders.append(sender)
        closables.append(sender)

    health_runner = await start_health_server(health)

    if config.voice.enabled:
        closables.append(voice_coordinator)

    try:
        # voice_coordinator.start() runs concurrently with the senders'
        # own start() below, not before it: each sender's start() is its
        # gateway's whole run loop (blocks until disconnect), so awaiting
        # voice_coordinator.start() first - it fires one refresh_groups()
        # immediately - guaranteed that first classification pass to run
        # before any sender had even logged in. Discord's HTTP client in
        # particular has no token at all until Client.start()/login() runs,
        # so that first pass always failed to resolve every Discord channel
        # (issue #113's `channel_is_voice`/`voice_occupants` fetch
        # fallback included) - harmless since the periodic 60s refresh
        # retries, but a needless guaranteed miss (and a wall of misleading
        # DEBUG noise) on every restart.
        starts = [sender.start() for sender in senders]
        if config.voice.enabled:
            starts.append(voice_coordinator.start())
        await asyncio.gather(*starts)
    finally:
        logger.info("shutting down bridge")
        await asyncio.gather(*(closable.close() for closable in closables), return_exceptions=True)
        await health_runner.cleanup()
        mongo.close()
