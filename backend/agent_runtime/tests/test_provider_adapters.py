# -*- coding: utf-8 -*-
"""backend.agent_runtime.provider_adapters 的 unittest 测试。

全部用网络替身（``urllib.request.urlopen`` 打桩），不发真实请求、不读真实凭据。
样例 JSON 按 DeepSeek / OpenAI / Anthropic 官方响应的形状构造。
"""

import io
import json
import socket
import unittest
import urllib.error
from types import SimpleNamespace
from unittest import mock

from backend.agent_runtime import provider_adapters as pa

SECRET = "sk-test-adapter-redaction-fixture"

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
            "effort": {
                "supported_levels": ["low", "high", "max"],
                "default_level": "high",
            },
            "api_capabilities": {
                "anthropic_messages": {
                    "system_prompt_update": True,
                    "tool_update": True,
                }
            },
        },
        {
            "id": "deepseek-v4-pro",
            "object": "model",
            "owned_by": "deepseek",
            "name": "DeepSeek V4 Pro",
            "context_window": 262144,
            "max_output_tokens": 131072,
            "input_modalities": ["text", "image"],
            "output_modalities": ["text"],
            "effort": {
                "supported_levels": ["low", "high", "max"],
                "default_level": "max",
            },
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

OPENAI_MODELS = {
    "object": "list",
    "data": [
        {"id": "gpt-4o", "object": "model", "created": 1, "owned_by": "openai"},
        {"id": "gpt-4o-mini", "object": "model", "created": 2, "owned_by": "openai"},
    ],
}

ANTHROPIC_MODELS = {
    "data": [
        {
            "id": "claude-sonnet-4",
            "type": "model",
            "display_name": "Claude Sonnet 4",
            "created_at": "2026-01-01T00:00:00Z",
        }
    ],
    "has_more": False,
    "first_id": "claude-sonnet-4",
    "last_id": "claude-sonnet-4",
}


class FakeResponse:
    """最小 urlopen 响应替身（上下文管理器 + read）。"""

    def __init__(self, payload, status: int = 200) -> None:
        self.status = status
        self._body = (
            payload
            if isinstance(payload, bytes)
            else json.dumps(payload, ensure_ascii=False).encode("utf-8")
        )

    def read(self, size: int = -1) -> bytes:
        if size is None or size < 0:
            return self._body
        return self._body[:size]

    def __enter__(self) -> "FakeResponse":
        return self

    def __exit__(self, *exc: object) -> bool:
        return False


def make_provider(**overrides: object) -> SimpleNamespace:
    data: dict = {
        "id": "deepseek-api",
        "api": "deepseek-messages",
        "vendor": "",
        "base_url": "",
        "api_key_env": "DEEPSEEK_API_KEY",
    }
    data.update(overrides)
    return SimpleNamespace(**data)


def fake_urlopen(payload, status: int = 200):
    return mock.patch.object(
        pa.urllib.request, "urlopen", return_value=FakeResponse(payload, status)
    )


def http_error(status: int) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(
        "https://upstream.example/models",
        status,
        "upstream text",
        None,
        io.BytesIO(b""),
    )


class VendorTests(unittest.TestCase):
    def test_vendor_parse_and_inference(self) -> None:
        self.assertIs(pa.Vendor.parse("deepseek"), pa.Vendor.DEEPSEEK)
        self.assertIsNone(pa.Vendor.parse("nope"))
        self.assertIs(pa.vendor_from_api("deepseek-messages"), pa.Vendor.DEEPSEEK)
        self.assertIs(pa.vendor_from_api("anthropic-messages"), pa.Vendor.ANTHROPIC)
        self.assertIs(
            pa.vendor_from_api("openai-completions"), pa.Vendor.OPENAI_COMPATIBLE
        )
        self.assertIs(pa.vendor_from_api("unknown"), pa.Vendor.CUSTOM)

    def test_explicit_vendor_wins(self) -> None:
        provider = make_provider(api="openai-completions", vendor="openai")
        self.assertIs(pa.resolve_vendor(vendor=provider.vendor, api=provider.api), pa.Vendor.OPENAI)
        self.assertIs(pa.resolve_vendor(vendor="", api="openai-completions"), pa.Vendor.OPENAI_COMPATIBLE)

    def test_presets_and_capabilities(self) -> None:
        presets = {preset.vendor: preset for preset in pa.vendor_presets()}
        self.assertEqual(len(presets), 5)
        self.assertEqual(presets[pa.Vendor.DEEPSEEK].base_url, "https://api.deepseek.com")
        self.assertEqual(
            presets[pa.Vendor.DEEPSEEK].anthropic_base_url,
            "https://api.deepseek.com/anthropic",
        )
        self.assertEqual(presets[pa.Vendor.OPENAI].base_url, "https://api.openai.com/v1")
        self.assertEqual(presets[pa.Vendor.ANTHROPIC].base_url, "https://api.anthropic.com/v1")
        self.assertTrue(presets[pa.Vendor.CUSTOM].requires_base_url)
        self.assertEqual(
            pa.capabilities_for("deepseek"),
            {"models": True, "balance": True, "usage": True},
        )
        self.assertEqual(
            pa.capabilities_for("openai"),
            {"models": True, "balance": False, "usage": True},
        )
        self.assertTrue(pa.preset_for("custom").as_dict()["requiresBaseURL"])


class UrlTests(unittest.TestCase):
    def test_deepseek_models_endpoint_variants(self) -> None:
        self.assertEqual(
            pa.models_endpoint(make_provider()), "https://api.deepseek.com/models"
        )
        self.assertEqual(
            pa.models_endpoint(make_provider(base_url="https://api.deepseek.com/v1")),
            "https://api.deepseek.com/v1/models",
        )
        self.assertEqual(
            pa.models_endpoint(
                make_provider(base_url="https://api.deepseek.com/anthropic")
            ),
            "https://api.deepseek.com/models",
        )
        self.assertEqual(
            pa.models_endpoint(
                make_provider(base_url="https://api.deepseek.com/anthropic/")
            ),
            "https://api.deepseek.com/models",
        )

    def test_balance_endpoint_uses_origin(self) -> None:
        self.assertEqual(
            pa.balance_endpoint(make_provider()),
            "https://api.deepseek.com/user/balance",
        )
        self.assertEqual(
            pa.balance_endpoint(
                make_provider(base_url="https://api.deepseek.com/v1")
            ),
            "https://api.deepseek.com/user/balance",
        )
        self.assertEqual(
            pa.balance_endpoint(
                make_provider(base_url="https://api.deepseek.com/anthropic")
            ),
            "https://api.deepseek.com/user/balance",
        )

    def test_openai_and_anthropic_endpoints_use_preset_base(self) -> None:
        self.assertEqual(
            pa.models_endpoint(make_provider(api="openai-completions", vendor="openai")),
            "https://api.openai.com/v1/models",
        )
        self.assertEqual(
            pa.models_endpoint(
                make_provider(api="anthropic-messages", vendor="anthropic")
            ),
            "https://api.anthropic.com/v1/models",
        )

    def test_endpoint_host_never_includes_path(self) -> None:
        self.assertEqual(
            pa.endpoint_host("https://api.deepseek.com/models"), "api.deepseek.com"
        )
        self.assertEqual(pa.endpoint_host("not a url"), "")


class FetchModelsTests(unittest.TestCase):
    def test_deepseek_models_parse_full_metadata(self) -> None:
        with fake_urlopen(DEEPSEEK_MODELS) as urlopen:
            catalog = pa.fetch_models(make_provider(), SECRET)
        self.assertIs(catalog.vendor, pa.Vendor.DEEPSEEK)
        self.assertEqual(catalog.endpoint_host, "api.deepseek.com")
        self.assertGreaterEqual(catalog.latency_ms, 0)
        self.assertIn("T", catalog.fetched_at)
        self.assertEqual([model.id for model in catalog.models], ["deepseek-flash", "deepseek-v4-pro"])
        flash = catalog.models[0]
        self.assertEqual(flash.name, "DeepSeek Flash")
        self.assertEqual(flash.owned_by, "deepseek")
        self.assertEqual(flash.context_window, 131072)
        self.assertEqual(flash.max_output_tokens, 65536)
        self.assertEqual(flash.input_modalities, ("text",))
        self.assertEqual(flash.output_modalities, ("text",))
        self.assertEqual(flash.effort_levels, ("low", "high", "max"))
        self.assertEqual(flash.effort_default, "high")
        payload = flash.as_dict()
        self.assertEqual(payload["contextWindow"], 131072)
        self.assertEqual(payload["maxOutputTokens"], 65536)
        self.assertEqual(payload["effortLevels"], ["low", "high", "max"])
        self.assertNotIn(SECRET, json.dumps(catalog.as_dict(), ensure_ascii=False))

        request_object = urlopen.call_args.args[0]
        self.assertEqual(request_object.full_url, "https://api.deepseek.com/models")
        headers = {name.lower(): value for name, value in request_object.headers.items()}
        self.assertEqual(headers["authorization"], f"Bearer {SECRET}")

    def test_openai_models(self) -> None:
        with fake_urlopen(OPENAI_MODELS) as urlopen:
            catalog = pa.fetch_models(
                make_provider(api="openai-completions", vendor="openai"), SECRET
            )
        self.assertEqual([model.id for model in catalog.models], ["gpt-4o", "gpt-4o-mini"])
        self.assertEqual(catalog.models[0].name, "gpt-4o")
        self.assertEqual(catalog.models[0].owned_by, "openai")
        request_object = urlopen.call_args.args[0]
        self.assertEqual(request_object.full_url, "https://api.openai.com/v1/models")
        headers = {name.lower(): value for name, value in request_object.headers.items()}
        self.assertEqual(headers["authorization"], f"Bearer {SECRET}")

    def test_anthropic_models_use_x_api_key_and_display_name(self) -> None:
        with fake_urlopen(ANTHROPIC_MODELS) as urlopen:
            catalog = pa.fetch_models(
                make_provider(api="anthropic-messages", vendor="anthropic"), SECRET
            )
        self.assertEqual(catalog.models[0].id, "claude-sonnet-4")
        self.assertEqual(catalog.models[0].name, "Claude Sonnet 4")
        request_object = urlopen.call_args.args[0]
        self.assertEqual(request_object.full_url, "https://api.anthropic.com/v1/models")
        headers = {name.lower(): value for name, value in request_object.headers.items()}
        self.assertEqual(headers["x-api-key"], SECRET)
        self.assertEqual(headers["anthropic-version"], pa.ANTHROPIC_VERSION)
        self.assertNotIn("authorization", headers)

    def test_custom_gateway_uses_configured_base_url(self) -> None:
        with fake_urlopen({"data": [{"id": "acme-think"}]}) as urlopen:
            catalog = pa.fetch_models(
                make_provider(
                    id="acme",
                    api="openai-completions",
                    base_url="https://gateway.example/v1",
                    api_key_env="ACME_API_KEY",
                ),
                SECRET,
            )
        self.assertIs(catalog.vendor, pa.Vendor.OPENAI_COMPATIBLE)
        self.assertEqual(
            urlopen.call_args.args[0].full_url, "https://gateway.example/v1/models"
        )
        self.assertEqual(catalog.models[0].name, "acme-think")

    def test_missing_key_raises_before_network(self) -> None:
        with mock.patch.object(
            pa.urllib.request, "urlopen", side_effect=AssertionError("no network")
        ):
            with self.assertRaises(pa.MissingKeyError) as captured:
                pa.fetch_models(make_provider(), "")
        self.assertEqual(captured.exception.code, "missing_key")
        self.assertEqual(captured.exception.safe_message, pa.MissingKeyError.default_message)
        self.assertNotIn(SECRET, str(captured.exception))

    def test_payload_without_data_is_invalid_response(self) -> None:
        with fake_urlopen({"unexpected": []}):
            with self.assertRaises(pa.ProviderResponseError) as captured:
                pa.fetch_models(make_provider(), SECRET)
        self.assertEqual(captured.exception.code, "invalid_response")


class FetchBalanceTests(unittest.TestCase):
    def test_deepseek_balance_parses_amounts(self) -> None:
        with fake_urlopen(DEEPSEEK_BALANCE) as urlopen:
            balance = pa.fetch_balance(make_provider(), SECRET)
        self.assertIsNotNone(balance)
        self.assertTrue(balance.is_available)
        self.assertEqual(balance.endpoint_host, "api.deepseek.com")
        self.assertEqual(len(balance.balances), 1)
        entry = balance.balances[0]
        self.assertEqual(entry.currency, "CNY")
        self.assertEqual(entry.total_balance, "7.55")
        self.assertEqual(entry.granted_balance, "0.00")
        self.assertEqual(entry.topped_up_balance, "7.55")
        self.assertEqual(
            urlopen.call_args.args[0].full_url,
            "https://api.deepseek.com/user/balance",
        )
        self.assertNotIn(SECRET, json.dumps(balance.as_dict(), ensure_ascii=False))

    def test_balance_origin_from_v1_or_anthropic_base(self) -> None:
        for base_url in (
            "https://api.deepseek.com/v1",
            "https://api.deepseek.com/anthropic",
        ):
            with self.subTest(base_url=base_url):
                with fake_urlopen(DEEPSEEK_BALANCE) as urlopen:
                    pa.fetch_balance(make_provider(base_url=base_url), SECRET)
                self.assertEqual(
                    urlopen.call_args.args[0].full_url,
                    "https://api.deepseek.com/user/balance",
                )

    def test_non_deepseek_vendor_returns_none_without_network(self) -> None:
        with mock.patch.object(
            pa.urllib.request, "urlopen", side_effect=AssertionError("no network")
        ):
            for provider in (
                make_provider(api="openai-completions", vendor="openai"),
                make_provider(api="anthropic-messages", vendor="anthropic"),
                make_provider(id="acme", api="openai-completions", base_url="https://gw.example/v1"),
            ):
                with self.subTest(vendor=provider.vendor):
                    self.assertIsNone(pa.fetch_balance(provider, SECRET))
        self.assertEqual(pa.unsupported_balance_reason("openai"), "vendor_balance_unsupported")
        self.assertFalse(pa.supports_balance("openai"))
        self.assertTrue(pa.supports_balance("deepseek"))

    def test_balance_without_infos_is_empty_not_error(self) -> None:
        with fake_urlopen({"is_available": False}):
            balance = pa.fetch_balance(make_provider(), SECRET)
        self.assertIsNotNone(balance)
        self.assertFalse(balance.is_available)
        self.assertEqual(balance.balances, [])


class ErrorMappingTests(unittest.TestCase):
    def _assert_code(self, side_effect, expected_code: str) -> Exception:
        with mock.patch.object(pa.urllib.request, "urlopen", side_effect=side_effect):
            with self.assertRaises(pa.ProviderAdapterError) as captured:
                pa.fetch_models(make_provider(), SECRET)
        self.assertEqual(captured.exception.code, expected_code)
        self.assertNotIn(SECRET, str(captured.exception))
        self.assertNotIn(SECRET, json.dumps(captured.exception.as_dict(), ensure_ascii=False))
        self.assertNotIn("upstream.example", str(captured.exception))
        return captured.exception

    def test_401_maps_to_auth_without_upstream_text(self) -> None:
        error = self._assert_code(http_error(401), "auth")
        self.assertEqual(error.status, 401)
        self.assertIsInstance(error, pa.ProviderAuthError)
        self.assertNotIn("upstream text", str(error))
        self.assertNotIn("Authentication Fails", str(error))

    def test_403_maps_to_auth(self) -> None:
        self._assert_code(http_error(403), "auth")

    def test_429_maps_to_rate_limited(self) -> None:
        self.assertIsInstance(self._assert_code(http_error(429), "rate_limited"), pa.ProviderRateLimitError)

    def test_http_500_maps_to_http_error_with_status(self) -> None:
        error = self._assert_code(http_error(500), "http_error")
        self.assertEqual(error.status, 500)

    def test_timeout_maps_to_timeout(self) -> None:
        self.assertIsInstance(
            self._assert_code(urllib.error.URLError(socket.timeout()), "timeout"),
            pa.ProviderTimeoutError,
        )
        with mock.patch.object(
            pa.urllib.request, "urlopen", side_effect=TimeoutError("slow")
        ):
            with self.assertRaises(pa.ProviderTimeoutError):
                pa.fetch_models(make_provider(), SECRET)

    def test_network_error_maps_to_network(self) -> None:
        self.assertIsInstance(
            self._assert_code(urllib.error.URLError(OSError("dns")), "network"),
            pa.ProviderNetworkError,
        )
        with mock.patch.object(
            pa.urllib.request, "urlopen", side_effect=OSError("boom")
        ):
            with self.assertRaises(pa.ProviderNetworkError):
                pa.fetch_models(make_provider(), SECRET)

    def test_invalid_json_maps_to_invalid_response(self) -> None:
        with fake_urlopen(b"<html>not json</html>"):
            with self.assertRaises(pa.ProviderResponseError) as captured:
                pa.fetch_models(make_provider(), SECRET)
        self.assertEqual(captured.exception.code, "invalid_response")

    def test_non_object_json_maps_to_invalid_response(self) -> None:
        with fake_urlopen([{"id": "x"}]):
            with self.assertRaises(pa.ProviderResponseError):
                pa.fetch_models(make_provider(), SECRET)

    def test_oversized_response_is_rejected(self) -> None:
        huge = b"{" + b" " * (pa.MAX_RESPONSE_BYTES + 10) + b"}"
        with fake_urlopen(huge):
            with self.assertRaises(pa.ProviderResponseError) as captured:
                pa.fetch_models(make_provider(), SECRET)
        self.assertEqual(captured.exception.code, "invalid_response")

    def test_unsupported_balance_error_is_safe(self) -> None:
        error = pa.UnsupportedVendorError()
        self.assertEqual(error.code, "unsupported")
        self.assertEqual(error.as_dict()["code"], "unsupported")


class DiagnoseTests(unittest.TestCase):
    def test_deepseek_diagnose_runs_models_and_balance(self) -> None:
        responses = [FakeResponse(DEEPSEEK_MODELS), FakeResponse(DEEPSEEK_BALANCE)]
        with mock.patch.object(pa.urllib.request, "urlopen", side_effect=responses):
            diagnostics = pa.diagnose(make_provider(), SECRET)
        self.assertTrue(diagnostics.ok)
        self.assertEqual(diagnostics.provider_id, "deepseek-api")
        self.assertIs(diagnostics.vendor, pa.Vendor.DEEPSEEK)
        steps = {step.name: step for step in diagnostics.steps}
        self.assertEqual(set(steps), {"models", "balance"})
        self.assertEqual(steps["models"].status, "ok")
        self.assertEqual(steps["models"].detail["model_count"], 2)
        self.assertEqual(steps["balance"].status, "ok")
        self.assertTrue(steps["balance"].detail["is_available"])
        payload = diagnostics.as_dict()
        self.assertEqual(payload["capabilities"], {"models": True, "balance": True, "usage": True})
        self.assertNotIn(SECRET, json.dumps(payload, ensure_ascii=False))

    def test_non_deepseek_balance_is_skipped(self) -> None:
        with fake_urlopen(OPENAI_MODELS):
            diagnostics = pa.diagnose(
                make_provider(api="openai-completions", vendor="openai"), SECRET
            )
        self.assertTrue(diagnostics.ok)
        steps = {step.name: step for step in diagnostics.steps}
        self.assertEqual(steps["balance"].status, "skipped")
        self.assertEqual(steps["balance"].code, "unsupported")
        self.assertEqual(steps["balance"].message, "vendor_balance_unsupported")

    def test_missing_key_marks_models_error_and_balance_skipped(self) -> None:
        with mock.patch.object(
            pa.urllib.request, "urlopen", side_effect=AssertionError("no network")
        ):
            diagnostics = pa.diagnose(make_provider(), "")
        self.assertFalse(diagnostics.ok)
        steps = {step.name: step for step in diagnostics.steps}
        self.assertEqual(steps["models"].status, "error")
        self.assertEqual(steps["models"].code, "missing_key")
        self.assertEqual(steps["balance"].status, "skipped")
        self.assertEqual(steps["balance"].code, "missing_key")

    def test_auth_error_reported_per_step_without_upstream_text(self) -> None:
        with mock.patch.object(
            pa.urllib.request, "urlopen", side_effect=http_error(401)
        ):
            diagnostics = pa.diagnose(make_provider(), SECRET)
        self.assertFalse(diagnostics.ok)
        steps = {step.name: step for step in diagnostics.steps}
        self.assertEqual(steps["models"].status, "error")
        self.assertEqual(steps["models"].code, "auth")
        self.assertEqual(steps["balance"].status, "error")
        self.assertEqual(steps["balance"].code, "auth")
        serialized = json.dumps(diagnostics.as_dict(), ensure_ascii=False)
        self.assertNotIn(SECRET, serialized)
        self.assertNotIn("upstream text", serialized)
        self.assertNotIn("Authentication Fails", serialized)


class UsageTests(unittest.TestCase):
    def test_sanitize_usage_whitelists_fields(self) -> None:
        payload = {
            "scope": "supervisor",
            "totals": {"tokens": 10},
            "by_provider_model": [{"provider": "deepseek-api", "model": "deepseek-flash"}],
            "sessions": [{"id": "s1"}],
            "generated_at": "2026-11-05T00:00:00+08:00",
            "secret": "should-drop",
            "debug": {"internal": True},
        }
        data = pa.sanitize_usage(payload)
        self.assertEqual(
            set(data),
            {"scope", "totals", "by_provider_model", "sessions", "generated_at"},
        )
        self.assertNotIn("secret", data)
        self.assertNotIn("debug", data)

    def test_sanitize_usage_scope_override(self) -> None:
        data = pa.sanitize_usage({"scope": "supervisor", "totals": {}}, scope="company")
        self.assertEqual(data["scope"], "company")
        self.assertEqual(pa.sanitize_usage("not-a-mapping"), {})


if __name__ == "__main__":
    unittest.main()
