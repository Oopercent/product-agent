"""Извлечение иллюстраций PDF и EPUB с локальным ответом вместо запроса к модели."""
import json
import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from conversion_samples import ConversionCase
from wikicore.areas.conversion.conversiongraphics import finalize_graphics


def response(url, **kwargs):
    content = json.loads(kwargs["content"])["messages"][0]["content"]
    ids = [part["text"].splitlines()[0][3:] for part in content
           if part["type"] == "text" and part["text"].startswith("id=")]
    descriptions = [{"id": key, "kind": "none", "topic": [], "structure": [], "pattern": []}
                    for key in ids]
    answer = json.dumps({"descriptions": descriptions})
    return SimpleNamespace(status_code=200, json=lambda: {
        "choices": [{"finish_reason": "stop", "message": {"content": answer}}], "usage": {}})


class Graphics(ConversionCase):
    def test_auto(self):
        ctx = SimpleNamespace(vault=SimpleNamespace(root=self.root))
        settings = {"python": self.programs["python"], "graphics": {"api_key_env": "TEST_GRAPHICS_KEY"}}
        for source in (self.epub(), self.pdf()):
            with self.subTest(format=source.suffix):
                work = self.root / source.stem
                result = self.worker(source, work)
                self.assertEqual(result["status"], "text_complete")
                post = Mock(side_effect=response)
                summary = finalize_graphics(ctx, source, work, settings, "auto", post=post)
                self.assertEqual(summary["status"], "completed", summary)
                self.assertEqual(summary["selected_images"], 1)
                post.assert_called_once()


if __name__ == "__main__":
    unittest.main()
