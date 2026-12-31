"""Сервер чтения wiki. --persistent включает постоянный режим без квитанций.

Codex CLI запускает сервер на одну попытку. Checker передаёт настройки через
`-c mcp_servers.wiki_ro.*`. Аргументы запуска:
  --root      корень базы (wiki читается из <root>/wiki);
  --receipts  файл квитанций во временной папке попытки;
  --attempt   идентификатор попытки, который выдал checker;
  --budget-chars  объём выдачи на попытку в символах;
  --rules     путь к lint.yaml (по умолчанию <root>/workspace/config/lint.yaml).
Реестр — только wiki_page_list, wiki_page_search, wiki_graph_read, wiki_page_read
(wikicore/entry/wikiroserver.py). Записи в базу нет.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

TOOLS = Path(__file__).resolve().parent.parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))


def main(argv=None) -> None:
    import anyio

    from wikicore.areas.wiki.wikireader import WikiReader
    from wikicore.entry.wikiroserver import serve_stdio
    ap = argparse.ArgumentParser(prog="wiki_ro_server")
    from wikicore.base.config import runtime
    root = runtime()
    ap.add_argument("--persistent", action="store_true")
    ap.add_argument("--root")
    ap.add_argument("--receipts")
    ap.add_argument("--attempt")
    ap.add_argument("--budget-chars", type=int)
    ap.add_argument("--rules")
    a = ap.parse_args(argv)
    if not (root / "wiki").is_dir():
        sys.exit("wiki_ro: нет папки wiki в корне базы")
    if a.persistent:
        if any(v is not None for k, v in vars(a).items() if k != "persistent"):
            ap.error("--persistent несовместим с параметрами попытки")
        reader = WikiReader(root, persistent=True)
    else:
        if not (a.root and a.receipts and a.attempt and a.budget_chars and a.budget_chars > 0):
            ap.error("нужны --root --receipts --attempt --budget-chars")
        if Path(a.root).resolve() != root or Path(a.receipts).resolve().is_relative_to(root):
            ap.error("проверьте --root и путь квитанций вне базы")
        reader = WikiReader(root, receipts_path=a.receipts, attempt_id=a.attempt,
                            budget_chars=a.budget_chars, rules_path=a.rules)
    anyio.run(serve_stdio, reader)


if __name__ == "__main__":
    main()
