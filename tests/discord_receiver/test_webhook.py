from __future__ import annotations

import asyncio
import time

import pytest

from stoat_discord_bridge.services.base import UnsupportedRelayTargetError
from tests.fakes.fake_discord import (
    FakeChannel,
    FakeClient,
    FakeForumChannel,
    FakeGuild,
    FakeThread,
    FakeUser,
    FakeWebhook,
    discord_forbidden,
)
from tests.discord_receiver.conftest import _edit, _make_receiver, _message


# ---------------------------------------------------------------- _get_or_create_webhook


async def test_creates_a_webhook_stamped_with_the_bots_avatar_when_none_exists():
    client = FakeClient()
    client.add_channel(FakeChannel(id=42))
    receiver = _make_receiver(client)

    webhook, thread = await receiver._get_or_create_webhook("42")

    assert webhook.created_with == {"name": "Bridge", "avatar": b"avatar-bytes"}
    assert thread is None


async def test_first_use_rotates_the_bots_existing_webhook():
    client = FakeClient()
    old = FakeWebhook(id=99, user=client.user)
    channel = client.add_channel(FakeChannel(id=42, webhooks=[old]))
    receiver = _make_receiver(client)

    webhook, _thread = await receiver._get_or_create_webhook("42")

    assert old.destroyed
    assert webhook is not old
    assert channel.created_webhooks == [webhook]
    assert not webhook.destroyed


async def test_rotation_spares_a_webhook_owned_by_a_different_user():
    client = FakeClient()
    other_webhook = FakeWebhook(id=1, user=FakeUser(id=555))
    channel = client.add_channel(FakeChannel(id=42, webhooks=[other_webhook]))
    receiver = _make_receiver(client)

    webhook, _thread = await receiver._get_or_create_webhook("42")

    assert webhook is not other_webhook
    assert not other_webhook.destroyed
    assert len(channel.created_webhooks) == 1


async def test_a_failed_delete_of_an_old_webhook_does_not_stop_the_rotation():
    client = FakeClient()
    old = FakeWebhook(id=99, user=client.user)
    old.delete_error = discord_forbidden()
    channel = client.add_channel(FakeChannel(id=42, webhooks=[old]))
    receiver = _make_receiver(client)

    webhook, _thread = await receiver._get_or_create_webhook("42")

    assert channel.created_webhooks == [webhook]


async def test_caches_the_webhook_across_calls_so_it_rotates_once_per_process():
    client = FakeClient()
    channel = client.add_channel(FakeChannel(id=42))
    receiver = _make_receiver(client)

    first, _thread1 = await receiver._get_or_create_webhook("42")
    second, _thread2 = await receiver._get_or_create_webhook("42")

    assert first is second
    assert len(channel.created_webhooks) == 1


async def test_a_new_receiver_rotates_the_webhook_again():
    client = FakeClient()
    channel = client.add_channel(FakeChannel(id=42))

    first, _ = await _make_receiver(client)._get_or_create_webhook("42")
    first.user = client.user  # Discord reports the creating bot as the webhook's user
    second, _ = await _make_receiver(client)._get_or_create_webhook("42")  # a restart

    assert first.destroyed
    assert not second.destroyed
    assert len(channel.created_webhooks) == 2


async def test_concurrent_first_use_creates_one_webhook():
    client = FakeClient()
    channel = client.add_channel(FakeChannel(id=42))
    receiver = _make_receiver(client)

    await asyncio.gather(*(receiver._get_or_create_webhook("42") for _ in range(5)))

    assert len(channel.created_webhooks) == 1


# ---------------------------------------------------------------- idle expiry


async def test_an_idle_webhook_is_deleted_after_a_day_and_recreated_on_next_use():
    client = FakeClient()
    channel = client.add_channel(FakeChannel(id=42))
    receiver = _make_receiver(client)
    webhook, _thread = await receiver._get_or_create_webhook("42")
    used_at = receiver._webhook_last_used["42"]

    assert await receiver._reap_idle_webhooks(now=used_at + 24 * 60 * 60 - 1) == 0
    assert not webhook.destroyed

    assert await receiver._reap_idle_webhooks(now=used_at + 24 * 60 * 60) == 1
    assert webhook.destroyed

    fresh, _thread = await receiver._get_or_create_webhook("42")
    assert fresh is not webhook
    assert channel.created_webhooks == [webhook, fresh]


async def test_using_a_webhook_resets_its_idle_clock():
    client = FakeClient()
    client.add_channel(FakeChannel(id=42))
    receiver = _make_receiver(client)
    webhook, _thread = await receiver._get_or_create_webhook("42")
    receiver._webhook_last_used["42"] = time.monotonic() - 30 * 60 * 60  # idle 30h

    await receiver._get_or_create_webhook("42")

    assert await receiver._reap_idle_webhooks() == 0
    assert not webhook.destroyed


async def test_the_idle_reaper_task_starts_with_the_first_webhook():
    client = FakeClient()
    client.add_channel(FakeChannel(id=42))
    receiver = _make_receiver(client)

    await receiver._get_or_create_webhook("42")

    assert receiver._idle_reaper is not None and not receiver._idle_reaper.done()
    receiver._idle_reaper.cancel()


# ---------------------------------------------------------------- startup purge


async def test_purge_deletes_the_bots_webhooks_in_channels_that_never_relay():
    client = FakeClient()
    guild = client.add_guild(FakeGuild(id=123))
    quiet = FakeWebhook(id=10, user=client.user)
    other_webhook = FakeWebhook(id=11, user=FakeUser(id=555))
    guild._webhooks = [quiet, other_webhook]
    receiver = _make_receiver(client)

    await receiver.purge_bot_webhooks()

    assert quiet.destroyed
    assert not other_webhook.destroyed


async def test_purge_runs_once_per_process():
    client = FakeClient()
    guild = client.add_guild(FakeGuild(id=123))
    receiver = _make_receiver(client)

    await receiver.purge_bot_webhooks()
    late = FakeWebhook(id=10, user=client.user)
    guild._webhooks = [late]
    await receiver.purge_bot_webhooks()

    assert not late.destroyed


async def test_the_first_relay_waits_for_the_purge_and_keeps_its_new_webhook():
    client = FakeClient()
    guild = client.add_guild(FakeGuild(id=123))
    channel = client.add_channel(FakeChannel(id=42))
    receiver = _make_receiver(client)

    webhook, _thread = await receiver._get_or_create_webhook("42")
    guild._webhooks = [webhook]  # what Discord would now list
    await receiver.purge_bot_webhooks()

    assert not webhook.destroyed
    assert channel.created_webhooks == [webhook]


async def test_a_failed_purge_is_logged_and_does_not_block_relays(caplog):
    client = FakeClient()
    guild = client.add_guild(FakeGuild(id=123))
    guild.webhooks_error = discord_forbidden()
    client.add_channel(FakeChannel(id=42))
    receiver = _make_receiver(client)

    webhook, _thread = await receiver._get_or_create_webhook("42")

    assert webhook is not None
    assert "NOT rotated" in caplog.text


async def test_resolves_the_parent_channels_webhook_for_a_thread():
    client = FakeClient()
    parent = client.add_channel(FakeChannel(id=42))
    thread = client.add_channel(FakeThread(id=777, parent=parent))
    receiver = _make_receiver(client)

    webhook, resolved_thread = await receiver._get_or_create_webhook("777")

    assert webhook.created_with == {"name": "Bridge", "avatar": b"avatar-bytes"}
    assert parent.created_webhooks == [webhook]
    assert resolved_thread is thread


async def test_threads_under_the_same_parent_share_one_cached_webhook():
    client = FakeClient()
    parent = client.add_channel(FakeChannel(id=42))
    client.add_channel(FakeThread(id=777, parent=parent))
    client.add_channel(FakeThread(id=778, parent=parent))
    receiver = _make_receiver(client)

    webhook_a, _ = await receiver._get_or_create_webhook("777")
    webhook_b, _ = await receiver._get_or_create_webhook("778")

    assert webhook_a is webhook_b
    assert len(parent.created_webhooks) == 1


async def test_get_or_create_webhook_rejects_a_forum_channel():
    client = FakeClient()
    forum = client.add_channel(FakeForumChannel(id=42))
    receiver = _make_receiver(client)

    with pytest.raises(UnsupportedRelayTargetError):
        await receiver._get_or_create_webhook("42")

    assert forum.created_webhooks == []


async def test_receive_rejects_a_forum_channel_target():
    client = FakeClient()
    client.add_channel(FakeForumChannel(id=42))
    receiver = _make_receiver(client)

    with pytest.raises(UnsupportedRelayTargetError):
        await receiver.receive(_message(), target_channel_id="42")


async def test_edit_message_rejects_a_forum_channel_target():
    client = FakeClient()
    client.add_channel(FakeForumChannel(id=42))
    receiver = _make_receiver(client)

    with pytest.raises(UnsupportedRelayTargetError):
        await receiver.edit_message(target_channel_id="42", target_message_ids=["1000"], edit=_edit())


async def test_delete_message_rejects_a_forum_channel_target():
    client = FakeClient()
    client.add_channel(FakeForumChannel(id=42))
    receiver = _make_receiver(client)

    with pytest.raises(UnsupportedRelayTargetError):
        await receiver.delete_message(target_channel_id="42", target_message_ids=["1000"])


async def test_receive_still_posts_into_a_forum_post_thread():
    client = FakeClient()
    forum = client.add_channel(FakeForumChannel(id=42))
    thread = client.add_channel(FakeThread(id=777, parent=forum))
    receiver = _make_receiver(client)

    ids = await receiver.receive(_message(), target_channel_id="777")

    webhook = forum.created_webhooks[0]
    assert webhook.sent[0]["thread"] is thread
    assert ids == ["1000"]


async def test_receive_posts_into_a_thread_through_its_parents_webhook():
    client = FakeClient()
    parent = client.add_channel(FakeChannel(id=42))
    thread = client.add_channel(FakeThread(id=777, parent=parent))
    receiver = _make_receiver(client)

    ids = await receiver.receive(_message(), target_channel_id="777")

    webhook = parent.created_webhooks[0]
    assert webhook.sent == [
        {"content": "hello", "username": "Alice", "avatar_url": "https://cdn.example/alice.png", "thread": thread}
    ]
    assert ids == ["1000"]


