from pathlib import Path
from threading import get_ident
from types import SimpleNamespace
from typing import List
from unittest.mock import AsyncMock, Mock
import asyncio

import pytest

from src.config.model_configs import APIProvider, ModelInfo, TaskConfig
from src.llm_models.exceptions import LLMTaskTimeoutError
from src.llm_models.model_client.base_client import APIResponse, RequestTraceContext, ResponseRequest
from src.llm_models import profile_retry, request_snapshot, utils_model
from src.llm_models.request_privacy import suppress_request_snapshots


PROFILE = "A_Memorix.PersonProfileEvidenceClassify"


def test_retry_history_requires_two_timeouts_and_recent_success(monkeypatch: pytest.MonkeyPatch):
    clock = 1000.0
    monkeypatch.setattr(profile_retry, "monotonic", lambda: clock)
    history = profile_retry.ProfileRetryHistory(1)
    options = ["slow", "recent"]
    history.record("slow", timed_out=True)
    history.record("recent", timed_out=False)
    assert history.choose(options) == "slow"
    clock += 901
    history.record("slow", timed_out=True)
    history.record("slow", timed_out=True)
    assert history.choose(options) == "slow"
    history.record("recent", timed_out=False)
    assert history.choose(options) == "recent"
    assert history.choose(["slow", "unknown", "recent"]) == "slow"
    history.forget("recent")
    assert history.choose(options) == "slow"
    history.record("recent", timed_out=False)
    clock += 901
    assert history.choose(options) == "slow"


@pytest.fixture
def routing(monkeypatch: pytest.MonkeyPatch):
    names = ["primary", "backup", "alternate"]
    models = [ModelInfo(name=name, model_identifier=name, api_provider="test", model_type="llm") for name in names]
    task = TaskConfig(model_list=names, hard_timeout=8, selection_strategy="sequential")
    config = SimpleNamespace(
        models=models, api_providers=[APIProvider(name="test")],
        model_task_config=SimpleNamespace(fast_model=task, planner=task),
    )
    manager = SimpleNamespace(get_model_config=lambda: config, reload_revision=100)
    monkeypatch.setattr(utils_model, "config_manager", manager)
    monkeypatch.setattr(utils_model.client_registry, "get_client_class_instance_async", AsyncMock())
    monkeypatch.setattr(utils_model, "has_request_snapshot", lambda error: True)
    monkeypatch.setattr(utils_model, "update_failed_request_attempt", Mock())
    monkeypatch.setattr(utils_model, "mark_request_final_failure", Mock())
    monkeypatch.setattr(utils_model.LLMOrchestrator, "_schedule_llm_error_event", Mock())
    profile_retry.profile_retry_history.cache_clear()
    calls: List[str] = []
    timeouts = {"primary", "backup"}

    async def send(self, api_provider, client, request, model_name):
        calls.append(model_name)
        if model_name in timeouts:
            raise LLMTaskTimeoutError(self.request_type, model_name, self.model_for_task.hard_timeout)
        return APIResponse()

    monkeypatch.setattr(utils_model.LLMOrchestrator, "_attempt_request_on_model_with_timeout", send)

    async def run(request_type=PROFILE, *, task_name="fast_model", model_name=None):
        calls.clear()
        orchestrator = utils_model.LLMOrchestrator(task_name, request_type)
        try:
            await orchestrator._execute_request(utils_model.RequestType.RESPONSE, model_name=model_name)
        finally:
            assert all(usage[2] == 0 for usage in orchestrator.model_usage.values())
        return list(calls)

    yield run, timeouts, calls, manager
    profile_retry.profile_retry_history.cache_clear()


@pytest.mark.asyncio
async def test_profile_retries_keep_primary_and_all_backups(routing):
    run, timeouts, calls, manager = routing
    original = ["primary", "backup", "alternate"]
    assert await run() == original
    assert await run() == original
    assert await run() == ["primary", "alternate"]
    assert await run("expression.selector") == original
    assert await run(task_name="planner") == original
    with pytest.raises(LLMTaskTimeoutError):
        await run(model_name="backup")
    assert calls == ["backup"]
    timeouts.add("alternate")
    with pytest.raises(LLMTaskTimeoutError):
        await run()
    assert calls == ["primary", "alternate", "backup"]
    timeouts.remove("alternate")
    assert await run() == original
    assert await run() == ["primary", "alternate"]
    manager.reload_revision += 1
    assert await run() == original
    timeouts.remove("primary")
    assert await run() == ["primary"]


@pytest.mark.asyncio
async def test_recovered_backup_returns_to_original_position(routing):
    run, timeouts, _, _ = routing
    await run()
    await run()
    timeouts.remove("backup")
    timeouts.add("alternate")
    assert await run() == ["primary", "alternate", "backup"]
    assert await run() == ["primary", "backup"]


@pytest.mark.asyncio
async def test_timeout_serializes_off_loop_and_respects_privacy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    model = ModelInfo(name="test", model_type="llm", api_provider="provider", model_identifier="test")
    provider = APIProvider(name="provider")
    orchestrator = object.__new__(utils_model.LLMOrchestrator)
    orchestrator.task_name = "fast_model"
    orchestrator.request_type = PROFILE
    orchestrator.model_for_task = TaskConfig(hard_timeout=1)
    monkeypatch.setattr(orchestrator, "_attempt_request_on_model", AsyncMock(side_effect=asyncio.TimeoutError))
    monkeypatch.setattr(request_snapshot, "LLM_REQUEST_LOG_DIR", tmp_path)
    write = Mock()
    monkeypatch.setattr(request_snapshot, "_write_snapshot", write)
    original = request_snapshot.serialize_client_request_snapshot
    threads = []

    def track(request):
        threads.append(get_ident())
        return original(request)

    monkeypatch.setattr(request_snapshot, "serialize_client_request_snapshot", track)

    async def timeout():
        trace = RequestTraceContext(task_name="fast_model", request_type=PROFILE)
        request = ResponseRequest(model_info=model, context_items=[], trace_context=trace)
        with pytest.raises(LLMTaskTimeoutError):
            await orchestrator._attempt_request_on_model_with_timeout(provider, None, request, model.name)
        return trace

    with suppress_request_snapshots():
        assert not (await timeout()).snapshot_path
    assert not threads
    write.assert_not_called()
    trace = await timeout()
    assert len(threads) == 1 and threads[0] != get_ident()
    assert Path(trace.snapshot_path).is_relative_to(tmp_path)
    write.assert_called_once()
    snapshot = write.call_args.args[1]
    assert snapshot["request"]["operation"] == "task.hard_timeout"
    assert snapshot["request"]["kind"] == "response"
