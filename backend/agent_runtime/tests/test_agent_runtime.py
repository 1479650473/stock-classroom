"""backend.agent_runtime 的 unittest 测试。

原则：不启动真实 dsh、不碰开发期目录；需要子进程时用当前 Python 解释器跑
``python -c``，需要管理 API 时用线程里的 ``http.server`` 假服务。
"""

import json
import logging
import os
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from flask import Flask

from backend.agent_runtime import RuntimeConfig, RuntimeManager, RuntimeStatus
from backend.agent_runtime import health, process
from backend.agent_runtime import manager as manager_module
from backend.agent_runtime import model_config as model_config_module
from backend.agent_runtime import watchdog as watchdog_module
from backend.agent_runtime.config import (
    ConfigError,
    CredentialError,
    MANUAL_STOP_FILENAME,
    portable_launcher,
    portable_runtime_dir,
    read_model_key,
    resolve_launcher,
)
from backend.agent_runtime.health import HealthError, RuntimeUnreachable
from backend.agent_runtime.manager import (
    BackupError,
    ManagerError,
    ProfileError,
    RollbackError,
    UpgradeError,
    UpgradeResult,
    _entry_id,
    _merge_patch,
    _split_patch_entries,
)
from backend.agent_runtime.watchdog import (
    RESTART_WINDOW_SECONDS,
    RuntimeWatchdog,
    install_watchdog,
)
from backend.api.blueprints import agent_runtime as runtime_bp

REPO_ROOT = Path(__file__).resolve().parents[3]
READY_STATE = {
    "setup": {"problem": None, "accounts": {}},
    "load": {"running": 1, "queued": 0, "maxWorkers": 4},
    "masterId": "master-1",
    "paused": False,
    "health": {"runtime": {"state": "ready", "detail": "runtime ok"}},
}


class RuntimeTestCase(unittest.TestCase):
    """临时目录 + 配置工厂 + 子进程兜底清理。"""

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="agent-runtime-test-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self._pids: list[int] = []
        self.addCleanup(self._kill_leftovers)
        package_logger = logging.getLogger("backend.agent_runtime")
        previous_level = package_logger.level
        package_logger.setLevel(logging.CRITICAL)
        self.addCleanup(package_logger.setLevel, previous_level)

    def _kill_leftovers(self) -> None:
        for pid in self._pids:
            process.terminate_tree(pid, timeout=5.0)

    def track(self, pid: int | None) -> None:
        if pid:
            self._pids.append(pid)

    def make_config(self, **overrides: object) -> RuntimeConfig:
        params: dict[str, object] = {
            "dsh_home": self.root / "dsh_home",
            "state_dir": self.root / "state",
            "log_dir": self.root / "state" / "logs",
            "profile": "quant-company",
            "host": "127.0.0.1",
            "port": process.find_free_port("127.0.0.1", 39000),
            "model_key_file": self.root / "credentials.yaml",
            "timeout": 5.0,
            "start_command": [sys.executable, "-c", "import time; time.sleep(30)"],
            "env": {},
        }
        params.update(overrides)
        return RuntimeConfig(**params)

    def make_manager(self, **overrides: object) -> RuntimeManager:
        """构造 manager，并把 ensure_profile 换成空实现（不调用真实 dsh）。"""
        patcher = mock.patch.object(RuntimeManager, "ensure_profile", return_value=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        return RuntimeManager(self.make_config(**overrides))


class FakeOrchestrator:
    """线程内的假管理 API：记录请求头，返回固定 JSON。"""

    def __init__(self, payload: dict, status: int = 200) -> None:
        self.payload = payload
        self.status_code = status
        self.requests: list[dict[str, str]] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802 - http.server 约定
                outer.requests.append(
                    {key.lower(): value for key, value in self.headers.items()}
                )
                body = json.dumps(outer.payload).encode("utf-8")
                self.send_response(outer.status_code)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args: object) -> None:  # noqa: A003
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = int(self.server.server_address[1])
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    def last_header(self, name: str) -> str | None:
        if not self.requests:
            return None
        return self.requests[-1].get(name.lower())


class FindFreePortTests(RuntimeTestCase):
    def test_returns_bindable_port(self) -> None:
        port = process.find_free_port("127.0.0.1", 39100)
        self.assertGreaterEqual(port, 39100)
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.bind(("127.0.0.1", port))

    def test_skips_occupied_preferred(self) -> None:
        holder = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.addCleanup(holder.close)
        holder.bind(("127.0.0.1", 0))
        holder.listen(1)
        preferred = int(holder.getsockname()[1])
        port = process.find_free_port("127.0.0.1", preferred)
        self.assertGreater(port, preferred)
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.bind(("127.0.0.1", port))

    def test_rejects_invalid_preferred(self) -> None:
        with self.assertRaises(process.ProcessError):
            process.find_free_port("127.0.0.1", 0)


class SpawnTests(RuntimeTestCase):
    def test_spawn_writes_stdout_and_stderr_to_log(self) -> None:
        log_path = self.root / "logs" / "spawn.log"
        handle = process.spawn(
            [
                sys.executable,
                "-c",
                "import sys; print('hello-stdout'); print('hello-stderr', file=sys.stderr)",
            ],
            env=os.environ.copy(),
            cwd=self.root,
            log_path=log_path,
        )
        self.track(handle.pid)
        self.assertGreater(handle.pid, 0)
        self.assertTrue(process.wait_gone(handle.pid, 30))
        text = log_path.read_text(encoding="utf-8")
        self.assertIn("hello-stdout", text)
        self.assertIn("hello-stderr", text)

    def test_spawn_appends_to_existing_log(self) -> None:
        log_path = self.root / "append.log"
        log_path.write_text("preexisting\n", encoding="utf-8")
        for _ in range(2):
            handle = process.spawn(
                [sys.executable, "-c", "print('again')"],
                env=os.environ.copy(),
                cwd=self.root,
                log_path=log_path,
            )
            self.track(handle.pid)
            self.assertTrue(process.wait_gone(handle.pid, 30))
        text = log_path.read_text(encoding="utf-8")
        self.assertTrue(text.startswith("preexisting\n"))
        self.assertEqual(text.count("again"), 2)

    def test_spawn_rejects_missing_workdir(self) -> None:
        with self.assertRaises(process.ProcessError):
            process.spawn(
                [sys.executable, "-c", "pass"],
                env={},
                cwd=self.root / "missing",
                log_path=self.root / "missing.log",
            )


class ProcessAliveTests(RuntimeTestCase):
    def test_detects_running_and_finished(self) -> None:
        handle = process.spawn(
            [sys.executable, "-c", "import time; time.sleep(0.4)"],
            env=os.environ.copy(),
            cwd=self.root,
            log_path=self.root / "sleep.log",
        )
        self.track(handle.pid)
        self.assertTrue(process.is_alive(handle.pid))
        self.assertTrue(process.wait_gone(handle.pid, 30))
        self.assertFalse(process.is_alive(handle.pid))
        self.assertFalse(process.is_alive(0))
        self.assertFalse(process.is_alive(-1))
        self.assertFalse(process.is_alive(None))  # type: ignore[arg-type]


class StatusTests(RuntimeTestCase):
    def test_no_state_file_is_not_running(self) -> None:
        manager = RuntimeManager(self.make_config())
        status = manager.status()
        self.assertFalse(status.running)
        self.assertIsNone(status.pid)
        self.assertFalse(status.ready)
        self.assertIn("未启动", status.detail or "")
        self.assertFalse(manager.config.state_dir.exists(), "status 不应创建目录")
        self.assertIsInstance(status, RuntimeStatus)

    def test_dead_pid_in_state_file_is_not_running(self) -> None:
        config = self.make_config()
        handle = process.spawn(
            [sys.executable, "-c", "pass"],
            env=os.environ.copy(),
            cwd=self.root,
            log_path=self.root / "dead.log",
        )
        self.assertTrue(process.wait_gone(handle.pid, 30))
        config.state_file.parent.mkdir(parents=True, exist_ok=True)
        config.state_file.write_text(
            json.dumps(
                {
                    "pid": handle.pid,
                    "port": config.port,
                    "started_at": "2026-01-01T00:00:00+08:00",
                    "profile": config.profile,
                    "dsh_home": str(config.dsh_home),
                }
            ),
            encoding="utf-8",
        )
        status = RuntimeManager(config).status()
        self.assertFalse(status.running)
        self.assertIn(str(handle.pid), status.detail or "")


class HealthTests(RuntimeTestCase):
    def test_get_state_sends_required_header(self) -> None:
        fake = FakeOrchestrator(READY_STATE)
        self.addCleanup(fake.stop)
        state = health.get_state(self.make_config(port=fake.port), timeout=5.0)
        self.assertEqual(state["masterId"], "master-1")
        self.assertEqual(fake.last_header("x-orchestrator-request"), "1")
        self.assertTrue((fake.last_header("host") or "").startswith("127.0.0.1"))

    def test_get_state_raises_when_unreachable(self) -> None:
        with self.assertRaises(RuntimeUnreachable):
            health.get_state(self.make_config(), timeout=1.0)

    def test_get_state_rejects_http_error(self) -> None:
        fake = FakeOrchestrator({}, status=403)
        self.addCleanup(fake.stop)
        with self.assertRaises(HealthError) as captured:
            health.get_state(self.make_config(port=fake.port), timeout=5.0)
        self.assertNotIsInstance(captured.exception, RuntimeUnreachable)
        self.assertIn("403", str(captured.exception))


class SummaryTests(unittest.TestCase):
    def test_ready_when_runtime_ready_and_no_problem(self) -> None:
        summary = health.summary(READY_STATE)
        self.assertTrue(summary["ready"])
        self.assertIsNone(summary["setup_problem"])
        self.assertEqual(summary["runtime_state"], "ready")
        self.assertFalse(summary["paused"])
        self.assertEqual(summary["load"]["running"], 1)

    def test_not_ready_when_setup_problem(self) -> None:
        state = dict(READY_STATE)
        state["setup"] = {
            "problem": {"code": "github", "detail": "GitHub 未登录", "place": "source"},
            "accounts": {},
        }
        summary = health.summary(state)
        self.assertFalse(summary["ready"])
        self.assertEqual(summary["setup_problem"]["code"], "github")
        self.assertEqual(summary["detail"], "GitHub 未登录")

    def test_not_ready_when_runtime_starting(self) -> None:
        state = dict(READY_STATE)
        state["health"] = {"runtime": {"state": "starting", "detail": "booting"}}
        summary = health.summary(state)
        self.assertFalse(summary["ready"])
        self.assertEqual(summary["runtime_state"], "starting")
        self.assertEqual(summary["detail"], "booting")

    def test_empty_state_is_not_ready(self) -> None:
        summary = health.summary({})
        self.assertFalse(summary["ready"])
        self.assertIsNone(summary["runtime_state"])
        self.assertEqual(summary["load"], {})

    def test_paused_flag_is_reported(self) -> None:
        state = dict(READY_STATE)
        state["paused"] = True
        self.assertTrue(health.summary(state)["paused"])


class CredentialTests(RuntimeTestCase):
    def test_read_model_key(self) -> None:
        path = self.root / "creds.yaml"
        path.write_text(
            "OTHER: 1\nDEEPSEEK_API_KEY: sk-abc123 # inline comment\n", encoding="utf-8"
        )
        self.assertEqual(read_model_key(path), "sk-abc123")

    def test_error_message_has_no_secret(self) -> None:
        path = self.root / "creds.yaml"
        path.write_text("OTHER: sk-should-not-leak\n", encoding="utf-8")
        with self.assertRaises(CredentialError) as captured:
            read_model_key(path)
        self.assertNotIn("sk-should-not-leak", str(captured.exception))
        self.assertIn(str(path), str(captured.exception))

    def test_missing_file(self) -> None:
        with self.assertRaises(CredentialError):
            read_model_key(self.root / "nope.yaml")


class ConfigTests(RuntimeTestCase):
    def test_rejects_invalid_port(self) -> None:
        with self.assertRaises(ConfigError):
            RuntimeConfig(port=99999, dsh_home=self.root / "dsh", state_dir=self.root / "state")

    def test_rejects_empty_profile(self) -> None:
        with self.assertRaises(ConfigError):
            RuntimeConfig(
                profile="  ",
                dsh_home=self.root / "dsh",
                state_dir=self.root / "state",
            )

    def test_log_file_follows_state_dir(self) -> None:
        config = RuntimeConfig(
            dsh_home=self.root / "dsh",
            state_dir=self.root / "state",
            profile="quant-company",
        )
        self.assertIsNone(config.log_dir)
        self.assertEqual(config.log_file.parent, self.root / "state" / "logs")
        self.assertEqual(config.log_file.name, "runtime-quant-company.log")

    def test_model_key_file_defaults_inside_runtime_home(self) -> None:
        """模型凭据默认在本运行时 home，绝不使用桌面 DSH 的 ~/.dsh。"""
        config = RuntimeConfig(
            dsh_home=self.root / "dsh",
            state_dir=self.root / "state",
            profile="quant-company",
        )
        self.assertEqual(
            config.model_key_file, self.root / "dsh" / ".credentials.yaml"
        )
        self.assertNotEqual(
            config.model_key_file, Path.home() / ".dsh" / ".credentials.yaml"
        )


class ManagerLifecycleTests(RuntimeTestCase):
    def test_start_writes_state_without_secret(self) -> None:
        secret = "sk-test-0123456789abcdef"
        (self.root / "credentials.yaml").write_text(
            f"DEEPSEEK_API_KEY: {secret}\n", encoding="utf-8"
        )
        manager = self.make_manager()
        status = manager.start()
        self.track(status.pid)
        self.assertTrue(status.running)
        self.assertIsNotNone(status.pid)
        self.assertFalse(status.ready)

        text = manager.config.state_file.read_text(encoding="utf-8")
        self.assertNotIn(secret, text)
        payload = json.loads(text)
        self.assertEqual(set(payload), {"pid", "port", "started_at", "profile", "dsh_home"})
        self.assertEqual(payload["pid"], status.pid)
        self.assertEqual(payload["profile"], "quant-company")
        self.assertEqual(payload["dsh_home"], str(manager.config.dsh_home))
        self.assertNotIn(secret, json.dumps(status.as_dict(), ensure_ascii=False))
        self.assertTrue(manager.status(probe=False).running)

    def test_build_env_injects_key_only_when_asked(self) -> None:
        secret = "sk-env-0123456789"
        (self.root / "credentials.yaml").write_text(
            f"DEEPSEEK_API_KEY: {secret}\n", encoding="utf-8"
        )
        manager = RuntimeManager(self.make_config(env={"CUSTOM_FLAG": "1"}))
        with_key = manager._build_env(include_model_key=True)
        self.assertEqual(with_key["DEEPSEEK_API_KEY"], secret)
        self.assertEqual(with_key["CUSTOM_FLAG"], "1")
        self.assertEqual(with_key["DSH_HOME"], str(manager.config.dsh_home))
        without_key = manager._build_env(include_model_key=False)
        self.assertNotIn("DEEPSEEK_API_KEY", without_key)

    def test_missing_credentials_degrades_to_no_key(self) -> None:
        manager = RuntimeManager(self.make_config())
        with mock.patch.dict(os.environ, {"DEEPSEEK_API_KEY": ""}):
            env = manager._build_env(include_model_key=True)
        self.assertNotIn("DEEPSEEK_API_KEY", env)

    def test_start_is_idempotent(self) -> None:
        manager = self.make_manager()
        first = manager.start()
        self.track(first.pid)
        second = manager.start()
        self.assertEqual(second.pid, first.pid)
        self.assertIn("已在运行", second.detail or "")

    def test_stop_terminates_running_process(self) -> None:
        manager = self.make_manager()
        status = manager.start()
        self.track(status.pid)
        self.assertTrue(manager.stop(timeout=15.0))
        self.assertTrue(process.wait_gone(status.pid, 10))
        self.assertFalse(manager.config.state_file.exists())
        self.assertFalse(manager.status(probe=False).running)

    def test_stop_without_process_returns_false(self) -> None:
        manager = self.make_manager()
        self.assertFalse(manager.stop(timeout=1.0))

    def test_stop_with_stale_pid_returns_false(self) -> None:
        config = self.make_config()
        handle = process.spawn(
            [sys.executable, "-c", "pass"],
            env=os.environ.copy(),
            cwd=self.root,
            log_path=self.root / "stale.log",
        )
        self.assertTrue(process.wait_gone(handle.pid, 30))
        config.state_file.parent.mkdir(parents=True, exist_ok=True)
        config.state_file.write_text(json.dumps({"pid": handle.pid}), encoding="utf-8")
        self.assertFalse(RuntimeManager(config).stop(timeout=1.0))
        self.assertFalse(config.state_file.exists())

    @unittest.skipUnless(process.IS_WINDOWS, "pid 复用校验仅在 Windows 上实现")
    def test_stop_refuses_when_pid_was_reused(self) -> None:
        manager = self.make_manager()
        status = manager.start()
        self.track(status.pid)
        payload = json.loads(manager.config.state_file.read_text(encoding="utf-8"))
        payload["started_at"] = "2020-01-01T00:00:00+08:00"
        manager.config.state_file.write_text(json.dumps(payload), encoding="utf-8")

        self.assertFalse(manager.stop(timeout=5.0))
        self.assertTrue(process.is_alive(status.pid))
        self.assertFalse(manager.config.state_file.exists())

    def test_stop_clears_stale_lock_directory(self) -> None:
        manager = self.make_manager()
        status = manager.start()
        self.track(status.pid)
        lock_dir = manager.config.lock_dir
        self.assertIsNotNone(lock_dir)
        lock_dir.mkdir()
        self.assertTrue(manager.stop(timeout=15.0))
        self.assertFalse(lock_dir.exists())

    def test_lock_cleanup_can_be_disabled(self) -> None:
        manager = self.make_manager(clean_lock_on_stop=False)
        status = manager.start()
        self.track(status.pid)
        lock_dir = manager.config.lock_dir
        lock_dir.mkdir()
        self.addCleanup(lambda: lock_dir.rmdir() if lock_dir.is_dir() else None)
        self.assertTrue(manager.stop(timeout=15.0))
        self.assertTrue(lock_dir.exists())

    def test_status_reports_api_error_while_process_alive(self) -> None:
        manager = self.make_manager()
        status = manager.start()
        self.track(status.pid)
        fake = FakeOrchestrator({}, status=403)
        self.addCleanup(fake.stop)
        payload = json.loads(manager.config.state_file.read_text(encoding="utf-8"))
        payload["port"] = fake.port
        manager.config.state_file.write_text(json.dumps(payload), encoding="utf-8")

        result = manager.status()
        self.assertTrue(result.running)
        self.assertFalse(result.ready)
        self.assertIn("403", result.detail or "")

    def test_wait_ready_uses_health_summary(self) -> None:
        manager = self.make_manager()
        status = manager.start()
        self.track(status.pid)
        with mock.patch.object(health, "get_state", return_value=READY_STATE):
            self.assertTrue(manager.wait_ready(2.0))
            self.assertTrue(manager.status().ready)

    def test_wait_ready_false_when_process_exited(self) -> None:
        manager = self.make_manager()
        self.assertFalse(manager.wait_ready(0.3))

    def test_status_detects_external_runtime_and_refuses_start(self) -> None:
        manager = RuntimeManager(self.make_config())
        with mock.patch.object(health, "get_state", return_value=READY_STATE):
            status = manager.status()
            self.assertTrue(status.running)
            self.assertIsNone(status.pid)
            self.assertTrue(status.ready)
            reused = manager.start()
            self.assertEqual(reused.pid, status.pid)
            self.assertIn("已在运行", reused.detail or "")
            with self.assertRaises(ManagerError):
                manager.start(force=True)


class EnsureProfileTests(RuntimeTestCase):
    def _fake_dsh(self) -> Path:
        script = self.root / "fake_dsh.py"
        script.write_text(
            "import os, pathlib, sys\n"
            "name = sys.argv[1]\n"
            "profile = pathlib.Path(os.environ['DSH_HOME']) / 'profiles' / name\n"
            "profile.mkdir(parents=True, exist_ok=True)\n"
            "(profile / 'cordis.patch.yml').write_text('[]\\n', encoding='utf-8')\n"
            "(profile / 'package.json').write_text('{}\\n', encoding='utf-8')\n"
            "print('composed')\n",
            encoding="utf-8",
        )
        return script

    def test_creates_profile_and_patch(self) -> None:
        script = self._fake_dsh()
        config = self.make_config(port=4011, start_command=[sys.executable, str(script)])
        manager = RuntimeManager(config)
        self.assertTrue(manager.ensure_profile())

        text = config.patch_file.read_text(encoding="utf-8")
        self.assertIn("port: 4011", text)
        self.assertIn("stateDir:", text)
        self.assertIn(config.state_dir.as_posix(), text)
        entries = {_entry_id(block) for block in _split_patch_entries(text)[1]}
        self.assertEqual(
            entries,
            {
                "webserver",
                "dsh-superagent",
                "dsh-superagent-github",
                "dsh-superagent-feishu",
                # 模型配置（model_config 默认值：只有内置 provider，没有 llm-pi-ai）
                "deepseek-account",
                "llm-deepseek-account",
                "account-controller",
                "llm-deepseek",
                "agent-default-model",
                None,  # insert: 列表里的领域 MCP client 行没有顶层 id
            },
        )
        self.assertIn("- insert:", text)
        self.assertIn("mcp-stock-classroom", text)
        self.assertIn("apiKeyEnv: DEEPSEEK_API_KEY", text)
        self.assertEqual(text.count("disabled: true"), 5)
        self.assertEqual(manager.missing_bundles(), ["dsh-superagent"])

    def test_updates_existing_patch_and_keeps_other_entries(self) -> None:
        script = self._fake_dsh()
        config = self.make_config(port=4022, start_command=[sys.executable, str(script)])
        config.profile_dir.mkdir(parents=True, exist_ok=True)
        config.patch_file.write_text(
            "# hand written\n"
            "- id: webserver\n"
            "  config:\n"
            "    host: 127.0.0.1\n"
            "    port: 3999\n"
            "- id: dsh-superagent\n"
            "  config:\n"
            "    stateDir: D:/old/state\n"
            "    model: deepseek-chat\n"
            "- id: my-plugin\n"
            "  config:\n"
            "    keep: yes\n"
            "- id: dsh-superagent-feishu\n"
            "  disabled: false\n",
            encoding="utf-8",
        )
        manager = RuntimeManager(config)
        self.assertFalse(manager.ensure_profile())

        text = config.patch_file.read_text(encoding="utf-8")
        self.assertIn("port: 4022", text)
        self.assertNotIn("port: 3999", text)
        self.assertIn(config.state_dir.as_posix(), text)
        self.assertNotIn("D:/old/state", text)
        self.assertIn("model: deepseek-chat", text)
        self.assertIn("- id: my-plugin", text)
        self.assertIn("keep: yes", text)
        self.assertIn("# hand written", text)
        # 2 个来源 + 2 个引擎账户插件 + account-controller
        self.assertEqual(text.count("disabled: true"), 5)
        self.assertNotIn("disabled: false", text)

    def test_provision_failure_raises_profile_error(self) -> None:
        config = self.make_config(
            start_command=[
                sys.executable,
                "-c",
                "import sys; sys.stderr.write('boom\\n'); raise SystemExit(3)",
            ]
        )
        with self.assertRaises(ProfileError) as captured:
            RuntimeManager(config).ensure_profile()
        self.assertIn("boom", str(captured.exception))


class BundleTests(RuntimeTestCase):
    def _config_with_manifest(self, payload: dict, **overrides: object) -> RuntimeConfig:
        config = self.make_config(**overrides)
        config.profile_dir.mkdir(parents=True, exist_ok=True)
        (config.profile_dir / "package.json").write_text(
            json.dumps(payload), encoding="utf-8"
        )
        return config

    def test_missing_bundle_is_reported(self) -> None:
        config = self._config_with_manifest(
            {"dsh": {"profile": {"bundles": ["@deepseek-ai/dsh-base"]}}}
        )
        self.assertEqual(RuntimeManager(config).missing_bundles(), ["dsh-superagent"])

    def test_bundle_in_bundles_is_declared(self) -> None:
        config = self._config_with_manifest(
            {"dsh": {"profile": {"bundles": ["@deepseek-ai/dsh-base", "dsh-superagent"]}}}
        )
        self.assertEqual(RuntimeManager(config).missing_bundles(), [])

    def test_bundle_in_dependencies_is_declared(self) -> None:
        config = self._config_with_manifest(
            {"dependencies": {"dsh-superagent": "link:D:/somewhere"}}
        )
        self.assertEqual(RuntimeManager(config).missing_bundles(), [])

    def test_required_bundles_can_be_configured_empty(self) -> None:
        config = self._config_with_manifest({}, required_bundles=())
        self.assertEqual(RuntimeManager(config).missing_bundles(), [])


class MergePatchTests(unittest.TestCase):
    def test_appends_missing_managed_entries(self) -> None:
        text = _merge_patch(
            "- id: my-plugin\n  config:\n    keep: yes\n",
            host="127.0.0.1",
            port=3082,
            state_dir="D:/state",
        )
        self.assertIn("- id: my-plugin", text)
        self.assertIn("keep: yes", text)
        self.assertIn("port: 3082", text)
        self.assertIn("stateDir:", text)
        self.assertEqual(text.count("disabled: true"), 2)

    def test_does_not_duplicate_existing_entries(self) -> None:
        text = _merge_patch(
            "- id: webserver\n  config:\n    port: 3082\n"
            "- id: dsh-superagent\n  config:\n    stateDir: D:/state\n",
            host="127.0.0.1",
            port=3090,
            state_dir="D:/state",
        )
        entries = [_entry_id(block) for block in _split_patch_entries(text)[1]]
        self.assertEqual(entries.count("webserver"), 1)
        self.assertEqual(entries.count("dsh-superagent"), 1)


class CliTests(RuntimeTestCase):
    def _run_cli(self, *args: str, env_extra: dict[str, str] | None = None) -> subprocess.CompletedProcess:
        env = os.environ.copy()
        env.update(
            {
                "SC_AGENT_RUNTIME_DSH_HOME": str(self.root / "dsh_home"),
                "SC_AGENT_RUNTIME_STATE_DIR": str(self.root / "state"),
                "SC_AGENT_RUNTIME_LOG_DIR": str(self.root / "state" / "logs"),
                "SC_AGENT_RUNTIME_PORT": str(process.find_free_port("127.0.0.1", 39500)),
                "SC_AGENT_RUNTIME_PROFILE": "quant-company",
                "PYTHONIOENCODING": "utf-8",
                "PYTHONPATH": str(REPO_ROOT),
            }
        )
        if env_extra:
            env.update(env_extra)
        return subprocess.run(
            [sys.executable, "-m", "backend.agent_runtime.cli", *args],
            cwd=str(REPO_ROOT),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
        )

    def test_status_exit_code_2_when_not_running(self) -> None:
        result = self._run_cli("status")
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("running : False", result.stdout)
        self.assertIn("profile : quant-company", result.stdout)

    def test_status_json_when_not_running(self) -> None:
        result = self._run_cli("status", "--json")
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        payload = json.loads(result.stdout)
        self.assertFalse(payload["running"])
        self.assertEqual(payload["profile"], "quant-company")

    def test_logs_prints_tail(self) -> None:
        log_dir = self.root / "state" / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        (log_dir / "runtime-quant-company.log").write_text(
            "one\ntwo\nthree\n", encoding="utf-8"
        )
        result = self._run_cli("logs", "-n", "2")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stdout.splitlines(), ["two", "three"])


class BundleInstallTests(RuntimeTestCase):
    """profile 缺 bundle 时自动 `dsh plugin add link:` 的行为。"""

    def _write_profile(self, bundles: list[str]) -> None:
        profile_dir = self.root / "dsh_home" / "profiles" / "quant-company"
        profile_dir.mkdir(parents=True, exist_ok=True)
        (profile_dir / "package.json").write_text(
            json.dumps({"name": "dsh-profile-quant-company", "dsh": {"profile": {"bundles": bundles}}}),
            encoding="utf-8",
        )

    def test_bundle_link_defaults_to_env(self) -> None:
        link = self.root / "bundle"
        link.mkdir()
        with mock.patch.dict(os.environ, {"SC_AGENT_RUNTIME_BUNDLE": str(link)}):
            config = self.make_config()
        self.assertEqual(config.bundle_link, link)

    def test_no_bundle_link_keeps_missing(self) -> None:
        self._write_profile([])
        manager = self.make_manager(bundle_link=None)
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("SC_AGENT_RUNTIME_BUNDLE", None)
            manager.config.bundle_link = None
        self.assertEqual(manager.missing_bundles(), ["dsh-superagent"])
        self.assertEqual(manager._install_bundles(), ["dsh-superagent"])

    def test_install_bundles_runs_plugin_add_and_updates_profile(self) -> None:
        self._write_profile([])
        link = self.root / "bundle"
        link.mkdir()
        manager = self.make_manager(bundle_link=link)
        recorded: list[list[str]] = []

        def fake_run(command, check=False, **kwargs):  # noqa: ANN001, ANN003 - 测试替身
            recorded.append(list(command))
            self._write_profile(["dsh-superagent"])
            return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

        with mock.patch("backend.agent_runtime.manager.subprocess.run", fake_run):
            remaining = manager._install_bundles()
        self.assertEqual(remaining, [])
        self.assertEqual(len(recorded), 1)
        self.assertIn("plugin", recorded[0])
        self.assertIn("--profile", recorded[0])
        self.assertEqual(recorded[0][-1], f"link:{link.resolve()}")

    def test_failed_install_keeps_missing_and_warns(self) -> None:
        self._write_profile([])
        link = self.root / "bundle"
        link.mkdir()
        manager = self.make_manager(bundle_link=link)

        def fake_run(command, check=False, **kwargs):  # noqa: ANN001, ANN003 - 测试替身
            return subprocess.CompletedProcess(command, 1, stdout="", stderr="pnpm failed")

        with mock.patch("backend.agent_runtime.manager.subprocess.run", fake_run), \
                self.assertLogs("backend.agent_runtime.manager", level="WARNING") as logs:
            remaining = manager._install_bundles()
        self.assertEqual(remaining, ["dsh-superagent"])
        self.assertTrue(any("安装 bundle 退出码 1" in line for line in logs.output))

    def test_missing_bundle_link_is_not_installed(self) -> None:
        self._write_profile([])
        link = self.root / "does-not-exist"
        manager = self.make_manager(bundle_link=link)
        with self.assertLogs("backend.agent_runtime.manager", level="WARNING") as logs:
            remaining = manager._install_bundles()
        self.assertEqual(remaining, ["dsh-superagent"])
        self.assertTrue(any("不是目录" in line for line in logs.output))


class McpPatchTests(RuntimeTestCase):
    """profile patch 里的 mcp-client 行（领域 MCP 服务器）。"""

    def _write_profile(self, blocks: str = "") -> None:
        profile_dir = self.root / "dsh_home" / "profiles" / "quant-company"
        profile_dir.mkdir(parents=True, exist_ok=True)
        (profile_dir / "package.json").write_text(
            json.dumps({"name": "dsh-profile-quant-company", "dsh": {"profile": {"bundles": ["dsh-superagent"]}}}),
            encoding="utf-8",
        )
        (profile_dir / "cordis.patch.yml").write_text(blocks, encoding="utf-8")

    def _ensure_patch(self, **overrides: object) -> str:
        self._write_profile()
        manager = RuntimeManager(self.make_config(bundle_link=self.root / "no-bundle", **overrides))
        with mock.patch.object(RuntimeManager, "_install_bundles", return_value=[]):
            manager.ensure_profile()
        return (self.root / "dsh_home" / "profiles" / "quant-company" / "cordis.patch.yml").read_text(encoding="utf-8")

    def test_patch_contains_mcp_client_row(self) -> None:
        text = self._ensure_patch(mcp_server_command=[sys.executable, "-m", "backend.mcp_server"])
        self.assertIn("mcp-stock-classroom", text)
        self.assertIn("@deepseek-ai/dsh-mcp-client", text)
        self.assertIn("transport: stdio", text)
        self.assertIn("-m", text)
        self.assertIn("backend.mcp_server", text)
        self.assertIn("toolCallTimeoutMs: 120000", text)

    def test_patch_carries_mcp_server_env(self) -> None:
        text = self._ensure_patch(mcp_server_env={"SC_COMPANY_DB": "D:/quant/company.db"})
        self.assertIn("env:", text)
        self.assertIn("SC_COMPANY_DB", text)
        self.assertIn("D:/quant/company.db", text)

    def test_mcp_server_env_defaults_to_install_company_db(self) -> None:
        config = self.make_config()
        self.assertIn("SC_COMPANY_DB", config.mcp_server_env)
        with mock.patch.dict(os.environ, {"SC_AGENT_RUNTIME_COMPANY_DB": str(self.root / "x.db")}):
            overridden = RuntimeConfig(**{
                "dsh_home": self.root / "dsh_home", "state_dir": self.root / "state",
                "log_dir": self.root / "state" / "logs", "profile": "quant-company",
                "host": "127.0.0.1", "port": 39002,
                "model_key_file": self.root / "credentials.yaml", "timeout": 5.0,
            })
        self.assertEqual(overridden.mcp_server_env["SC_COMPANY_DB"], str(self.root / "x.db"))

    def test_disabled_mcp_leaves_no_row(self) -> None:
        text = self._ensure_patch(mcp_server_command=None)
        self.assertNotIn("mcp-stock-classroom", text)
        self.assertIn("stateDir:", text)

    def test_existing_mcp_row_is_replaced(self) -> None:
        old = (
            "- insert:\n"
            "    - id: mcp-stock-classroom\n"
            "      name: '@deepseek-ai/dsh-mcp-client'\n"
            "      config:\n"
            "        serverName: old\n"
            "        transport: stdio\n"
            "        command: old\n"
        )
        self._write_profile(old)
        manager = RuntimeManager(self.make_config(
            bundle_link=self.root / "no-bundle",
            mcp_server_name="sc",
            mcp_server_command=[sys.executable, "-m", "backend.mcp_server"],
        ))
        with mock.patch.object(RuntimeManager, "_install_bundles", return_value=[]):
            manager.ensure_profile()
        text = (self.root / "dsh_home" / "profiles" / "quant-company" / "cordis.patch.yml").read_text(encoding="utf-8")
        self.assertIn("serverName: sc", text)
        self.assertNotIn("serverName: old", text)
        self.assertEqual(text.count("mcp-stock-classroom"), 1)
        self.assertEqual(text.count("- insert:"), 1)

    def test_mcp_command_env_override(self) -> None:
        command = self.root / "fake-mcp.exe"
        with mock.patch.dict(os.environ, {"SC_AGENT_RUNTIME_MCP_COMMAND": str(command)}):
            config = self.make_config()
        self.assertEqual(config.mcp_server_command, [str(command)])
        with mock.patch.dict(os.environ, {"SC_AGENT_RUNTIME_MCP_DISABLE": "1"}):
            disabled = RuntimeConfig(**{**{
                "dsh_home": self.root / "dsh_home", "state_dir": self.root / "state",
                "log_dir": self.root / "state" / "logs", "profile": "quant-company",
                "host": "127.0.0.1", "port": 39001,
                "model_key_file": self.root / "credentials.yaml", "timeout": 5.0,
            }})
        self.assertIsNone(disabled.mcp_server_command)


class LogRedactionTests(RuntimeTestCase):
    """tail_log 必须把 Web UI 会话 token 脱敏后再对外展示。"""

    def test_tail_log_masks_ui_token(self) -> None:
        manager = RuntimeManager(self.make_config())
        manager.config.log_file.parent.mkdir(parents=True, exist_ok=True)
        manager.config.log_file.write_text(
            "dsh web: http://127.0.0.1:3082/?token=SECRETTOKEN123\n"
            "another line\n",
            encoding="utf-8",
        )
        lines = manager.tail_log(10)
        joined = "\n".join(lines)
        self.assertNotIn("SECRETTOKEN123", joined)
        self.assertIn("token=***", joined)
        self.assertIn("another line", joined)

    def test_tail_log_keeps_other_text_and_handles_absent_token(self) -> None:
        manager = RuntimeManager(self.make_config())
        manager.config.log_file.parent.mkdir(parents=True, exist_ok=True)
        manager.config.log_file.write_text("plain line with tokenless text\n", encoding="utf-8")
        self.assertEqual(manager.tail_log(5), ["plain line with tokenless text"])


class PanelUrlTests(RuntimeTestCase):
    """panel_url：从日志尾窗提取当前端口的回环面板地址（token 保留原值）。"""

    def _manager(
        self, *, running: bool = True, text: str | None = None, **overrides: object
    ) -> RuntimeManager:
        manager = self.make_manager(**overrides)
        config = manager.config
        config.log_file.parent.mkdir(parents=True, exist_ok=True)
        if text is not None:
            config.log_file.write_text(text, encoding="utf-8")
        if running:
            manager._write_state(os.getpid(), config.port, None)
        return manager

    @staticmethod
    def _line(port: int, token: str, host: str = "127.0.0.1") -> str:
        return f"dsh web: http://{host}:{port}/?token={token}\n"

    def test_returns_latest_url_with_full_token(self) -> None:
        manager = self._manager()
        port = manager.config.port
        manager.config.log_file.write_text(
            self._line(port, "OLD_TOKEN")
            + "another line\n"
            + self._line(port, "NEW_TOKEN_123")
            + "trailing noise\n",
            encoding="utf-8",
        )
        panel = manager.panel_url()
        self.assertIsNotNone(panel)
        assert panel is not None  # 让后续断言对类型检查器也成立
        self.assertEqual(panel["url"], f"http://127.0.0.1:{port}/?token=NEW_TOKEN_123")
        self.assertNotIn("OLD_TOKEN", panel["url"])
        self.assertEqual(panel["port"], port)
        self.assertIsInstance(panel["port"], int)
        self.assertEqual(panel["path"], str(manager.config.log_file))

    def test_ignores_url_outside_tail_window(self) -> None:
        """尾窗之前（更早）的 token 不再有效，不读整文件。"""
        manager = self._manager()
        log = manager.config.log_file
        log.write_text(
            self._line(manager.config.port, "STALE_TOKEN") + "padding line\n" * 60_000,
            encoding="utf-8",
        )
        self.assertGreater(log.stat().st_size, 256 * 1024)
        self.assertIsNone(manager.panel_url())

    def test_finds_url_at_end_of_large_log(self) -> None:
        """文件很大时仍能读到末尾的有效行。"""
        manager = self._manager()
        log = manager.config.log_file
        log.write_text(
            "noise line\n" * 60_000
            + self._line(manager.config.port, "LATEST_TOKEN"),
            encoding="utf-8",
        )
        self.assertGreater(log.stat().st_size, 256 * 1024)
        panel = manager.panel_url()
        self.assertIsNotNone(panel)
        assert panel is not None
        self.assertIn("token=LATEST_TOKEN", panel["url"])

    def test_rejects_port_mismatch(self) -> None:
        manager = self._manager()
        manager.config.log_file.write_text(
            self._line(manager.config.port + 1, "TOKEN"), encoding="utf-8"
        )
        self.assertIsNone(manager.panel_url())

    def test_rejects_non_loopback_host(self) -> None:
        manager = self._manager()
        for host in ("localhost", "0.0.0.0", "192.168.1.10"):
            with self.subTest(host=host):
                manager.config.log_file.write_text(
                    self._line(manager.config.port, "TOKEN", host=host),
                    encoding="utf-8",
                )
                self.assertIsNone(manager.panel_url())

    def test_rejects_invalid_token_characters(self) -> None:
        manager = self._manager()
        port = manager.config.port
        for token in ("BAD/TOKEN", "BAD;TOKEN", "***", "BAD TOKEN"):
            with self.subTest(token=token):
                manager.config.log_file.write_text(
                    self._line(port, token), encoding="utf-8"
                )
                self.assertIsNone(manager.panel_url())

    def test_masked_last_line_does_not_fall_back_to_older_token(self) -> None:
        """stop 后旧行被脱敏成 token=***：不能拿更早的明文 token 顶上。"""
        manager = self._manager()
        port = manager.config.port
        manager.config.log_file.write_text(
            self._line(port, "LIVE_TOKEN") + self._line(port, "***"),
            encoding="utf-8",
        )
        self.assertIsNone(manager.panel_url())

    def test_missing_log_file_returns_none(self) -> None:
        self.assertIsNone(self._manager().panel_url())

    def test_log_without_panel_line_returns_none(self) -> None:
        self.assertIsNone(self._manager(text="boot line\nready\n").panel_url())

    def test_process_not_running_returns_none(self) -> None:
        manager = self._manager(running=False)
        manager.config.log_file.write_text(
            self._line(manager.config.port, "TOKEN"), encoding="utf-8"
        )
        self.assertIsNone(manager.panel_url())

    def test_panel_url_never_logs_token_or_writes_audit(self) -> None:
        manager = self._manager()
        manager.config.log_file.write_text(
            self._line(manager.config.port, "SECRET_TOKEN_ABC"), encoding="utf-8"
        )
        fake_logger = mock.MagicMock()
        with mock.patch.object(manager_module, "logger", fake_logger):
            panel = manager.panel_url()
        self.assertIsNotNone(panel)
        assert panel is not None
        self.assertIn("SECRET_TOKEN_ABC", panel["url"])
        self.assertNotIn("SECRET_TOKEN_ABC", repr(fake_logger.mock_calls))
        self.assertFalse(manager.audit_file.exists(), "panel_url 不应写审计")


class FakePanelManager:
    """只实现 panel 端点用到的 ``panel_url()``。"""

    def __init__(self, panel: dict | None) -> None:
        self.panel = panel
        self.calls = 0

    def panel_url(self) -> dict | None:
        self.calls += 1
        return self.panel


class PanelApiTests(RuntimeTestCase):
    """GET /api/agent_runtime/panel：桌面通道 + 本机回环 + 503 契约。"""

    def setUp(self) -> None:
        super().setUp()
        self.app = Flask(__name__)
        self.app.config.update(TESTING=True)
        self.app.register_blueprint(runtime_bp.bp)
        self.client = self.app.test_client()
        self.client.environ_base["HTTP_X_COMPANY_CHANNEL"] = "desktop"
        self.panel = {
            "url": "http://127.0.0.1:3082/?token=SECRET_TOKEN_1",
            "port": 3082,
            "path": "D:/state/logs/runtime-quant-company.log",
        }
        self.fake = FakePanelManager(self.panel)
        patcher = mock.patch.object(runtime_bp, "_MANAGER", self.fake)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_requires_desktop_channel(self) -> None:
        bare = self.app.test_client()  # 不带 X-Company-Channel
        response = bare.get("/api/agent_runtime/panel")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.get_json()["error"]["code"], "company_human_channel_required"
        )
        self.assertEqual(self.fake.calls, 0)

    def test_rejects_non_local_remote_addr(self) -> None:
        response = self.client.get(
            "/api/agent_runtime/panel",
            environ_base={"REMOTE_ADDR": "10.0.0.9"},
        )
        self.assertEqual(response.status_code, 403)
        body = response.get_json()
        self.assertEqual(body["error"]["code"], "company_local_only")
        self.assertIsNone(body["data"])
        self.assertEqual(self.fake.calls, 0, "拒绝时不应去读日志")

    def test_returns_503_when_panel_unavailable(self) -> None:
        self.fake.panel = None
        response = self.client.get("/api/agent_runtime/panel")
        self.assertEqual(response.status_code, 503)
        body = response.get_json()
        self.assertEqual(body["error"]["code"], "agent_runtime_not_running")
        self.assertTrue(body["error"]["retriable"])
        self.assertEqual(body["error"]["details"]["hint"], "先启动运行时")
        self.assertIsNone(body["data"])

    def test_returns_full_token_url(self) -> None:
        response = self.client.get("/api/agent_runtime/panel")
        self.assertEqual(response.status_code, 200)
        body = response.get_json()
        self.assertEqual(body["code"], 0)
        self.assertEqual(
            body["data"],
            {"url": self.panel["url"], "port": 3082, "ready": True},
        )
        self.assertIn("token=SECRET_TOKEN_1", body["data"]["url"])
        self.assertNotIn("path", body["data"])
        self.assertEqual(response.headers.get("Cache-Control"), "no-store")

    def test_accepts_ipv6_loopback(self) -> None:
        response = self.client.get(
            "/api/agent_runtime/panel",
            environ_base={"REMOTE_ADDR": "::1"},
        )
        self.assertEqual(response.status_code, 200)

    def test_token_not_logged_and_no_audit_write(self) -> None:
        fake_logger = mock.MagicMock()
        with mock.patch.object(runtime_bp, "logger", fake_logger), mock.patch(
            "backend.company.audit.AuditLog.append"
        ) as append:
            response = self.client.get("/api/agent_runtime/panel")
        self.assertEqual(response.status_code, 200)
        self.assertIn("SECRET_TOKEN_1", response.get_json()["data"]["url"])
        self.assertNotIn("SECRET_TOKEN_1", repr(fake_logger.mock_calls))
        append.assert_not_called()


class LauncherPriorityTests(RuntimeTestCase):
    """resolve_launcher 的四级优先级（Q5 便携运行时）。"""

    def _make_portable(self, base: Path | None = None) -> Path:
        root = base if base is not None else self.root / "portable"
        (root / "dsh" / "lib").mkdir(parents=True, exist_ok=True)
        (root / "node.exe").write_bytes(b"MZ portable node")
        (root / "dsh" / "lib" / "bin.js").write_text("// portable dsh\n", encoding="utf-8")
        return root

    def test_env_override_wins_over_portable(self) -> None:
        portable = self._make_portable()
        env = {"SC_AGENT_RUNTIME_LAUNCHER": json.dumps(["/custom/node", "/custom/bin.js"])}
        with mock.patch.dict(os.environ, env):
            launcher = resolve_launcher(portable)
        self.assertEqual(launcher, ["/custom/node", "/custom/bin.js"])

    def test_portable_runtime_is_second_priority(self) -> None:
        portable = self._make_portable()
        with mock.patch.dict(os.environ, {"SC_AGENT_RUNTIME_LAUNCHER": ""}):
            with mock.patch(
                "backend.agent_runtime.config.shutil.which",
                side_effect=lambda name: sys.executable if name == "node" else "/usr/bin/dsh",
            ):
                launcher = resolve_launcher(portable)
        self.assertEqual(
            launcher,
            [str(portable / "node.exe"), str(portable / "dsh" / "lib" / "bin.js")],
        )

    def test_portable_dir_env_override(self) -> None:
        portable = self._make_portable(self.root / "elsewhere")
        env = {
            "SC_AGENT_RUNTIME_PORTABLE_DIR": str(portable),
            "SC_AGENT_RUNTIME_LAUNCHER": "",
        }
        with mock.patch.dict(os.environ, env):
            self.assertEqual(portable_runtime_dir(), portable)
            self.assertEqual(
                portable_launcher(),
                [str(portable / "node.exe"), str(portable / "dsh" / "lib" / "bin.js")],
            )

    def test_incomplete_portable_falls_back_to_global_node(self) -> None:
        portable = self.root / "portable"
        (portable / "dsh" / "lib").mkdir(parents=True)
        (portable / "dsh" / "lib" / "bin.js").write_text("// only bin.js\n", encoding="utf-8")
        dsh_bin = self.root / "global" / "lib" / "bin.js"
        dsh_bin.parent.mkdir(parents=True)
        dsh_bin.write_text("// global\n", encoding="utf-8")
        env = {
            "SC_AGENT_RUNTIME_LAUNCHER": "",
            "SC_AGENT_RUNTIME_DSH_BIN": str(dsh_bin),
            "SC_AGENT_RUNTIME_PORTABLE_DIR": str(portable),
        }
        with mock.patch.dict(os.environ, env):
            with mock.patch(
                "backend.agent_runtime.config.shutil.which",
                side_effect=lambda name: sys.executable if name == "node" else None,
            ):
                self.assertEqual(resolve_launcher(), [sys.executable, str(dsh_bin)])

    def test_path_dsh_is_last_resort(self) -> None:
        env = {
            "SC_AGENT_RUNTIME_LAUNCHER": "",
            "SC_AGENT_RUNTIME_DSH_BIN": "",
            "SC_AGENT_RUNTIME_PORTABLE_DIR": str(self.root / "empty-portable"),
        }
        with mock.patch.dict(os.environ, env):
            with mock.patch(
                "backend.agent_runtime.config.shutil.which",
                side_effect=lambda name: "C:/fake/dsh.cmd" if name == "dsh" else None,
            ):
                self.assertEqual(resolve_launcher(), ["C:/fake/dsh.cmd"])

    def test_error_when_nothing_found(self) -> None:
        env = {"SC_AGENT_RUNTIME_LAUNCHER": "", "SC_AGENT_RUNTIME_DSH_BIN": ""}
        with mock.patch.dict(os.environ, env):
            with mock.patch("backend.agent_runtime.config.shutil.which", return_value=None):
                with self.assertRaises(ConfigError):
                    resolve_launcher(self.root / "nope")

    def test_runtime_config_launcher_uses_portable(self) -> None:
        portable = self._make_portable()
        env = {
            "SC_AGENT_RUNTIME_PORTABLE_DIR": str(portable),
            "SC_AGENT_RUNTIME_LAUNCHER": "",
        }
        with mock.patch.dict(os.environ, env):
            config = RuntimeConfig(
                dsh_home=self.root / "dsh_home",
                state_dir=self.root / "state",
                log_dir=self.root / "state" / "logs",
                profile="quant-company",
                port=39003,
                model_key_file=self.root / "credentials.yaml",
            )
            self.assertEqual(
                config.launcher,
                [str(portable / "node.exe"), str(portable / "dsh" / "lib" / "bin.js")],
            )


class StateDatabaseTestCase(RuntimeTestCase):
    """状态库（orchestrator.sqlite）测试基类：建库、读标记、读审计。"""

    def _make_db(self, value: str = "v1", *, wal: bool = False) -> Path:
        db = self.root / "state" / "orchestrator.sqlite"
        db.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(db)
        try:
            if wal:
                conn.execute("PRAGMA journal_mode=WAL")
            conn.execute(
                "CREATE TABLE IF NOT EXISTS marker (id INTEGER PRIMARY KEY, value TEXT)"
            )
            conn.execute("DELETE FROM marker")
            conn.execute("INSERT INTO marker (value) VALUES (?)", (value,))
            conn.commit()
        finally:
            conn.close()
        return db

    def _read_marker(self, db: Path) -> str:
        target = Path(db).resolve()
        conn = sqlite3.connect(target.as_uri() + "?mode=ro&immutable=1", uri=True)
        try:
            row = conn.execute("SELECT value FROM marker ORDER BY id DESC LIMIT 1").fetchone()
        finally:
            conn.close()
        return "" if row is None else str(row[0])

    def _audit_entries(self, manager: RuntimeManager) -> list[dict]:
        path = manager.audit_file
        if not path.is_file():
            return []
        return [
            json.loads(line)
            for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    def _manager(self) -> RuntimeManager:
        return RuntimeManager(self.make_config())


class StateBackupTests(StateDatabaseTestCase):
    """backup_state：一致性、原子性、WAL、命名与错误路径。"""

    def test_backup_copies_database_without_moving_it(self) -> None:
        manager = self._manager()
        db = self._make_db("v1")
        backup = manager.backup_state("pre-upgrade")

        self.assertTrue(backup.is_file())
        self.assertEqual(backup.parent, self.root / "state" / "backups")
        self.assertRegex(
            backup.name, r"^orchestrator-\d{8}T\d{6}-pre-upgrade(-\d+)?\.sqlite$"
        )
        self.assertEqual(self._read_marker(backup), "v1")
        self.assertTrue(db.is_file(), "原库必须原地保留")
        self.assertEqual(self._read_marker(db), "v1")

    def test_backup_includes_uncheckpointed_wal_rows(self) -> None:
        db = self._make_db("v1", wal=True)
        writer = sqlite3.connect(db)
        self.addCleanup(writer.close)
        writer.execute("INSERT INTO marker (value) VALUES ('v2')")
        writer.commit()

        backup = self._manager().backup_state("wal")

        self.assertEqual(self._read_marker(backup), "v2")

    def test_backup_is_unique_and_leaves_no_temp_files(self) -> None:
        manager = self._manager()
        self._make_db("v1")
        backups = [manager.backup_state("same") for _ in range(3)]

        self.assertEqual(len({item.name for item in backups}), 3)
        for item in backups:
            self.assertTrue(item.is_file())
            self.assertEqual(self._read_marker(item), "v1")
        leftovers = [
            item.name
            for item in (self.root / "state" / "backups").iterdir()
            if ".tmp" in item.name or item.name.startswith(".")
        ]
        self.assertEqual(leftovers, [])

    def test_backup_without_database_raises(self) -> None:
        manager = self._manager()
        with self.assertRaises(BackupError):
            manager.backup_state("missing")
        self.assertFalse((self.root / "state" / "backups").exists())

    def test_corrupt_database_backup_fails_without_partial_file(self) -> None:
        db = self.root / "state" / "orchestrator.sqlite"
        db.parent.mkdir(parents=True, exist_ok=True)
        db.write_bytes(b"this is not a sqlite database" * 64)

        manager = self._manager()
        with self.assertRaises(BackupError):
            manager.backup_state("corrupt")

        backups_dir = self.root / "state" / "backups"
        self.assertEqual(list(backups_dir.glob("*.sqlite")), [])
        self.assertEqual([item for item in backups_dir.iterdir() if item.name != "."], [])

    def test_backup_tag_cannot_escape_backup_directory(self) -> None:
        manager = self._manager()
        self._make_db("v1")
        backup = manager.backup_state("../../evil tag")
        self.assertEqual(backup.parent, self.root / "state" / "backups")
        self.assertNotIn("..", backup.name)
        self.assertNotIn("/", backup.name)
        self.assertNotIn("\\", backup.name)


class RollbackTests(StateDatabaseTestCase):
    """rollback：完整性校验、替换、边车清理、停止运行时与审计。"""

    def test_rollback_restores_backup_content(self) -> None:
        manager = self._manager()
        db = self._make_db("v1")
        backup = manager.backup_state("pre")
        conn = sqlite3.connect(db)
        conn.execute("DELETE FROM marker")
        conn.execute("INSERT INTO marker (value) VALUES ('v2-broken')")
        conn.commit()
        conn.close()

        restored = manager.rollback(backup)

        self.assertEqual(restored, db)
        self.assertEqual(self._read_marker(db), "v1")
        self.assertEqual(self._read_marker(backup), "v1")

    def test_rollback_removes_stale_wal_sidecars(self) -> None:
        manager = self._manager()
        db = self._make_db("v1")
        backup = manager.backup_state("pre")
        (db.parent / (db.name + "-wal")).write_bytes(b"stale wal bytes")
        (db.parent / (db.name + "-shm")).write_bytes(b"stale shm bytes")

        manager.rollback(backup)

        self.assertFalse((db.parent / (db.name + "-wal")).exists())
        self.assertFalse((db.parent / (db.name + "-shm")).exists())
        self.assertEqual(self._read_marker(db), "v1")

    def test_rollback_missing_backup_raises_and_audits(self) -> None:
        manager = self._manager()
        self._make_db("v1")
        missing = self.root / "state" / "backups" / "nope.sqlite"
        with self.assertRaises(RollbackError):
            manager.rollback(missing)

        entries = self._audit_entries(manager)
        self.assertEqual(entries[-1]["action"], "rollback")
        self.assertEqual(entries[-1]["status"], "failed")
        self.assertFalse(entries[-1]["rolled_back"])
        self.assertIn("备份不存在", entries[-1]["detail"])

    def test_rollback_rejects_corrupt_backup_and_keeps_live_database(self) -> None:
        manager = self._manager()
        db = self._make_db("v1")
        bad = self.root / "state" / "backups" / "bad.sqlite"
        bad.parent.mkdir(parents=True)
        bad.write_bytes(b"definitely not a database" * 32)

        with self.assertRaises(RollbackError) as captured:
            manager.rollback(bad)

        self.assertIn("integrity_check", str(captured.exception))
        self.assertEqual(self._read_marker(db), "v1")
        entries = self._audit_entries(manager)
        self.assertEqual(entries[-1]["status"], "failed")

    def test_rollback_stops_runtime_before_swap(self) -> None:
        manager = self._manager()
        db = self._make_db("v1")
        backup = manager.backup_state("pre")
        statuses = [mock.Mock(running=True), mock.Mock(running=False)]
        stop = mock.Mock(return_value=True)
        with mock.patch.object(RuntimeManager, "status", side_effect=statuses), \
                mock.patch.object(RuntimeManager, "stop", stop):
            manager.rollback(backup)

        stop.assert_called_once()
        self.assertEqual(self._read_marker(db), "v1")
        entries = self._audit_entries(manager)
        self.assertTrue(entries[-1]["rolled_back"])
        self.assertIn("停止运行时=True", entries[-1]["detail"])

    def test_rollback_refuses_when_runtime_still_running(self) -> None:
        manager = self._manager()
        db = self._make_db("v1")
        backup = manager.backup_state("pre")
        with mock.patch.object(
            RuntimeManager, "status", return_value=mock.Mock(running=True)
        ), mock.patch.object(RuntimeManager, "stop", return_value=False):
            with self.assertRaises(RollbackError) as captured:
                manager.rollback(backup)

        self.assertIn("仍在运行", str(captured.exception))
        self.assertEqual(self._read_marker(db), "v1")


class UpgradeTests(StateDatabaseTestCase):
    """upgrade：备份 → 替换动作 → 审计；失败自动回滚。"""

    def _runtime_source(self) -> Path:
        source = self.root / "new-runtime" / "dsh"
        (source / "lib").mkdir(parents=True, exist_ok=True)
        (source / "lib" / "bin.js").write_text("// new dsh\n", encoding="utf-8")
        (source / "package.json").write_text(
            json.dumps({"name": "@deepseek-ai/dsh", "version": "9.9.9"}),
            encoding="utf-8",
        )
        return source

    def test_upgrade_success_backs_up_runs_action_and_audits(self) -> None:
        manager = self._manager()
        self._make_db("v1")
        source = self._runtime_source()
        called: list[Path] = []

        def runner(path: Path) -> int:
            called.append(path)
            return 0

        result = manager.upgrade(source, runner=runner)

        self.assertIsInstance(result, UpgradeResult)
        self.assertTrue(result.ok)
        self.assertEqual(result.returncode, 0)
        self.assertEqual(called, [source])
        self.assertIsNotNone(result.backup_path)
        self.assertTrue(result.backup_path.is_file())
        self.assertEqual(self._read_marker(result.backup_path), "v1")
        entries = self._audit_entries(manager)
        self.assertEqual(entries[-1]["action"], "upgrade")
        self.assertEqual(entries[-1]["status"], "ok")
        self.assertEqual(entries[-1]["stage"], "apply")
        self.assertEqual(entries[-1]["runtime_source"], str(source))
        self.assertEqual(entries[-1]["backup"], str(result.backup_path))

    def test_upgrade_failure_rolls_back_state_database(self) -> None:
        manager = self._manager()
        db = self._make_db("v1")
        source = self._runtime_source()

        def failing_runner(path: Path) -> int:
            conn = sqlite3.connect(db)
            conn.execute("DELETE FROM marker")
            conn.execute("INSERT INTO marker (value) VALUES ('half-migrated')")
            conn.commit()
            conn.close()
            raise RuntimeError("替换二进制失败")

        with self.assertRaises(UpgradeError) as captured:
            manager.upgrade(source, runner=failing_runner)

        result = captured.exception.result
        self.assertIsNotNone(result)
        self.assertFalse(result.ok)
        self.assertTrue(result.rolled_back)
        self.assertEqual(self._read_marker(db), "v1")

        entries = self._audit_entries(manager)
        rollbacks = [entry for entry in entries if entry["action"] == "rollback"]
        upgrades = [entry for entry in entries if entry["action"] == "upgrade"]
        self.assertEqual(rollbacks[-1]["status"], "ok")
        self.assertEqual(upgrades[-1]["status"], "failed")
        self.assertTrue(upgrades[-1]["rolled_back"])
        self.assertIn("替换二进制失败", upgrades[-1]["detail"])

    def test_upgrade_nonzero_returncode_is_failure(self) -> None:
        manager = self._manager()
        db = self._make_db("v1")
        source = self._runtime_source()
        with self.assertRaises(UpgradeError):
            manager.upgrade(source, runner=lambda path: 3)
        self.assertEqual(self._read_marker(db), "v1")
        self.assertEqual(self._audit_entries(manager)[-1]["status"], "failed")

    def test_upgrade_without_database_stops_before_action(self) -> None:
        manager = self._manager()
        source = self._runtime_source()
        called: list[Path] = []
        with self.assertRaises(UpgradeError) as captured:
            manager.upgrade(source, runner=lambda path: called.append(path) or 0)

        self.assertEqual(called, [])
        self.assertIsNotNone(captured.exception.result)
        self.assertIsNone(captured.exception.result.backup_path)
        entries = self._audit_entries(manager)
        self.assertEqual(entries[-1]["stage"], "backup")
        self.assertEqual(entries[-1]["status"], "failed")

    def test_upgrade_rejects_invalid_source_without_backup(self) -> None:
        manager = self._manager()
        self._make_db("v1")
        with self.assertRaises(UpgradeError):
            manager.upgrade(self.root / "not-a-runtime", runner=lambda path: 0)

        entries = self._audit_entries(manager)
        self.assertEqual(entries[-1]["stage"], "validate")
        self.assertEqual(entries[-1]["status"], "failed")
        backups = self.root / "state" / "backups"
        self.assertEqual(list(backups.glob("*.sqlite")) if backups.is_dir() else [], [])

    def test_upgrade_default_commands_call_build_script(self) -> None:
        manager = self._manager()
        self._make_db("v1")
        source = self._runtime_source()
        recorded: list[list[str]] = []

        def fake_run(argv, **kwargs):  # noqa: ANN001, ANN003 - 测试替身
            recorded.append(list(argv))
            return subprocess.CompletedProcess(argv, 0, stdout="ok", stderr="")

        with mock.patch("backend.agent_runtime.manager.subprocess.run", fake_run):
            result = manager.upgrade(source)

        self.assertTrue(result.ok)
        self.assertEqual(len(recorded), 2)
        self.assertIn("build_agent_runtime.py", recorded[0][1])
        self.assertEqual(recorded[0][2:], ["--force", "--source", str(source)])
        self.assertEqual(recorded[1][2:], ["--verify-only"])

    def test_upgrade_can_skip_verify_command(self) -> None:
        manager = self._manager()
        self._make_db("v1")
        source = self._runtime_source()
        recorded: list[list[str]] = []

        def fake_run(argv, **kwargs):  # noqa: ANN001, ANN003 - 测试替身
            recorded.append(list(argv))
            return subprocess.CompletedProcess(argv, 0, stdout="ok", stderr="")

        with mock.patch("backend.agent_runtime.manager.subprocess.run", fake_run):
            manager.upgrade(source, verify=False)

        self.assertEqual(len(recorded), 1)

    def test_upgrade_custom_command_appends_runtime_source(self) -> None:
        manager = self._manager()
        self._make_db("v1")
        source = self._runtime_source()
        recorded: list[list[str]] = []

        def fake_run(argv, **kwargs):  # noqa: ANN001, ANN003 - 测试替身
            recorded.append(list(argv))
            return subprocess.CompletedProcess(argv, 0, stdout="ok", stderr="")

        with mock.patch("backend.agent_runtime.manager.subprocess.run", fake_run):
            result = manager.upgrade(source, command=["swap-tool.exe", "--apply"])

        self.assertTrue(result.ok)
        self.assertEqual(recorded, [["swap-tool.exe", "--apply", str(source)]])

    def test_upgrade_external_command_failure_rolls_back(self) -> None:
        manager = self._manager()
        db = self._make_db("v1")
        source = self._runtime_source()

        def fake_run(argv, **kwargs):  # noqa: ANN001, ANN003 - 测试替身
            return subprocess.CompletedProcess(argv, 7, stdout="", stderr="boom: copy failed")

        with mock.patch("backend.agent_runtime.manager.subprocess.run", fake_run):
            with self.assertRaises(UpgradeError) as captured:
                manager.upgrade(source, command=["swap-tool.exe"])

        self.assertTrue(captured.exception.result.rolled_back)
        self.assertEqual(self._read_marker(db), "v1")
        self.assertIn("退出码 7", str(captured.exception))
        self.assertIn("boom", self._audit_entries(manager)[-1]["detail"])

    def test_upgrade_audit_is_jsonl_one_line_per_success(self) -> None:
        manager = self._manager()
        self._make_db("v1")
        source = self._runtime_source()
        manager.upgrade(source, runner=lambda path: 0)
        manager.upgrade(source, runner=lambda path: 0)

        lines = manager.audit_file.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 2)
        for line in lines:
            entry = json.loads(line)
            self.assertEqual(
                set(entry),
                {
                    "ts",
                    "action",
                    "status",
                    "stage",
                    "tag",
                    "runtime_source",
                    "backup",
                    "returncode",
                    "rolled_back",
                    "detail",
                },
            )
            self.assertEqual(entry["action"], "upgrade")
            self.assertEqual(entry["status"], "ok")


class LogHousekeepingTests(RuntimeTestCase):
    """日志轮转与落盘脱敏：超限滚成 .1..N；token 不长期明文留盘。"""

    def _manager(self, *, max_mb: float, keep: int) -> "RuntimeManager":
        config = self.make_config()
        manager = RuntimeManager(config)
        manager.config.log_max_mb = max_mb
        manager.config.log_keep = keep
        manager.config.log_file.parent.mkdir(parents=True, exist_ok=True)
        return manager

    def test_rotate_moves_oversized_log(self) -> None:
        manager = self._manager(max_mb=0.001, keep=3)  # 1 KiB
        manager.config.log_file.write_text("x" * 4096, encoding="utf-8")
        moved = manager._rotate_log()
        self.assertEqual(len(moved), 1)
        self.assertFalse(manager.config.log_file.exists())
        first = manager.config.log_file.with_name(manager.config.log_file.name + ".1")
        self.assertTrue(first.is_file())
        self.assertEqual(first.stat().st_size, 4096)

    def test_rotate_shifts_old_files_and_drops_extra(self) -> None:
        manager = self._manager(max_mb=0.001, keep=2)
        path = manager.config.log_file
        path.write_text("new" * 512, encoding="utf-8")
        path.with_name(path.name + ".1").write_text("old1", encoding="utf-8")
        path.with_name(path.name + ".2").write_text("old2", encoding="utf-8")
        path.with_name(path.name + ".3").write_text("old3", encoding="utf-8")
        manager._rotate_log()
        self.assertEqual(path.with_name(path.name + ".1").read_text(encoding="utf-8"), "new" * 512)
        self.assertEqual(path.with_name(path.name + ".2").read_text(encoding="utf-8"), "old1")
        self.assertFalse(path.with_name(path.name + ".3").exists(), "超过保留份数的旧文件要删除")

    def test_rotate_is_noop_below_limit(self) -> None:
        manager = self._manager(max_mb=1.0, keep=3)
        manager.config.log_file.write_text("small", encoding="utf-8")
        self.assertEqual(manager._rotate_log(), [])
        self.assertTrue(manager.config.log_file.is_file())

    def test_mask_log_redacts_token_and_keeps_other_lines(self) -> None:
        manager = self._manager(max_mb=20.0, keep=3)
        manager.config.log_file.write_text(
            "dsh web: http://127.0.0.1:3082/?token=SECRETTOKEN123\ninfo line\n", encoding="utf-8")
        self.assertTrue(manager.mask_log())
        text = manager.config.log_file.read_text(encoding="utf-8")
        self.assertNotIn("SECRETTOKEN123", text)
        self.assertIn("token=***", text)
        self.assertIn("info line", text)
        self.assertFalse(manager.mask_log(), "已脱敏的文件不需要再次改写")

    def test_mask_log_ignores_missing_file(self) -> None:
        manager = self._manager(max_mb=20.0, keep=3)
        self.assertFalse(manager.mask_log())

    def test_housekeeping_never_raises_on_bad_path(self) -> None:
        manager = self._manager(max_mb=0.001, keep=3)
        manager.config.log_file.write_text("x" * 4096, encoding="utf-8")
        with mock.patch.object(manager, "mask_log", side_effect=PermissionError("busy")):
            manager.log_housekeeping()  # 不抛异常，只记 warning


def fake_status(
    *,
    running: bool,
    ready: bool = False,
    pid: int | None = None,
    detail: str | None = None,
) -> RuntimeStatus:
    """构造一个 RuntimeStatus，供看门狗测试用（不涉及真实进程）。"""
    return RuntimeStatus(
        running=running,
        pid=pid,
        port=39000,
        ready=ready,
        detail=detail,
        log_file=Path("runtime.log"),
        started_at=None,
    )


class FakeRuntimeManager:
    """看门狗测试用的假 manager：按脚本返回状态，记录 start/restart 调用。"""

    def __init__(self, statuses: list[object], *, state_dir: Path) -> None:
        base = Path(state_dir)
        self.config = SimpleNamespace(
            state_dir=base,
            manual_stop_file=base / MANUAL_STOP_FILENAME,
        )
        self._statuses = list(statuses)
        self.status_calls = 0
        self.start_calls = 0
        self.restart_calls = 0
        self.stop_calls: list[bool] = []

    def status(self, probe: bool = True) -> RuntimeStatus:
        self.status_calls += 1
        if not self._statuses:
            raise AssertionError("FakeRuntimeManager 的状态脚本为空")
        item = self._statuses[0] if len(self._statuses) == 1 else self._statuses.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item  # type: ignore[return-value]

    def start(self) -> RuntimeStatus:
        self.start_calls += 1
        return fake_status(running=True, ready=False, pid=9001)

    def restart(self, timeout: float | None = None) -> RuntimeStatus:
        self.restart_calls += 1
        return fake_status(running=True, ready=False, pid=9002)

    def stop(self, timeout: float | None = None, manual: bool = True) -> bool:
        self.stop_calls.append(manual)
        return True


_WATCHDOG_ENV_KEYS = (
    "SC_AGENT_RUNTIME_AUTO_START",
    "SC_AGENT_RUNTIME_WATCHDOG",
    "SC_AGENT_RUNTIME_WATCHDOG_INTERVAL",
    "SC_AGENT_RUNTIME_WATCHDOG_FAILURES",
    "SC_AGENT_RUNTIME_WATCHDOG_MAX_RESTARTS",
    "SC_AGENT_RUNTIME_WATCHDOG_GRACE",
)


class WatchdogConfigTests(RuntimeTestCase):
    """P0-2 配置：五个字段 + 布尔解析 + 边界校验。"""

    def _config(self, env: dict[str, str] | None = None, **overrides: object) -> RuntimeConfig:
        params: dict[str, object] = {
            "dsh_home": self.root / "dsh",
            "state_dir": self.root / "state",
            "profile": "quant-company",
        }
        params.update(overrides)
        with mock.patch.dict(os.environ, {}, clear=False):
            for key in _WATCHDOG_ENV_KEYS:
                os.environ.pop(key, None)
            os.environ.update(env or {})
            return RuntimeConfig(**params)

    def test_defaults_are_conservative(self) -> None:
        config = self._config()
        self.assertFalse(config.auto_start)
        self.assertFalse(config.watchdog)
        self.assertEqual(config.watchdog_interval, 30.0)
        self.assertEqual(config.watchdog_failures, 3)
        self.assertEqual(config.watchdog_max_restarts, 5)
        self.assertEqual(config.watchdog_startup_grace, 60.0)

    def test_startup_grace_env_and_validation(self) -> None:
        self.assertEqual(
            self._config({"SC_AGENT_RUNTIME_WATCHDOG_GRACE": "12.5"}).watchdog_startup_grace,
            12.5,
        )
        self.assertEqual(
            self._config({"SC_AGENT_RUNTIME_WATCHDOG_GRACE": "bogus"}).watchdog_startup_grace,
            60.0,
        )
        with self.assertRaises(ConfigError):
            self._config({"SC_AGENT_RUNTIME_WATCHDOG_GRACE": "-1"})

    def test_manual_stop_file_is_under_state_dir(self) -> None:
        config = self._config()
        self.assertEqual(config.manual_stop_file, config.state_dir / "manual-stop")
        self.assertEqual(config.manual_stop_file.name, MANUAL_STOP_FILENAME)

    def test_boolean_env_accepts_truthy_and_falsy_tokens(self) -> None:
        for token in ("1", "true", "TRUE", " yes ", "On"):
            with self.subTest(token=token):
                self.assertTrue(
                    self._config({"SC_AGENT_RUNTIME_AUTO_START": token}).auto_start
                )
        for token in ("0", "false", "FALSE", " no ", "Off"):
            with self.subTest(token=token):
                self.assertFalse(
                    self._config({"SC_AGENT_RUNTIME_AUTO_START": token}).auto_start
                )

    def test_invalid_boolean_falls_back_to_default(self) -> None:
        config = self._config({"SC_AGENT_RUNTIME_AUTO_START": "maybe"})
        self.assertFalse(config.auto_start)
        self.assertFalse(config.watchdog)

        # 已设置但非法：watchdog 回退默认 False，不跟随 auto_start。
        invalid_watchdog = self._config(
            {"SC_AGENT_RUNTIME_AUTO_START": "1", "SC_AGENT_RUNTIME_WATCHDOG": "maybe"}
        )
        self.assertTrue(invalid_watchdog.auto_start)
        self.assertFalse(invalid_watchdog.watchdog)

    def test_watchdog_follows_auto_start_when_unset(self) -> None:
        config = self._config({"SC_AGENT_RUNTIME_AUTO_START": "1"})
        self.assertTrue(config.auto_start)
        self.assertTrue(config.watchdog, "auto_start=True 且未显式设置 watchdog 时应跟随")

        programmatic = self._config(auto_start=True)
        self.assertTrue(programmatic.watchdog)

    def test_explicit_watchdog_wins_over_auto_start(self) -> None:
        disabled = self._config(
            {"SC_AGENT_RUNTIME_AUTO_START": "1", "SC_AGENT_RUNTIME_WATCHDOG": "0"}
        )
        self.assertTrue(disabled.auto_start)
        self.assertFalse(disabled.watchdog, "显式 watchdog=0 不能被 auto_start 覆盖")

        only_watchdog = self._config({"SC_AGENT_RUNTIME_WATCHDOG": "true"})
        self.assertFalse(only_watchdog.auto_start)
        self.assertTrue(only_watchdog.watchdog)

    def test_numeric_env_overrides(self) -> None:
        config = self._config(
            {
                "SC_AGENT_RUNTIME_WATCHDOG_INTERVAL": "12.5",
                "SC_AGENT_RUNTIME_WATCHDOG_FAILURES": "4",
                "SC_AGENT_RUNTIME_WATCHDOG_MAX_RESTARTS": "7",
            }
        )
        self.assertEqual(config.watchdog_interval, 12.5)
        self.assertEqual(config.watchdog_failures, 4)
        self.assertEqual(config.watchdog_max_restarts, 7)

    def test_invalid_numeric_env_falls_back_to_default(self) -> None:
        config = self._config(
            {
                "SC_AGENT_RUNTIME_WATCHDOG_INTERVAL": "abc",
                "SC_AGENT_RUNTIME_WATCHDOG_FAILURES": "x",
                "SC_AGENT_RUNTIME_WATCHDOG_MAX_RESTARTS": "",
            }
        )
        self.assertEqual(config.watchdog_interval, 30.0)
        self.assertEqual(config.watchdog_failures, 3)
        self.assertEqual(config.watchdog_max_restarts, 5)

    def test_interval_must_be_positive(self) -> None:
        for value in (0, -1, "0", "-2.5"):
            with self.subTest(value=value):
                with self.assertRaises(ConfigError):
                    self._config({"SC_AGENT_RUNTIME_WATCHDOG_INTERVAL": str(value)})
        with self.assertRaises(ConfigError):
            self._config(watchdog_interval=0.0)

    def test_failures_must_be_at_least_one(self) -> None:
        for value in (0, -3):
            with self.subTest(value=value):
                with self.assertRaises(ConfigError):
                    self._config({"SC_AGENT_RUNTIME_WATCHDOG_FAILURES": str(value)})

    def test_max_restarts_must_be_at_least_one(self) -> None:
        for value in (0, -1):
            with self.subTest(value=value):
                with self.assertRaises(ConfigError):
                    self._config(
                        {"SC_AGENT_RUNTIME_WATCHDOG_MAX_RESTARTS": str(value)}
                    )


class ManualStopMarkerTests(RuntimeTestCase):
    """Manager 的手动停止标记：显式停写，内部停不写，启动成功清。"""

    def test_stop_manual_writes_marker_without_process(self) -> None:
        manager = self.make_manager()
        self.assertFalse(manager.stop(timeout=1.0))
        marker = manager.config.manual_stop_file
        self.assertTrue(marker.is_file())
        content = marker.read_text(encoding="utf-8")
        self.assertIn("manual stop at", content)
        self.assertIn("profile=quant-company", content)

    def test_stop_non_manual_does_not_write_marker(self) -> None:
        manager = self.make_manager()
        self.assertFalse(manager.stop(timeout=1.0, manual=False))
        self.assertFalse(manager.config.manual_stop_file.exists())

    def test_start_clears_existing_marker(self) -> None:
        manager = self.make_manager()
        marker = manager.config.manual_stop_file
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text("stale marker\n", encoding="utf-8")

        status = manager.start()
        self.track(status.pid)
        self.assertFalse(marker.exists(), "start 成功后应清除 manual-stop")
        self.assertTrue(manager.status(probe=False).running)

    def test_restart_leaves_no_marker(self) -> None:
        manager = self.make_manager()
        first = manager.start()
        self.track(first.pid)
        second = manager.restart()
        self.track(second.pid)
        self.assertFalse(manager.config.manual_stop_file.exists())

    def test_health_ok_follows_health_probe(self) -> None:
        manager = self.make_manager()
        status = manager.start()
        self.track(status.pid)
        with mock.patch.object(health, "get_state", return_value=READY_STATE):
            self.assertTrue(manager.health_ok())
        with mock.patch.object(
            health, "get_state", side_effect=RuntimeUnreachable("boom")
        ):
            self.assertFalse(manager.health_ok())


class RuntimeWatchdogCheckTests(RuntimeTestCase):
    """check_once 的判定矩阵（全部用 FakeRuntimeManager，不真起进程）。"""

    def _watchdog(
        self,
        statuses: list[object],
        *,
        auto_start: bool = False,
        failures: int = 3,
        max_restarts: int = 5,
        interval: float = 30.0,
        grace: float = 0.0,
    ) -> tuple[FakeRuntimeManager, RuntimeWatchdog]:
        manager = FakeRuntimeManager(statuses, state_dir=self.root / "state")
        watchdog = RuntimeWatchdog(
            manager,
            interval=interval,
            failures_before_restart=failures,
            max_restarts_per_hour=max_restarts,
            auto_start=auto_start,
            # 既有判定矩阵测试不测宽限期：默认 0 保持旧语义。
            startup_grace=grace,
        )
        return manager, watchdog

    def test_healthy_runtime_returns_none(self) -> None:
        manager, watchdog = self._watchdog(
            [fake_status(running=True, ready=True, pid=123)]
        )
        result = watchdog.check_once()
        self.assertEqual(result["action"], "none")
        self.assertIn("正常", result["reason"])
        self.assertEqual(manager.start_calls, 0)
        self.assertEqual(manager.restart_calls, 0)

    def test_waits_for_consecutive_failures_before_restart(self) -> None:
        manager, watchdog = self._watchdog(
            [fake_status(running=True, ready=False, pid=123)], failures=3
        )
        first = watchdog.check_once()
        second = watchdog.check_once()
        self.assertEqual(first["action"], "none")
        self.assertEqual(second["action"], "none")
        self.assertEqual(second["failures"], 2)
        self.assertEqual(manager.restart_calls, 0)

        third = watchdog.check_once()
        self.assertEqual(third["action"], "restart")
        self.assertEqual(manager.restart_calls, 1)
        self.assertEqual(third["failures"], 0)

    def test_healthy_check_resets_failure_streak(self) -> None:
        manager, watchdog = self._watchdog(
            [
                fake_status(running=True, ready=False),
                fake_status(running=True, ready=False),
                fake_status(running=True, ready=True),
                fake_status(running=True, ready=False),
                fake_status(running=True, ready=False),
                fake_status(running=True, ready=False),
            ],
            failures=3,
        )
        actions = [watchdog.check_once()["action"] for _ in range(6)]
        self.assertEqual(actions[:3], ["none", "none", "none"])
        self.assertEqual(actions[3:], ["none", "none", "restart"])
        self.assertEqual(manager.restart_calls, 1)

    def test_starts_process_when_absent_and_auto_start(self) -> None:
        manager, watchdog = self._watchdog(
            [fake_status(running=False)], auto_start=True
        )
        result = watchdog.check_once()
        self.assertEqual(result["action"], "start")
        self.assertEqual(manager.start_calls, 1)
        self.assertEqual(manager.restart_calls, 0)

    def test_skips_start_when_auto_start_disabled(self) -> None:
        manager, watchdog = self._watchdog([fake_status(running=False)])
        result = watchdog.check_once()
        self.assertEqual(result["action"], "skip")
        self.assertIn("未启用自动启动", result["reason"])
        self.assertEqual(manager.start_calls, 0)

    def test_manual_stop_marker_blocks_start(self) -> None:
        manager, watchdog = self._watchdog(
            [fake_status(running=False)], auto_start=True
        )
        manager.config.manual_stop_file.parent.mkdir(parents=True, exist_ok=True)
        manager.config.manual_stop_file.write_text("stop\n", encoding="utf-8")

        result = watchdog.check_once()
        self.assertEqual(result["action"], "skip")
        self.assertTrue(result["manual_stop"])
        self.assertIn("手动停止标记", result["reason"])
        self.assertEqual(manager.start_calls, 0)
        self.assertEqual(manager.status_calls, 0, "有标记时不应再去探活")

    def test_manual_stop_marker_blocks_restart(self) -> None:
        manager, watchdog = self._watchdog(
            [fake_status(running=True, ready=False)], failures=1
        )
        manager.config.manual_stop_file.parent.mkdir(parents=True, exist_ok=True)
        manager.config.manual_stop_file.write_text("stop\n", encoding="utf-8")

        result = watchdog.check_once()
        self.assertEqual(result["action"], "skip")
        self.assertEqual(manager.restart_calls, 0)

    def test_restart_rate_limit_blocks_after_max(self) -> None:
        manager, watchdog = self._watchdog(
            [fake_status(running=True, ready=False)],
            failures=1,
            max_restarts=2,
        )
        actions = [watchdog.check_once()["action"] for _ in range(5)]
        self.assertEqual(actions, ["restart", "restart", "skip", "skip", "skip"])
        self.assertEqual(manager.restart_calls, 2)
        last = watchdog.check_once()
        self.assertIn("上限", last["reason"])

    def test_restart_rate_limit_recovers_after_window(self) -> None:
        manager, watchdog = self._watchdog(
            [fake_status(running=True, ready=False)],
            failures=1,
            max_restarts=1,
        )
        self.assertEqual(watchdog.check_once()["action"], "restart")
        self.assertEqual(watchdog.check_once()["action"], "skip")

        for index in range(len(watchdog._restart_times)):
            watchdog._restart_times[index] -= RESTART_WINDOW_SECONDS + 1
        self.assertEqual(watchdog.check_once()["action"], "restart")
        self.assertEqual(manager.restart_calls, 2)

    def test_start_stop_thread_lifecycle(self) -> None:
        manager, watchdog = self._watchdog(
            [fake_status(running=True, ready=True)], interval=0.01
        )
        self.assertTrue(watchdog.start())
        self.assertTrue(watchdog.running)
        self.assertFalse(watchdog.start(), "重复 start 应返回 False")
        watchdog.stop()
        self.assertFalse(watchdog.running)
        self.assertTrue(watchdog.start(), "stop 之后允许再次启动")
        watchdog.stop()
        self.assertGreaterEqual(manager.status_calls, 1)

    def test_thread_survives_manager_status_exception(self) -> None:
        manager, watchdog = self._watchdog(
            [RuntimeError("探活炸了"), fake_status(running=True, ready=True)],
            interval=0.01,
        )
        self.addCleanup(watchdog.stop)
        watchdog.start()
        deadline = time.monotonic() + 5.0
        while manager.status_calls < 2 and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(watchdog.running, "单次异常不应杀死看门狗线程")
        self.assertGreaterEqual(manager.status_calls, 2)

    def test_logs_action_and_reason(self) -> None:
        manager, watchdog = self._watchdog(
            [fake_status(running=False)], auto_start=True
        )
        with self.assertLogs("backend.agent_runtime.watchdog", level="INFO") as logs:
            watchdog.check_once()
        self.assertTrue(
            any("action=start" in line and "自动启动" in line for line in logs.output),
            logs.output,
        )


class WatchdogStartupGraceTests(RuntimeTestCase):
    """冷启动宽限期：刚 start/restart 后不把"还没 ready"当成故障杀掉。"""

    def _watchdog(self, statuses: list[object], *, failures: int = 2, grace: float = 300.0) -> tuple[FakeRuntimeManager, "RuntimeWatchdog"]:
        manager = FakeRuntimeManager(statuses, state_dir=self.root / "state")
        watchdog = RuntimeWatchdog(
            manager,
            interval=5.0,
            failures_before_restart=failures,
            max_restarts_per_hour=5,
            auto_start=True,
            startup_grace=grace,
        )
        return manager, watchdog

    def test_start_then_not_ready_within_grace_does_not_restart(self) -> None:
        manager, watchdog = self._watchdog([
            fake_status(running=False),
            fake_status(running=True, ready=False, pid=9001),
            fake_status(running=True, ready=False, pid=9001),
        ])
        self.assertEqual(watchdog.check_once()["action"], "start")
        second = watchdog.check_once()
        self.assertEqual(second["action"], "none")
        self.assertIn("宽限", second["reason"])
        self.assertEqual(manager.restart_calls, 0)

    def test_after_grace_expiry_failures_count_then_restart(self) -> None:
        manager, watchdog = self._watchdog([fake_status(running=True, ready=False, pid=123)], grace=0.01)
        watchdog._started_at = time.monotonic() - 1.0  # 宽限期已过
        self.assertEqual(watchdog.check_once()["action"], "none")
        self.assertEqual(watchdog.check_once()["action"], "restart")
        self.assertEqual(manager.restart_calls, 1)

    def test_ready_clears_grace_state(self) -> None:
        _, watchdog = self._watchdog([
            fake_status(running=True, ready=False),
            fake_status(running=True, ready=True, pid=9001),
        ])
        watchdog._started_at = time.monotonic()
        self.assertEqual(watchdog.check_once()["action"], "none")
        self.assertEqual(watchdog.check_once()["action"], "none")
        self.assertEqual(watchdog._started_at, 0.0, "ready 后应清掉宽限起点")


class InstallWatchdogTests(RuntimeTestCase):
    """install_watchdog：单例 + 自动启动/看门狗线程的开关矩阵。"""

    def setUp(self) -> None:
        super().setUp()
        watchdog_module._reset_watchdog_for_tests()
        self.addCleanup(watchdog_module._reset_watchdog_for_tests)

    def _manager(self) -> FakeRuntimeManager:
        return FakeRuntimeManager(
            [fake_status(running=True, ready=True)], state_dir=self.root / "state"
        )

    def test_install_is_idempotent(self) -> None:
        config = self.make_config(auto_start=False, watchdog=True)
        manager = self._manager()
        first = install_watchdog(config, manager)
        self.assertTrue(first["installed"])
        self.assertTrue(first["thread_started"])
        self.assertEqual(manager.start_calls, 0)
        instance = watchdog_module._WATCHDOG
        self.assertIsNotNone(instance)

        second = install_watchdog()
        self.assertFalse(second["installed"])
        self.assertTrue(second["already_installed"])
        self.assertIs(watchdog_module._WATCHDOG, instance, "不应重复创建/启动线程")
        self.assertEqual(manager.start_calls, 0)

    def test_watchdog_only_does_not_start_process(self) -> None:
        config = self.make_config(auto_start=False, watchdog=True)
        manager = self._manager()
        result = install_watchdog(config, manager)
        self.assertFalse(result["started"])
        self.assertTrue(result["thread_started"])
        self.assertEqual(manager.start_calls, 0)

    def test_auto_start_only_starts_process(self) -> None:
        config = self.make_config(auto_start=True, watchdog=False)
        manager = self._manager()
        result = install_watchdog(config, manager)
        self.assertTrue(result["started"])
        self.assertFalse(result["thread_started"])
        self.assertEqual(manager.start_calls, 1)

    def test_manual_stop_blocks_auto_start(self) -> None:
        config = self.make_config(auto_start=True, watchdog=False)
        config.manual_stop_file.parent.mkdir(parents=True, exist_ok=True)
        config.manual_stop_file.write_text("stop\n", encoding="utf-8")
        manager = self._manager()
        result = install_watchdog(config, manager)
        self.assertFalse(result["started"])
        self.assertTrue(result["manual_stop"])
        self.assertEqual(manager.start_calls, 0)


class ServerSchedulerWiringTests(unittest.TestCase):
    """Flask create_app 尾部钩子：SC_COMPANY_SCHEDULER=1 时启动公司经营调度线程。"""

    def _patch_env(self, values: dict[str, str]) -> None:
        patcher = mock.patch.dict(os.environ, {}, clear=False)
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("SC_COMPANY_SCHEDULER", None)
        os.environ.update(values)

    def test_create_app_starts_scheduler_when_env_set(self) -> None:
        self._patch_env({"SC_COMPANY_SCHEDULER": "1"})
        with mock.patch(
            "backend.company.scheduler.scheduler_thread_alive", return_value=False
        ), mock.patch(
            "backend.company.scheduler.start_background", return_value=object()
        ) as start, mock.patch("backend.company.scheduler.stop_background"):
            from backend.api import server

            app = server.create_app()
            self.assertIsNotNone(app)
            start.assert_called_once()

    def test_create_app_skips_scheduler_without_env(self) -> None:
        self._patch_env({})
        with mock.patch(
            "backend.company.scheduler.start_background", return_value=object()
        ) as start:
            from backend.api import server

            app = server.create_app()
            self.assertIsNotNone(app)
            start.assert_not_called()


class ServerWatchdogWiringTests(unittest.TestCase):
    """Flask create_app 尾部钩子：按环境变量装配，未设环境变量不碰。"""

    _ENV_KEYS = (
        "SC_AGENT_RUNTIME_AUTO_START",
        "SC_AGENT_RUNTIME_WATCHDOG",
        "SC_COMPANY_AUTO_INIT",
    )

    def _patch_env(self, values: dict[str, str]) -> None:
        patcher = mock.patch.dict(os.environ, {}, clear=False)
        patcher.start()
        self.addCleanup(patcher.stop)
        for key in self._ENV_KEYS:
            os.environ.pop(key, None)
        os.environ.update(values)

    def test_create_app_installs_watchdog_when_env_set(self) -> None:
        self._patch_env({"SC_AGENT_RUNTIME_AUTO_START": "1"})
        with mock.patch(
            "backend.agent_runtime.watchdog.install_watchdog",
            return_value={"installed": True},
        ) as install:
            from backend.api import server

            app = server.create_app()
            self.assertIsNotNone(app)
            install.assert_called_once_with()

    def test_create_app_skips_watchdog_without_env(self) -> None:
        self._patch_env({})
        with mock.patch(
            "backend.agent_runtime.watchdog.install_watchdog",
            return_value={"installed": True},
        ) as install:
            from backend.api import server

            app = server.create_app()
            self.assertIsNotNone(app)
            install.assert_not_called()


class WatchdogNotifyTests(RuntimeTestCase):
    """P1：看门狗动作写入通知中心（kind=company），healthy 不写、失败写 error。"""

    def _watchdog(
        self,
        statuses: list[object],
        *,
        failures: int = 3,
        auto_start: bool = False,
    ) -> tuple[FakeRuntimeManager, RuntimeWatchdog]:
        manager = FakeRuntimeManager(statuses, state_dir=self.root / "state")
        watchdog = RuntimeWatchdog(
            manager,
            interval=30.0,
            failures_before_restart=failures,
            max_restarts_per_hour=5,
            auto_start=auto_start,
            startup_grace=0.0,
        )
        return manager, watchdog

    def test_restart_notifies_once_for_repeated_event(self) -> None:
        manager, watchdog = self._watchdog(
            [fake_status(running=True, ready=False, pid=7)], failures=1
        )
        with mock.patch("backend.notify.push") as push:
            self.assertEqual(watchdog.check_once()["action"], "restart")
            self.assertEqual(watchdog.check_once()["action"], "restart")
        self.assertEqual(manager.restart_calls, 2)
        self.assertEqual(push.call_count, 1, "同一 action/reason 只通知一次，避免刷屏")
        args, kwargs = push.call_args
        self.assertEqual(args[0], "company")
        self.assertIn("重启", args[1])
        self.assertEqual(kwargs["level"], "warn")
        self.assertEqual(kwargs["key"], "watchdog:restart")
        self.assertEqual(
            kwargs["extra"], {"code": "WATCHDOG_EVENT", "action": "restart"}
        )

    def test_healthy_none_does_not_notify(self) -> None:
        _, watchdog = self._watchdog([fake_status(running=True, ready=True, pid=7)])
        with mock.patch("backend.notify.push") as push:
            self.assertEqual(watchdog.check_once()["action"], "none")
        push.assert_not_called()

    def test_auto_start_notifies_info(self) -> None:
        _, watchdog = self._watchdog([fake_status(running=False)], auto_start=True)
        with mock.patch("backend.notify.push") as push:
            self.assertEqual(watchdog.check_once()["action"], "start")
        push.assert_called_once()
        kwargs = push.call_args.kwargs
        self.assertEqual(kwargs["level"], "info")
        self.assertEqual(kwargs["key"], "watchdog:start")
        self.assertEqual(
            kwargs["extra"], {"code": "WATCHDOG_EVENT", "action": "start"}
        )

    def test_start_failure_notifies_error(self) -> None:
        manager, watchdog = self._watchdog(
            [fake_status(running=False)], auto_start=True
        )
        with mock.patch.object(
            manager, "start", side_effect=RuntimeError("无法拉起")
        ), mock.patch("backend.notify.push") as push:
            result = watchdog.check_once()
        self.assertEqual(result["action"], "skip")
        self.assertIn("自动启动失败", result["reason"])
        push.assert_called_once()
        kwargs = push.call_args.kwargs
        self.assertEqual(kwargs["level"], "error")
        self.assertEqual(kwargs["key"], "watchdog:start_failed")
        self.assertEqual(kwargs["extra"]["action"], "start_failed")
        self.assertIn("无法拉起", kwargs["detail"])

    def test_restart_failure_notifies_error(self) -> None:
        manager, watchdog = self._watchdog(
            [fake_status(running=True, ready=False, pid=7)], failures=1
        )
        with mock.patch.object(
            manager, "restart", side_effect=RuntimeError("重启炸了")
        ), mock.patch("backend.notify.push") as push:
            result = watchdog.check_once()
        self.assertEqual(result["action"], "skip")
        self.assertIn("重启失败", result["reason"])
        push.assert_called_once()
        kwargs = push.call_args.kwargs
        self.assertEqual(kwargs["level"], "error")
        self.assertEqual(kwargs["key"], "watchdog:restart_failed")
        self.assertEqual(kwargs["extra"]["action"], "restart_failed")

    def test_notify_exception_does_not_break_check(self) -> None:
        _, watchdog = self._watchdog(
            [fake_status(running=True, ready=False, pid=7)], failures=1
        )
        with mock.patch("backend.notify.push", side_effect=OSError("disk full")):
            result = watchdog.check_once()
        self.assertEqual(result["action"], "restart", "通知失败不应影响看门狗判定")

    def test_last_action_time_survives_healthy_checks(self) -> None:
        _, watchdog = self._watchdog(
            [
                fake_status(running=False),
                fake_status(running=True, ready=True, pid=9001),
            ],
            auto_start=True,
        )
        with mock.patch("backend.notify.push"):
            started = watchdog.check_once()
            healthy = watchdog.check_once()
        self.assertEqual(started["action"], "start")
        self.assertEqual(healthy["action"], "none")
        self.assertIsNotNone(started["last_action_at"])
        self.assertEqual(
            healthy["last_action_at"],
            started["last_action_at"],
            "正常态沿用最近一次动作时间，不被每次探活覆盖",
        )

    def test_plain_skip_does_not_count_as_action(self) -> None:
        _, watchdog = self._watchdog([fake_status(running=False)], auto_start=False)
        with mock.patch("backend.notify.push") as push:
            result = watchdog.check_once()
        self.assertEqual(result["action"], "skip")
        self.assertIsNone(result["last_action_at"])
        push.assert_not_called()


class WatchdogStatusTests(RuntimeTestCase):
    """watchdog_status：未安装 / 已安装字段与手动停止标记（只读，不探活）。"""

    _FIELDS = {
        "installed",
        "running",
        "auto_start",
        "interval",
        "failures_before_restart",
        "max_restarts_per_hour",
        "startup_grace",
        "last_result",
        "recent_restarts_count",
        "manual_stop",
    }

    def setUp(self) -> None:
        super().setUp()
        watchdog_module._reset_watchdog_for_tests()
        self.addCleanup(watchdog_module._reset_watchdog_for_tests)

    def test_not_installed_returns_only_installed_false(self) -> None:
        self.assertEqual(watchdog_module.watchdog_status(), {"installed": False})

    def test_installed_reads_config_last_result_and_restarts(self) -> None:
        config = self.make_config(auto_start=False, watchdog=False)
        manager = FakeRuntimeManager(
            [fake_status(running=True, ready=True)], state_dir=self.root / "state"
        )
        install_watchdog(config, manager)
        instance = watchdog_module._WATCHDOG
        self.assertIsNotNone(instance)
        last = {
            "action": "restart",
            "reason": "已重启",
            "at": "2026-11-04T00:30:00+08:00",
        }
        instance.last_result = dict(last)  # type: ignore[union-attr]
        instance._restart_times.extend(  # type: ignore[union-attr]
            [time.monotonic(), time.monotonic()]
        )

        data = watchdog_module.watchdog_status()
        self.assertEqual(set(data), self._FIELDS)
        self.assertTrue(data["installed"])
        self.assertFalse(data["running"], "watchdog=False 时线程未启动")
        self.assertFalse(data["auto_start"])
        self.assertEqual(data["interval"], config.watchdog_interval)
        self.assertEqual(data["failures_before_restart"], config.watchdog_failures)
        self.assertEqual(
            data["max_restarts_per_hour"], config.watchdog_max_restarts
        )
        self.assertEqual(data["startup_grace"], config.watchdog_startup_grace)
        self.assertEqual(data["last_result"], last)
        self.assertEqual(data["recent_restarts_count"], 2)
        self.assertFalse(data["manual_stop"])
        self.assertEqual(manager.status_calls, 0, "watchdog_status 只读，不应探活")

    def test_manual_stop_marker_is_reported(self) -> None:
        config = self.make_config(auto_start=False, watchdog=False)
        manager = FakeRuntimeManager(
            [fake_status(running=True, ready=True)], state_dir=self.root / "state"
        )
        install_watchdog(config, manager)
        config.manual_stop_file.parent.mkdir(parents=True, exist_ok=True)
        config.manual_stop_file.write_text("stop\n", encoding="utf-8")
        self.assertTrue(watchdog_module.watchdog_status()["manual_stop"])


# ── 多模型配置（model_providers.json → profile patch / 启动环境） ──────────
class ModelSettingsPatchTests(RuntimeTestCase):
    """apply_model_settings：禁用引擎账户插件 + llm-deepseek + llm-pi-ai + 默认模型。"""

    def _config_with_patch(self, text: str = "") -> RuntimeConfig:
        config = self.make_config()
        config.profile_dir.mkdir(parents=True, exist_ok=True)
        config.patch_file.write_text(text, encoding="utf-8")
        return config

    def _custom_payload(self) -> dict:
        return {
            "default": {"provider": "acme", "model": "acme-think"},
            "providers": [
                {
                    "id": "deepseek-api",
                    "api": "deepseek-messages",
                    "baseURL": "https://api.deepseek.com/anthropic",
                    "apiKeyEnv": "DEEPSEEK_API_KEY",
                    "models": [
                        {"id": "deepseek-flash"},
                        {"id": "deepseek-v4-pro", "contextWindow": 262144},
                    ],
                },
                {
                    "id": "acme",
                    "displayName": "Acme Gateway",
                    "api": "openai-completions",
                    "baseURL": "https://gateway.example/v1",
                    "apiKeyEnv": "ACME_API_KEY",
                    "apiKey": "sk-patch-secret",
                    "models": [{"id": "acme-think", "contextWindow": 262144}],
                },
                {
                    "id": "anthropic-gw",
                    "api": "anthropic-messages",
                    "baseURL": "https://api.example/anthropic",
                    "models": [{"id": "claude-x", "name": "Claude X"}],
                },
            ],
        }

    def test_default_settings_disable_accounts_and_write_builtin(self) -> None:
        config = self._config_with_patch("")
        manager = RuntimeManager(config)
        self.assertTrue(manager.apply_model_settings(model_config_module.default_settings()))
        text = config.patch_file.read_text(encoding="utf-8")
        self.assertIn("- id: deepseek-account\n  disabled: true", text)
        self.assertIn("- id: llm-deepseek-account\n  disabled: true", text)
        self.assertEqual(text.count("disabled: true"), 3)
        self.assertIn("- id: llm-deepseek", text)
        self.assertIn("apiKeyEnv: DEEPSEEK_API_KEY", text)
        self.assertIn('{"id":"deepseek-flash"', text)
        self.assertIn('{"id":"deepseek-v4-pro"', text)
        self.assertIn("- id: agent-default-model", text)
        # 本产品 id deepseek-api 在写 patch 时映射为 DSH 引擎路由 deepseek-official
        self.assertIn("provider: deepseek-official", text)
        self.assertIn("model: deepseek-flash", text)
        self.assertNotIn("llm-pi-ai", text)

    def test_custom_providers_written_to_pi_ai_without_builtin(self) -> None:
        config = self._config_with_patch("")
        manager = RuntimeManager(config)
        settings = model_config_module.validate_settings(self._custom_payload())
        self.assertTrue(manager.apply_model_settings(settings))
        text = config.patch_file.read_text(encoding="utf-8")
        self.assertIn("- id: llm-pi-ai", text)
        self.assertIn("      acme:", text)
        self.assertIn("      anthropic-gw:", text)
        self.assertNotIn("      deepseek-api:", text)
        self.assertIn("displayName: Acme Gateway", text)
        self.assertIn("api: anthropic-messages", text)
        self.assertIn("apiKeyEnv: ANTHROPIC_GW_API_KEY", text)
        self.assertIn("provider: acme", text)
        self.assertIn("model: acme-think", text)
        # 内置 provider 的 baseURL 只写进 llm-deepseek
        self.assertIn("baseURL: 'https://api.deepseek.com/anthropic'", text)
        # API Key 绝不进 patch
        self.assertNotIn("sk-patch-secret", text)
        self.assertNotIn("apiKey:", text)

    def test_base_url_is_removed_when_builtin_has_none(self) -> None:
        config = self._config_with_patch("")
        manager = RuntimeManager(config)
        manager.apply_model_settings(model_config_module.validate_settings(self._custom_payload()))
        settings = model_config_module.default_settings()
        self.assertTrue(manager.apply_model_settings(settings))
        text = config.patch_file.read_text(encoding="utf-8")
        self.assertNotIn("api.deepseek.com/anthropic", text)
        self.assertIn("apiKeyEnv: DEEPSEEK_API_KEY", text)

    def test_apply_is_idempotent_and_keeps_one_backup(self) -> None:
        original = "# hand written\n\n- id: my-plugin\n  config:\n    keep: yes\n"
        config = self._config_with_patch(original)
        manager = RuntimeManager(config)
        settings = model_config_module.validate_settings(self._custom_payload())
        self.assertTrue(manager.apply_model_settings(settings))
        first = config.patch_file.read_text(encoding="utf-8")
        self.assertFalse(manager.apply_model_settings(settings))
        self.assertEqual(config.patch_file.read_text(encoding="utf-8"), first)
        self.assertEqual(first.count("- id: llm-pi-ai"), 1)
        self.assertEqual(first.count("- id: agent-default-model"), 1)
        backups = list(config.profile_dir.glob("*.bak"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_text(encoding="utf-8"), original)
        self.assertIn("keep: yes", first)
        self.assertFalse(list(config.profile_dir.glob("*.tmp")))

    def test_existing_entries_keep_unmanaged_content(self) -> None:
        config = self._config_with_patch(
            "# hand written\n"
            "- id: llm-deepseek\n"
            "  config:\n"
            "    reasoningEffort: high\n"
            "- id: deepseek-account\n"
            "  config:\n"
            "    desktopPlatform: win32\n"
            "- id: agent-default-model\n"
            "  config:\n"
            "    provider: deepseek-api\n"
            "    model: deepseek-flash\n"
            "    reasoning: high\n"
            "- id: llm-pi-ai\n"
            "  config:\n"
            "    providers:\n"
            "      old:\n"
            "        api: openai-completions\n"
            "        baseURL: 'https://old.example/v1'\n"
            "        models: [{\"id\": \"old\"}]\n"
        )
        manager = RuntimeManager(config)
        settings = model_config_module.validate_settings(self._custom_payload())
        self.assertTrue(manager.apply_model_settings(settings))
        text = config.patch_file.read_text(encoding="utf-8")
        self.assertIn("reasoningEffort: high", text)
        self.assertIn("desktopPlatform: win32", text)
        self.assertIn("reasoning: high", text)
        self.assertNotIn("old.example", text)
        self.assertNotIn("      old:", text)
        self.assertIn("provider: acme", text)
        self.assertIn("- id: deepseek-account\n  config:\n    desktopPlatform: win32\n  disabled: true", text)

    def test_removing_custom_providers_drops_pi_ai_entry(self) -> None:
        config = self._config_with_patch("")
        manager = RuntimeManager(config)
        manager.apply_model_settings(model_config_module.validate_settings(self._custom_payload()))
        self.assertIn("- id: llm-pi-ai", config.patch_file.read_text(encoding="utf-8"))
        self.assertTrue(manager.apply_model_settings(model_config_module.default_settings()))
        text = config.patch_file.read_text(encoding="utf-8")
        self.assertNotIn("llm-pi-ai", text)
        self.assertNotIn("acme", text)
        self.assertNotIn("anthropic-gw", text)
        self.assertIn("provider: deepseek-official", text)

    def test_backup_is_overwritten_with_latest_previous_content(self) -> None:
        config = self._config_with_patch("# v1\n")
        manager = RuntimeManager(config)
        manager.apply_model_settings(model_config_module.default_settings())
        after_first = config.patch_file.read_text(encoding="utf-8")
        manager.apply_model_settings(
            model_config_module.validate_settings(self._custom_payload())
        )
        backups = list(config.profile_dir.glob("*.bak"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_text(encoding="utf-8"), after_first)


class ModelSettingsEnsureProfileTests(RuntimeTestCase):
    """ensure_profile 会按 model_config_path 自动写模型配置。"""

    def _fake_dsh(self) -> Path:
        script = self.root / "fake_dsh_models.py"
        script.write_text(
            "import os, pathlib, sys\n"
            "name = sys.argv[1]\n"
            "profile = pathlib.Path(os.environ['DSH_HOME']) / 'profiles' / name\n"
            "profile.mkdir(parents=True, exist_ok=True)\n"
            "(profile / 'cordis.patch.yml').write_text('[]\\n', encoding='utf-8')\n"
            "(profile / 'package.json').write_text('{}\\n', encoding='utf-8')\n",
            encoding="utf-8",
        )
        return script

    def test_ensure_profile_applies_saved_settings(self) -> None:
        script = self._fake_dsh()
        config = self.make_config(start_command=[sys.executable, str(script)])
        settings = model_config_module.validate_settings(
            {
                "default": {"provider": "acme", "model": "acme-think"},
                "providers": [
                    {
                        "id": "deepseek-api",
                        "api": "deepseek-messages",
                        "models": [{"id": "deepseek-flash"}],
                    },
                    {
                        "id": "acme",
                        "api": "openai-completions",
                        "baseURL": "https://gateway.example/v1",
                        "models": [{"id": "acme-think"}],
                    },
                ],
            }
        )
        model_config_module.save_settings(settings, config.model_config_path)
        manager = RuntimeManager(config)
        with mock.patch.object(RuntimeManager, "_install_bundles", return_value=[]):
            manager.ensure_profile()
        text = config.patch_file.read_text(encoding="utf-8")
        self.assertIn("- id: deepseek-account", text)
        self.assertIn("- id: llm-deepseek-account", text)
        self.assertIn("- id: llm-pi-ai", text)
        self.assertIn("      acme:", text)
        self.assertIn("provider: acme", text)
        self.assertIn("model: acme-think", text)
        self.assertIn("port:", text)

    def _runtime_home_credentials(self, config) -> Path:
        """凭据文件放进项目运行时自己的 home，模拟打包后的产品环境。"""
        path = config.dsh_home / ".credentials.yaml"
        path.parent.mkdir(parents=True, exist_ok=True)
        return path

    def test_ensure_profile_copies_api_key_from_legacy_user_credentials(self) -> None:
        """首次启动：只从桌面 ~/.dsh 只读复制 API Key，绝不带账户记录，也不改源文件。"""
        script = self._fake_dsh()
        credentials = self.root / "dsh_home" / ".credentials.yaml"
        config = self.make_config(
            start_command=[sys.executable, str(script)],
            model_key_file=credentials,
        )
        legacy = self.root / "legacy-user" / ".credentials.yaml"
        legacy.parent.mkdir(parents=True, exist_ok=True)
        legacy_text = (
            "version: 1\n"
            "refs:\n"
            "  DEEPSEEK_API_KEY: sk-legacy-keep\n"
            "records:\n"
            "  deepseek-account-platform/default:\n"
            "    kind: oauth\n"
        )
        legacy.write_text(legacy_text, encoding="utf-8")
        manager = RuntimeManager(config)
        with mock.patch.object(
            RuntimeManager,
            "_legacy_user_credentials",
            return_value=legacy,
        ), mock.patch.object(RuntimeManager, "_install_bundles", return_value=[]):
            manager.ensure_profile()
        copied = credentials.read_text(encoding="utf-8")
        self.assertIn("DEEPSEEK_API_KEY: sk-legacy-keep", copied)
        self.assertNotIn("deepseek-account-platform", copied)
        self.assertEqual(legacy.read_text(encoding="utf-8"), legacy_text)

    def test_ensure_profile_purges_account_credentials_in_runtime_home(self) -> None:
        script = self._fake_dsh()
        config = self.make_config(start_command=[sys.executable, str(script)])
        credentials = self._runtime_home_credentials(config)
        credentials.write_text(
            "version: 1\n"
            "refs:\n"
            "  DEEPSEEK_API_KEY: sk-keep\n"
            "records:\n"
            "  client-connection/browser-session:\n"
            "    kind: browser-session\n"
            "  deepseek-account-platform/device:\n"
            "    kind: device\n"
            "  deepseek-account-platform/default:\n"
            "    kind: oauth\n",
            encoding="utf-8",
        )
        config = self.make_config(
            start_command=[sys.executable, str(script)],
            model_key_file=credentials,
        )
        manager = RuntimeManager(config)
        with mock.patch.object(RuntimeManager, "_install_bundles", return_value=[]):
            manager.ensure_profile()
        text = credentials.read_text(encoding="utf-8")
        self.assertNotIn("deepseek-account-platform", text)
        self.assertIn("DEEPSEEK_API_KEY: sk-keep", text)
        self.assertIn("client-connection/browser-session", text)

    def test_ensure_profile_never_touches_user_home_credentials(self) -> None:
        """安全边界：桌面发行版 DSH 的 ~/.dsh 凭据只读，绝不清理/改写。"""
        script = self._fake_dsh()
        config = self.make_config(start_command=[sys.executable, str(script)])
        # 默认 model_key_file 在运行时 home 之外（模拟用户自己的 ~/.dsh）
        self.assertFalse(str(config.model_key_file).startswith(str(config.dsh_home)))
        original = (
            "version: 1\n"
            "refs:\n"
            "  DEEPSEEK_API_KEY: sk-keep\n"
            "records:\n"
            "  deepseek-account-platform/device:\n"
            "    kind: device\n"
            "  deepseek-account-platform/default:\n"
            "    kind: oauth\n"
        )
        config.model_key_file.write_text(original, encoding="utf-8")
        manager = RuntimeManager(config)
        with mock.patch.object(RuntimeManager, "_install_bundles", return_value=[]):
            manager.ensure_profile()
        self.assertEqual(config.model_key_file.read_text(encoding="utf-8"), original)

    def test_ensure_profile_survives_credential_cleanup_failure(self) -> None:
        script = self._fake_dsh()
        config = self.make_config(start_command=[sys.executable, str(script)])
        credentials = self._runtime_home_credentials(config)
        credentials.write_text("version: 1\n", encoding="utf-8")
        config = self.make_config(
            start_command=[sys.executable, str(script)],
            model_key_file=credentials,
        )
        manager = RuntimeManager(config)
        with mock.patch.object(
            manager_module,
            "purge_account_credentials",
            side_effect=RuntimeError("boom"),
        ), mock.patch.object(RuntimeManager, "_install_bundles", return_value=[]):
            manager.ensure_profile()
        self.assertTrue(config.patch_file.is_file())


class ModelProviderEnvTests(RuntimeTestCase):
    """启动环境：provider apiKeyEnv 注入（显式 env 优先、空值不写、key 不落日志）。"""

    def _write_settings(self, config: RuntimeConfig, payload: dict):
        settings = model_config_module.validate_settings(payload)
        model_config_module.save_settings(settings, config.model_config_path)
        return settings

    def _payload(self, *, builtin_key: str = "", acme_key: str = "sk-acme-env") -> dict:
        return {
            "default": {"provider": "acme", "model": "acme-think"},
            "providers": [
                {
                    "id": "deepseek-api",
                    "api": "deepseek-messages",
                    "apiKey": builtin_key,
                    "models": [{"id": "deepseek-flash"}],
                },
                {
                    "id": "acme",
                    "api": "openai-completions",
                    "baseURL": "https://gateway.example/v1",
                    "apiKeyEnv": "SC_TEST_ACME_KEY",
                    "apiKey": acme_key,
                    "models": [{"id": "acme-think"}],
                },
            ],
        }

    def test_build_env_injects_provider_keys(self) -> None:
        config = self.make_config()
        self._write_settings(config, self._payload(builtin_key="sk-settings-builtin"))
        manager = RuntimeManager(config)
        with mock.patch.dict(os.environ, {"DEEPSEEK_API_KEY": "", "SC_TEST_ACME_KEY": ""}):
            env = manager._build_env(include_model_key=True)
        self.assertEqual(env["DEEPSEEK_API_KEY"], "sk-settings-builtin")
        self.assertEqual(env["SC_TEST_ACME_KEY"], "sk-acme-env")

    def test_explicit_env_is_not_overridden(self) -> None:
        config = self.make_config(env={"SC_TEST_ACME_KEY": "sk-explicit"})
        self._write_settings(config, self._payload())
        manager = RuntimeManager(config)
        with mock.patch.dict(os.environ, {"DEEPSEEK_API_KEY": "", "SC_TEST_ACME_KEY": ""}):
            env = manager._build_env(include_model_key=True)
        self.assertEqual(env["SC_TEST_ACME_KEY"], "sk-explicit")

    def test_settings_key_wins_over_credential_file(self) -> None:
        config = self.make_config()
        (self.root / "credentials.yaml").write_text(
            "DEEPSEEK_API_KEY: sk-file-builtin\n", encoding="utf-8"
        )
        self._write_settings(config, self._payload(builtin_key="sk-settings-builtin"))
        manager = RuntimeManager(config)
        with mock.patch.dict(os.environ, {"DEEPSEEK_API_KEY": "", "SC_TEST_ACME_KEY": ""}):
            env = manager._build_env(include_model_key=True)
        self.assertEqual(env["DEEPSEEK_API_KEY"], "sk-settings-builtin")

    def test_empty_key_is_not_injected(self) -> None:
        config = self.make_config()
        self._write_settings(config, self._payload(acme_key=""))
        manager = RuntimeManager(config)
        with mock.patch.dict(os.environ, {}, clear=True):
            env = manager._build_env(include_model_key=True)
        self.assertNotIn("SC_TEST_ACME_KEY", env)

    def test_no_provider_keys_without_model_key_flag(self) -> None:
        config = self.make_config()
        self._write_settings(config, self._payload())
        manager = RuntimeManager(config)
        with mock.patch.dict(os.environ, {}, clear=True):
            env = manager._build_env(include_model_key=False)
        self.assertNotIn("SC_TEST_ACME_KEY", env)
        self.assertNotIn("DEEPSEEK_API_KEY", env)

    def test_provider_key_never_logged_or_written_to_patch(self) -> None:
        secret = "sk-never-log-123456"
        config = self.make_config()
        settings = self._write_settings(config, self._payload(acme_key=secret))
        manager = RuntimeManager(config)
        with mock.patch.object(manager_module, "logger") as fake_logger:
            manager.apply_model_settings(settings)
            with mock.patch.dict(os.environ, {}, clear=True):
                env = manager._build_env(include_model_key=True)
        self.assertEqual(env["SC_TEST_ACME_KEY"], secret)
        self.assertNotIn(secret, repr(fake_logger.mock_calls))
        self.assertNotIn(secret, config.patch_file.read_text(encoding="utf-8"))


class ModelConfigPathTests(RuntimeTestCase):
    def test_default_path_follows_state_dir(self) -> None:
        with mock.patch.dict(os.environ, {"SC_AGENT_MODEL_CONFIG": ""}):
            config = self.make_config()
        self.assertEqual(
            config.model_config_path,
            config.state_dir / model_config_module.CONFIG_FILENAME,
        )

    def test_env_override(self) -> None:
        override = self.root / "custom" / "providers.json"
        with mock.patch.dict(os.environ, {"SC_AGENT_MODEL_CONFIG": str(override)}):
            config = self.make_config()
        self.assertEqual(config.model_config_path, override)

    def test_explicit_argument_wins_over_env(self) -> None:
        explicit = self.root / "explicit.json"
        with mock.patch.dict(
            os.environ, {"SC_AGENT_MODEL_CONFIG": str(self.root / "env.json")}
        ):
            config = self.make_config(model_config_path=explicit)
        self.assertEqual(config.model_config_path, explicit)


# ── 通知文件隔离（看门狗测试会真实 push）──
_NOTIFY_TMP: tempfile.TemporaryDirectory | None = None
_NOTIFY_ORIGINAL_PATH: str | None = None


def setUpModule() -> None:
    """把 notify.PATH 指到临时目录：看门狗动作不得污染真实 data/notifications.json。"""
    global _NOTIFY_TMP, _NOTIFY_ORIGINAL_PATH
    from backend import notify

    _NOTIFY_ORIGINAL_PATH = notify.PATH
    _NOTIFY_TMP = tempfile.TemporaryDirectory(prefix="watchdog-notify-")
    notify.PATH = os.path.join(_NOTIFY_TMP.name, "notifications.json")


def tearDownModule() -> None:
    from backend import notify

    if _NOTIFY_ORIGINAL_PATH is not None:
        notify.PATH = _NOTIFY_ORIGINAL_PATH
    if _NOTIFY_TMP is not None:
        _NOTIFY_TMP.cleanup()


if __name__ == "__main__":
    unittest.main()
