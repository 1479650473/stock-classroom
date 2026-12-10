# -*- coding: utf-8 -*-
"""agent_runtime 蓝图的接口测试（不启动真实 dsh 进程）."""
from __future__ import annotations

import json
import os
import tempfile
import unittest
import urllib.error
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from backend.agent_runtime import model_config
from backend.api.blueprints import agent_runtime as bp_module


@dataclass
class FakeStatus:
    running: bool = True
    ready: bool = True
    pid: int = 4321
    port: int = 3082
    profile: str = "quant-company"
    started_at: str = "2026-11-03T05:00:00+08:00"
    log_file: str = "D:/dev/state/logs/runtime.log"
    detail: str = "-"


class FakeManager:
    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self.missing: list[str] = []
        self.config = SimpleNamespace(profile="quant-company")

    def status(self, probe: bool = True) -> FakeStatus:
        self.calls.append(("status", probe))
        return FakeStatus()

    def health_summary(self):
        self.calls.append(("health_summary",))
        return {"ready": True, "setup_problem": None, "runtime_state": "ready",
                "detail": "Orchestrator is ready", "paused": False,
                "load": {"running": 1, "queued": 0, "maxWorkers": 3}}

    def start(self, force: bool = False) -> FakeStatus:
        self.calls.append(("start", force))
        return FakeStatus()

    def stop(self) -> bool:
        self.calls.append(("stop",))
        return True

    def ensure_profile(self) -> bool:
        self.calls.append(("ensure_profile",))
        return False

    def missing_bundles(self) -> list[str]:
        return list(self.missing)

    def tail_log(self, lines: int) -> list[str]:
        self.calls.append(("tail_log", lines))
        return [f"line-{index}" for index in range(lines)][-3:]


class AgentRuntimeBlueprintTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        from backend.api.server import create_app

        cls.app = create_app()
        cls.app.config.update(TESTING=True)

    def setUp(self) -> None:
        self.manager = FakeManager()
        patcher = mock.patch.object(bp_module, "_MANAGER", self.manager)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.client = self.app.test_client()

    def test_status_returns_runtime_fields(self) -> None:
        response = self.client.get("/api/agent_runtime/status")
        self.assertEqual(response.status_code, 200)
        body = response.get_json()
        self.assertEqual(body["code"], 0)
        self.assertTrue(body["data"]["ready"])
        self.assertEqual(body["data"]["port"], 3082)
        self.assertEqual(self.manager.calls, [("status", True)])

    def test_health_returns_summary(self) -> None:
        response = self.client.get("/api/agent_runtime/health")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.get_json()["data"]["ready"])

    def test_health_unreachable_returns_503(self) -> None:
        self.manager.health_summary = lambda: None  # type: ignore[method-assign]
        response = self.client.get("/api/agent_runtime/health")
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.get_json()["data"], None)
        self.assertEqual(response.get_json()["error"]["code"], "agent_runtime_unreachable")

    def test_start_ensures_profile_then_starts(self) -> None:
        response = self.client.post("/api/agent_runtime/start?force=1")
        self.assertEqual(response.status_code, 200)
        body = response.get_json()["data"]
        self.assertTrue(body["running"])
        self.assertFalse(body["profile_created"])
        self.assertIn(("ensure_profile",), self.manager.calls)
        self.assertIn(("start", True), self.manager.calls)

    def test_stop_returns_status(self) -> None:
        response = self.client.post("/api/agent_runtime/stop")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.get_json()["data"]["stopped"])

    def test_ensure_profile_reports_missing_bundles(self) -> None:
        self.manager.missing = ["dsh-superagent"]
        response = self.client.post("/api/agent_runtime/ensure-profile")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["data"]["missing_bundles"], ["dsh-superagent"])

    def test_logs_clamps_lines(self) -> None:
        response = self.client.get("/api/agent_runtime/logs?lines=999999")
        self.assertEqual(response.status_code, 200)
        self.assertIn(("tail_log", 2000), self.manager.calls)
        self.assertEqual(response.get_json()["data"]["lines"], ["line-1997", "line-1998", "line-1999"])


class FakeModelManager:
    """模型配置 API 用的假 manager：只暴露 config + 状态/启停。"""

    def __init__(self, *, model_config_path: Path, model_key_file: Path) -> None:
        self.calls: list[tuple] = []
        self.running = False
        self.restart_error: Exception | None = None
        self.config = SimpleNamespace(
            profile="quant-company",
            port=3082,
            model_config_path=model_config_path,
            model_key_file=model_key_file,
        )

    def _status(self) -> FakeStatus:
        return FakeStatus(
            running=self.running,
            ready=self.running,
            pid=4321 if self.running else None,
        )

    def status(self, probe: bool = True) -> FakeStatus:
        self.calls.append(("status", probe))
        return self._status()

    def ensure_profile(self) -> bool:
        self.calls.append(("ensure_profile",))
        return False

    def start(self, force: bool = False) -> FakeStatus:
        self.calls.append(("start", force))
        self.running = True
        return self._status()

    def restart(self, timeout: float | None = None) -> FakeStatus:
        self.calls.append(("restart", timeout))
        if self.restart_error is not None:
            raise self.restart_error
        self.running = True
        return self._status()


class FakeModelResponse:
    """最小可用的 urlopen 响应替身（上下文管理器 + read）。"""

    def __init__(self, payload: object, status: int = 200) -> None:
        self.status = status
        self._body = (
            payload
            if isinstance(payload, bytes)
            else json.dumps(payload, ensure_ascii=False).encode("utf-8")
        )

    def read(self, size: int = -1) -> bytes:
        return self._body

    def __enter__(self) -> "FakeModelResponse":
        return self

    def __exit__(self, *exc: object) -> bool:
        return False


class AgentRuntimeModelsApiTest(unittest.TestCase):
    """GET/PUT /models 与 POST /models/test（不联网、不读真实 ~/.dsh）。"""

    @classmethod
    def setUpClass(cls) -> None:
        from backend.api.server import create_app

        cls.app = create_app()
        cls.app.config.update(TESTING=True)

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="agent-runtime-models-api-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.model_config_path = self.root / "state" / "model_providers.json"
        self.model_key_file = self.root / "credentials.yaml"
        self.manager = FakeModelManager(
            model_config_path=self.model_config_path,
            model_key_file=self.model_key_file,
        )
        patcher = mock.patch.object(bp_module, "_MANAGER", self.manager)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.real_company_audit = bp_module._company_audit
        audit_patcher = mock.patch.object(bp_module, "_company_audit")
        self.company_audit = audit_patcher.start()
        self.addCleanup(audit_patcher.stop)
        self.client = self.app.test_client()
        self.client.environ_base["HTTP_X_COMPANY_CHANNEL"] = "desktop"

    # -- 工具 ---------------------------------------------------------
    def builtin_provider(self, **overrides: object) -> dict:
        data: dict = {
            "id": "deepseek-api",
            "api": "deepseek-messages",
            "apiKeyEnv": "DEEPSEEK_API_KEY",
            "models": [{"id": "deepseek-flash"}],
        }
        data.update(overrides)
        return data

    def acme_provider(self, **overrides: object) -> dict:
        data: dict = {
            "id": "acme",
            "displayName": "Acme",
            "api": "openai-completions",
            "baseURL": "https://gateway.example/v1",
            "apiKeyEnv": "ACME_API_KEY",
            "apiKey": "sk-api-secret",
            "models": [{"id": "acme-think", "contextWindow": 262144}],
        }
        data.update(overrides)
        return data

    def payload(self, *, key: str = "sk-api-secret", builtin: bool = True) -> dict:
        providers = [self.acme_provider(apiKey=key)]
        if builtin:
            providers.insert(0, self.builtin_provider())
        return {
            "providers": providers,
            "default": {"provider": "acme", "model": "acme-think"},
        }

    def put(self, payload: dict, **kwargs: object):
        return self.client.put("/api/agent_runtime/models", json=payload, **kwargs)

    def post_test(self, payload: dict):
        return self.client.post("/api/agent_runtime/models/test", json=payload)

    def load_settings(self):
        return model_config.load_settings(self.model_config_path)

    # -- GET ----------------------------------------------------------
    def test_get_requires_desktop_channel(self) -> None:
        bare = self.app.test_client()
        response = bare.get("/api/agent_runtime/models")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.get_json()["error"]["code"], "company_human_channel_required"
        )

    def test_get_rejects_non_local_remote_addr(self) -> None:
        response = self.client.get(
            "/api/agent_runtime/models", environ_base={"REMOTE_ADDR": "10.0.0.9"}
        )
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.get_json()["error"]["code"], "company_local_only")

    def test_get_defaults_without_file(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=True):
            response = self.client.get("/api/agent_runtime/models")
        self.assertEqual(response.status_code, 200)
        data = response.get_json()["data"]
        self.assertEqual(data["default"], {"provider": "deepseek-api", "model": "deepseek-flash"})
        provider = data["providers"][0]
        self.assertEqual(provider["id"], "deepseek-api")
        self.assertTrue(provider["builtin"])
        self.assertEqual(provider["api"], "deepseek-messages")
        self.assertFalse(provider["hasKey"])
        self.assertEqual(data["credentials"], {"source": "none"})
        self.assertNotIn('"apiKey"', response.get_data(as_text=True))

    def test_get_hides_secret_and_reports_has_key(self) -> None:
        settings = model_config.validate_settings(self.payload())
        model_config.save_settings(settings, self.model_config_path)
        with mock.patch.dict(os.environ, {}, clear=True):
            response = self.client.get("/api/agent_runtime/models")
        self.assertEqual(response.status_code, 200)
        body = response.get_data(as_text=True)
        self.assertNotIn("sk-api-secret", body)
        providers = {item["id"]: item for item in response.get_json()["data"]["providers"]}
        self.assertTrue(providers["acme"]["hasKey"])
        self.assertEqual(providers["acme"]["models"][0]["contextWindow"], 262144)

    def test_get_has_key_from_credentials_file(self) -> None:
        self.model_key_file.write_text("DEEPSEEK_API_KEY: sk-file\n", encoding="utf-8")
        with mock.patch.dict(os.environ, {}, clear=True):
            response = self.client.get("/api/agent_runtime/models")
        data = response.get_json()["data"]
        self.assertTrue(data["providers"][0]["hasKey"])
        self.assertEqual(data["credentials"]["source"], "credentials_file")

    # -- PUT ----------------------------------------------------------
    def test_put_requires_json_object(self) -> None:
        response = self.client.put(
            "/api/agent_runtime/models", data="not-json", content_type="application/json"
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.get_json()["error"]["details"], {"reason": "invalid_payload"}
        )

    def test_put_invalid_api_returns_reason_and_writes_nothing(self) -> None:
        payload = self.payload()
        payload["providers"][1]["api"] = "grpc"
        response = self.put(payload)
        self.assertEqual(response.status_code, 400)
        body = response.get_json()
        self.assertEqual(body["error"]["code"], "company_invalid_argument")
        self.assertEqual(body["error"]["details"]["reason"], "invalid_api")
        self.assertFalse(self.model_config_path.exists())

    def test_put_saves_and_reports_needs_restart(self) -> None:
        response = self.put(self.payload())
        self.assertEqual(response.status_code, 200)
        data = response.get_json()["data"]
        self.assertTrue(data["saved"])
        self.assertTrue(data["needs_restart"])
        self.assertFalse(data["runtime"]["running"])
        self.assertTrue(any("未启动" in item for item in data["warnings"]))
        self.assertIn(("ensure_profile",), self.manager.calls)
        saved = self.load_settings()
        self.assertEqual(saved.default_provider, "acme")
        self.assertEqual(saved.default_model, "acme-think")
        self.assertEqual(saved.providers[1].api_key, "sk-api-secret")

    def test_put_invalid_default_model_returns_reason(self) -> None:
        payload = self.payload()
        payload["default"] = {"provider": "acme", "model": "ghost"}
        response = self.put(payload)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.get_json()["error"]["details"]["reason"], "invalid_default_model"
        )

    def test_put_keeps_key_when_field_omitted(self) -> None:
        self.assertEqual(self.put(self.payload()).status_code, 200)
        payload = self.payload()
        payload["providers"][1].pop("apiKey")
        self.assertEqual(self.put(payload).status_code, 200)
        self.assertEqual(self.load_settings().providers[1].api_key, "sk-api-secret")

    def test_put_star_star_keeps_key_and_empty_clears(self) -> None:
        self.put(self.payload(key="sk-first"))
        self.assertEqual(self.put(self.payload(key="***")).status_code, 200)
        self.assertEqual(self.load_settings().providers[1].api_key, "sk-first")
        self.assertEqual(self.put(self.payload(key="")).status_code, 200)
        self.assertEqual(self.load_settings().providers[1].api_key, "")

    def test_put_restart_query_calls_restart(self) -> None:
        self.manager.running = True
        response = self.put(self.payload(), query_string={"restart": "1"})
        self.assertEqual(response.status_code, 200)
        data = response.get_json()["data"]
        self.assertFalse(data["needs_restart"])
        self.assertIn(("restart", None), self.manager.calls)

    def test_put_restart_body_starts_when_not_running(self) -> None:
        payload = self.payload()
        payload["restart"] = True
        response = self.put(payload)
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.get_json()["data"]["needs_restart"])
        self.assertIn(("start", False), self.manager.calls)

    def test_put_restart_failure_is_reported_as_warning(self) -> None:
        self.manager.running = True
        self.manager.restart_error = RuntimeError("boom")
        response = self.put(self.payload(), query_string={"restart": "1"})
        self.assertEqual(response.status_code, 200)
        data = response.get_json()["data"]
        self.assertTrue(data["saved"])
        self.assertTrue(data["needs_restart"])
        self.assertTrue(any("重启失败" in item for item in data["warnings"]))
        self.assertNotIn("sk-api-secret", response.get_data(as_text=True))

    def test_put_writes_local_audit_without_key(self) -> None:
        self.assertEqual(self.put(self.payload()).status_code, 200)
        audit_file = self.model_config_path.parent / model_config.AUDIT_FILENAME
        self.assertTrue(audit_file.is_file())
        text = audit_file.read_text(encoding="utf-8")
        self.assertNotIn("sk-api-secret", text)
        entry = json.loads(text.splitlines()[-1])
        self.assertEqual(entry["action"], "model_settings_saved")
        self.assertEqual(entry["payload"]["providers"], ["deepseek-api", "acme"])
        self.assertEqual(entry["payload"]["withKey"], ["acme"])
        self.company_audit.assert_called_once()
        action, payload = self.company_audit.call_args.args
        self.assertEqual(action, "model_settings_saved")
        self.assertNotIn("sk-api-secret", json.dumps(payload, ensure_ascii=False))

    def test_company_audit_payload_has_no_key(self) -> None:
        with mock.patch.object(bp_module, "_company_audit", self.real_company_audit), mock.patch(
            "backend.api.blueprints.company._db", return_value=object()
        ), mock.patch("backend.company.audit.AuditLog.append") as append:
            response = self.put(self.payload())
        self.assertEqual(response.status_code, 200)
        append.assert_called_once()
        payload = append.call_args.kwargs["payload"]
        self.assertNotIn("sk-api-secret", json.dumps(payload, ensure_ascii=False))
        self.assertEqual(payload["withKey"], ["acme"])

    def test_put_key_not_logged(self) -> None:
        with mock.patch.object(bp_module, "logger") as fake_logger:
            response = self.put(self.payload())
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("sk-api-secret", repr(fake_logger.mock_calls))
        self.assertNotIn("sk-api-secret", response.get_data(as_text=True))

    def test_write_endpoints_require_channel(self) -> None:
        bare = self.app.test_client()
        self.assertEqual(bare.put("/api/agent_runtime/models", json=self.payload()).status_code, 400)
        self.assertEqual(
            bare.post("/api/agent_runtime/models/test", json={"id": "acme"}).status_code,
            400,
        )

    def test_write_endpoints_reject_non_local(self) -> None:
        response = self.client.put(
            "/api/agent_runtime/models",
            json=self.payload(),
            environ_base={"REMOTE_ADDR": "10.0.0.9"},
        )
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.get_json()["error"]["code"], "company_local_only")

    # -- POST /models/test --------------------------------------------
    def test_test_builtin_returns_credential_without_network(self) -> None:
        self.model_key_file.write_text("DEEPSEEK_API_KEY: sk-file\n", encoding="utf-8")
        with mock.patch.dict(os.environ, {}, clear=True), mock.patch.object(
            bp_module.urllib.request, "urlopen", side_effect=AssertionError("no network")
        ):
            response = self.post_test(
                {"provider": self.builtin_provider(), "model": "deepseek-flash"}
            )
        self.assertEqual(response.status_code, 200)
        data = response.get_json()["data"]
        self.assertTrue(data["ok"])
        self.assertEqual(data["kind"], "credential")
        self.assertEqual(data["models"], [])
        self.assertEqual(data["model"], "deepseek-flash")

    def test_test_builtin_without_key_reports_missing(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=True):
            response = self.post_test({"provider": self.builtin_provider()})
        self.assertEqual(response.status_code, 200)
        data = response.get_json()["data"]
        self.assertFalse(data["ok"])
        self.assertIn("API Key", data["error"])

    def test_test_custom_provider_success_with_bearer_auth(self) -> None:
        response_payload = {
            "data": [{"id": "acme-think"}, {"id": "acme-fast"}],
        }
        with mock.patch.dict(os.environ, {}, clear=True), mock.patch.object(
            bp_module.urllib.request,
            "urlopen",
            return_value=FakeModelResponse(response_payload),
        ) as urlopen:
            response = self.post_test(
                {"provider": self.acme_provider(), "model": "acme-think"}
            )
        self.assertEqual(response.status_code, 200)
        data = response.get_json()["data"]
        self.assertTrue(data["ok"])
        self.assertEqual(data["status"], 200)
        self.assertEqual(data["models"], ["acme-think", "acme-fast"])
        self.assertTrue(data["modelFound"])
        request_object = urlopen.call_args.args[0]
        self.assertEqual(request_object.full_url, "https://gateway.example/v1/models")
        headers = {name.lower(): value for name, value in request_object.headers.items()}
        self.assertEqual(headers["authorization"], "Bearer sk-api-secret")

    def test_test_anthropic_provider_uses_x_api_key(self) -> None:
        provider = self.acme_provider(
            id="anthropic-gw",
            api="anthropic-messages",
            baseURL="https://api.example/anthropic/v1",
            apiKeyEnv="ANTHROPIC_KEY",
        )
        with mock.patch.dict(os.environ, {}, clear=True), mock.patch.object(
            bp_module.urllib.request,
            "urlopen",
            return_value=FakeModelResponse({"models": {"claude-x": {"name": "Claude X"}}}),
        ) as urlopen:
            response = self.post_test({"provider": provider})
        self.assertEqual(response.status_code, 200)
        data = response.get_json()["data"]
        self.assertEqual(data["models"], ["claude-x"])
        request_object = urlopen.call_args.args[0]
        self.assertEqual(
            request_object.full_url, "https://api.example/anthropic/v1/models"
        )
        headers = {name.lower(): value for name, value in request_object.headers.items()}
        self.assertEqual(headers["x-api-key"], "sk-api-secret")
        self.assertEqual(headers["anthropic-version"], "2023-06-01")

    def test_test_http_error_reports_status_without_key(self) -> None:
        error = urllib.error.HTTPError(
            "https://gateway.example/v1/models", 401, "Unauthorized", None, None
        )
        with mock.patch.dict(os.environ, {}, clear=True), mock.patch.object(
            bp_module.urllib.request, "urlopen", side_effect=error
        ):
            response = self.post_test({"provider": self.acme_provider()})
        self.assertEqual(response.status_code, 200)
        body = response.get_data(as_text=True)
        self.assertNotIn("sk-api-secret", body)
        data = response.get_json()["data"]
        self.assertFalse(data["ok"])
        self.assertEqual(data["status"], 401)

    def test_test_network_error_is_reported(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=True), mock.patch.object(
            bp_module.urllib.request,
            "urlopen",
            side_effect=urllib.error.URLError("timed out"),
        ):
            response = self.post_test({"provider": self.acme_provider()})
        self.assertEqual(response.status_code, 200)
        data = response.get_json()["data"]
        self.assertFalse(data["ok"])
        self.assertIn("无法连接", data["error"])

    def test_test_by_saved_provider_id(self) -> None:
        self.put(self.payload())
        with mock.patch.dict(os.environ, {}, clear=True), mock.patch.object(
            bp_module.urllib.request,
            "urlopen",
            return_value=FakeModelResponse({"data": [{"id": "acme-think"}]}),
        ) as urlopen:
            response = self.post_test({"id": "acme"})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.get_json()["data"]["ok"])
        self.assertIn("https://gateway.example/v1/models", urlopen.call_args.args[0].full_url)

    def test_test_unknown_provider_id_returns_reason(self) -> None:
        response = self.post_test({"id": "ghost"})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.get_json()["error"]["details"]["reason"], "unknown_provider"
        )


if __name__ == "__main__":
    unittest.main()
