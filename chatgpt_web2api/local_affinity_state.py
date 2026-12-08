"""Atomic, private metadata snapshots for a single persistent browser profile."""
import json
import logging
import os
import stat
import tempfile
from pathlib import Path

logger=logging.getLogger(__name__)
MAX_STATE_BYTES=2*1024*1024


def state_path(config,name):
    override=os.getenv("KESTREL_AFFINITY_STATE_DIR")
    if override=="0":return None
    if override:return Path(override)/name
    # The persistent-container profile and its state share the existing
    # mounted volume. Generic library/test profiles remain process-local.
    if Path(config.chrome.user_data_dir).resolve().parent==Path("/data"):
        return Path("/data/kestrel-state")/name
    return None


class LocalState:
    def __init__(self,path):
        self.path=Path(path) if path is not None else None
        self.usable=self.path is not None

    def load(self):
        if not self.usable:return None
        try:
            fd=os.open(self.path,os.O_RDONLY|os.O_NOFOLLOW)
            with os.fdopen(fd,"rb") as f:
                st=os.fstat(f.fileno())
                if (not stat.S_ISREG(st.st_mode) or st.st_uid!=os.getuid()
                        or st.st_mode&0o077 or st.st_size>MAX_STATE_BYTES):
                    raise ValueError("Invalid local state permissions or size")
                raw=f.read(MAX_STATE_BYTES+1)
            if len(raw)>MAX_STATE_BYTES:raise ValueError("State size limit")
            data=json.loads(raw)
            if not isinstance(data,dict) or data.get("version")!=1:
                raise ValueError("Invalid local state format")
            return data
        except FileNotFoundError:return None
        except (OSError,ValueError,TypeError,RecursionError):
            self.usable=False
            logger.warning("LOCAL_STATE_LOAD_FAILED file=%s",self.path.name)
            return None

    def save(self,data):
        if not self.usable:return False
        tmp=None
        try:
            raw=json.dumps({"version":1,**data},ensure_ascii=True,separators=(",",":"),allow_nan=False).encode()
            if len(raw)>MAX_STATE_BYTES:raise ValueError("State size limit")
            self.path.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
            st=self.path.parent.stat()
            if st.st_uid!=os.getuid() or st.st_mode&0o077 or self.path.parent.is_symlink():
                raise ValueError("Invalid local state directory")
            fd,tmp=tempfile.mkstemp(prefix=".state-",dir=self.path.parent)
            with os.fdopen(fd,"wb") as f:
                f.write(raw)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp,self.path)
            tmp=None
            fd=os.open(self.path.parent,os.O_RDONLY|os.O_DIRECTORY)
            try:os.fsync(fd)
            finally:os.close(fd)
            return True
        except (OSError,ValueError,TypeError,RecursionError):
            logger.warning("LOCAL_STATE_SAVE_FAILED file=%s",self.path.name)
            return False
        finally:
            if tmp is not None:
                try:os.unlink(tmp)
                except OSError:pass
