"""流式分析在执行服务完成归档后才发送 done，浏览器无需再保存结果。"""
from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator, Callable
from contextlib import aclosing
from pathlib import Path

_SESSION_CHECK_INTERVAL_S = 3.0


async def archive_analysis(stream: AsyncIterator[str], save: Callable[[dict], dict],
                           data_dir: Path, dataset: str, fields: dict) -> AsyncIterator[str]:
    from app.services.auth import AuthError, require_current_session
    from app.services.shared_runtime import publish_data_update

    meta = {}
    content = []
    failed = False
    last_checked = 0.0
    async with aclosing(stream):
        async for chunk in stream:
            event = json.loads(chunk)
            is_done = event.get("type") == "done"
            now = time.monotonic()
            if is_done or last_checked == 0.0 or (now - last_checked) >= _SESSION_CHECK_INTERVAL_S:
                try:
                    await asyncio.to_thread(require_current_session)
                except AuthError as exc:
                    yield json.dumps({"type": "error", "message": exc.detail, "code": exc.code}, ensure_ascii=False)
                    yield json.dumps({"type": "done"})
                    return
                last_checked = time.monotonic()
            if event.get("type") == "meta":
                meta = {key: value for key, value in event.items() if key != "type"}
            elif event.get("type") == "delta":
                content.append(event.get("content", ""))
            elif event.get("type") == "error":
                failed = True
            elif is_done and not failed and content:
                report = save({**meta, **fields, "content": "".join(content)})
                publish_data_update(data_dir, [dataset], private=True)
                chunk = json.dumps({**event, "archived": True, "report_id": report["id"]}, ensure_ascii=False)
            yield chunk
