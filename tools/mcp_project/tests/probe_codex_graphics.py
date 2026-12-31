"""ЖИВАЯ проба описания графики через Codex. Вызывает модель.

Запускать только по прямому слову владельца на этот вызов. При исходе unknown или отказе не
повторять: прочитать result.json в папке пробы и спросить владельца.

Одна пачка из трёх синтетических изображений с вымышленными данными (synthetic_graphics.py)
уходит рабочим адаптером graphicsrequest.request_batch с настройками провайдера codex из
servers.yaml (модель и уровень усилий провайдера, тайм-аут пачки 480 с). Конфигурация на
диске не меняется: graphics.provider=codex подставляется только в памяти. Запись попытки
(intent.json, result.json) — в папке, переданной аргументом; она должна быть вне базы и
пустой. Повторный запуск с той же папкой новой отправки не делает (result → reused,
intent без result → unknown).

  & $env:AGENT_PYTHON -B mcp_project\\tests\\probe_codex_graphics.py <папка пробы>
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent.parent))

import synthetic_graphics as S  # noqa: E402
from wikicore.base.config import _graphics_provider, config_path, load_yaml  # noqa: E402
from wikicore.base.conversionconfig import parse_conversion  # noqa: E402
from wikicore.areas.conversion.graphicsprovider import graphics_model  # noqa: E402
from wikicore.areas.conversion.graphicsrequest import request_batch  # noqa: E402


def main() -> int:
    if len(sys.argv) != 2:
        print(__doc__)
        return 2
    scope = Path(sys.argv[1]).resolve()
    root = Path(os.environ["KNOWLEDGE_ROOT"]).resolve()
    if root in scope.parents or scope == root:
        print("папка пробы должна быть вне базы")
        return 2
    raw = load_yaml(config_path())
    conv = parse_conversion({**raw["services"]["project"]["conversion"],
                             "call_budget_seconds": 600})
    conv["graphics"]["provider"] = "codex"
    _graphics_provider(conv, raw)
    options = conv["graphics"]
    items = S.items()
    result = request_batch(scope, items, graphics_model(options), options=options)
    summary = {k: result.get(k) for k in ("status", "reason", "reused", "model", "sent")}
    summary["diagnostics"] = result.get("diagnostics")
    summary["checks"] = [{k: c.get(k) for k in ("id", "insertable", "language_ok", "unreliable",
                                                 "number_count", "removed_number_count",
                                                 "number_removals", "source_text_duplicate")}
                         for c in result.get("checks") or []]
    summary["descriptions"] = result.get("descriptions")
    summary["raw_response"] = result.get("raw_response")
    summary["images"] = [{"id": i["id"], "bytes": len(i["data"])} for i in items]
    print(json.dumps(summary, ensure_ascii=False, indent=1))
    return 0 if result.get("status") == "completed" else 1


if __name__ == "__main__":
    sys.exit(main())
