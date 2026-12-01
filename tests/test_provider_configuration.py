"""Credential routing checks. All provider calls are mocked."""

import os
import runpy
from pathlib import Path
from unittest.mock import Mock

import httpx
import pytest

from jev_ultrafast import model
from jev_ultrafast.demo import load_environment


def test_env_loader_reads_windows_bom_without_aliasing_keys(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(os, "environ", {})
    (tmp_path / ".env.local").write_text("GEMINI_API_KEY=fake-google-key\n", encoding="utf-8-sig")

    load_environment()

    assert os.environ["GEMINI_API_KEY"] == "fake-google-key"
    assert "TEXT_MODEL_API_KEY" not in os.environ


@pytest.mark.parametrize("endpoint", [None, "https://example.invalid/v1"])
def test_gemini_key_stops_before_other_provider_requests(monkeypatch, endpoint):
    monkeypatch.setenv("GEMINI_API_KEY", "fake-google-key")
    monkeypatch.delenv("TEXT_MODEL_API_KEY", raising=False)
    monkeypatch.delenv("TEXT_MODEL_BASE_URL", raising=False)
    if endpoint:
        monkeypatch.setenv("TEXT_MODEL_BASE_URL", endpoint)
    monkeypatch.setenv("TEXT_MODEL", "deepseek-chat")
    post = Mock(side_effect=AssertionError("unexpected provider request"))
    monkeypatch.setattr(model, "post_json", post)

    with pytest.raises(ValueError, match="GEMINI_API_KEY requires"):
        model.choose_llm([], {}, {}, "Review a fixture", [])
    with pytest.raises(ValueError, match="GEMINI_API_KEY requires"):
        model.field_text({"goal": "Enter fixture text"})
    post.assert_not_called()


def test_explicit_google_configuration_uses_gemini_key(monkeypatch):
    endpoint = "https://generativelanguage.googleapis.com/v1beta/openai"
    monkeypatch.setenv("TEXT_MODEL_BASE_URL", endpoint + "/")
    monkeypatch.setenv("TEXT_MODEL", "gemini-test-model")
    monkeypatch.setenv("TEXT_MODEL_API_KEY", " ")
    monkeypatch.setenv("GEMINI_API_KEY", "fake-google-key")
    post = Mock(return_value={"choices": [{"message": {"content": '{"operation":"DONE","target":null}'}}]})
    monkeypatch.setattr(model, "post_json", post)

    model.choose_llm(["DONE"], {}, {}, "Review a fixture", [])

    assert post.call_args.args[:2] == (endpoint + "/chat/completions", "fake-google-key")


def test_openrouter_probe_rejects_another_provider_before_creating_a_client(monkeypatch, tmp_path):
    script = Path(__file__).resolve().parents[1] / "scripts/probe_models.py"
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("TEXT_MODEL_API_KEY", "fake-google-key")
    monkeypatch.setenv("TEXT_MODEL_BASE_URL", "https://generativelanguage.googleapis.com/v1beta/openai")
    client = Mock(side_effect=AssertionError("unexpected HTTP client"))
    monkeypatch.setattr(httpx, "Client", client)

    with pytest.raises(SystemExit, match="OpenRouter"):
        runpy.run_path(str(script))
    client.assert_not_called()
