"""Read existing records without changing their bytes or invalidating plan hashes.
Old machine fields are diagnostic only. Never use them as configuration.
"""
OLD = "wikillm"
NAMES = ("product-agent", OLD)
MARKS = tuple(f"<!-- {name}:server -->" for name in NAMES)
ARCHIVES = tuple(f"Архив задачи ({name})" for name in NAMES)
OLD_FIELDS = {"WIKILLM_" + k: "AGENT_" + k for k in (
    "CONFIG", "AUDIT_CONFIG", "PYTHON", "PANDOC", "JAVA", "CODEX", "CODEX_HOME", "MODEL_API_URL")}
OLD_FIELDS.update(WIKILLM_ROOT="KNOWLEDGE_ROOT", WIKILLM_AGENT_ROOT="AGENT_ROOT",
                  WIKILLM_JAR="AGENT_PLANTUML_JAR", WIKILLM_DOT="AGENT_GRAPHVIZ_DOT",
                  VLAUDE_ROOT="AGENT_EXTENSION_ROOT")


def old_queue(work: dict) -> str:
    """Раньше состояние очереди сохраняло только имя операции."""
    if work.get("name") == "ingest_begin":
        return "begin"
    if work.get("name") == "source_remove":
        return "remove"
    return "short"
