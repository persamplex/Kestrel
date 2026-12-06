"""Drained, budgeted container recovery; never retries a submitted prompt."""
import asyncio
import json
import logging
import os
import stat
import tempfile
import time
from pathlib import Path

logger=logging.getLogger(__name__)

def restart_permitted(pool):
    return bool(pool.pool.closed and not pool.pool.leased and not pool.pool.creating
        and not getattr(pool.pool,"recycling",{}) and not pool.engine.active and not pool.engine.pending and not pool.runtime.inflight
        and not pool.guard.auth_blocked and not pool.guard.remaining()
        and pool.outer._breakers.first_open() is None)

def consume_restart_budget(path, now=None, *, window=600, limit=2):
    """Persist across container restarts; invalid/unwritable state suppresses restart."""
    path=Path(path)
    now=time.time() if now is None else now
    temp=None
    try:
        # The persistent login directory is owned by the service account.
        directory=path.parent
        st=directory.lstat()
        if not stat.S_ISDIR(st.st_mode) or st.st_uid!=os.getuid() or st.st_mode&0o077:
            return False
        try:
            fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW)
        except FileNotFoundError:
            history=[]
        else:
            with os.fdopen(fd) as inp:
                st=os.fstat(inp.fileno())
                if not stat.S_ISREG(st.st_mode) or st.st_uid!=os.getuid() or st.st_size>4096:
                    return False
                history=json.load(inp)
        if not isinstance(history,list) or any(type(t) not in (int,float) or not 0<=t<=now for t in history):
            return False
        history=[t for t in history if now-t<window]
        if len(history)>=limit:
            return False
        fd,temp=tempfile.mkstemp(prefix=".pool-restart-",dir=directory)
        with os.fdopen(fd,"w") as out:
            json.dump(history+[now],out)
            out.flush();os.fsync(out.fileno())
        os.replace(temp,path);temp=None
        return True
    except (OSError,ValueError,TypeError):
        return False
    finally:
        if temp is not None:
            try:os.unlink(temp)
            except OSError:pass

async def watch_fatal_pool(pool,budget_path,request_shutdown,*,poll=5,grace=15):
    first=None
    while True:
        await asyncio.sleep(poll)
        if not restart_permitted(pool):
            first=None
            continue
        if first is None:
            first=time.monotonic()
            pool.supervisor_restart_state="waiting_for_grace"
        if time.monotonic()-first<grace:
            continue
        if not consume_restart_budget(budget_path):
            pool.supervisor_restart_state="budget_blocked"
            logger.error("Fatal pool recovery suppressed by persistent restart budget")
            return
        pool.supervisor_restart_state="requested"
        logger.warning("Drained fatal pool; requesting controlled container recovery")
        request_shutdown()
        return
