"""Подставной checker для тестов project и checker (рабочий код использует LocalChecker).

Ctx(..., checker=CheckerClient(url, timeout, post=...)) передаёт запрос функции
post(url, json=..., ...). Тесты подставляют post, который возвращает заготовленный ответ
или направляет запрос в обработчик checker. Ошибки транспорта моделируют потерю ответа:
до отправки — dependency_unavailable, после отправки — outcome_unknown.
"""
from __future__ import annotations

from wikicore.base.errors import OpError


class CheckerClient:
    def __init__(self, base_url: str, timeout: float, *, post):
        self.base_url = base_url.rstrip("/")
        self.timeout = float(timeout)
        self._post = post

    def call(self, path: str, payload: dict) -> dict:
        import httpx
        try:
            r = self._post(self.base_url + path, json=payload,
                           headers={"Content-Type": "application/json"}, timeout=self.timeout)
        except (httpx.ConnectError, httpx.ConnectTimeout) as e:
            raise OpError("dependency_unavailable",
                          f"сервер проверок недоступен ({type(e).__name__})") from None
        except httpx.HTTPError as e:
            raise OpError("outcome_unknown",
                          f"ответ сервера проверок не получен ({type(e).__name__}); "
                          "исход выясняется по журналу проверок") from None
        try:
            body = r.json()
        except ValueError:
            raise OpError("outcome_unknown",
                          f"checker вернул HTTP {r.status_code} без разбираемого ответа") from None
        if not isinstance(body, dict) or "outcome" not in body:
            raise OpError("outcome_unknown", "checker вернул ответ неизвестной формы")
        return body
