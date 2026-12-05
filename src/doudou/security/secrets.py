"""Secret loading and redaction helpers."""

from __future__ import annotations

import re
from typing import Any

#: 与密钥相关的字段名模式。命中后其值在日志与 ``config show`` 中被打码。
_SENSITIVE_NAME = re.compile(
    r"(?:api[_-]?key|apikey|secret|token|password|passwd|credential|authorization|(?:^|_)key$)",
    re.IGNORECASE,
)

MASK = "********"

_URL_CREDENTIALS = re.compile(
    r"(?P<scheme>[a-zA-Z][\w+.-]*://)(?P<user>[^:/@\s]+):(?P<password>[^@/\s]+)@"
)


def is_sensitive(name: str) -> bool:
    """字段名是否属于敏感字段。"""
    return bool(_SENSITIVE_NAME.search(name))


def mask(value: str, *, keep: int = 4) -> str:
    """保留首尾少量字符用于辨认，其余打码。"""
    if not value:
        return ""
    if len(value) <= keep + 2:
        return MASK
    return f"{value[:keep]}{MASK}"


def redact(value: Any, *, keep: int = 4) -> Any:
    """递归打码字典/列表中的敏感字段值。

    非敏感字段原样保留，方便排查配置问题。敏感字段如果是字典/列表
    （例如 ``model.api_keys``），里面的字符串值也全部打码，只保留键名。
    """
    if isinstance(value, dict):
        return {
            key: (
                _redact_tree(item, keep=keep) if is_sensitive(str(key)) else redact(item, keep=keep)
            )
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [redact(item, keep=keep) for item in value]
    if isinstance(value, str):
        return _URL_CREDENTIALS.sub(rf"\g<scheme>\g<user>:{MASK}@", value)
    return value


def _redact_tree(value: Any, *, keep: int) -> Any:
    """把敏感字段下的所有字符串都打码。"""
    if isinstance(value, str):
        return mask(value, keep=keep) if keep else MASK
    if isinstance(value, dict):
        return {key: _redact_tree(item, keep=keep) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_redact_tree(item, keep=keep) for item in value]
    return value


__all__ = ["MASK", "is_sensitive", "mask", "redact"]
