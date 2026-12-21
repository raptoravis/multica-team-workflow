"""One immutable seed per test process. Each test owns its checkout and refs."""
import atexit
from functools import lru_cache
from pathlib import Path
import tempfile

from setup_workflow import ROOT, git


@lru_cache(maxsize=1)
def seed():
    tmp = tempfile.TemporaryDirectory()
    atexit.register(tmp.cleanup)
    source = git(ROOT, "rev-parse", "--show-toplevel")
    bare = Path(tmp.name) / "seed.git"
    git(ROOT, "clone", "--bare", "--no-local", "--depth", "1", source, str(bare))
    return bare, source


def clone_fixture(target):
    bare, source = seed()
    git(ROOT, "clone", "--no-local", "--depth", "1", str(bare), str(target))
    git(target, "remote", "set-url", "origin", source)
