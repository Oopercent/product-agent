"""Разрешение ссылок на изображения в raw без чтения их содержимого."""
from __future__ import annotations

import os
from pathlib import Path, PurePosixPath

from .markdown import IMAGE_SUFFIXES
from wikicore.base.paths import is_link_or_junction, filename_key, mac_metadata

ATTACHMENT_LIMITATION = (
    "вложения: проверяется наличие и однозначность пути, содержимое изображений "
    "не извлечено и не проверено")


class AttachmentResolver:
    def __init__(self, root: Path):
        self.root = root.resolve()
        self.raw = self.root / "raw"
        self._names: dict[str, list[Path]] | None = None

    def _safe(self, path: Path) -> bool:
        # Junction/symlink запрещены даже при цели внутри raw.
        try:
            rel = path.relative_to(self.raw)
            cur = self.raw
            for part in ("", *rel.parts):
                cur = cur / part
                if is_link_or_junction(cur):
                    return False
            return path.resolve().is_relative_to(self.raw.resolve())
        except (ValueError, OSError, RuntimeError):
            return False

    def _index(self) -> dict[str, list[Path]]:
        if self._names is None:
            names: dict[str, list[Path]] = {}
            if self._safe(self.raw) and self.raw.is_dir():
                def walk_error(error):
                    raise error  # недоступная папка не доказывает уникальность имени

                for directory, dirs, files in os.walk(self.raw, followlinks=False, onerror=walk_error):
                    base = Path(directory)
                    dirs[:] = sorted(d for d in dirs if not mac_metadata(d) and self._safe(base / d))
                    for name in sorted(files):
                        if mac_metadata(name):
                            continue
                        p = base / name
                        if p.suffix.lower() in IMAGE_SUFFIXES and self._safe(p) and p.is_file():
                            names.setdefault(filename_key(name), []).append(p)
            self._names = names
        return self._names

    def resolve(self, target: str, sources: list[str]) -> tuple[str | None, str | None]:
        """Канонический путь или явная диагностика; произвольного выбора нет."""
        target = target.replace("\\", "/")
        parts = PurePosixPath(target).parts
        if not parts or target.startswith("/") or ":" in target or any(
                ord(c) < 32 or c in '<>"?*|' for c in target):
            return None, f"недопустимый путь вложения: {target}"
        if PurePosixPath(target).suffix.lower() not in IMAGE_SUFFIXES:
            return None, f"неподдерживаемое вложение (ожидается PNG/SVG/JPEG): {target}"
        try:
            if "/" not in target:
                candidates = self._index().get(filename_key(target), [])
            elif target.startswith("raw/"):
                candidates = [self.root / target]
            else:
                candidates = [self.root / s.replace("\\", "/") for s in sources
                              if s.replace("\\", "/").startswith("raw/")]
                candidates = [s.parent / target for s in candidates]
            if any(not self._safe(p) for p in candidates):
                return None, f"путь вложения выходит за raw или содержит ссылку/junction: {target}"
            found = sorted({filename_key(p.resolve().relative_to(self.root).as_posix())
                            for p in candidates if p.is_file()})
        except (OSError, RuntimeError, ValueError) as e:
            return None, f"не удалось проверить вложение {target}: {type(e).__name__}"
        if not found:
            return None, f"вложение не найдено: {target}"
        if len(found) != 1:
            return None, f"неоднозначное вложение {target}: " + "; ".join(found)
        return found[0], None
