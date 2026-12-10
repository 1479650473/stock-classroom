# -*- coding: utf-8 -*-
"""backend.agent_runtime.model_config 的 unittest 测试。

原则：全部用临时目录，不读真实 ``~/.dsh``、不碰 dev profile、不发网络请求。
"""

import json
import logging
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from backend.agent_runtime import credential_cleanup as cc
from backend.agent_runtime import model_config as mc
from backend.agent_runtime import provider_adapters as pa


def builtin_payload(**overrides: object) -> dict:
    data: dict = {
        "id": "deepseek-api",
        "displayName": "DeepSeek API",
        "api": "deepseek-messages",
        "apiKeyEnv": "DEEPSEEK_API_KEY",
        "models": [
            {"id": "deepseek-flash", "name": "DeepSeek Flash"},
            {"id": "deepseek-v4-pro", "contextWindow": 262144},
        ],
    }
    data.update(overrides)
    return data


def acme_payload(**overrides: object) -> dict:
    data: dict = {
        "id": "acme",
        "displayName": "Acme Gateway",
        "api": "openai-completions",
        "baseURL": "https://gateway.example/v1",
        "apiKeyEnv": "ACME_API_KEY",
        "apiKey": "sk-acme-secret",
        "models": [{"id": "acme-think", "contextWindow": 262144}],
    }
    data.update(overrides)
    return data


def settings_payload(
    providers: list | None = None, default: dict | None = None
) -> dict:
    return {
        "providers": providers if providers is not None else [builtin_payload()],
        "default": default or {"provider": "deepseek-api", "model": "deepseek-flash"},
    }


class ModelConfigTestCase(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="model-config-test-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.path = self.root / "model_providers.json"

    def write_file(self, payload: object, path: Path | None = None) -> Path:
        target = path or self.path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False),
            encoding="utf-8",
        )
        return target


class DefaultsTests(ModelConfigTestCase):
    def test_default_settings_has_single_builtin_provider(self) -> None:
        settings = mc.default_settings()
        self.assertEqual(len(settings.providers), 1)
        provider = settings.providers[0]
        self.assertEqual(provider.id, mc.BUILTIN_PROVIDER_ID)
        self.assertEqual(provider.id, "deepseek-api")
        self.assertEqual(provider.display_name, "DeepSeek API")
        self.assertTrue(provider.builtin)
        self.assertEqual(provider.api, mc.BUILTIN_API)
        self.assertEqual(provider.vendor, "deepseek")
        self.assertEqual(provider.base_url, "")
        self.assertEqual(provider.api_key_env, "DEEPSEEK_API_KEY")
        self.assertEqual(
            provider.capabilities,
            {"models": True, "balance": True, "usage": True},
        )
        self.assertNotIn("deepseek-account", [p.id for p in settings.providers])

    def test_default_settings_default_model_and_catalog(self) -> None:
        settings = mc.default_settings()
        self.assertEqual(settings.default_provider, "deepseek-api")
        self.assertEqual(settings.default_model, "deepseek-flash")
        self.assertEqual(
            [model.id for model in settings.providers[0].models],
            ["deepseek-flash", "deepseek-v4-pro"],
        )

    def test_default_env_name_derives_from_provider_id(self) -> None:
        self.assertEqual(mc.default_env_name("acme"), "ACME_API_KEY")
        self.assertEqual(mc.default_env_name("acme-gateway"), "ACME_GATEWAY_API_KEY")

    def test_supported_apis_cover_builtin_and_gateways(self) -> None:
        self.assertEqual(
            mc.SUPPORTED_APIS,
            {
                "deepseek-messages",
                "openai-completions",
                "openai-responses",
                "anthropic-messages",
            },
        )


class SettingsPathTests(ModelConfigTestCase):
    def test_env_override_wins(self) -> None:
        override = self.root / "custom" / "providers.json"
        with mock.patch.dict(os.environ, {"SC_AGENT_MODEL_CONFIG": str(override)}):
            self.assertEqual(mc.settings_path(), override)

    def test_explicit_data_root(self) -> None:
        with mock.patch.dict(os.environ, {"SC_AGENT_MODEL_CONFIG": ""}):
            path = mc.settings_path(self.root / "data")
        self.assertEqual(path, self.root / "data" / "model_providers.json")

    def test_default_follows_runtime_state_dir(self) -> None:
        state = self.root / "state"
        with mock.patch.dict(
            os.environ,
            {
                "SC_AGENT_MODEL_CONFIG": "",
                "SC_AGENT_RUNTIME_STATE_DIR": str(state),
            },
        ):
            self.assertEqual(mc.settings_path(), state / "model_providers.json")


class LoadSaveTests(ModelConfigTestCase):
    def test_load_missing_file_returns_defaults(self) -> None:
        settings = mc.load_settings(self.root / "missing.json")
        self.assertEqual(settings.default_provider, "deepseek-api")

    def test_save_creates_directory_and_round_trips(self) -> None:
        target = self.root / "nested" / "dir" / "model_providers.json"
        settings = mc.validate_settings(
            settings_payload(
                providers=[builtin_payload(), acme_payload()],
                default={"provider": "acme", "model": "acme-think"},
            )
        )
        summary = mc.save_settings(settings, target)
        self.assertTrue(target.is_file())
        self.assertEqual(summary["providerCount"], 2)
        loaded = mc.load_settings(target)
        self.assertEqual(loaded.default_provider, "acme")
        self.assertEqual(loaded.default_model, "acme-think")
        acme = next(item for item in loaded.providers if item.id == "acme")
        self.assertEqual(acme.api_key, "sk-acme-secret")
        self.assertEqual(acme.base_url, "https://gateway.example/v1")
        self.assertEqual(acme.models[0].context_window, 262144)

    def test_save_is_atomic_and_leaves_no_temp_file(self) -> None:
        settings = mc.validate_settings(settings_payload())
        mc.save_settings(settings, self.path)
        leftovers = [item.name for item in self.root.iterdir() if item.name.endswith(".tmp")]
        self.assertEqual(leftovers, [])
        text = self.path.read_text(encoding="utf-8")
        self.assertTrue(text.endswith("\n"))
        self.assertEqual(json.loads(text)["default"]["provider"], "deepseek-api")

    def test_save_summary_never_contains_key(self) -> None:
        settings = mc.validate_settings(
            settings_payload(providers=[builtin_payload(), acme_payload()])
        )
        summary = mc.save_settings(settings, self.path)
        text = json.dumps(summary, ensure_ascii=False)
        self.assertNotIn("sk-acme-secret", text)
        self.assertNotIn("apiKey", text)
        self.assertTrue(any(item["hasKey"] for item in summary["providers"]))

    def test_save_updated_at_is_iso_timestamp(self) -> None:
        summary = mc.save_settings(mc.validate_settings(settings_payload()), self.path)
        self.assertTrue(summary["updatedAt"])
        self.assertIn("T", summary["updatedAt"])

    def test_load_corrupt_json_falls_back_to_defaults(self) -> None:
        self.write_file('{"providers": [ truncated')
        settings = mc.load_settings(self.path)
        self.assertEqual([p.id for p in settings.providers], ["deepseek-api"])

    def test_load_invalid_semantics_falls_back_to_defaults(self) -> None:
        self.write_file({"providers": [acme_payload(api="not-an-api")]})
        settings = mc.load_settings(self.path)
        self.assertEqual(settings.default_provider, "deepseek-api")

    def test_load_unreadable_file_falls_back_to_defaults(self) -> None:
        with mock.patch.object(Path, "read_text", side_effect=PermissionError("denied")):
            settings = mc.load_settings(self.root / "whatever.json")
        self.assertEqual(settings.default_provider, "deepseek-api")

    def test_load_does_not_log_secret_from_corrupt_file(self) -> None:
        secret = "sk-log-leak-987654"
        # 截断的 JSON 故意含密钥文本：回退日志只允许出现路径与原因。
        self.write_file('{"providers": [{"apiKey": "' + secret + '"},')
        with self.assertLogs("backend.agent_runtime.model_config", level="WARNING") as captured:
            mc.load_settings(self.path)
        self.assertNotIn(secret, "\n".join(captured.output))

    def test_repr_of_settings_never_contains_key(self) -> None:
        settings = mc.validate_settings(
            settings_payload(providers=[builtin_payload(), acme_payload()])
        )
        self.assertNotIn("sk-acme-secret", repr(settings))


class ValidationTests(ModelConfigTestCase):
    def _reason(self, payload: object) -> str:
        with self.assertRaises(mc.ValidationError) as captured:
            mc.validate_settings(payload)
        return captured.exception.detail["reason"]

    def test_rejects_invalid_provider_ids(self) -> None:
        for provider_id in ("a", "A", "1abc", "ab_c", "-abc", "a" * 33):
            with self.subTest(provider_id=provider_id):
                payload = settings_payload(providers=[acme_payload(id=provider_id)])
                self.assertEqual(self._reason(payload), "invalid_provider_id")

    def test_rejects_duplicate_provider_ids(self) -> None:
        payload = settings_payload(
            providers=[builtin_payload(), acme_payload(), acme_payload()]
        )
        self.assertEqual(self._reason(payload), "duplicate_provider_id")

    def test_rejects_unknown_api(self) -> None:
        payload = settings_payload(providers=[acme_payload(api="grpc")])
        self.assertEqual(self._reason(payload), "invalid_api")

    def test_builtin_flag_only_allowed_for_builtin_id(self) -> None:
        payload = settings_payload(providers=[acme_payload(builtin=True)])
        self.assertEqual(self._reason(payload), "builtin_not_allowed")

    def test_builtin_provider_requires_messages_api(self) -> None:
        payload = settings_payload(
            providers=[builtin_payload(api="openai-completions")]
        )
        self.assertEqual(self._reason(payload), "invalid_api")

    def test_custom_provider_cannot_use_messages_api(self) -> None:
        payload = settings_payload(providers=[acme_payload(api="deepseek-messages")])
        self.assertEqual(self._reason(payload), "invalid_api")

    def test_custom_provider_requires_base_url(self) -> None:
        payload = settings_payload(providers=[acme_payload(baseURL="")])
        self.assertEqual(self._reason(payload), "missing_base_url")

    def test_custom_provider_requires_models(self) -> None:
        payload = settings_payload(providers=[acme_payload(models=[])])
        self.assertEqual(self._reason(payload), "missing_models")

    def test_base_url_must_be_http_without_credentials_or_query(self) -> None:
        for base_url in (
            "ftp://gateway.example/v1",
            "https://user:pass@gateway.example/v1",
            "https://gateway.example/v1?token=x",
            "https://gateway.example/v1#frag",
            "not-a-url",
        ):
            with self.subTest(base_url=base_url):
                payload = settings_payload(providers=[acme_payload(baseURL=base_url)])
                self.assertEqual(self._reason(payload), "invalid_base_url")

    def test_base_url_error_message_does_not_echo_url(self) -> None:
        secretish = "https://user:supersecret@gateway.example/v1"
        with self.assertRaises(mc.ValidationError) as captured:
            mc.validate_settings(settings_payload(providers=[acme_payload(baseURL=secretish)]))
        self.assertNotIn("supersecret", str(captured.exception))

    def test_model_ids_must_be_non_empty_and_unique(self) -> None:
        empty = settings_payload(providers=[acme_payload(models=[{"id": "  "}])])
        self.assertEqual(self._reason(empty), "invalid_model")
        duplicate = settings_payload(
            providers=[acme_payload(models=[{"id": "x"}, {"id": "x"}])]
        )
        self.assertEqual(self._reason(duplicate), "duplicate_model_id")

    def test_model_count_limit(self) -> None:
        models = [{"id": f"model-{index}"} for index in range(mc.MAX_MODELS_PER_PROVIDER + 1)]
        payload = settings_payload(providers=[acme_payload(models=models)])
        self.assertEqual(self._reason(payload), "too_many_models")

    def test_provider_count_limit(self) -> None:
        providers = [
            acme_payload(id=f"acme-{index}")
            for index in range(mc.MAX_PROVIDERS + 1)
        ]
        payload = settings_payload(
            providers=providers,
            default={"provider": "acme-0", "model": "acme-think"},
        )
        self.assertEqual(self._reason(payload), "too_many_providers")

    def test_default_provider_must_exist(self) -> None:
        payload = settings_payload(default={"provider": "ghost", "model": "x"})
        self.assertEqual(self._reason(payload), "invalid_default_provider")

    def test_default_model_must_belong_to_provider(self) -> None:
        payload = settings_payload(
            providers=[builtin_payload()],
            default={"provider": "deepseek-api", "model": "ghost-model"},
        )
        self.assertEqual(self._reason(payload), "invalid_default_model")

    def test_snake_case_payload_is_accepted(self) -> None:
        settings = mc.validate_settings(
            {
                "providers": [
                    {
                        "id": "acme",
                        "display_name": "Acme",
                        "api": "anthropic-messages",
                        "base_url": "https://api.example/v1",
                        "api_key_env": "ACME_KEY",
                        "api_key": "sk-snake",
                        "models": [{"id": "claude-x", "context_window": 200000}],
                    }
                ],
                "default_provider": "acme",
                "default_model": "claude-x",
                "updated_at": "2026-11-04T10:00:00+08:00",
            }
        )
        self.assertEqual(settings.default_provider, "acme")
        self.assertEqual(settings.providers[0].api_key_env, "ACME_KEY")
        self.assertEqual(settings.providers[0].api_key, "sk-snake")
        self.assertEqual(settings.providers[0].models[0].context_window, 200000)
        self.assertEqual(settings.updated_at, "2026-11-04T10:00:00+08:00")

    def test_validation_error_detail_has_stable_reason(self) -> None:
        with self.assertRaises(mc.ValidationError) as captured:
            mc.validate_settings([])
        self.assertEqual(captured.exception.detail, {"reason": "invalid_payload"})
        self.assertEqual(captured.exception.reason, "invalid_payload")


class EnvTests(ModelConfigTestCase):
    def test_env_for_providers_returns_only_configured_keys(self) -> None:
        settings = mc.validate_settings(
            settings_payload(
                providers=[
                    builtin_payload(apiKey="sk-builtin"),
                    acme_payload(apiKey=""),
                    acme_payload(id="beta", apiKey="sk-beta"),
                ],
                default={"provider": "deepseek-api", "model": "deepseek-flash"},
            )
        )
        resolved = mc.env_for_providers(settings)
        self.assertEqual(resolved, {"DEEPSEEK_API_KEY": "sk-builtin", "ACME_API_KEY": "sk-beta"})

    def test_env_for_providers_last_provider_wins_for_shared_env(self) -> None:
        settings = mc.validate_settings(
            settings_payload(
                providers=[
                    builtin_payload(apiKey="sk-first"),
                    acme_payload(id="beta", apiKeyEnv="DEEPSEEK_API_KEY", apiKey="sk-second"),
                ],
                default={"provider": "deepseek-api", "model": "deepseek-flash"},
            )
        )
        self.assertEqual(mc.env_for_providers(settings)["DEEPSEEK_API_KEY"], "sk-second")


class PublicViewTests(ModelConfigTestCase):
    def test_public_settings_hides_key_and_reports_has_key(self) -> None:
        settings = mc.validate_settings(
            settings_payload(
                providers=[builtin_payload(apiKey="sk-builtin-secret"), acme_payload()],
                default={"provider": "acme", "model": "acme-think"},
            )
        )
        view = mc.public_settings(settings, key_file=self.root / "nokeys.yaml", environ={})
        text = json.dumps(view, ensure_ascii=False)
        self.assertNotIn("sk-builtin-secret", text)
        self.assertNotIn("sk-acme-secret", text)
        self.assertNotIn('"apiKey"', text)
        self.assertTrue(all(item["hasKey"] for item in view["providers"]))
        self.assertEqual(view["default"]["provider"], "acme")

    def test_has_key_true_when_environment_variable_is_set(self) -> None:
        settings = mc.validate_settings(
            settings_payload(
                providers=[acme_payload(apiKey="")],
                default={"provider": "acme", "model": "acme-think"},
            )
        )
        view = mc.public_settings(
            settings,
            key_file=self.root / "missing.yaml",
            environ={"ACME_API_KEY": "sk-from-env"},
        )
        self.assertTrue(view["providers"][0]["hasKey"])

    def test_has_key_true_from_credential_file_for_builtin(self) -> None:
        key_file = self.root / "credentials.yaml"
        key_file.write_text("DEEPSEEK_API_KEY: sk-file-secret\n", encoding="utf-8")
        settings = mc.default_settings()
        view = mc.public_settings(settings, key_file=key_file, environ={})
        self.assertTrue(view["providers"][0]["hasKey"])
        self.assertEqual(view["credentials"]["source"], "credentials_file")

    def test_has_key_false_without_any_source(self) -> None:
        view = mc.public_settings(mc.default_settings(), key_file=self.root / "none.yaml", environ={})
        self.assertFalse(view["providers"][0]["hasKey"])
        self.assertEqual(view["credentials"], {"source": "none"})

    def test_credentials_source_precedence(self) -> None:
        key_file = self.root / "credentials.yaml"
        key_file.write_text("DEEPSEEK_API_KEY: sk-file\n", encoding="utf-8")
        with_settings = mc.validate_settings(
            settings_payload(providers=[builtin_payload(apiKey="sk-config")])
        )
        self.assertEqual(
            mc.credentials_source(with_settings, key_file=key_file, environ={})["source"],
            "settings",
        )
        plain = mc.validate_settings(settings_payload())
        self.assertEqual(
            mc.credentials_source(plain, key_file=key_file, environ={})["source"],
            "credentials_file",
        )
        self.assertEqual(
            mc.credentials_source(
                plain, key_file=self.root / "missing.yaml", environ={"DEEPSEEK_API_KEY": "sk-env"}
            )["source"],
            "environment",
        )


class AuditTests(ModelConfigTestCase):
    def test_audit_redacts_secret_fields_and_values(self) -> None:
        target = self.root / "audit.jsonl"
        written = mc.append_audit(
            "model_settings_saved",
            {
                "providers": ["acme"],
                "apiKey": "sk-audit-secret",
                "note": "value sk-audit-secret here",
            },
            path=target,
            secrets=["sk-audit-secret"],
        )
        self.assertTrue(written)
        text = target.read_text(encoding="utf-8")
        self.assertNotIn("sk-audit-secret", text)
        entry = json.loads(text.splitlines()[0])
        self.assertEqual(entry["action"], "model_settings_saved")
        self.assertNotIn("apiKey", entry["payload"])
        self.assertIn("***", entry["payload"]["note"])
        self.assertEqual(entry["payload"]["providers"], ["acme"])

    def test_audit_failure_is_not_fatal(self) -> None:
        with mock.patch.object(Path, "open", side_effect=PermissionError("denied")):
            self.assertFalse(mc.append_audit("x", {"providers": []}, path=self.root / "a.jsonl"))


class VendorTests(ModelConfigTestCase):
    """vendor 推断 / capabilities 派生 / 厂商预设。"""

    def test_vendor_inferred_from_api(self) -> None:
        cases = {
            "deepseek-messages": "deepseek",
            "anthropic-messages": "anthropic",
            "openai-completions": "openai-compatible",
            "openai-responses": "openai-compatible",
        }
        for api, expected in cases.items():
            with self.subTest(api=api):
                if api == "deepseek-messages":
                    provider = mc.validate_provider(builtin_payload(api=api))
                else:
                    provider = mc.validate_provider(acme_payload(api=api))
                self.assertEqual(provider.vendor, expected)

    def test_explicit_vendor_wins_over_api_inference(self) -> None:
        provider = mc.validate_provider(
            acme_payload(api="openai-completions", vendor="openai")
        )
        self.assertEqual(provider.vendor, "openai")
        self.assertEqual(provider.capabilities["balance"], False)
        self.assertEqual(provider.capabilities["usage"], True)

    def test_invalid_vendor_is_rejected(self) -> None:
        payload = settings_payload(providers=[acme_payload(vendor="huggingface")])
        with self.assertRaises(mc.ValidationError) as captured:
            mc.validate_settings(payload)
        self.assertEqual(captured.exception.detail["reason"], "invalid_vendor")

    def test_builtin_must_be_deepseek_vendor(self) -> None:
        payload = settings_payload(providers=[builtin_payload(vendor="openai")])
        with self.assertRaises(mc.ValidationError) as captured:
            mc.validate_settings(payload)
        self.assertEqual(captured.exception.detail["reason"], "invalid_vendor")

    def test_preset_base_url_allows_empty_for_named_vendors(self) -> None:
        provider = mc.validate_provider(
            {
                "id": "openai-gw",
                "api": "openai-completions",
                "vendor": "openai",
                "apiKeyEnv": "OPENAI_API_KEY",
                "models": [{"id": "gpt-x"}],
            }
        )
        self.assertEqual(provider.base_url, "")
        self.assertEqual(pa.provider_base_url(provider), "https://api.openai.com/v1")

    def test_compatible_gateway_still_requires_base_url(self) -> None:
        payload = settings_payload(providers=[acme_payload(baseURL="")])
        with self.assertRaises(mc.ValidationError) as captured:
            mc.validate_settings(payload)
        self.assertEqual(captured.exception.detail["reason"], "missing_base_url")

    def test_vendor_presets_are_exposed_for_settings_ui(self) -> None:
        presets = {preset.vendor.value: preset for preset in pa.vendor_presets()}
        self.assertEqual(
            set(presets),
            {"deepseek", "openai", "anthropic", "openai-compatible", "custom"},
        )
        self.assertEqual(presets["deepseek"].base_url, "https://api.deepseek.com")
        self.assertEqual(
            presets["deepseek"].anthropic_base_url,
            "https://api.deepseek.com/anthropic",
        )
        self.assertTrue(presets["custom"].requires_base_url)
        self.assertEqual(presets["deepseek"].api_key_env, "DEEPSEEK_API_KEY")


class ModelMetadataTests(ModelConfigTestCase):
    """ModelEntry 元数据：校验范围 + 保存/读取/公开视图往返。"""

    def _full_model(self) -> dict:
        return {
            "id": "deepseek-flash",
            "name": "DeepSeek Flash",
            "contextWindow": 131072,
            "maxOutputTokens": 65536,
            "inputModalities": ["text", "image"],
            "outputModalities": ["text"],
            "effortLevels": ["low", "high", "max"],
            "ownedBy": "deepseek",
        }

    def test_metadata_round_trips_through_save_and_load(self) -> None:
        settings = mc.validate_settings(
            settings_payload(providers=[builtin_payload(models=[self._full_model()])])
        )
        entry = settings.providers[0].models[0]
        self.assertEqual(entry.max_output_tokens, 65536)
        self.assertEqual(entry.input_modalities, ("text", "image"))
        self.assertEqual(entry.output_modalities, ("text",))
        self.assertEqual(entry.effort_levels, ("low", "high", "max"))
        self.assertEqual(entry.owned_by, "deepseek")
        mc.save_settings(settings, self.path)
        loaded = mc.load_settings(self.path, migrate=False)
        loaded_entry = loaded.providers[0].models[0]
        self.assertEqual(loaded_entry.as_dict(), entry.as_dict())
        self.assertEqual(loaded_entry.context_window, 131072)

    def test_metadata_appears_in_public_view(self) -> None:
        settings = mc.validate_settings(
            settings_payload(
                providers=[builtin_payload(models=[self._full_model()], apiKey="sk-x")]
            )
        )
        view = mc.public_settings(settings, key_file=self.root / "none.yaml", environ={})
        provider = view["providers"][0]
        self.assertEqual(provider["vendor"], "deepseek")
        self.assertEqual(provider["capabilities"], {"models": True, "balance": True, "usage": True})
        self.assertEqual(view["routableProviders"], ["deepseek-api"])
        model = provider["models"][0]
        self.assertEqual(model["contextWindow"], 131072)
        self.assertEqual(model["maxOutputTokens"], 65536)
        self.assertEqual(model["inputModalities"], ["text", "image"])
        self.assertEqual(model["effortLevels"], ["low", "high", "max"])
        self.assertEqual(model["ownedBy"], "deepseek")
        self.assertNotIn('"apiKey":', json.dumps(view))
        vendors = {item["vendor"] for item in view["vendors"]}
        self.assertIn("deepseek", vendors)

    def test_routable_providers_require_key_and_models(self) -> None:
        settings = mc.validate_settings(
            settings_payload(
                providers=[
                    builtin_payload(apiKey=""),
                    acme_payload(apiKey="sk-acme"),
                    acme_payload(id="beta", apiKey="sk-beta"),
                ],
                default={"provider": "acme", "model": "acme-think"},
            )
        )
        view = mc.public_settings(settings, key_file=self.root / "none.yaml", environ={})
        self.assertEqual(view["routableProviders"], ["acme", "beta"])

    def test_invalid_metadata_is_rejected(self) -> None:
        bad_models = (
            {"id": "m", "maxOutputTokens": 0},
            {"id": "m", "contextWindow": mc.MAX_CONTEXT_WINDOW + 1},
            {"id": "m", "inputModalities": ["hologram"]},
            {"id": "m", "effortLevels": ["ultra"]},
            {"id": "m", "inputModalities": "text,image"},
            {"id": "m", "ownedBy": "x" * (mc.MAX_OWNED_BY + 1)},
        )
        for model in bad_models:
            with self.subTest(model=model):
                payload = settings_payload(providers=[acme_payload(models=[model])])
                with self.assertRaises(mc.ValidationError) as captured:
                    mc.validate_settings(payload)
                self.assertEqual(captured.exception.detail["reason"], "invalid_model")

    def test_snake_case_metadata_is_accepted(self) -> None:
        provider = mc.validate_provider(
            acme_payload(
                models=[
                    {
                        "id": "m",
                        "max_output_tokens": 4096,
                        "input_modalities": ["text"],
                        "output_modalities": ["text"],
                        "effort_levels": ["high"],
                        "owned_by": "acme",
                    }
                ]
            )
        )
        entry = provider.models[0]
        self.assertEqual(entry.max_output_tokens, 4096)
        self.assertEqual(entry.effort_levels, ("high",))
        self.assertEqual(entry.owned_by, "acme")


class MigrationTests(ModelConfigTestCase):
    """历史 id deepseek-official → deepseek-api 的读写迁移。"""

    def legacy_payload(self) -> dict:
        return {
            "version": 1,
            "default": {"provider": "deepseek-official", "model": "deepseek-flash"},
            "providers": [
                {
                    "id": "deepseek-official",
                    "displayName": "DeepSeek 官方",
                    "api": "deepseek-messages",
                    "baseURL": "",
                    "apiKeyEnv": "DEEPSEEK_API_KEY",
                    "builtin": True,
                    "models": [
                        {"id": "deepseek-flash", "name": "DeepSeek Flash"},
                        {"id": "deepseek-v4-pro", "name": "DeepSeek V4 Pro"},
                    ],
                },
                {
                    "id": "deepseek-openai",
                    "api": "openai-completions",
                    "baseURL": "https://api.deepseek.com/v1",
                    "apiKeyEnv": "DEEPSEEK_API_KEY",
                    "models": [{"id": "deepseek-chat"}],
                },
            ],
        }

    def test_validate_migrates_legacy_ids(self) -> None:
        settings = mc.validate_settings(self.legacy_payload())
        self.assertEqual(settings.providers[0].id, "deepseek-api")
        self.assertEqual(settings.providers[0].display_name, "DeepSeek API")
        self.assertTrue(settings.providers[0].builtin)
        self.assertEqual(settings.providers[0].vendor, "deepseek")
        self.assertEqual(settings.default_provider, "deepseek-api")
        self.assertEqual(mc.migrate_provider_id("deepseek-official"), "deepseek-api")
        self.assertEqual(mc.migrate_provider_id("acme"), "acme")

    def test_migration_keeps_custom_display_name(self) -> None:
        payload = self.legacy_payload()
        payload["providers"][0]["displayName"] = "My DeepSeek"
        settings = mc.validate_settings(payload)
        self.assertEqual(settings.providers[0].id, "deepseek-api")
        self.assertEqual(settings.providers[0].display_name, "My DeepSeek")

    def test_already_migrated_display_name_is_untouched(self) -> None:
        payload = self.legacy_payload()
        payload["providers"][0]["id"] = "deepseek-api"
        payload["default"]["provider"] = "deepseek-api"
        payload["providers"][0]["displayName"] = "DeepSeek 官方 API"
        settings = mc.validate_settings(payload)
        self.assertEqual(settings.providers[0].display_name, "DeepSeek 官方 API")

    def test_load_rewrites_legacy_file_atomically(self) -> None:
        self.write_file(self.legacy_payload())
        settings = mc.load_settings(self.path)
        self.assertEqual(settings.default_provider, "deepseek-api")
        text = self.path.read_text(encoding="utf-8")
        self.assertNotIn("deepseek-official", text)
        self.assertIn('"id": "deepseek-api"', text)
        self.assertIn('"vendor": "deepseek"', text)
        # 幂等：再读一次不会再改写，内容稳定
        again = mc.load_settings(self.path)
        self.assertEqual(again.default_provider, "deepseek-api")
        self.assertEqual(self.path.read_text(encoding="utf-8"), text)

    def test_load_migrate_false_leaves_file_untouched(self) -> None:
        self.write_file(self.legacy_payload())
        before = self.path.read_text(encoding="utf-8")
        settings = mc.load_settings(self.path, migrate=False)
        self.assertEqual(settings.providers[0].id, "deepseek-api")
        self.assertEqual(self.path.read_text(encoding="utf-8"), before)
        self.assertIn("deepseek-official", before)

    def test_load_migration_keeps_api_key(self) -> None:
        payload = self.legacy_payload()
        payload["providers"][0]["apiKey"] = "sk-legacy-secret"
        self.write_file(payload)
        settings = mc.load_settings(self.path)
        self.assertEqual(settings.providers[0].api_key, "sk-legacy-secret")
        self.assertIn("sk-legacy-secret", self.path.read_text(encoding="utf-8"))

    def test_save_after_migration_never_writes_legacy_id(self) -> None:
        settings = mc.validate_settings(self.legacy_payload())
        mc.save_settings(settings, self.path)
        self.assertNotIn("deepseek-official", self.path.read_text(encoding="utf-8"))

    def test_default_provider_pointing_to_other_provider_survives_migration(self) -> None:
        payload = self.legacy_payload()
        payload["default"] = {"provider": "deepseek-openai", "model": "deepseek-chat"}
        settings = mc.validate_settings(payload)
        self.assertEqual(settings.default_provider, "deepseek-openai")
        self.assertEqual(settings.providers[0].id, "deepseek-api")


class CredentialCleanupTests(ModelConfigTestCase):
    """凭据文件去账户化：只删账户授权记录，保留 API Key 与本地连接记录。"""

    def credential_text(self) -> str:
        return (
            "version: 1\n"
            "refs:\n"
            "  DEEPSEEK_API_KEY: sk-keep-secret\n"
            "  LOCAL_API_KEY: local-keep-secret\n"
            "  DEEPSEEK_ACCOUNT_SESSION: acct-session-value\n"
            "  ACCOUNT_API_KEY: sk-account-shaped\n"
            "records:\n"
            "  client-connection/browser-session:\n"
            "    kind: browser-session\n"
            "    payload:\n"
            "      version: 3\n"
            "      secret: browser-secret-value\n"
            "  deepseek-account-platform/device:\n"
            "    kind: device\n"
            "    payload:\n"
            "      id: device-1\n"
            "  deepseek-account-platform/default:\n"
            "    kind: oauth\n"
            "    payload:\n"
            "      version: 1\n"
            "      token: account-token-value\n"
            "      issuer: deepseek\n"
        )

    def write_credentials(self) -> Path:
        target = self.root / "credentials.yaml"
        target.write_text(self.credential_text(), encoding="utf-8")
        return target

    def test_removes_account_records_and_refs_only(self) -> None:
        target = self.write_credentials()
        result = cc.purge_account_credentials(target)
        self.assertTrue(result["changed"])
        self.assertEqual(
            result["removed_records"],
            [
                "deepseek-account-platform/default",
                "deepseek-account-platform/device",
            ],
        )
        self.assertEqual(result["removed_refs"], ["DEEPSEEK_ACCOUNT_SESSION"])
        text = target.read_text(encoding="utf-8")
        self.assertNotIn("deepseek-account-platform", text)
        self.assertNotIn("acct-session-value", text)
        # API Key 与本地连接记录必须保留
        self.assertIn("DEEPSEEK_API_KEY: sk-keep-secret", text)
        self.assertIn("LOCAL_API_KEY: local-keep-secret", text)
        self.assertIn("client-connection/browser-session", text)
        self.assertIn("browser-secret-value", text)
        # 名字像 API Key 的 refs 不误删
        self.assertIn("ACCOUNT_API_KEY", text)
        self.assertEqual(result["error"], None)

    def test_result_records_names_only(self) -> None:
        target = self.write_credentials()
        result = cc.purge_account_credentials(target)
        serialized = json.dumps(result, ensure_ascii=False)
        for secret_name in (
            "sk-keep-secret",
            "account-token-value",
            "acct-session-value",
            "browser-secret-value",
        ):
            self.assertNotIn(secret_name, serialized)
        self.assertIn("DEEPSEEK_API_KEY", result["kept"])
        self.assertIn("client-connection/browser-session", result["kept"])

    def test_purge_is_idempotent(self) -> None:
        target = self.write_credentials()
        cc.purge_account_credentials(target)
        first = target.read_text(encoding="utf-8")
        second_result = cc.purge_account_credentials(target)
        self.assertFalse(second_result["changed"])
        self.assertEqual(second_result["removed_records"], [])
        self.assertEqual(target.read_text(encoding="utf-8"), first)

    def test_missing_file_returns_empty_result(self) -> None:
        result = cc.purge_account_credentials(self.root / "missing.yaml")
        self.assertFalse(result["changed"])
        self.assertEqual(result["removed_records"], [])
        self.assertEqual(result["removed_refs"], [])
        self.assertEqual(result["kept"], [])
        self.assertIsNone(result["error"])

    def test_backup_is_optional_and_kept_out_of_default_flow(self) -> None:
        target = self.write_credentials()
        cc.purge_account_credentials(target)
        self.assertFalse((self.root / "credentials.yaml.bak").exists())
        target2 = self.root / "second.yaml"
        target2.write_text(self.credential_text(), encoding="utf-8")
        result = cc.purge_account_credentials(target2, backup=True)
        self.assertTrue(result["backup"])
        self.assertTrue((self.root / "second.yaml.bak").is_file())

    def test_read_credential_refs_returns_key_values(self) -> None:
        target = self.write_credentials()
        refs = cc.read_credential_refs(target)
        self.assertEqual(refs["DEEPSEEK_API_KEY"], "sk-keep-secret")
        self.assertEqual(refs["LOCAL_API_KEY"], "local-keep-secret")
        self.assertEqual(cc.read_credential_refs(self.root / "missing.yaml"), {})

    def test_purge_does_not_touch_unrelated_files(self) -> None:
        target = self.write_credentials()
        other = self.root / "other.yaml"
        other.write_text("refs:\n  DEEPSEEK_API_KEY: sk-other\n", encoding="utf-8")
        cc.purge_account_credentials(target)
        self.assertEqual(
            other.read_text(encoding="utf-8"),
            "refs:\n  DEEPSEEK_API_KEY: sk-other\n",
        )


if __name__ == "__main__":
    unittest.main()
