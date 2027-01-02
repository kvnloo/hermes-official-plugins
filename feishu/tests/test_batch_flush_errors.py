"""A delayed text/media batch flush has no caller, so the adapter has to report its failure (#1473)."""

import asyncio
import gc
import logging

import pytest

from gateway.config import PlatformConfig, Platform
from gateway.platforms.event import MessageEvent, MessageType
from gateway.session import SessionSource
from feishu_plugin.adapter import FeishuAdapter


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["text", "media"])
async def test_failed_batch_flush_is_logged_once_by_the_adapter(monkeypatch, caplog, kind):
    adapter = FeishuAdapter(PlatformConfig())
    media = kind == "media"
    adapter._text_batch_delay_seconds = adapter._media_batch_delay_seconds = 0.01
    enqueue = adapter._enqueue_media_event if media else adapter._enqueue_text_event
    tasks = adapter._pending_media_batch_tasks if media else adapter._pending_text_batch_tasks
    dispatched = asyncio.Event()

    async def dispatch(event):
        dispatched.set()
        raise RuntimeError("dispatch failed")

    monkeypatch.setattr(adapter, "_handle_message_with_guards", dispatch)
    unhandled = []
    loop = asyncio.get_running_loop()
    loop.set_exception_handler(lambda _loop, context: unhandled.append(context))

    def incoming(text):
        source = SessionSource(platform=Platform("feishu"), chat_id="chat", user_id="alice")
        return MessageEvent(source=source, text=text,
                            message_type=MessageType.PHOTO if media else MessageType.TEXT)

    # The second arrival restarts the debounce timer, cancelling the first flush task.
    await enqueue(incoming("one"))
    first = next(iter(tasks.values()))
    await enqueue(incoming("two"))
    await asyncio.wait_for(dispatched.wait(), 2)
    await asyncio.sleep(0.01)
    assert first.cancelled()
    del first
    gc.collect()  # an unretrieved task exception reaches the loop handler only on collection
    loop.set_exception_handler(None)

    assert unhandled == []
    errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert [r.getMessage() for r in errors] == ["[Feishu] Background inbound processing failed"]
    assert str(errors[0].exc_info[1]) == "dispatch failed"
