import os
from pathlib import Path


def vault_rules():
    return Path(os.environ["KNOWLEDGE_ROOT"]) / "workspace/config/lint.yaml"
