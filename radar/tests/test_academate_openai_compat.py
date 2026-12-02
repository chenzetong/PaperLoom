"""Exercise the image-layer patch against a disposable copy of the real engine."""
from __future__ import annotations

import hashlib
import importlib
import io
import json
import shutil
import subprocess
import sys
import urllib.request
from pathlib import Path
from types import SimpleNamespace

import pytest

PROJECT = Path(__file__).resolve().parents[2]
UPSTREAM = PROJECT.parent / "academate-paper-server" / "backend" / "app"
PATCHER = PROJECT / "deploy" / "patches" / "apply_academate_openai_compat.py"


def _hashes(root):
    return {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in root.rglob("*") if p.is_file()}


@pytest.fixture(scope="module")
def patched_app(tmp_path_factory):
    assert UPSTREAM.is_dir(), "Tests require the adjacent academate-paper-server checkout"
    before = _hashes(UPSTREAM)
    target = tmp_path_factory.mktemp("academate") / "app"
    shutil.copytree(UPSTREAM, target)
    command = [sys.executable, str(PATCHER), str(target)]
    first = subprocess.run(command, check=True, capture_output=True, text=True)
    assert "6 files updated" in first.stdout
    once = _hashes(target)
    second = subprocess.run(command, check=True, capture_output=True, text=True)
    assert "0 files updated" in second.stdout
    assert _hashes(target) == once
    assert _hashes(UPSTREAM) == before
    sys.path.insert(0, str(target.parent))
    yield target
    sys.path.remove(str(target.parent))
    for name in list(sys.modules):
        if name == "app" or name.startswith("app."):
            del sys.modules[name]
    assert _hashes(UPSTREAM) == before


def test_patch_fails_before_any_writes_on_upstream_drift(patched_app, tmp_path):
    target = tmp_path / "app"
    shutil.copytree(UPSTREAM, target)
    file = target / "infrastructure/llm/qa.py"
    file.write_text(file.read_text().replace('normalized not in {"glm", "deepseek"}', 'normalized not in {"glm"}'))
    before = _hashes(target)
    result = subprocess.run([sys.executable, str(PATCHER), str(target)], capture_output=True, text=True)
    assert result.returncode != 0
    assert "Unsupported AcadeMate source" in result.stderr
    assert _hashes(target) == before


@pytest.mark.parametrize("provider", ["glm", "deepseek", "openai", "openai_compatible", "anthropic"])
@pytest.mark.parametrize("api_base", ["", "https://gateway.example/v1"])
def test_task_credential_selection(patched_app, provider, api_base):
    select = importlib.import_module("app.application.credentials").select_llm_task_credential
    metadata = SimpleNamespace(id="key-id", provider=provider, api_base=api_base, model="test",
                               configured=True, requires_reentry=False)
    service = SimpleNamespace(default_for_user=lambda uid: metadata)
    options = dict(user_id="owner", environment_configured=True, environment_provider=provider,
                   environment_api_base=api_base, environment_model="test")
    for credential_service in (service, None):
        credential = select(credential_service=credential_service, **options)
        if provider == "anthropic" or (not api_base and provider != "openai"):
            assert credential is None
        else:
            assert credential.provider == provider
            assert credential.api_base == (api_base or "https://api.openai.com/v1")
    metadata.requires_reentry = True
    assert select(credential_service=service, **options) is None


@pytest.mark.parametrize("provider", ["openai", "openai_compatible", "glm", "deepseek"])
@pytest.mark.parametrize("kind", ["translation", "qa", "paper_map"])
def test_real_chat_wire_payload_and_fenced_output(patched_app, monkeypatch, provider, kind):
    module = importlib.import_module(f"app.infrastructure.llm.{kind}")
    builders = {"translation": "build_translator", "qa": "build_question_answerer", "paper_map": "build_paper_map_generator"}
    client = getattr(module, builders[kind])(api_key="SECRET", model="tiny-model", api_base="https://gateway.example/v1",
                                           provider=provider, timeout_seconds=15)
    seen = []
    if kind == "translation":
        domain = importlib.import_module("app.domain.translation")
        request = domain.TranslationRequest("zh-CN", "Paper", None, None, None,
                                            (domain.TranslationUnit("title", "Hello"),))
        answer = {"translations": [{"unit_key": "title", "translated_segments": [
            {"segment_key": "TEXT_0", "translated_text": "你好"}], "entities": []}]}
    elif kind == "qa":
        domain = importlib.import_module("app.domain.qa")
        request = domain.QARequest("q", "What?", "paper", "Paper", "ORIGINAL", None, (), 100)
        answer = {"answer": "The answer.", "citations": []}
    else:
        domain = importlib.import_module("app.domain.paper_map")
        candidates = tuple(domain.PaperMapQuestionCandidate(f"q{i}", f"Question {i}?", "method") for i in range(4))
        request = domain.PaperMapPlanRequest("paper", "Paper", "Abstract", candidates, (), 100)
        answer = {"primary_type": "METHOD", "secondary_types": [], "confidence": 0.9,
                  "questions": [{"question_key": f"q{i}", "rationale": "Relevant", "evidence_block_ids": []} for i in range(4)]}

    def urlopen(req, *, timeout):
        assert timeout == 15
        assert req.full_url == "https://gateway.example/v1/chat/completions"
        assert req.get_header("Authorization") == "Bearer SECRET"
        seen.append(json.loads(req.data))
        response = io.BytesIO(json.dumps({"choices": [{"message": {"content": "```json\n" + json.dumps(answer) + "\n```"}}]}).encode())
        response.headers = {"x-request-id": "request-id"}
        return response

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    if kind == "translation":
        assert client.translate(request, system_prompt="Translate").translations == {"title": "你好"}
    elif kind == "qa":
        assert client.answer(request, system_prompt="Answer").answer == "The answer."
    else:
        assert len(client.plan(request, system_prompt="Plan").questions) == 4
    assert len(seen) == 1
    payload = seen[0]
    expected = {"model", "messages", "response_format", "stream"}
    if kind != "translation":
        expected.add("max_tokens")
    if provider in {"glm", "deepseek"}:
        expected.add("thinking")
        thinking = "enabled" if kind == "paper_map" and provider == "glm" else "disabled"
        assert payload["thinking"] == {"type": thinking}
        if thinking == "enabled":
            expected.add("reasoning_effort")
            assert payload["reasoning_effort"] == "high"
    assert set(payload) == expected


@pytest.mark.parametrize("kind,builder", [("translation", "build_translator"), ("qa", "build_question_answerer"),
                                         ("paper_map", "build_paper_map_generator")])
def test_builder_defaults_and_validation(patched_app, kind, builder):
    build = getattr(importlib.import_module(f"app.infrastructure.llm.{kind}"), builder)
    options = dict(api_key="SECRET", model="test", api_base="", timeout_seconds=15)
    assert build(provider="openai", **options)._endpoint() == "https://api.openai.com/v1/chat/completions"
    assert "bigmodel.cn" in build(provider="glm", **options)._endpoint()
    for provider in ("deepseek", "openai_compatible", "anthropic"):
        with pytest.raises(ValueError):
            build(provider=provider, **options)


@pytest.mark.parametrize("api_base,expected", [
    ("", "OpenAIResponsesRenderRepairClient"),
    ("https://api.openai.com/v1", "OpenAIResponsesRenderRepairClient"),
    ("https://api.openai.com/v1/", "OpenAIResponsesRenderRepairClient"),
    ("https://gateway.example/v1", "OpenAICompatibleChatRenderRepairClient"),
    ("https://api.openai.com.evil.test/v1", "OpenAICompatibleChatRenderRepairClient"),
])
def test_render_repair_custom_host_routing(patched_app, api_base, expected):
    module = importlib.import_module("app.infrastructure.llm.render_repair")
    client = module.build_render_repair_client(api_key="SECRET", model="test", api_base=api_base, provider="openai")
    assert type(client).__name__ == expected
    assert client._endpoint().endswith("/responses" if "Responses" in expected else "/chat/completions")
