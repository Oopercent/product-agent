import os
import shutil
from pathlib import Path


def vault_rules():
    return Path(os.environ["KNOWLEDGE_ROOT"]) / "workspace/config/lint.yaml"


def clean_guarded_fixture(root):
    """POSIX rmtree uses dir_fd and bare names, which fail absolute-path audit hooks."""
    if os.name == "nt":
        shutil.rmtree(root)
        return
    for parent, directories, files in root.walk(top_down=False):
        for name in files:
            (parent / name).unlink()
        for name in directories:
            (parent / name).rmdir()
    root.rmdir()
