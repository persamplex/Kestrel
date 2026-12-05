"""Recover transport before the next request, never replay a send."""
import logging

logger = logging.getLogger(__name__)


class RecoveryManager:
    def __init__(self, driver):
        self.driver = driver
        self.dirty = False

    def mark_failed(self, exc):
        self.dirty = True
        logger.warning("Session marked dirty: %s; no automatic replay", type(exc).__name__)

    async def prepare(self):
        if not self.dirty:
            return
        logger.info("Recovering browser transport before next independent request")
        await self.driver.reconnect()
        self.dirty = False
        logger.info("Browser transport recovery completed")
