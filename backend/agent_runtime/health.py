"""运行时管理 API 客户端：``GET /orchestrator/api/state``。

只用标准库 ``http.client``（不引 requests）。请求必须带
``x-orchestrator-request: 1``，否则服务端返回 403。

返回的 JSON 形状（节选）::

    {
      "setup": {"problem": null | {...}, "accounts": ...},
      "load": {"running": int, "queued": int, "maxWorkers": int},
      "masterId": "...",
      "paused": false,
      "health": {"runtime": {"state": "ready", "detail": "...", "at": "..."}, ...}
    }
"""

import http.client
import json
from collections.abc import Mapping
from typing import Any

from .config import RuntimeConfig

STATE_PATH = "/orchestrator/api/state"
REQUEST_HEADER = "x-orchestrator-request"
REQUEST_HEADER_VALUE = "1"
DEFAULT_TIMEOUT = 3.0


class HealthError(RuntimeError):
    """管理 API 返回了非预期结果（HTTP 错误 / JSON 不合法）。"""


class RuntimeUnreachable(HealthError):
    """管理 API 连不上（未启动 / 端口不对 / 超时）。"""


def get_state(config: RuntimeConfig, timeout: float | None = None) -> dict[str, Any]:
    """读取运行时管理 API 的 state，返回解析后的 dict。

    :raises RuntimeUnreachable: 连接失败或超时
    :raises HealthError: HTTP 状态非 200 或响应不是 JSON 对象
    """
    limit = DEFAULT_TIMEOUT if timeout is None else float(timeout)
    host = config.host
    port = int(config.port)
    conn = http.client.HTTPConnection(host, port, timeout=limit)
    try:
        conn.request(
            "GET",
            STATE_PATH,
            headers={
                REQUEST_HEADER: REQUEST_HEADER_VALUE,
                "accept": "application/json",
            },
        )
        response = conn.getresponse()
        status = response.status
        body = response.read()
    except (OSError, http.client.HTTPException) as exc:
        raise RuntimeUnreachable(
            f"管理 API 不可达 http://{host}:{port}{STATE_PATH}（{type(exc).__name__}）"
        ) from None
    finally:
        conn.close()

    if status != 200:
        raise HealthError(f"管理 API 返回 HTTP {status}")

    try:
        payload = json.loads(body.decode("utf-8", errors="replace"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise HealthError("管理 API 返回的 JSON 无法解析") from exc
    if not isinstance(payload, dict):
        raise HealthError("管理 API 返回的 JSON 不是对象")
    return payload


def _as_mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def summary(state: Mapping[str, Any]) -> dict[str, Any]:
    """把管理 API 的 state 压缩成给 UI/CLI 用的摘要。

    ``ready`` 的判定：setup 没有阻塞性问题，且 ``health.runtime.state == "ready"``。
    """
    if not isinstance(state, Mapping):
        return {
            "ready": False,
            "setup_problem": None,
            "runtime_state": None,
            "detail": "管理 API 返回的 state 不是对象",
            "paused": False,
            "load": {},
        }
    setup = _as_mapping(state.get("setup"))
    problem = setup.get("problem")
    health = _as_mapping(state.get("health"))
    runtime = _as_mapping(health.get("runtime"))
    runtime_state = runtime.get("state")
    runtime_detail = runtime.get("detail")

    problem_detail: str | None = None
    if isinstance(problem, Mapping):
        candidate = problem.get("detail") or problem.get("code")
        problem_detail = str(candidate) if candidate else None
    elif isinstance(problem, str) and problem.strip():
        problem_detail = problem.strip()

    # setup 有问题时优先给出“要修什么”，否则用 runtime 的细节。
    detail: str | None
    if problem_detail:
        detail = problem_detail
    elif isinstance(runtime_detail, str) and runtime_detail.strip():
        detail = runtime_detail.strip()
    else:
        detail = None

    return {
        "ready": problem is None and runtime_state == "ready",
        "setup_problem": problem,
        "runtime_state": runtime_state,
        "detail": detail,
        "paused": bool(state.get("paused")),
        "load": _as_mapping(state.get("load")),
    }
