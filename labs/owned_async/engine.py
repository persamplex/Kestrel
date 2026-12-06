"""Compatibility import for the shared dispatcher used by local fixtures."""
from chatgpt_web2api.async_dispatch import Busy, Dispatcher, Job, QueueTimeout, StageTimeout, clock, resources

__all__ = ["Busy", "Dispatcher", "Job", "QueueTimeout", "StageTimeout", "clock", "resources"]
