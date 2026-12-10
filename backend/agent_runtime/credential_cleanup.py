# -*- coding: utf-8 -*-
"""凭据文件去账户化：清除 DSH 账户授权记录，只保留 API Key。

背景：DSH 的 ``~/.dsh/.credentials.yaml`` 同时存放两类东西：

- ``refs``：命名的密钥引用（如 ``DEEPSEEK_API_KEY`` / ``LOCAL_API_KEY``）；
- ``records``：连接/授权记录，其中 ``deepseek-account-platform/*`` 是
  **DeepSeek 账户登录**留下的设备/令牌记录。

本产品只用 API Key 接模型（不登录、不使用账户），所以启动前要确保账户授权
记录不再残留在本机：

- 删除 ``records`` 中名字含 ``deepseek-account`` 或 ``account-platform`` 的条目；
- 删除 ``refs`` 中名字含 ``account`` 的条目（``*_API_KEY`` 形态的密钥引用保护，
  不会被误删）；
- **保留** API Key 引用与 ``client-connection/browser-session`` 等本地连接记录；
- 只删条目、不改其它字节；写回用「同目录临时文件 + :func:`os.replace`」原子替换，
  权限尽力收到 ``0o600``；
- 幂等：没有可删条目时不写盘；文件不存在返回空结果。

解析策略：优先用已安装的 PyYAML 做**语义**判定（先 ``import yaml``，失败就用
标准库手写解析）；实际删除用按行定位（只删目标条目的行段），尽量不重排/不重写
其它内容。若语义上仍残留账户条目（例如 flow 写法无法按行删除），在 PyYAML 可用时
退化为整文件重写。

安全：返回值只记条目**名字**与状态，绝不返回值、不打印文件内容；异常消息只含路径
与异常类型。
"""

from __future__ import annotations

import logging
import os
import re
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

logger = logging.getLogger(__name__)

#: 凭据文件里两个需要清理的顶层段。
RECORD_SECTION = "records"
REFS_SECTION = "refs"
#: ``records`` 里视为「账户授权」的键名标记（小写子串匹配）。
ACCOUNT_RECORD_MARKERS: tuple[str, ...] = ("deepseek-account", "account-platform")
#: ``refs`` 里视为「账户相关」的键名标记（小写子串匹配）。
ACCOUNT_REF_MARKERS: tuple[str, ...] = ("account",)
#: 受保护的引用后缀：形如 ``XXX_API_KEY`` 的条目即使名字里带 account 也不删。
PROTECTED_REF_SUFFIXES: tuple[str, ...] = ("_api_key",)
#: 备份后缀（仅在显式 ``backup=True`` 时生成；默认不生成，避免账户痕迹留在 .bak）。
BACKUP_SUFFIX = ".bak"

_KEY_RE = re.compile(
    r"^(?P<indent>[ \t]*)(?P<key>\"[^\"]*\"|'[^']*'|[^:#][^:]*?)[ \t]*:(?P<value>.*)$"
)


class CredentialCleanupError(RuntimeError):
    """凭据清理无法完成（写入失败等）；消息只含路径与异常类型。"""


@dataclass(frozen=True, slots=True)
class _ChildSpan:
    """某个顶层 section 下的一个子条目：键名 + 行区间 ``[start, end)``。"""

    key: str
    start: int
    end: int


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------
def _unquote(value: str) -> str:
    text = str(value or "").strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "'\"":
        return text[1:-1]
    return text


def _is_ignorable(line: str) -> bool:
    stripped = line.strip()
    return not stripped or stripped.startswith("#")


def _indent_of(line: str) -> int:
    expanded = line.replace("\t", "  ")
    return len(expanded) - len(expanded.lstrip(" "))


def _key_of(line: str) -> str | None:
    match = _KEY_RE.match(line)
    if match is None:
        return None
    return _unquote(match.group("key"))


def _yaml_module():
    """尝试导入 PyYAML（已安装才用；导入失败返回 None，不报错）。"""
    try:
        import yaml  # type: ignore[import-not-found]
    except Exception:  # noqa: BLE001 - 没装/装坏了都退回手写解析
        return None
    return yaml


def _safe_load(text: str) -> Mapping[str, Any] | None:
    yaml = _yaml_module()
    if yaml is None:
        return None
    try:
        data = yaml.safe_load(text)
    except Exception:  # noqa: BLE001 - 坏 YAML 交给手写解析兜底（不写盘）
        return None
    return data if isinstance(data, Mapping) else None


def _mapping_section(data: Mapping[str, Any] | None, name: str) -> dict[str, Any]:
    if not isinstance(data, Mapping):
        return {}
    value = data.get(name)
    return dict(value) if isinstance(value, Mapping) else {}


# ---------------------------------------------------------------------------
# 按行扫描：找到 refs / records 的子条目行段
# ---------------------------------------------------------------------------
def _section_bounds(lines: list[str], section: str) -> tuple[int, int] | None:
    """顶层 ``section:`` 的 ``(header_index, end_index)``；``end_index`` 为下一个顶格键。"""
    header = None
    for index, line in enumerate(lines):
        if _is_ignorable(line) or _indent_of(line) != 0:
            continue
        if _key_of(line) == section:
            header = index
            break
    if header is None:
        return None
    end = len(lines)
    for index in range(header + 1, len(lines)):
        line = lines[index]
        if _is_ignorable(line):
            continue
        if _indent_of(line) == 0:
            end = index
            break
    return header, end


def _child_indent(lines: list[str], start: int, end: int) -> int | None:
    """section 内子条目的缩进（取最小正缩进）。"""
    found: int | None = None
    for index in range(start + 1, end):
        line = lines[index]
        if _is_ignorable(line):
            continue
        indent = _indent_of(line)
        if indent <= 0:
            continue
        if found is None or indent < found:
            found = indent
    return found


def _child_spans(lines: list[str], section: str) -> list[_ChildSpan]:
    """解析 ````section`` 下的子条目行段（块式 YAML）。"""
    bounds = _section_bounds(lines, section)
    if bounds is None:
        return []
    header, end = bounds
    indent = _child_indent(lines, header, end)
    if indent is None:
        return []
    spans: list[_ChildSpan] = []
    index = header + 1
    while index < end:
        line = lines[index]
        if _is_ignorable(line) or _indent_of(line) != indent:
            index += 1
            continue
        key = _key_of(line)
        if key is None:
            index += 1
            continue
        stop = index + 1
        while stop < end:
            candidate = lines[stop]
            if _is_ignorable(candidate):
                stop += 1
                continue
            if _indent_of(candidate) <= indent:
                break
            stop += 1
        # 尾部的空行/注释不属于该条目，保留给下一个条目。
        while stop > index + 1 and _is_ignorable(lines[stop - 1]):
            stop -= 1
        spans.append(_ChildSpan(key=key, start=index, end=stop))
        index = stop
    return spans


# ---------------------------------------------------------------------------
# 判定
# ---------------------------------------------------------------------------
def is_account_record(name: object) -> bool:
    """``records`` 键名是否属于账户授权记录。"""
    lowered = str(name or "").strip().lower()
    if not lowered:
        return False
    return any(marker in lowered for marker in ACCOUNT_RECORD_MARKERS)


def is_account_ref(name: object) -> bool:
    """``refs`` 键名是否属于账户相关条目（``*_API_KEY`` 形态受保护）。"""
    lowered = str(name or "").strip().lower()
    if not lowered:
        return False
    if any(lowered.endswith(suffix) for suffix in PROTECTED_REF_SUFFIXES):
        return False
    return any(marker in lowered for marker in ACCOUNT_REF_MARKERS)


def _account_keys(data: Mapping[str, Any] | None, lines: list[str]) -> tuple[list[str], list[str]]:
    """待删除的 ``(records, refs)`` 键名；优先用 YAML 语义结果。"""
    from_yaml = data is not None
    record_names = (
        list(_mapping_section(data, RECORD_SECTION).keys())
        if from_yaml
        else [span.key for span in _child_spans(lines, RECORD_SECTION)]
    )
    ref_names = (
        list(_mapping_section(data, REFS_SECTION).keys())
        if from_yaml
        else [span.key for span in _child_spans(lines, REFS_SECTION)]
    )
    removed_records = [name for name in record_names if is_account_record(name)]
    removed_refs = [name for name in ref_names if is_account_ref(name)]
    return removed_records, removed_refs


def _scan_credential_names(lines: list[str]) -> tuple[list[str], list[str]]:
    """按行取 ``(records, refs)`` 的键名（结果保留顺序）。"""
    return (
        [span.key for span in _child_spans(lines, RECORD_SECTION)],
        [span.key for span in _child_spans(lines, REFS_SECTION)],
    )


def _remove_keys(lines: list[str], section: str, keys: set[str]) -> tuple[list[str], list[str]]:
    """删除 ``section`` 下键名在 ``keys`` 里的条目行段；返回 (新行, 实际删除的键)。"""
    if not keys:
        return list(lines), []
    removed: list[str] = []
    drop: set[int] = set()
    for span in _child_spans(lines, section):
        if span.key not in keys:
            continue
        removed.append(span.key)
        drop.update(range(span.start, span.end))
    if not drop:
        return list(lines), removed
    return [line for index, line in enumerate(lines) if index not in drop], removed


def _dump_with_yaml(data: Mapping[str, Any], *, removed_records: list[str], removed_refs: list[str]) -> str | None:
    """语义重写（仅当按行删除后仍有残留、且 PyYAML 可用时使用）。"""
    yaml = _yaml_module()
    if yaml is None:
        return None
    payload = dict(data)
    for section, keys in (
        (RECORD_SECTION, removed_records),
        (REFS_SECTION, removed_refs),
    ):
        current = payload.get(section)
        if not isinstance(current, Mapping):
            continue
        cleaned = dict(current)
        for key in keys:
            cleaned.pop(key, None)
        payload[section] = cleaned
    try:
        return yaml.safe_dump(
            payload,
            allow_unicode=True,
            sort_keys=False,
            default_flow_style=False,
        )
    except Exception:  # noqa: BLE001 - 重写失败就不要写盘
        return None


# ---------------------------------------------------------------------------
# 读写
# ---------------------------------------------------------------------------
def _read_text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _write_atomic(path: Path, text: str) -> None:
    """同目录临时文件 → chmod 0600 → :func:`os.replace`。"""
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary.write_text(text, encoding="utf-8", newline="\n")
        try:
            os.chmod(temporary, 0o600)
        except OSError:
            pass
        os.replace(temporary, path)
    except OSError as exc:
        raise CredentialCleanupError(
            f"无法写入凭据文件：{path}（{type(exc).__name__}）"
        ) from exc
    finally:
        try:
            temporary.unlink()
        except OSError:
            pass


def _empty_result(path: Path, *, error: str | None = None) -> dict[str, Any]:
    return {
        "path": str(path),
        "removed_records": [],
        "removed_refs": [],
        "kept": [],
        "changed": False,
        "backup": None,
        "error": error,
    }


def purge_account_credentials(
    path: Path | str, *, backup: bool = False
) -> dict[str, Any]:
    """删除凭据文件里的账户授权记录，只保留 API Key 与本地连接记录。

    :param path: ``.credentials.yaml`` 路径；不存在返回空结果（不抛异常）
    :param backup: 写回前是否留一份 ``<name>.bak``（默认不留，避免账户痕迹残留）
    :return: ``{path, removed_records, removed_refs, kept, changed, backup, error}``
        —— 只含条目**名字**，不含任何值
    :raises CredentialCleanupError: 写盘失败（读失败/坏文件只返回 ``error``，不写盘）
    """
    target = Path(path).expanduser()
    if not target.is_file():
        return _empty_result(target)
    try:
        text = _read_text(target)
    except (OSError, UnicodeDecodeError) as exc:
        logger.warning("读取凭据文件失败：%s（%s）", target, type(exc).__name__)
        return _empty_result(target, error="unreadable")

    lines = text.splitlines()
    data = _safe_load(text)
    removed_records, removed_refs = _account_keys(data, lines)
    if not removed_records and not removed_refs:
        records, refs = _scan_credential_names(lines)
        return {
            **_empty_result(target),
            "kept": [*refs, *records],
        }

    new_lines, removed_records = _remove_keys(lines, RECORD_SECTION, set(removed_records))
    new_lines, removed_refs = _remove_keys(new_lines, REFS_SECTION, set(removed_refs))
    rendered = "\n".join(new_lines)
    if text.endswith("\n"):
        rendered += "\n"

    # 语义复核：按行删除没覆盖到的（如 flow 写法）再整文件重写。
    reloaded = _safe_load(rendered) if data is not None else None
    if data is not None and reloaded is not None:
        leftover_records = [
            name
            for name in _mapping_section(reloaded, RECORD_SECTION)
            if is_account_record(name)
        ]
        leftover_refs = [
            name for name in _mapping_section(reloaded, REFS_SECTION) if is_account_ref(name)
        ]
        if leftover_records or leftover_refs:
            rewritten = _dump_with_yaml(data, removed_records=removed_records, removed_refs=removed_refs)
            if rewritten is None:
                return _empty_result(target, error="unsupported_layout")
            rendered = rewritten
            removed_records = list(dict.fromkeys([*removed_records, *leftover_records]))
            removed_refs = list(dict.fromkeys([*removed_refs, *leftover_refs]))

    backup_path: str | None = None
    if backup:
        candidate = target.with_name(target.name + BACKUP_SUFFIX)
        try:
            shutil.copy2(target, candidate)
            try:
                os.chmod(candidate, 0o600)
            except OSError:
                pass
            backup_path = str(candidate)
        except OSError as exc:
            logger.warning("备份凭据文件失败：%s（%s）", candidate, type(exc).__name__)

    _write_atomic(target, rendered)
    records_kept, refs_kept = _scan_credential_names(rendered.splitlines())
    logger.info(
        "已清除账户授权凭据：records=%d refs=%d（值不记录）",
        len(removed_records),
        len(removed_refs),
    )
    return {
        "path": str(target),
        "removed_records": sorted(set(removed_records)),
        "removed_refs": sorted(set(removed_refs)),
        "kept": [*refs_kept, *records_kept],
        "changed": True,
        "backup": backup_path,
        "error": None,
    }


# ---------------------------------------------------------------------------
# 读取（供 API 解析 key：provider.api_key → env → credentials refs）
# ---------------------------------------------------------------------------
def _scalar_value(raw: str) -> str:
    value = raw.split(" #", 1)[0].strip()
    return _unquote(value)


def read_credential_refs(path: Path | str) -> dict[str, str]:
    """读取凭据文件 ``refs`` 段（``name -> value``）；失败返回空 dict。

    只返回值给内存里的调用方（API 解析 key），不写日志、不落盘。
    """
    target = Path(path).expanduser()
    try:
        text = target.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return {}
    data = _safe_load(text)
    section = _mapping_section(data, REFS_SECTION)
    if section:
        refs: dict[str, str] = {}
        for name, value in section.items():
            if isinstance(value, (str, int, float)) and not isinstance(value, bool):
                text_value = str(value).strip()
                if text_value:
                    refs[str(name)] = text_value
        if refs:
            return refs
    # 手写解析兜底：只认单行标量。
    lines = text.splitlines()
    refs = {}
    for span in _child_spans(lines, REFS_SECTION):
        match = _KEY_RE.match(lines[span.start])
        if match is None:
            continue
        value = _scalar_value(match.group("value"))
        if value:
            refs[span.key] = value
    return refs


__all__ = [
    "RECORD_SECTION",
    "REFS_SECTION",
    "ACCOUNT_RECORD_MARKERS",
    "ACCOUNT_REF_MARKERS",
    "PROTECTED_REF_SUFFIXES",
    "BACKUP_SUFFIX",
    "CredentialCleanupError",
    "is_account_record",
    "is_account_ref",
    "purge_account_credentials",
    "read_credential_refs",
]
