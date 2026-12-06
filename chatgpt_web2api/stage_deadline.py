"""Strict internal-operation deadlines; never wrap model generation."""
import asyncio
from contextlib import asynccontextmanager

class StageDeadline(TimeoutError):
    def __init__(self,stage):
        self.stage=stage
        super().__init__(f"{stage} deadline exceeded")

@asynccontextmanager
async def stage_deadline(stage,seconds):
    try:
        async with asyncio.timeout(seconds):
            yield
    except StageDeadline:
        raise
    except TimeoutError as exc:
        from .kestrel import mark_label
        mark_label("timeout_stage",stage)
        raise StageDeadline(stage) from exc
