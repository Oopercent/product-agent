"""Общий HTTP-транспорт моделей: OpenAI-совместимый POST /chat/completions.

Модуль отвечает только за отправку: адрес, заголовки с ключом, функцию отправки по
умолчанию (httpx.post) и признак «запрос точно не ушёл». Разбор ответа, журнал и
сообщения остаются у вызывающих: modelcall (checker, аудит), web_search_server,
graphicsrequest. Значение ключа не возвращается и не попадает в исключения.
"""
from __future__ import annotations


def chat_endpoint(base_url: str) -> str:
    """Базовый адрес шлюза → адрес /chat/completions."""
    url = base_url.rstrip("/")
    return url if url.endswith("/chat/completions") else url + "/chat/completions"


def auth_headers(key: str) -> dict:
    return {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}


def default_post(post=None):
    """Переданная функция отправки (тесты, учёт расхода) или httpx.post."""
    if post is not None:
        return post
    import httpx
    return httpx.post


def post_chat(url: str, key: str, *, timeout, body: dict | None = None,
              wire: bytes | None = None, post=None, **options):
    """Один POST без повтора. body отправляется как JSON, wire — как готовые байты.

    Исключения транспорта не перехватываются: исход классифицирует вызывающий
    (см. not_sent_errors).
    """
    payload = {"json": body} if wire is None else {"content": wire}
    return default_post(post)(url, **payload, headers=auth_headers(key), timeout=timeout,
                              **options)


def not_sent_errors(*, pool_timeout: bool = False, connect_error: bool = True) -> tuple:
    """Исключения httpx, при которых запрос не был передан шлюзу.

    ConnectTimeout — всегда. ConnectError (отказ в соединении) и PoolTimeout вызывающий
    включает явно: проверки и поиск считают ConnectError неотправкой, графика — нет.
    Прочие httpx.HTTPError означают, что запрос мог быть исполнен.
    """
    import httpx
    errors = [httpx.ConnectTimeout]
    if connect_error:
        errors.append(httpx.ConnectError)
    if pool_timeout:
        errors.append(httpx.PoolTimeout)
    return tuple(errors)
