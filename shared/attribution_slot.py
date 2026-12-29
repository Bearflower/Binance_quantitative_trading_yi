import fcntl, os, stat
from contextlib import contextmanager


def _verify(fd, path):
    fd_st = os.fstat(fd)
    path_st = os.lstat(path)
    if (not stat.S_ISREG(fd_st.st_mode) or not stat.S_ISREG(path_st.st_mode)
            or fd_st.st_dev != path_st.st_dev or fd_st.st_ino != path_st.st_ino
            or fd_st.st_nlink != 1 or path_st.st_nlink != 1):
        raise RuntimeError("unsafe attribution slot")


@contextmanager
def attribution_slot(path, exclusive=False):
    p = os.fsdecode(path)
    if not os.path.isabs(p) or os.path.basename(p) != "attribution.slot":
        raise ValueError("path must be an absolute attribution.slot path")
    fd = os.open(p, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
    try:
        _verify(fd, p)
        fcntl.flock(fd, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB)
        try:
            _verify(fd, p)
            yield
        finally:
            _verify(fd, p)
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)
