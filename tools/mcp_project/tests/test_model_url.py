"""Exercise the four HTTP clients without network access."""
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import httpx
import yaml

from wikicore.areas.audit.common import load_settings
from wikicore.areas.web.web_search import WebSettings, call_api
from wikicore.base import config
from wikicore.areas.checks import modelcall
from wikicore.areas.conversion.graphicsrequest import request_batch

FIELD = "AGENT_MODEL_API_URL"


def check(directory):
    raw = config.load_yaml(config.config_path())
    shared = raw["providers"]["routerai"]["url"]
    checker = raw["services"]["checker"]
    checker.update(provider="routerai", second_opinion_wiki_tools=False,
                   consult_enabled=False)
    graphics = raw["services"]["project"]["conversion"]["graphics"]
    graphics.pop("provider", None)
    graphics.pop("timeout_seconds", None)
    path = directory / "servers.yaml"
    path.write_text(yaml.safe_dump(raw), encoding="utf8")
    os.environ.update(AGENT_CONFIG=str(path), CHECKER_MODEL="test", ROUTERAI_API_KEY="stub")
    os.environ.pop(FIELD, None)
    for i, url in enumerate([shared, "https://example.invalid/v1/"]):
        if i:
            os.environ[FIELD] = url
        calls = []

        def post(endpoint, **kwargs):
            calls.append(endpoint)
            return httpx.Response(200, json={"choices": [{"message": {"content": "{}"}}]})

        web = WebSettings.from_config(config.load("web_search"))
        call_api("test", settings=web, filters={}, post=post)
        for service in (config.load("checker").checker, load_settings().service):
            assert service and not modelcall.is_codex(service)
            modelcall.chat(service, [{"role": "user", "content": "test"}], post=post)
        options = config.load("project").project["conversion"]["graphics"]
        request_batch(directory / str(i), [{"id": "a", "text": "test", "data": b"x"}],
                      "test", options=options, post=post)
        assert calls == [url.rstrip("/") + "/chat/completions"] * 4, calls

    for bad in ("", "http://example.org", "https://", "https://x:bad", "https://a b", "https://x@y"):
        os.environ[FIELD] = bad
        for load in (lambda: config.load("checker"), lambda: config.load("project"),
                     lambda: config.load("web_search"), load_settings):
            try:
                load()
            except config.ConfigError as exc:
                assert FIELD in str(exc)
            else:
                raise AssertionError(bad)
    del os.environ[FIELD]
    raw["providers"]["routerai"]["url"] = ""
    try:
        config.model_url(raw)
    except config.ConfigError as exc:
        assert "providers.routerai.url" in str(exc)
    else:
        raise AssertionError("empty common URL accepted")


if __name__ == "__main__":
    with TemporaryDirectory() as tmp, patch.dict(os.environ):
        check(Path(tmp))
    print("HTTP clients OK")
