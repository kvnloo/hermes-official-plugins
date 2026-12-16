"""Text held on ``session not ready`` (#855) reaches the peer exactly once, in order."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest
import weixin_plugin.adapter as weixin
from gateway.config import PlatformConfig

_STALE = {"ret": -2, "errmsg": "prepare failed"}


class _Peer:
    """Fake iLink: rejects every send until ``ready``; texts in ``broken`` fail with another error."""

    def __init__(self):
        self.ready, self.broken, self.delivered = False, set(), []

    async def send_message(self, *_args, text, **_kwargs):
        if not self.ready:
            return _STALE
        if text in self.broken:
            return {"ret": 1, "errmsg": "temporary"}
        self.delivered.append(text)
        return {"ret": 0}


@pytest.fixture
def peer(monkeypatch):
    fake = _Peer()
    monkeypatch.setattr(weixin, "_send_message", fake.send_message)
    return fake


def _adapter():
    extra = {"account_id": "bot", "group_policy": "open"}
    adapter = weixin.WeixinAdapter(PlatformConfig(enabled=True, token="t", extra=extra))
    adapter._send_session = adapter._session = adapter._poll_session = MagicMock()
    adapter._send_chunk_retries = 0
    adapter._send_chunk_delay_seconds = 0
    return adapter


def test_core_retry_path_holds_one_copy(peer):
    async def run():
        adapter = _adapter()
        await adapter._send_with_retry("peer", "hello")
        peer.ready = True
        await adapter._flush_held_outbound("peer")

    asyncio.run(run())
    assert peer.delivered == ["hello"]


def test_interrupted_flush_keeps_exactly_the_unsent_chunks(peer):
    first, second = "a" * 30, "b" * 30

    async def run():
        adapter = _adapter()
        adapter.MAX_MESSAGE_LENGTH = 40
        adapter._hold_outbound_text("peer", f"{first}\n\n{second}")
        adapter._hold_outbound_text("peer", "later")
        peer.ready, peer.broken = True, {second}
        await adapter._flush_held_outbound("peer")
        peer.broken = set()
        await adapter._flush_held_outbound("peer")

    asyncio.run(run())
    assert peer.delivered == [first, second, "later"]


def test_group_reply_is_flushed_by_the_next_room_message(peer):
    async def run():
        adapter = _adapter()
        adapter._enqueue_text_event = MagicMock()
        adapter._fetch_typing_ticket = AsyncMock()
        await adapter.send("room", "group reply")
        peer.ready = True
        await adapter._process_message(
            {
                "from_user_id": "member",
                "room_id": "room",
                "message_id": "1",
                "item_list": [{"type": weixin.ITEM_TEXT, "text_item": {"text": "hi"}}],
            }
        )

    asyncio.run(run())
    assert peer.delivered == ["group reply"]
