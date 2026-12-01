from __future__ import annotations

from types import SimpleNamespace

from .utils import positive_pixiv_id, response_is_pixiv_error_page


def field(value, name, default=None):
    return value.get(name, default) if isinstance(value, dict) else getattr(value, name, default)


def required_field(value, name):
    if isinstance(value, dict):
        if name not in value:
            raise ValueError(f"上游响应缺少 {name}")
        return value[name]
    sentinel = object()
    result = getattr(value, name, sentinel)
    if result is sentinel:
        raise ValueError(f"上游响应缺少 {name}")
    return result


def read_list_page(response, name, *, identity=lambda item: field(item, "id")):
    if response_is_pixiv_error_page(response):
        raise ValueError("上游返回错误页")
    items = required_field(response, name)
    next_url = required_field(response, "next_url")
    if not isinstance(items, (list, tuple)):
        raise ValueError("上游列表格式无效")
    identifiers = [positive_pixiv_id(identity(item)) for item in items]
    if len(set(identifiers)) != len(identifiers):
        raise ValueError("上游列表包含重复 ID")
    if next_url is not None and (not items or not isinstance(next_url, str) or not next_url):
        raise ValueError("上游分页状态无效")
    return items, identifiers, next_url


def as_object(value):
    return SimpleNamespace(**value) if isinstance(value, dict) else value
