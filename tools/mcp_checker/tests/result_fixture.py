import test_checker
from wikicore.base.fsutil import sha256_file
from wikicore.formats.taskmodel import Card, SEC_RESULT, content_sha256

PAGE = "wiki/DEF-0001-klient.md"
QUOTE = "Клиент — тот, кто платит."
CLAIM = "Любой посетитель считается клиентом."


def setup_case(root):
    test_checker.make_vault(root)
    (root / PAGE).write_text("---\nstatus: draft\nsources: []\n---\n# Клиент\n" + QUOTE,
                             encoding="utf-8")
    tid = "T-20261128-001"
    td = root / "workspace/tasks" / tid
    td.mkdir()
    primary = td / "result.md"
    primary.write_text(CLAIM, encoding="utf-8")
    files = [{"role": "primary", "relative_name": primary.name, "sha256": sha256_file(primary)}]
    sha = content_sha256(files)
    card = Card("# Проба\n\n## Цель\nПроверка определения\n\n## Уровень\nL1\n")
    (td / "task_card.md").write_text(card.with_server(SEC_RESULT, {
        "files": files, "content_sha256": sha,
        "basis_references": [{"kind": "wiki", "ref": PAGE, "sha256": sha256_file(root / PAGE)}]}),
        encoding="utf-8")
    return tid, sha
