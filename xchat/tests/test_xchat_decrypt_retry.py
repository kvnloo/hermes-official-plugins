"""A failed public-key fetch is retried; an unreadable event alone never holds the cursor."""
from unittest.mock import AsyncMock, MagicMock

import pytest

from gateway.config import PlatformConfig
from xchat_plugin.adapter import XChatAdapter


def _adapter(blobs, key_events=()):
    adapter = XChatAdapter(PlatformConfig(enabled=True, extra={"access_token": "tok_1"}))
    adapter._bot_user_id = "111"
    adapter._cursors["111-222"] = "99"
    adapter._known_senders = {"111", "222"}
    data = [{"id": str(100 + i), "sender_id": "222", "encoded_event": b} for i, b in enumerate(blobs)]
    adapter._api = MagicMock()
    adapter._api.get_events = AsyncMock(return_value={
        "data": data[::-1], "meta": {"conversation_key_events": list(key_events)}})
    adapter._api.get_public_keys = AsyncMock(return_value=[])
    adapter._crypto = MagicMock()
    adapter._crypto.decrypt_batch.return_value = {}
    adapter._dispatch_inbound = AsyncMock()
    adapter._maybe_mark_read = AsyncMock()
    return adapter


def _message(blob):
    if blob == "unreadable":
        raise RuntimeError("unreadable")
    return {"type": "Message", "sender_id": "222", "conversation_id": "111-222", "id": blob}


@pytest.mark.asyncio
async def test_failed_key_refresh_is_retried_before_the_message_is_skipped(monkeypatch):
    monkeypatch.setattr("xchat_plugin.adapter.message_text", lambda e: "hello")
    adapter = _adapter(["rotated"], key_events=["key-change"])
    roster = []
    outage = [True]

    async def public_keys(sender_id):
        if sender_id != "222":
            return []
        if outage:
            outage.pop()
            raise RuntimeError("503")
        return [{"public_key_version": "2", "signing_public_key": "k"}]

    def decrypt_one(blob, _keys):
        if not roster:
            raise RuntimeError("unverified KeyChange")
        return _message(blob)

    adapter._api.get_public_keys = AsyncMock(side_effect=public_keys)
    adapter._crypto.set_signing_keys.side_effect = roster.extend
    adapter._crypto.decrypt_one.side_effect = decrypt_one

    await adapter._poll_conversation("111-222")
    assert adapter._cursors["111-222"] == "99"

    await adapter._poll_conversation("111-222")
    adapter._dispatch_inbound.assert_awaited_once()
    assert adapter._cursors["111-222"] == "100"


@pytest.mark.asyncio
async def test_unreadable_events_do_not_delay_later_messages(monkeypatch):
    monkeypatch.setattr("xchat_plugin.adapter.message_text", lambda e: "hello")
    adapter = _adapter(["unreadable", "unreadable", "readable"])
    adapter._crypto.decrypt_one.side_effect = lambda blob, _keys: _message(blob)

    await adapter._poll_conversation("111-222")
    adapter._dispatch_inbound.assert_awaited_once()
    assert adapter._cursors["111-222"] == "102"
