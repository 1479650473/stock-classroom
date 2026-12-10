# -*- coding: utf-8 -*-
"""provider 适配 API（sync / balance / diagnostics / usage）的蓝图测试。

全部用网络替身与临时目录：不启动运行时、不联网、不读真实 ``~/.dsh``。
"""

from __future__ import annotations

import io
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

SECRET = "sk-provider-api-secret"

DEEPSEEK_MODELS = {
    "object": "list",
    "data": [
        {
            "id": "deepseek-flash",
            "object": "model",
            "owned_by": "deepseek",
            "name": "DeepSeek Flash",
            "context_window": 131072,
            "max_output_tokens": 65536,
            "input_modalities": ["text"],
            "output_modalities": ["text"],
            "effort": {"supported_levels": ["low", "high", "max"], "default_level": "high"},
        },
        {
            "id": "deepseek-v4-pro",
            "object": "model",
            "owned_by": "deepseek",
            "name": "DeepSeek V4 Pro",
            "context_window": 262144,
            "input_modalities": ["text", "image"],
            "output_modalities": ["text"],
        },
    ],
}

DEEPSEEK_BALANCE = {
    "is_available": True,
    "balance_infos": [
        {
            "currency": "CNY",
            "total_balance": "7.55",
            "granted_balance": "0.00",
            "topped_up_balance": "7.55",
        }
    ],
}


@dataclass
class FakeStatus:
    running: bool = False
    ready: bool = False
    pid: int | None = None
    port: int = 3082
    profile: str = "quant-company"
    started_at: str | None = None
    log_file: str = "D:/tmp/runtime.log"
    detail: str | None = None


class FakeModelManager:
    """只暴露新端点需要的 config + status；不跑真实运行时。"""

    def __init__(self, *, model_config_path: Path, model_key_file: Path) -> None:
        self.calls: list[tuple] = []
        self.config = SimpleNamespace(
            profile="quant-company",
            port=3082,
            host="127.0.0.1",
            model_config_path=model_config_path,
            model_key_file=model_key_file,
        )

    def status(self, probe: bool = True) -> FakeStatus:
        self.calls.append(("status", probe))
        return FakeStatus()

    def ensure_profile(self) -> bool:
        self.calls.append(("ensure_profile",))
        return False


class FakeResponse:
    def __init__(self, payload, status: int = 200) -> None:
        self.status = status
        self._body = (
            payload
            if isinstance(payload, bytes)
            else json.dumps(payload, ensure_ascii=False).encode("utf-8")
        )

    def read(self, size: int = -1) -> bytes:
        return self._body if size is None or size < 0 else self._body[:size]

    def __enter__(self) -> "FakeResponse":
        return self

    def __exit__(self, *exc: object) -> bool:
        return False


def http_error(status: int) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(
        "https://upstream.example/models",
        status,
        "Authentication Fails",
        None,
        io.BytesIO(b""),
    )


class ProviderApiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        from backend.api.server import create_app

        cls.app = create_app()
        cls.app.config.update(TESTING=True)

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="provider-api-")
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
        self.client = self.app.test_client()
        self.client.environ_base["HTTP_X_COMPANY_CHANNEL"] = "desktop"

    # -- fixtures -----------------------------------------------------
    def builtin_provider(self, **overrides: object) -> dict:
        data: dict = {
            "id": "deepseek-api",
            "displayName": "DeepSeek API",
            "api": "deepseek-messages",
            "apiKeyEnv": "DEEPSEEK_API_KEY",
            "models": [{"id": "deepseek-flash", "name": "DeepSeek Flash"}],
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
            "apiKey": SECRET,
            "models": [{"id": "acme-think"}],
        }
        data.update(overrides)
        return data

    def save(self, *, builtin: bool = True, builtin_key: str = SECRET, **acme: object) -> None:
        providers = [self.acme_provider(**acme)]
        if builtin:
            providers.insert(0, self.builtin_provider(apiKey=builtin_key))
        settings = model_config.validate_settings(
            {
                "providers": providers,
                "default": {"provider": "acme", "model": "acme-think"},
            }
        )
        model_config.save_settings(settings, self.model_config_path)

    def audit_lines(self) -> list[dict]:
        audit_file = self.model_config_path.parent / model_config.AUDIT_FILENAME
        if not audit_file.is_file():
            return []
        return [
            json.loads(line)
            for line in audit_file.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    # -- GET /models --------------------------------------------------
    def test_get_models_reports_vendor_capabilities_and_metadata(self) -> None:
        self.save()
        with mock.patch.dict(os.environ, {}, clear=True):
            response = self.client.get("/api/agent_runtime/models")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers.get("Cache-Control"), "no-store")
        data = response.get_json()["data"]
        providers = {item["id"]: item for item in data["providers"]}
        self.assertEqual(providers["deepseek-api"]["vendor"], "deepseek")
        self.assertEqual(
            providers["deepseek-api"]["capabilities"],
            {"models": True, "balance": True, "usage": True},
        )
        self.assertEqual(
            providers["acme"]["capabilities"],
            {"models": True, "balance": False, "usage": True},
        )
        self.assertEqual(data["routableProviders"], ["deepseek-api", "acme"])
        self.assertTrue(providers["acme"]["models"])
        self.assertEqual(len(data["vendors"]), 5)
        self.assertNotIn(SECRET, response.get_data(as_text=True))
        self.assertNotIn('"apiKey":', response.get_data(as_text=True))

    def test_get_models_never_returns_key(self) -> None:
        self.save()
        with mock.patch.dict(os.environ, {}, clear=True):
            response = self.client.get("/api/agent_runtime/models")
        self.assertNotIn(SECRET, response.get_data(as_text=True))

    # -- POST /models/sync --------------------------------------------
    def post_sync(self, payload: dict):
        return self.client.post("/api/agent_runtime/models/sync", json=payload)

    def test_sync_deepseek_returns_models_with_metadata(self) -> None:
        self.save()
        with mock.patch.dict(os.environ, {}, clear=True), mock.patch.object(
            bp_module.urllib.request,
            "urlopen",
            return_value=FakeResponse(DEEPSEEK_MODELS),
        ) as urlopen:
            response = self.post_sync({"providerId": "deepseek-api"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers.get("Cache-Control"), "no-store")
        body = response.get_data(as_text=True)
        self.assertNotIn(SECRET, body)
        data = response.get_json()["data"]
        self.assertEqual(data["provider_id"], "deepseek-api")
        self.assertEqual(data["vendor"], "deepseek")
        self.assertGreaterEqual(data["latency_ms"], 0)
        self.assertTrue(data["fetched_at"])
        self.assertEqual(
            data["capabilities"], {"models": True, "balance": True, "usage": True}
        )
        models = {item["id"]: item for item in data["models"]}
        self.assertEqual(models["deepseek-flash"]["contextWindow"], 131072)
        self.assertEqual(models["deepseek-flash"]["maxOutputTokens"], 65536)
        self.assertEqual(models["deepseek-flash"]["effortLevels"], ["low", "high", "max"])
        self.assertEqual(models["deepseek-v4-pro"]["inputModalities"], ["text", "image"])
        self.assertEqual(
            urlopen.call_args.args[0].full_url, "https://api.deepseek.com/models"
        )
        headers = {
            name.lower(): value
            for name, value in urlopen.call_args.args[0].headers.items()
        }
        self.assertEqual(headers["authorization"], f"Bearer {SECRET}")

    def test_sync_audit_records_provider_vendor_result_only(self) -> None:
        self.save()
        with mock.patch.dict(os.environ, {}, clear=True), mock.patch.object(
            bp_module.urllib.request,
            "urlopen",
            return_value=FakeResponse(DEEPSEEK_MODELS),
        ):
            self.post_sync({"providerId": "deepseek-api"})
        lines = self.audit_lines()
        self.assertTrue(lines)
        entry = lines[-1]
        self.assertEqual(entry["action"], "model_sync")
        self.assertEqual(entry["payload"]["provider"], "deepseek-api")
        self.assertEqual(entry["payload"]["vendor"], "deepseek")
        self.assertEqual(entry["payload"]["result"], "ok")
        self.assertNotIn(SECRET, json.dumps(entry, ensure_ascii=False))

    def test_sync_key_not_logged(self) -> None:
        self.save()
        with mock.patch.dict(os.environ, {}, clear=True), mock.patch.object(
            bp_module.urllib.request,
            "urlopen",
            return_value=FakeResponse(DEEPSEEK_MODELS),
        ), mock.patch.object(bp_module, "logger") as fake_logger:
            response = self.post_sync({"providerId": "deepseek-api"})
        self.assertEqual(response.status_code, 200)
        self.assertNotIn(SECRET, repr(fake_logger.mock_calls))

    def test_sync_unknown_provider_returns_400(self) -> None:
        self.save()
        response = self.post_sync({"providerId": "ghost"})
        self.assertEqual(response.status_code, 400)
        error = response.get_json()["error"]
        self.assertEqual(error["code"], "provider_not_found")
        self.assertEqual(error["details"]["reason"], "provider_not_found")
        self.assertEqual(response.headers.get("Cache-Control"), "no-store")

    def test_sync_missing_key_returns_400_without_network(self) -> None:
        self.save(builtin_key="")
        with mock.patch.dict(os.environ, {}, clear=True), mock.patch.object(
            bp_module.urllib.request, "urlopen", side_effect=AssertionError("no network")
        ):
            response = self.post_sync({"providerId": "deepseek-api"})
        self.assertEqual(response.status_code, 400)
        error = response.get_json()["error"]
        self.assertEqual(error["code"], "provider_key_missing")
        self.assertEqual(error["details"]["vendor"], "deepseek")

    def test_sync_upstream_401_maps_to_502_safe_code(self) -> None:
        self.save()
        with mock.patch.dict(os.environ, {}, clear=True), mock.patch.object(
            bp_module.urllib.request, "urlopen", side_effect=http_error(401)
        ):
            response = self.post_sync({"providerId": "deepseek-api"})
        self.assertEqual(response.status_code, 502)
        self.assertEqual(response.headers.get("Cache-Control"), "no-store")
        body = response.get_data(as_text=True)
        self.assertNotIn(SECRET, body)
        self.assertNotIn("Authentication Fails", body)
        error = response.get_json()["error"]
        self.assertEqual(error["code"], "provider_upstream_error")
        self.assertEqual(error["details"]["code"], "auth")
        self.assertFalse(error["retriable"])

    def test_sync_body_validation(self) -> None:
        self.save()
        self.assertEqual(
            self.post_sync({"providerId": ""}).get_json()["error"]["details"]["reason"],
            "invalid_provider",
        )
        self.assertEqual(self.post_sync({}).status_code, 400)
        bad = self.client.post(
            "/api/agent_runtime/models/sync",
            data="not-json",
            content_type="application/json",
        )
        self.assertEqual(bad.status_code, 400)
        self.assertEqual(
            bad.get_json()["error"]["details"]["reason"], "invalid_payload"
        )

    def test_sync_channel_and_local_gates(self) -> None:
        bare = self.app.test_client()
        self.assertEqual(
            bare.post(
                "/api/agent_runtime/models/sync", json={"providerId": "acme"}
            ).status_code,
            400,
        )
        response = self.client.post(
            "/api/agent_runtime/models/sync",
            json={"providerId": "acme"},
            environ_base={"REMOTE_ADDR": "10.0.0.9"},
        )
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.get_json()["error"]["code"], "company_local_only")

    def test_sync_reads_key_from_credentials_refs(self) -> None:
        self.save(apiKey="")
        self.model_key_file.write_text(
            "version: 1\nrefs:\n  ACME_API_KEY: sk-from-refs\n",
            encoding="utf-8",
        )
        with mock.patch.dict(os.environ, {}, clear=True), mock.patch.object(
            bp_module.urllib.request,
            "urlopen",
            return_value=FakeResponse({"data": [{"id": "acme-think"}]}),
        ) as urlopen:
            response = self.post_sync({"providerId": "acme"})
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("sk-from-refs", response.get_data(as_text=True))
        headers = {
            name.lower(): value
            for name, value in urlopen.call_args.args[0].headers.items()
        }
        self.assertEqual(headers["authorization"], "Bearer sk-from-refs")

    # -- GET /models/balance ------------------------------------------
    def get_balance(self, **kwargs: object):
        return self.client.get("/api/agent_runtime/models/balance", **kwargs)

    def test_balance_deepseek_returns_amounts(self) -> None:
        self.save()
        with mock.patch.dict(os.environ, {}, clear=True), mock.patch.object(
            bp_module.urllib.request,
            "urlopen",
            return_value=FakeResponse(DEEPSEEK_BALANCE),
        ) as urlopen:
            response = self.get_balance(query_string={"providerId": "deepseek-api"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers.get("Cache-Control"), "no-store")
        self.assertNotIn(SECRET, response.get_data(as_text=True))
        data = response.get_json()["data"]
        self.assertEqual(data["provider_id"], "deepseek-api")
        self.assertTrue(data["is_available"])
        self.assertEqual(data["balance_infos"][0]["currency"], "CNY")
        self.assertEqual(data["balance_infos"][0]["total_balance"], "7.55")
        self.assertEqual(
            urlopen.call_args.args[0].full_url,
            "https://api.deepseek.com/user/balance",
        )

    def test_balance_unsupported_vendor_returns_400(self) -> None:
        self.save()
        response = self.get_balance(query_string={"providerId": "acme"})
        self.assertEqual(response.status_code, 400)
        error = response.get_json()["error"]
        self.assertEqual(error["code"], "balance_unsupported")
        self.assertEqual(error["details"]["reason"], "vendor_balance_unsupported")
        self.assertEqual(error["details"]["vendor"], "openai-compatible")

    def test_balance_missing_key_returns_400(self) -> None:
        self.save(builtin_key="")
        with mock.patch.dict(os.environ, {}, clear=True):
            response = self.get_balance(query_string={"providerId": "deepseek-api"})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.get_json()["error"]["code"], "provider_key_missing")

    def test_balance_missing_provider_id_is_invalid_argument(self) -> None:
        self.save()
        response = self.get_balance()
        self.assertEqual(response.status_code, 400)
        error = response.get_json()["error"]
        self.assertEqual(error["code"], "company_invalid_argument")
        self.assertEqual(error["details"]["reason"], "invalid_provider")

    def test_balance_unknown_provider_returns_400(self) -> None:
        self.save()
        response = self.get_balance(query_string={"providerId": "ghost"})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.get_json()["error"]["code"], "provider_not_found")

    def test_balance_upstream_error_returns_502(self) -> None:
        self.save()
        with mock.patch.dict(os.environ, {}, clear=True), mock.patch.object(
            bp_module.urllib.request, "urlopen", side_effect=http_error(500)
        ):
            response = self.get_balance(query_string={"providerId": "deepseek-api"})
        self.assertEqual(response.status_code, 502)
        error = response.get_json()["error"]
        self.assertEqual(error["code"], "provider_upstream_error")
        self.assertEqual(error["details"]["code"], "http_error")
        self.assertTrue(error["retriable"])

    def test_balance_channel_gate(self) -> None:
        bare = self.app.test_client()
        self.assertEqual(
            bare.get(
                "/api/agent_runtime/models/balance",
                query_string={"providerId": "deepseek-api"},
            ).status_code,
            400,
        )

    # -- POST /models/diagnostics -------------------------------------
    def post_diagnostics(self, payload: dict):
        return self.client.post("/api/agent_runtime/models/diagnostics", json=payload)

    def test_diagnostics_deepseek_reports_both_steps(self) -> None:
        self.save()
        responses = [FakeResponse(DEEPSEEK_MODELS), FakeResponse(DEEPSEEK_BALANCE)]
        with mock.patch.dict(os.environ, {}, clear=True), mock.patch.object(
            bp_module.urllib.request, "urlopen", side_effect=responses
        ):
            response = self.post_diagnostics({"providerId": "deepseek-api"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers.get("Cache-Control"), "no-store")
        self.assertNotIn(SECRET, response.get_data(as_text=True))
        data = response.get_json()["data"]
        self.assertTrue(data["ok"])
        self.assertTrue(data["has_key"])
        self.assertEqual(data["vendor"], "deepseek")
        steps = {step["name"]: step for step in data["steps"]}
        self.assertEqual(steps["models"]["status"], "ok")
        self.assertEqual(steps["models"]["detail"]["model_count"], 2)
        self.assertEqual(steps["balance"]["status"], "ok")
        self.assertEqual(steps["balance"]["detail"]["is_available"], True)
        self.assertEqual(
            data["capabilities"], {"models": True, "balance": True, "usage": True}
        )
        entry = self.audit_lines()[-1]
        self.assertEqual(entry["action"], "model_diagnostics")
        self.assertEqual(entry["payload"]["result"], "ok")
        self.assertNotIn(SECRET, json.dumps(entry, ensure_ascii=False))

    def test_diagnostics_without_key_reports_missing_key(self) -> None:
        self.save(builtin_key="")
        with mock.patch.dict(os.environ, {}, clear=True), mock.patch.object(
            bp_module.urllib.request, "urlopen", side_effect=AssertionError("no network")
        ):
            response = self.post_diagnostics({"providerId": "deepseek-api"})
        self.assertEqual(response.status_code, 200)
        data = response.get_json()["data"]
        self.assertFalse(data["ok"])
        self.assertFalse(data["has_key"])
        steps = {step["name"]: step for step in data["steps"]}
        self.assertEqual(steps["models"]["status"], "error")
        self.assertEqual(steps["models"]["code"], "missing_key")
        self.assertEqual(steps["balance"]["status"], "skipped")

    def test_diagnostics_non_deepseek_skips_balance(self) -> None:
        self.save()
        with mock.patch.dict(os.environ, {}, clear=True), mock.patch.object(
            bp_module.urllib.request,
            "urlopen",
            return_value=FakeResponse({"data": [{"id": "acme-think"}]}),
        ):
            response = self.post_diagnostics({"providerId": "acme"})
        self.assertEqual(response.status_code, 200)
        data = response.get_json()["data"]
        steps = {step["name"]: step for step in data["steps"]}
        self.assertEqual(steps["balance"]["status"], "skipped")
        self.assertEqual(steps["balance"]["code"], "unsupported")

    def test_diagnostics_unknown_provider_returns_400(self) -> None:
        self.save()
        response = self.post_diagnostics({"providerId": "ghost"})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.get_json()["error"]["code"], "provider_not_found")

    # -- GET /models/usage --------------------------------------------
    def test_usage_proxies_whitelisted_fields(self) -> None:
        upstream = {
            "scope": "supervisor",
            "totals": {"tokens": 12},
            "by_provider_model": [{"provider": "deepseek-api"}],
            "sessions": [{"id": "s1"}],
            "generated_at": "2026-11-05T00:00:00+08:00",
            "internal_secret": "drop-me",
        }
        with mock.patch.object(
            bp_module, "_supervisor_request", return_value=(200, upstream)
        ) as proxied:
            response = self.client.get("/api/agent_runtime/models/usage")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers.get("Cache-Control"), "no-store")
        data = response.get_json()["data"]
        self.assertEqual(
            set(data),
            {"scope", "totals", "by_provider_model", "sessions", "generated_at"},
        )
        self.assertEqual(data["scope"], "supervisor")
        self.assertNotIn("internal_secret", data)
        self.assertEqual(proxied.call_args.args[0], "GET")
        self.assertIn("scope=supervisor", proxied.call_args.args[1])

    def test_usage_scope_override_and_invalid_scope(self) -> None:
        with mock.patch.object(
            bp_module, "_supervisor_request", return_value=(200, {"totals": {}})
        ) as proxied:
            response = self.client.get("/api/agent_runtime/models/usage?scope=company")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["data"]["scope"], "company")
        self.assertIn("scope=company", proxied.call_args.args[1])
        invalid = self.client.get("/api/agent_runtime/models/usage?scope=team")
        self.assertEqual(invalid.status_code, 400)
        error = invalid.get_json()["error"]
        self.assertEqual(error["code"], "company_invalid_argument")
        self.assertEqual(error["details"]["reason"], "invalid_scope")

    def test_usage_runtime_unavailable_returns_503(self) -> None:
        with mock.patch.object(
            bp_module,
            "_supervisor_request",
            side_effect=bp_module.SupervisorUnavailable("down"),
        ):
            response = self.client.get("/api/agent_runtime/models/usage")
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.headers.get("Cache-Control"), "no-store")
        self.assertEqual(
            response.get_json()["error"]["code"], "agent_runtime_unavailable"
        )

    def test_usage_upstream_error_returns_502_without_body(self) -> None:
        with mock.patch.object(
            bp_module,
            "_supervisor_request",
            side_effect=bp_module.SupervisorUpstreamError("bad", upstream_status=404),
        ):
            response = self.client.get("/api/agent_runtime/models/usage")
        self.assertEqual(response.status_code, 502)
        error = response.get_json()["error"]
        self.assertEqual(error["code"], "agent_runtime_upstream_error")
        self.assertEqual(error["details"]["upstream_status"], 404)
        self.assertNotIn("bad", response.get_data(as_text=True))

    def test_usage_channel_and_local_gates(self) -> None:
        bare = self.app.test_client()
        self.assertEqual(
            bare.get("/api/agent_runtime/models/usage").status_code, 400
        )
        response = self.client.get(
            "/api/agent_runtime/models/usage",
            environ_base={"REMOTE_ADDR": "10.0.0.9"},
        )
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.get_json()["error"]["code"], "company_local_only")

    def test_usage_audit_has_scope_and_result_only(self) -> None:
        with mock.patch.object(
            bp_module, "_supervisor_request", return_value=(200, {"totals": {"tokens": 1}})
        ):
            self.client.get("/api/agent_runtime/models/usage?scope=company")
        entry = self.audit_lines()[-1]
        self.assertEqual(entry["action"], "model_usage")
        self.assertEqual(entry["payload"], {"result": "ok", "scope": "company"})


if __name__ == "__main__":
    unittest.main()
