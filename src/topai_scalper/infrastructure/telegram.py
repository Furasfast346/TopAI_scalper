from __future__ import annotations

import asyncio
import logging

import aiohttp

log = logging.getLogger(__name__)


class TelegramNotifier:
    def __init__(self, token: str = "", chat_id: str = ""):
        self.token, self.chat_id = token.strip(), chat_id.strip()
        self.enabled = bool(self.token and self.chat_id)
        self.queue: asyncio.Queue[str | None] = asyncio.Queue(maxsize=300)
        self.session: aiohttp.ClientSession | None = None
        self.worker: asyncio.Task | None = None

    async def start(self) -> None:
        if not self.enabled or self.worker is not None:
            return
        self.session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=8))
        self.worker = asyncio.create_task(self._run(), name="telegram-notifier")

    def send(self, message: str) -> None:
        if not self.enabled:
            return
        try:
            self.queue.put_nowait(message[:3900])
        except asyncio.QueueFull:
            log.warning("Telegram notifier queue is full; dropping notification")

    async def _run(self) -> None:
        assert self.session is not None
        url = f"https://api.telegram.org/bot{self.token}/sendMessage"
        while True:
            message = await self.queue.get()
            try:
                if message is None:
                    return
                for attempt in range(3):
                    try:
                        async with self.session.post(url, json={"chat_id": self.chat_id, "text": message,
                                                                  "disable_web_page_preview": True}) as response:
                            if response.status == 200:
                                break
                            body = (await response.text())[:200]
                            if response.status < 500 and response.status != 429:
                                log.error("Telegram rejected message: HTTP %s %s", response.status, body)
                                break
                    except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                        log.warning("Telegram send failed: %s", exc)
                    if attempt < 2:
                        await asyncio.sleep(attempt + 1)
            finally:
                self.queue.task_done()

    async def close(self) -> None:
        if not self.worker:
            return
        await self.queue.join()
        self.queue.put_nowait(None)
        await self.worker
        self.worker = None
        if self.session:
            await self.session.close()
            self.session = None
