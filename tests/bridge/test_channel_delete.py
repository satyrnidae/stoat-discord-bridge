"""Tests for BridgeCoordinator.handle_channel_deleted - a deleted source channel
or thread deletes the copies that the bridge created from it."""

from __future__ import annotations

from tests.bridge.conftest import FakeReceiver, _link, _link_copy


async def _members(channel_mappings, group):
    return {(m.connector_id, m.channel_id) for m in await channel_mappings.get_mapped_channels(group)}


async def test_deleting_the_origin_deletes_its_copies(coordinator_parts):
    coordinator, channel_mappings, *_ = coordinator_parts
    await _link(channel_mappings, "g", "discord", "100")
    await _link_copy(channel_mappings, "g", "stoat", "200", ("discord", "100"))
    stoat = FakeReceiver("stoat", supports_channel_delete=True)
    coordinator.register_receiver(stoat)

    await coordinator.handle_channel_deleted("discord", "100")

    assert stoat.channel_deletes == ["200"]
    assert await _members(channel_mappings, "g") == set()


async def test_deleting_a_copy_does_not_delete_the_origin(coordinator_parts):
    coordinator, channel_mappings, *_ = coordinator_parts
    await _link(channel_mappings, "g", "discord", "100")
    await _link_copy(channel_mappings, "g", "stoat", "200", ("discord", "100"))
    discord = FakeReceiver("discord", supports_channel_delete=True)
    coordinator.register_receiver(discord)

    await coordinator.handle_channel_deleted("stoat", "200")

    assert discord.channel_deletes == []


async def test_a_linked_channel_that_is_not_a_copy_is_never_deleted(coordinator_parts):
    coordinator, channel_mappings, *_ = coordinator_parts
    await _link(channel_mappings, "g", "discord", "100")
    await _link(channel_mappings, "g", "stoat", "200")
    stoat = FakeReceiver("stoat", supports_channel_delete=True)
    coordinator.register_receiver(stoat)

    await coordinator.handle_channel_deleted("discord", "100")

    assert stoat.channel_deletes == []


async def test_a_copy_of_a_copy_is_deleted_too(coordinator_parts):
    coordinator, channel_mappings, *_ = coordinator_parts
    await _link(channel_mappings, "g", "discord", "100")
    await _link_copy(channel_mappings, "g", "stoat", "200", ("discord", "100"))
    await _link_copy(channel_mappings, "g", "irc", "#c", ("stoat", "200"))
    stoat = FakeReceiver("stoat", supports_channel_delete=True)
    irc = FakeReceiver("irc", supports_channel_delete=True)
    coordinator.register_receiver(stoat)
    coordinator.register_receiver(irc)

    await coordinator.handle_channel_deleted("discord", "100")

    assert stoat.channel_deletes == ["200"]
    assert irc.channel_deletes == ["#c"]


async def test_the_echo_of_a_delete_that_the_bridge_issued_is_dropped(coordinator_parts):
    coordinator, channel_mappings, *_ = coordinator_parts
    await _link(channel_mappings, "g", "discord", "100")
    await _link_copy(channel_mappings, "g", "stoat", "200", ("discord", "100"))
    await _link_copy(channel_mappings, "g", "irc", "#c", ("stoat", "200"))
    discord = FakeReceiver("discord", supports_channel_delete=True)
    coordinator.register_receiver(discord)
    coordinator.register_receiver(FakeReceiver("stoat", supports_channel_delete=True))
    irc = FakeReceiver("irc", supports_channel_delete=True)
    coordinator.register_receiver(irc)

    await coordinator.handle_channel_deleted("discord", "100")
    await coordinator.handle_channel_deleted("stoat", "200")  # the echo

    assert irc.channel_deletes == ["#c"]  # deleted once only
    assert discord.channel_deletes == []


async def test_a_connector_that_cannot_delete_keeps_its_copy_linked_to_the_others(coordinator_parts):
    coordinator, channel_mappings, *_ = coordinator_parts
    await _link(channel_mappings, "g", "discord", "100")
    await _link_copy(channel_mappings, "g", "irc", "#c", ("discord", "100"))
    await _link_copy(channel_mappings, "g", "stoat", "200", ("discord", "100"))
    stoat = FakeReceiver("stoat", supports_channel_delete=True)
    coordinator.register_receiver(stoat)
    coordinator.register_receiver(FakeReceiver("irc", supports_channel_delete=False))

    await coordinator.handle_channel_deleted("discord", "100")

    assert stoat.channel_deletes == ["200"]
    # IRC cannot delete, and it is the last member, so the group is dissolved.
    assert await _members(channel_mappings, "g") == set()


async def test_a_failed_delete_keeps_the_copy_linked_and_does_not_raise(coordinator_parts):
    coordinator, channel_mappings, *_ = coordinator_parts
    await _link(channel_mappings, "g", "discord", "100")
    await _link_copy(channel_mappings, "g", "stoat", "200", ("discord", "100"))
    await _link_copy(channel_mappings, "g", "irc", "#c", ("discord", "100"))
    coordinator.register_receiver(FakeReceiver("stoat", supports_channel_delete=True, channel_delete_fails=True))
    irc = FakeReceiver("irc", supports_channel_delete=True)
    coordinator.register_receiver(irc)

    await coordinator.handle_channel_deleted("discord", "100")

    assert irc.channel_deletes == ["#c"]
    # The origin and the IRC copy are gone, so the lone Stoat channel is unlinked.
    assert await _members(channel_mappings, "g") == set()


async def test_an_unmapped_channel_is_ignored(coordinator_parts):
    coordinator, *_ = coordinator_parts
    await coordinator.handle_channel_deleted("discord", "999")  # must not raise
