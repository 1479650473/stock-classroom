# -*- coding: utf-8 -*-
"""P2 首启宪章模块测试：常量、幂等 plan、apply 失败语义、status、wait。

运行::

    cd D:\\小光工作区\\projects\\stock-classroom
    C:\\Python314\\python.exe -m unittest backend.company.tests.test_first_run -v

全部用 mock fetch/put，**不发真实 HTTP**；inbox 目录一律指向临时目录。
"""
from __future__ import annotations

import copy
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from backend.company import first_run as fr

REPO = Path(__file__).resolve().parents[3]
SCRIPT = REPO / "scripts" / "quant_company_bootstrap.py"
_ENV_KEYS = (
    fr.INBOX_ENV,
    fr.RUNTIME_PORT_ENV,
    fr.RUNTIME_URL_ENV,
    fr.RUNTIME_HOST_ENV,
)


def installed_sources() -> list[dict]:
    """运行时 ``GET /settings`` 里 7 个已安装但默认未配置的 Source。"""
    return [
        {"id": kind, "revision": 0, "enabled": False, "config": {}}
        for kind in fr.INBOX_SOURCES
    ]


def empty_settings() -> dict:
    return {"blocks": {}, "sources": installed_sources()}


def apply_plan(settings: dict, plan: list[dict]) -> dict:
    """把 plan 合并回 settings（模拟运行时接受 PUT 后的回读值）。"""
    result = copy.deepcopy(settings)
    blocks = result.setdefault("blocks", {})
    sources = {
        str(item.get("id")): item
        for item in result.setdefault("sources", [])
        if isinstance(item, dict)
    }
    for step in plan:
        body = step.get("body")
        if body is None:
            continue
        path = str(step["path"])
        if path.startswith("settings/source:"):
            kind = path.split(":", 1)[1]
            instance = sources.get(kind)
            if instance is None:
                instance = {"id": kind, "revision": 0, "enabled": False, "config": {}}
                result["sources"].append(instance)
                sources[kind] = instance
            instance["enabled"] = body["value"]["enabled"]
            instance["config"] = copy.deepcopy(body["value"]["config"])
            instance["revision"] = int(body.get("revision") or 0) + 1
        else:
            name = path.split("/", 1)[1]
            blocks[name] = {
                "value": copy.deepcopy(body["value"]),
                "revision": int(body.get("revision") or 0) + 1,
            }
    return result


def configured_settings(inbox: str) -> dict:
    settings = empty_settings()
    return apply_plan(settings, fr.plan_charter(settings, inbox_dir=inbox))


class FirstRunTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._saved_env = {key: os.environ.pop(key, None) for key in _ENV_KEYS}
        self.addCleanup(self._restore_env)
        fr.reset_state_for_tests()
        self.addCleanup(fr.reset_state_for_tests)
        temporary = tempfile.TemporaryDirectory(prefix="first-run-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.inbox = str(self.root / "inbox")

    def _restore_env(self) -> None:
        for key, value in self._saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


class CharterConstantsTest(FirstRunTestCase):
    def test_books_align_with_company_bootstrap(self) -> None:
        self.assertEqual([book["id"] for book in fr.BOOKS],
                         ["alpha-paper", "alpha-shadow", "alpha-live"])
        self.assertEqual([book["state"] for book in fr.BOOKS], ["paper", "shadow", "live"])
        self.assertEqual([book["capital"] for book in fr.BOOKS], [1_000_000, 1_000_000, 500_000])
        paper, shadow, live = (book["limits"] for book in fr.BOOKS)
        self.assertEqual(
            paper,
            {"maxDrawdown": 0.20, "maxExposure": 0.90,
             "maxSingleWeight": 0.30, "maxDailyTurnover": 2.00},
        )
        self.assertEqual(
            shadow,
            {"maxDrawdown": 0.20, "maxExposure": 0.95,
             "maxSingleWeight": 0.10, "maxDailyTurnover": 1.00},
        )
        self.assertEqual(
            live,
            {"maxDrawdown": 0.15, "maxExposure": 0.90,
             "maxSingleWeight": 0.20, "maxDailyTurnover": 1.00},
        )
        for book in fr.BOOKS:
            self.assertEqual(book["strategies"], ["S-REV"])

    def test_rule_department_source_and_cadence_counts(self) -> None:
        self.assertEqual(len(fr.RULES), 9)
        self.assertEqual(len({rule["id"] for rule in fr.RULES}), 9)
        self.assertEqual(len(fr.DEPARTMENTS), 7)
        self.assertEqual(len(fr.INBOX_SOURCES), 7)
        self.assertEqual(len(set(fr.INBOX_SOURCES)), 7)
        self.assertEqual(len(fr.CADENCE), 4)
        self.assertEqual(len(fr.ROLE_PRESETS), 7)
        # 9 条规则里 human-request 不映射角色；其余 8 条有 ruleRoles。
        self.assertEqual(len(fr.ROLE_ROLES), 8)
        self.assertEqual(fr.REQUEST_ROLES, {"human-chat": {"role": "portfolio-manager"}})
        self.assertEqual(fr.ROLE_ROLES["risk-breach"],
                         {"role": "risk-officer", "book": "alpha-paper"})
        self.assertEqual(fr.ROLE_ROLES["model-decay"], {"role": "researcher"})
        self.assertEqual(fr.ROLE_ROLES["account-review"],
                         {"role": "reporter", "book": "alpha-paper"})
        self.assertEqual(fr.ROLE_ROLES["live-trade-request"], {"role": "portfolio-manager"})

    def test_every_inbox_source_has_policy_part(self) -> None:
        settings = empty_settings()
        policy = next(
            step for step in fr.plan_charter(settings, inbox_dir=self.inbox)
            if step["path"] == "settings/policy"
        )["body"]["value"]
        for kind in fr.INBOX_SOURCES:
            part = policy["sources"][kind]
            self.assertEqual(part["admission"], {"inbox": {"unlistedUnaddressed": "inferred"}})
            self.assertIsInstance(part["allowed"], list)
        self.assertEqual(policy["sources"]["human-chat"]["allowed"],
                         [{"id": "pm", "name": "PM"}])


class PlanCharterTest(FirstRunTestCase):
    def test_new_install_plans_full_charter(self) -> None:
        plan = fr.plan_charter(empty_settings(), inbox_dir=self.inbox)
        paths = [step["path"] for step in plan]
        self.assertEqual(paths[:4],
                         ["settings/eval", "settings/executor",
                          "settings/company", "settings/policy"])
        self.assertEqual(paths[4:], [f"settings/source:{kind}" for kind in fr.INBOX_SOURCES])
        self.assertEqual(len(plan), 11)
        by_path = {step["path"]: step["body"]["value"] for step in plan}
        self.assertEqual(len(by_path["settings/policy"]["rules"]), 9)
        self.assertEqual(len(by_path["settings/company"]["books"]), 3)
        self.assertEqual(len(by_path["settings/company"]["departments"]), 7)
        self.assertEqual(len(by_path["settings/company"]["cadence"]), 4)
        self.assertEqual(len(by_path["settings/executor"]["rolePresets"]), 7)
        self.assertEqual(len(by_path["settings/policy"]["sources"]), 7)

    def test_plan_is_idempotent_after_apply(self) -> None:
        settings = configured_settings(self.inbox)
        self.assertEqual(fr.plan_charter(settings, inbox_dir=self.inbox), [])

    def test_plan_preserves_unknown_rules_books_and_departments(self) -> None:
        settings = empty_settings()
        settings["blocks"] = {
            "company": {"revision": 3, "value": {
                "books": [{"id": "custom-book", "name": "自定义簿", "strategies": [],
                           "capital": 1, "limits": {}, "state": "research"}],
                "departments": [{"id": "custom-dept", "name": "自定义部",
                                 "roles": ["auditor"]}],
                "cadence": [], "ruleRoles": {}, "requestRoles": {},
            }},
            "policy": {"revision": 2, "value": {
                "rules": [{"id": "custom-rule", "name": "自定义规则",
                           "enabled": True, "instruction": "保留我"}],
                "sources": {},
            }},
        }
        plan = fr.plan_charter(settings, inbox_dir=self.inbox)
        by_path = {step["path"]: step["body"]["value"] for step in plan}
        company = by_path["settings/company"]
        self.assertIn("custom-book", [book["id"] for book in company["books"]])
        self.assertIn("alpha-paper", [book["id"] for book in company["books"]])
        self.assertIn("custom-dept", [dept["id"] for dept in company["departments"]])
        policy = by_path["settings/policy"]
        self.assertIn("custom-rule", [rule["id"] for rule in policy["rules"]])
        self.assertEqual(len(policy["rules"]), 10)
        # 二次 plan（模拟运行时已接受）仍不重复、仍保留未知项。
        self.assertEqual(fr.plan_charter(apply_plan(settings, plan), inbox_dir=self.inbox), [])

    def test_plan_keeps_non_empty_human_chat_allowed(self) -> None:
        settings = empty_settings()
        settings["blocks"] = {"policy": {"revision": 1, "value": {
            "rules": [], "sources": {"human-chat": {
                "allowed": [{"id": "alice", "name": "Alice"}],
                "admission": {"inbox": {"unlistedUnaddressed": "ignore"}},
            }},
        }}}
        plan = fr.plan_charter(settings, inbox_dir=self.inbox)
        policy = next(step for step in plan if step["path"] == "settings/policy")["body"]["value"]
        self.assertEqual(policy["sources"]["human-chat"]["allowed"],
                         [{"id": "alice", "name": "Alice"}])
        self.assertEqual(
            policy["sources"]["human-chat"]["admission"]["inbox"]["unlistedUnaddressed"],
            "inferred",
        )
        self.assertEqual(policy["sources"]["human-chat"]["admission"]["inbox"],
                         {"unlistedUnaddressed": "inferred"})

    def test_plan_keeps_existing_cadence(self) -> None:
        custom = [{"id": "custom-open", "phase": "open", "at": "09:30",
                   "rule": "human-request", "enabled": True}]
        settings = empty_settings()
        settings["blocks"] = {"company": {"revision": 1, "value": {
            "books": [], "departments": [], "cadence": custom,
            "ruleRoles": {}, "requestRoles": {},
        }}}
        plan = fr.plan_charter(settings, inbox_dir=self.inbox)
        company = next(step for step in plan if step["path"] == "settings/company")["body"]["value"]
        self.assertEqual(company["cadence"], custom)

    def test_plan_fills_default_cadence_when_empty(self) -> None:
        plan = fr.plan_charter(empty_settings(), inbox_dir=self.inbox)
        company = next(step for step in plan if step["path"] == "settings/company")["body"]["value"]
        self.assertEqual([item["phase"] for item in company["cadence"]],
                         ["pre_open", "close", "weekly", "monthly"])
        self.assertEqual([item["at"] for item in company["cadence"]],
                         ["08:30", "15:05", "15:30", "15:30"])

    def test_missing_inbox_dir_skips_and_reports_sources(self) -> None:
        plan = fr.plan_charter(empty_settings(), inbox_dir="")
        sources = [step for step in plan if step["kind"] == "source"]
        self.assertEqual(len(sources), 7)
        for step in sources:
            self.assertIsNone(step["body"])
            self.assertEqual(step["skip"], "missing_inbox_dir")

    def test_source_config_is_absolute_with_poll_settings(self) -> None:
        plan = fr.plan_charter(empty_settings(), inbox_dir=self.inbox)
        source = next(step for step in plan if step["path"] == "settings/source:human-chat")
        value = source["body"]["value"]
        self.assertTrue(value["enabled"])
        self.assertTrue(Path(value["config"]["inboxDir"]).is_absolute())
        self.assertEqual(value["config"]["pollSeconds"], 15)
        self.assertEqual(value["config"]["failuresBeforeError"], 3)

    def test_plan_accepts_value_wrapped_source_entries(self) -> None:
        """真实 DSH GET /settings 把 source 值包在 ``value`` 里。"""
        settings = empty_settings()
        settings["sources"] = [
            {"id": kind, "kind": kind, "installed": True, "revision": 5,
             "value": {"enabled": False, "config": {}}}
            for kind in fr.INBOX_SOURCES
        ]
        plan = fr.plan_charter(settings, inbox_dir=self.inbox)
        sources = [step for step in plan if step["kind"] == "source"]
        self.assertEqual(len(sources), 7)
        self.assertEqual(sources[0]["body"]["revision"], 5)
        # 已配置（value 包裹）时二次 plan 为空。
        settings["sources"] = [
            {"id": step["path"].split(":", 1)[1], "kind": "x", "installed": True,
             "revision": 6, "value": step["body"]["value"]}
            for step in sources
        ]
        self.assertEqual(
            [step for step in fr.plan_charter(settings, inbox_dir=self.inbox)
             if step["kind"] == "source"],
            [],
        )

    def test_plan_skips_uninstalled_source(self) -> None:
        settings = empty_settings()
        settings["sources"][0]["installed"] = False
        plan = fr.plan_charter(settings, inbox_dir=self.inbox)
        skipped = [
            step for step in plan
            if step["kind"] == "source" and step.get("skip") == "source_not_installed"
        ]
        self.assertEqual(len(skipped), 1)
        self.assertEqual(skipped[0]["path"], f"settings/source:{fr.INBOX_SOURCES[0]}")

    def test_plan_merges_role_presets_and_rule_roles(self) -> None:
        settings = empty_settings()
        settings["blocks"] = {
            "executor": {"revision": 4, "value": {"rolePresets": {
                "researcher": "custom-researcher", "auditor": "custom-auditor"}}},
            "company": {"revision": 4, "value": {
                "books": [], "departments": [], "cadence": [],
                "ruleRoles": {"custom-rule": {"role": "auditor"}},
                "requestRoles": {"custom-source": {"role": "auditor"}},
            }},
        }
        plan = fr.plan_charter(settings, inbox_dir=self.inbox)
        executor = next(step for step in plan if step["path"] == "settings/executor")["body"]
        self.assertEqual(executor["revision"], 4)
        presets = executor["value"]["rolePresets"]
        self.assertEqual(presets["researcher"], "quant-researcher")
        self.assertEqual(presets["auditor"], "quant-auditor")
        company = next(step for step in plan if step["path"] == "settings/company")["body"]["value"]
        self.assertEqual(company["ruleRoles"]["custom-rule"], {"role": "auditor"})
        self.assertEqual(company["ruleRoles"]["run-review"],
                         {"role": "experimenter", "book": "alpha-paper"})
        self.assertEqual(company["requestRoles"]["custom-source"], {"role": "auditor"})
        self.assertEqual(company["requestRoles"]["human-chat"],
                         {"role": "portfolio-manager"})

    def test_observe_only_changes_eval_mode(self) -> None:
        settings = configured_settings(self.inbox)
        plan = fr.plan_charter(settings, inbox_dir=self.inbox, observe=True)
        self.assertEqual([step["path"] for step in plan], ["settings/eval"])
        self.assertEqual(plan[0]["body"]["value"]["mode"], "observe")

    def test_existing_observe_is_not_flipped_by_default(self) -> None:
        settings = configured_settings(self.inbox)
        settings["blocks"]["eval"]["value"]["mode"] = "observe"
        self.assertEqual(fr.plan_charter(settings, inbox_dir=self.inbox), [])


class EvalModeTest(FirstRunTestCase):
    """首启 eval.mode：全新 profile 的默认 observe 必须改 auto，否则公司 AI 永不接单。"""

    def _settings_with_eval(self, mode: str, revision: int) -> dict:
        settings = empty_settings()
        settings["blocks"] = {
            "eval": {"value": {"mode": mode, "timeoutSeconds": 120, "model": None}, "revision": revision}
        }
        return settings

    def test_fresh_observe_becomes_auto(self) -> None:
        settings = self._settings_with_eval("observe", 0)
        plan = fr.plan_charter(settings, inbox_dir=self.inbox)
        step = next(item for item in plan if item["path"] == "settings/eval")
        self.assertEqual(step["body"]["value"]["mode"], "auto")
        self.assertEqual(step["body"]["revision"], 0)

    def test_explicit_observe_with_revision_is_kept(self) -> None:
        settings = self._settings_with_eval("observe", 3)
        plan = fr.plan_charter(settings, inbox_dir=self.inbox)
        self.assertNotIn("settings/eval", [item["path"] for item in plan])

    def test_fresh_auto_is_a_noop(self) -> None:
        settings = self._settings_with_eval("auto", 0)
        plan = fr.plan_charter(settings, inbox_dir=self.inbox)
        self.assertNotIn("settings/eval", [item["path"] for item in plan])


class ApplyCharterTest(FirstRunTestCase):
    def _fetch(self, settings: dict):
        return mock.Mock(return_value=settings)

    def test_apply_puts_all_steps_in_order(self) -> None:
        fetch = self._fetch(empty_settings())
        put = mock.Mock()
        result = fr.apply_charter({"port": 1}, fetch=fetch, put=put, inbox_dir=self.inbox)
        self.assertTrue(result["applied"])
        self.assertTrue(result["runtime_ready"])
        self.assertEqual(result["runtime_base"], "http://127.0.0.1:1")
        self.assertEqual(
            [call.args[0] for call in put.call_args_list],
            ["settings/eval", "settings/executor", "settings/company", "settings/policy",
             *[f"settings/source:{kind}" for kind in fr.INBOX_SOURCES]],
        )
        self.assertEqual([step["status"] for step in result["steps"]],
                         ["ok"] * 11)
        self.assertEqual(result["summary"]["rules"], 9)
        self.assertEqual(result["summary"]["books"], 3)
        self.assertEqual(result["summary"]["sources"], 7)
        fetch.assert_called_once_with(fr.SETTINGS_PATH)

    def test_apply_continues_after_one_failed_step(self) -> None:
        fetch = self._fetch(empty_settings())
        calls: list[str] = []

        def put(path, body):
            calls.append(path)
            if path == "settings/company":
                raise RuntimeError("HTTP 400: bad company")
            return None

        result = fr.apply_charter({"port": 1}, fetch=fetch, put=put,
                                  inbox_dir=self.inbox)
        self.assertFalse(result["applied"])
        self.assertEqual(result["reason"], "steps_failed")
        statuses = {step["path"]: step["status"] for step in result["steps"]}
        self.assertEqual(statuses["settings/company"], "failed")
        self.assertEqual(statuses["settings/policy"], "ok")
        self.assertEqual(statuses["settings/source:model-monitor"], "ok")
        self.assertEqual(len(calls), 11, "失败后其余 10 步仍执行")
        failed = next(step for step in result["steps"] if step["status"] == "failed")
        self.assertIn("bad company", failed["error"])

    def test_apply_unreachable_returns_result_without_raising(self) -> None:
        fetch = mock.Mock(side_effect=RuntimeError("connection refused"))
        put = mock.Mock()
        result = fr.apply_charter({"port": 1}, fetch=fetch, put=put, inbox_dir=self.inbox)
        self.assertFalse(result["applied"])
        self.assertFalse(result["runtime_ready"])
        self.assertEqual(result["reason"], "runtime_unreachable")
        self.assertEqual(result["steps"], [])
        self.assertEqual(result["runtime_base"], "http://127.0.0.1:1")
        put.assert_not_called()

    def test_apply_no_changes_is_a_noop_success(self) -> None:
        fetch = self._fetch(configured_settings(self.inbox))
        put = mock.Mock()
        result = fr.apply_charter({"port": 1}, fetch=fetch, put=put, inbox_dir=self.inbox)
        self.assertTrue(result["applied"])
        self.assertEqual(result["steps"], [])
        put.assert_not_called()
        self.assertEqual(result["summary"]["sources"], 7)
        self.assertEqual(result["summary"]["sources_applied"], 0)

    def test_dry_run_does_not_put(self) -> None:
        fetch = self._fetch(empty_settings())
        put = mock.Mock()
        result = fr.apply_charter({"port": 1}, fetch=fetch, put=put,
                                  inbox_dir=self.inbox, dry_run=True)
        self.assertFalse(result["applied"])
        self.assertTrue(result["dry_run"])
        self.assertEqual({step["status"] for step in result["steps"]}, {"planned"})
        put.assert_not_called()

    def test_dry_run_reports_skipped_sources(self) -> None:
        result = fr.apply_charter({"port": 1}, fetch=self._fetch(empty_settings()),
                                  put=mock.Mock(), inbox_dir="", dry_run=True)
        skipped = [step for step in result["steps"] if step["status"] == "skipped"]
        self.assertEqual(len(skipped), 7)
        self.assertEqual(result["summary"]["sources"], 7)
        self.assertEqual(result["summary"]["sources_applied"], 0)
        self.assertEqual(result["summary"]["sources_skipped"], 7)

    def test_observe_mode_written_to_eval(self) -> None:
        fetch = self._fetch(empty_settings())
        put = mock.Mock()
        fr.apply_charter({"port": 1}, fetch=fetch, put=put,
                         inbox_dir=self.inbox, observe=True)
        eval_body = next(call.args[1] for call in put.call_args_list
                         if call.args[0] == "settings/eval")
        self.assertEqual(eval_body["value"]["mode"], "observe")


class CharterStatusTest(FirstRunTestCase):
    def test_configured_when_all_key_settings_present(self) -> None:
        settings = configured_settings(self.inbox)
        status = fr.charter_status({"port": 1}, fetch=mock.Mock(return_value=settings))
        self.assertTrue(status["configured"])
        self.assertTrue(status["runtime_ready"])
        self.assertEqual(status["missing"], [])
        self.assertEqual(status["runtime_base"], "http://127.0.0.1:1")

    def test_missing_rule_is_reported(self) -> None:
        settings = configured_settings(self.inbox)
        settings["blocks"]["policy"]["value"]["rules"] = [
            rule for rule in settings["blocks"]["policy"]["value"]["rules"]
            if rule["id"] != "risk-breach"
        ]
        status = fr.charter_status({"port": 1}, fetch=mock.Mock(return_value=settings))
        self.assertFalse(status["configured"])
        self.assertIn("rules:risk-breach", status["missing"])

    def test_missing_or_disabled_source_is_reported(self) -> None:
        settings = configured_settings(self.inbox)
        for item in settings["sources"]:
            if item["id"] == "model-monitor":
                item["enabled"] = False
        settings["sources"] = [item for item in settings["sources"]
                               if item["id"] != "account-paper"]
        status = fr.charter_status({"port": 1}, fetch=mock.Mock(return_value=settings))
        self.assertIn("sources:model-monitor", status["missing"])
        self.assertIn("sources:account-paper", status["missing"])

    def test_empty_cadence_is_not_configured(self) -> None:
        settings = configured_settings(self.inbox)
        settings["blocks"]["company"]["value"]["cadence"] = []
        status = fr.charter_status({"port": 1}, fetch=mock.Mock(return_value=settings))
        self.assertFalse(status["configured"])
        self.assertIn("cadence", status["missing"])

    def test_readback_value_wrapped_sources_count_as_enabled(self) -> None:
        """运行时读回的 source 把值包在 ``value`` 里；刚同步完不能误报未配置。"""
        settings = configured_settings(self.inbox)
        settings["sources"] = [
            {"id": item["id"], "kind": item.get("kind", item["id"]), "installed": True,
             "value": {"enabled": item["enabled"], "config": dict(item.get("config") or {})},
             "revision": item.get("revision", 0)}
            for item in settings["sources"]
        ]
        status = fr.charter_status({"port": 1}, fetch=mock.Mock(return_value=settings))
        self.assertTrue(status["configured"], status.get("missing"))
        self.assertEqual(status["missing"], [])

    def test_readback_value_wrapped_disabled_source_is_reported(self) -> None:
        settings = configured_settings(self.inbox)
        for item in settings["sources"]:
            if item["id"] == "risk-monitor":
                item["enabled"] = False
        settings["sources"] = [
            {"id": item["id"], "value": {"enabled": item["enabled"], "config": {}}}
            for item in settings["sources"]
        ]
        status = fr.charter_status({"port": 1}, fetch=mock.Mock(return_value=settings))
        self.assertIn("sources:risk-monitor", status["missing"])

    def test_runtime_unreachable_is_reported(self) -> None:
        fetch = mock.Mock(side_effect=OSError("connection refused"))
        status = fr.charter_status({"port": 1}, fetch=fetch)
        self.assertFalse(status["configured"])
        self.assertFalse(status["runtime_ready"])
        self.assertEqual(status["missing"], ["runtime_unreachable"])


class WaitAndApplyTest(FirstRunTestCase):
    def test_waits_for_ready_then_applies(self) -> None:
        applied = {"applied": True, "runtime_ready": True, "steps": [], "summary": {}}
        apply = mock.Mock(return_value=applied)
        states = [
            {"health": {"runtime": {"state": "starting"}}},
            {"health": {"runtime": {"state": "starting"}}},
            {"health": {"runtime": {"state": "ready"}}},
        ]
        with mock.patch.object(fr, "_fetch_state", side_effect=states) as state, \
                mock.patch.object(fr.time, "sleep") as sleep:
            result = fr.wait_and_apply({"port": 1}, timeout=30, interval=0, apply=apply)
        self.assertTrue(result["applied"])
        self.assertEqual(state.call_count, 3)
        self.assertEqual(sleep.call_count, 2)
        apply.assert_called_once_with({"port": 1})
        self.assertEqual(fr.last_apply()["applied"], True)

    def test_timeout_does_not_apply(self) -> None:
        apply = mock.Mock()
        not_ready = {"health": {"runtime": {"state": "starting"}}}
        with mock.patch.object(fr, "_fetch_state", return_value=not_ready), \
                mock.patch.object(fr.time, "sleep"):
            result = fr.wait_and_apply({"port": 1}, timeout=0, interval=0, apply=apply)
        self.assertFalse(result["applied"])
        self.assertFalse(result["runtime_ready"])
        self.assertEqual(result["reason"], "runtime_not_ready")
        apply.assert_not_called()
        self.assertEqual(fr.last_apply()["reason"], "runtime_not_ready")


class HelpersTest(FirstRunTestCase):
    def test_resolve_inbox_dir_priority(self) -> None:
        self.assertEqual(fr.resolve_inbox_dir(""), None)
        self.assertEqual(fr.resolve_inbox_dir(None), str(fr.DEFAULT_INBOX_DIR))
        with mock.patch.dict(os.environ, {fr.INBOX_ENV: str(self.root / "from-env")}):
            self.assertEqual(fr.resolve_inbox_dir(None), str(self.root / "from-env"))
            self.assertEqual(fr.resolve_inbox_dir(self.inbox), self.inbox)

    def test_resolve_inbox_dir_normalizes_relative(self) -> None:
        resolved = fr.resolve_inbox_dir("data/some-inbox")
        self.assertTrue(Path(str(resolved)).is_absolute())

    def test_runtime_base_from_env_and_config(self) -> None:
        with mock.patch.dict(os.environ, {fr.RUNTIME_PORT_ENV: "3999"}, clear=False):
            os.environ.pop(fr.RUNTIME_URL_ENV, None)
            self.assertEqual(fr.runtime_base(), "http://127.0.0.1:3999")
        self.assertEqual(
            fr.runtime_base({"host": "127.0.0.1", "port": 3123}),
            "http://127.0.0.1:3123",
        )
        self.assertEqual(
            fr.runtime_base("http://127.0.0.1:3082/orchestrator/api/settings"),
            "http://127.0.0.1:3082",
        )
        self.assertIsNone(fr.runtime_base({"port": "not-a-port"}))

    def test_record_apply_is_isolated_copy(self) -> None:
        payload = {"applied": False, "reason": "runtime_unreachable", "steps": []}
        fr.record_apply(payload)
        payload["reason"] = "mutated"
        stored = fr.last_apply()
        self.assertEqual(stored["reason"], "runtime_unreachable")
        stored["reason"] = "mutated-again"
        self.assertEqual(fr.last_apply()["reason"], "runtime_unreachable")

    def test_last_apply_is_none_before_first_run(self) -> None:
        self.assertIsNone(fr.last_apply())


class BootstrapScriptCliTest(FirstRunTestCase):
    def test_help_exits_zero(self) -> None:
        completed = subprocess.run(
            [sys.executable, str(SCRIPT), "--help"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn("--inbox-dir", completed.stdout)

    def test_dry_run_against_closed_port_fails_cleanly(self) -> None:
        completed = subprocess.run(
            [sys.executable, str(SCRIPT), "--dry-run", "--port", "9",
             "--inbox-dir", str(self.root / "inbox")],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60,
        )
        self.assertEqual(completed.returncode, 2, completed.stdout + completed.stderr)
        self.assertNotIn("Traceback", completed.stderr)
        self.assertIn("http://127.0.0.1:9", completed.stderr)


if __name__ == "__main__":
    unittest.main()
