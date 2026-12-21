"""Utility functions for sync operations.

This module contains helper functions extracted from sync_engine.py for better
code organization and reusability.
"""

from __future__ import annotations

import hashlib
import logging
import re
from functools import wraps
from pathlib import Path
from typing import Any, Callable, TypeVar
from urllib.parse import urlparse

from ..rate_limiter import cancellable_sleep

logger = logging.getLogger(__name__)

T = TypeVar('T')

# 明确的限流标志：完整 token，避免 "rate" 子串误匹配 moderate/generate 等词
_RATE_LIMIT_TOKENS = ("rate limit", "rate-limit", "ratelimit", "too many requests", "429")
_RATE_LIMIT_MESSAGE = re.compile(r"\brate[ _-]?limit(?:ed|ing)?\b|\btoo many requests\b|\bhttp(?:/\d[.\d]*)?[: ]+429\b|^\s*429\b", re.I)

# 重试补丁覆盖的 pixivpy 方法名单。sync_engine 的六方法之外，状态检查还用到
# user_detail——名单收在这里供各调用点共享，新增 API 调用时记得登记
# （tests/test_retry_coverage.py 断言 src 里的 api.xxx( 调用点都在名单或豁免表里）。
RETRY_PATCHED_METHODS = (
    "user_bookmarks_novel",
    "user_following",
    "user_novels",
    "novel_detail",
    "novel_series",
    "webview_novel",
    "user_detail",
    "novel_follow",
)


def response_is_auth_failed(value: Any) -> bool:
    from ..pixiv_fetch import _auth_failed, _parse_pixiv_error_json

    if isinstance(value, BaseException):
        return _auth_failed(_parse_pixiv_error_json(value))
    error = value.get("error") if isinstance(value, dict) else getattr(value, "error", None)
    return _auth_failed(error)


def response_is_rate_limited(value: Any) -> bool:
    from ..pixiv_fetch import _parse_pixiv_error_json

    if isinstance(value, BaseException):
        if _extract_status_code(value) == 429:
            return True
        error = _parse_pixiv_error_json(value) or str(value)
    else:
        error = value.get("error") if isinstance(value, dict) else getattr(value, "error", None)
    fields = (error.get(name) for name in ("message", "reason", "user_message")) if isinstance(error, dict) else (error,)
    return any(isinstance(field, str) and _RATE_LIMIT_MESSAGE.search(field) for field in fields)


def response_is_pixiv_error_page(result: Any) -> bool:
    """判断分页响应是否是 Pixiv 的错误对象（而非正常列表页）。

    pixivpy 被限流/鉴权失败时不抛异常，而是返回 ``{"error": {...}}`` 形态的
    JsonDict。分页代码若只看 ``getattr(result, "novels", [])``，会把错误页当成
    「空的最后一页」记为成功——A14-01 的根因。此函数只做「是不是错误页」判定，
    不区分错误类型（限流/鉴权/参数错），调用方应按失败处理。
    """
    error = None
    if isinstance(result, dict):
        error = result.get("error")
    else:
        try:
            error = getattr(result, "error", None)
        except Exception:  # pragma: no cover - 异常属性访问的兜底
            error = None
    if error is None:
        return False
    # 正常响应不会带非空 error 字段；str（如 "ok"）或 dict 都算错误页。
    # 用「error 键存在且值非 None」而非文案匹配，保持与判定器同一 fail-safe 方向。
    return not (isinstance(error, str) and not error.strip())


class _RetryCancelBinding:
    """挂在 api 实例上的取消回调槽：包装函数每次退避时现取 ``stop_requested``。

    补丁是幂等的（方法只包一次），取消回调却会随调用方变化：``jobs/services._login``
    先以无回调的状态打补丁，随后 ``BookmarkNovelSyncService`` 带着任务的取消回调
    再打一次。以前第二次因幂等判定被整体跳过，回调永远停在 None，退避退化成
    不可取消的整段 sleep（S7）。现在幂等只管「不重复包装」，回调每次都重绑到槽上。
    """

    __slots__ = ("stop_requested",)

    def __init__(self) -> None:
        self.stop_requested: Callable[[], bool] | None = None


_RETRY_BINDING_ATTR = "_pixiv_retry_cancel_binding"


def _retry_cancel_binding(api: Any) -> _RetryCancelBinding | None:
    # 用 vars() 而不是 getattr：MagicMock 之类的替身对任意属性名都会造出子对象，
    # getattr 会把它误当成已有的槽。
    try:
        binding = vars(api).get(_RETRY_BINDING_ATTR)
    except TypeError:
        binding = getattr(api, _RETRY_BINDING_ATTR, None)
    if isinstance(binding, _RetryCancelBinding):
        return binding
    binding = _RetryCancelBinding()
    try:
        setattr(api, _RETRY_BINDING_ATTR, binding)
    except (AttributeError, TypeError):
        return None
    return binding


def apply_pixiv_retry_patch(
    api: Any,
    stop_requested: Callable[[], bool] | None = None,
    max_retries: int = 3,
    base_delay: float = 5.0,
    method_names: tuple[str, ...] = RETRY_PATCHED_METHODS,
) -> None:
    """把 retry_on_pixiv_error 就地打到 api 对象上；重复调用幂等。

    sync_engine.BookmarkNovelSyncService 与 jobs/services 的各任务共用同一个
    AppPixivAPI 实例，但重试补丁以前只在 service 构造时打一次，名单外的调用点
    （状态检查的 user_detail 等）裸奔。统一从这里打：已包装的方法（检测
    ``_pixiv_retry_original`` 标记）不重复包装。

    ``stop_requested`` 每次调用都会重绑（最后一次调用为准），已包装的方法在退避时
    读取当前绑定的回调，而不是第一次打补丁时的那个。
    """
    binding = _retry_cancel_binding(api)
    if binding is not None:
        binding.stop_requested = stop_requested
    for method_name in method_names:
        if not hasattr(api, method_name):
            continue
        current = getattr(api, method_name)
        if getattr(current, "_pixiv_retry_original", None) is not None:
            continue  # 已包装过，避免叠加退避；取消回调已在上面重绑
        original = current
        if binding is not None:
            wrapped = retry_on_pixiv_error(
                max_retries=max_retries,
                base_delay=base_delay,
                resolve_stop_requested=lambda b=binding: b.stop_requested,
            )(original)
        else:
            # api 不接受新属性（极少见）：退回旧行为，回调固定在本次调用的值
            wrapped = retry_on_pixiv_error(
                max_retries=max_retries,
                base_delay=base_delay,
                stop_requested=stop_requested,
            )(original)
        renew = getattr(api, "__dict__", {}).get("_pixiv_reauthenticate")
        if renew is not None:
            wrapped = _retry_after_renewal(wrapped, renew, binding)
        wrapped._pixiv_retry_original = original
        setattr(api, method_name, wrapped)


def _retry_after_renewal(call, renew, binding):
    def check_cancel():
        if binding and binding.stop_requested and binding.stop_requested():
            raise InterruptedError("Task stopped by user")

    @wraps(call)
    def invoke(*args, **kwargs):
        check_cancel()
        try:
            result = call(*args, **kwargs)
        except InterruptedError:
            raise
        except Exception as exc:
            check_cancel()
            if not response_is_auth_failed(exc) or not renew():
                raise
        else:
            check_cancel()
            if not response_is_auth_failed(result) or not renew():
                return result
        check_cancel()
        return call(*args, **kwargs)

    return invoke


def _extract_status_code(exc: Exception) -> int | None:
    """尽力从异常对象上取 HTTP 状态码。

    pixivpy 的 PixivError 只有 reason/header/body，无状态码；
    但底层 requests 异常（HTTPError 等）带 response.status_code。
    """
    for attr in ("status_code", "status", "code"):
        value = getattr(exc, attr, None)
        if isinstance(value, int):
            return value
    response = getattr(exc, "response", None)
    if response is not None:
        value = getattr(response, "status_code", None)
        if isinstance(value, int):
            return value
    return None


def retry_on_pixiv_error(
    max_retries: int = 3,
    base_delay: float = 5.0,
    stop_requested: Callable[[], bool] | None = None,
    resolve_stop_requested: Callable[[], Callable[[], bool] | None] | None = None,
) -> Callable[[Callable[..., T]], Callable[..., T]]:
    """Pixiv API重试装饰器:捕获429/网络错误,指数退避重试。

    Args:
        max_retries: 最大重试次数(不含首次调用)
        base_delay: 基础延迟(秒),429时翻倍退避,最长60s
        stop_requested: 固定的取消回调
        resolve_stop_requested: 每次退避前调用，返回当时的取消回调（优先于
            stop_requested）；apply_pixiv_retry_patch 用它实现回调重绑
    """
    def decorator(func: Callable[..., T]) -> Callable[..., T]:
        @wraps(func)
        def wrapper(*args: Any, **kwargs: Any) -> T:
            last_exc = None
            for attempt in range(max_retries + 1):
                try:
                    return func(*args, **kwargs)
                except InterruptedError:
                    raise
                except Exception as e:
                    last_exc = e
                    # 429 或网络错误才重试
                    is_rate_limit = False
                    is_network = False
                    err_str = str(e).lower()
                    status_code = _extract_status_code(e)
                    if status_code is not None:
                        # 有明确状态码时以状态码为准
                        is_rate_limit = status_code == 429
                    elif any(token in err_str for token in _RATE_LIMIT_TOKENS):
                        is_rate_limit = True
                    if not is_rate_limit and any(k in err_str for k in ["connection", "timeout", "network", "unreachable"]):
                        is_network = True

                    if not (is_rate_limit or is_network):
                        raise  # 非重试类错误立即抛出

                    if attempt < max_retries:
                        delay = min(base_delay * (2 ** attempt), 60.0) if is_rate_limit else base_delay
                        logger.warning(
                            f"{func.__name__} {'rate limited (429)' if is_rate_limit else 'network error'}, "
                            f"retry {attempt+1}/{max_retries} after {delay:.1f}s: {e}"
                        )
                        current_stop = (
                            resolve_stop_requested() if resolve_stop_requested is not None else stop_requested
                        )
                        cancellable_sleep(delay, current_stop)
                    else:
                        logger.error(f"{func.__name__} failed after {max_retries} retries: {e}")

            raise last_exc  # type: ignore
        return wrapper
    return decorator


def positive_pixiv_id(value: Any) -> int:
    if isinstance(value, str) and value.isascii() and value.isdecimal() and len(value) <= 19:
        value = int(value)
    if type(value) is not int or not 0 < value < 2**63:
        raise ValueError("无效的 Pixiv ID 或游标")
    return value


def next_user_page_query(api: Any, next_url: str | None, current: dict[str, Any]) -> dict[str, Any] | None:
    if next_url is None:
        return None
    try:
        params = api.parse_qs(next_url)
        offset = positive_pixiv_id(params["offset"])
        same_user = positive_pixiv_id(params.get("user_id", current["user_id"])) == current["user_id"]
        same_scope = "restrict" not in current or params.get("restrict", current["restrict"]) == current["restrict"]
        if same_user and same_scope and offset > current.get("offset", 0):
            return {**current, "offset": offset}
    except (AttributeError, KeyError, TypeError, ValueError):
        pass
    raise ValueError("Invalid Pixiv user pagination cursor")


def _to_plain(value: Any) -> Any:
    """将 Pixiv API 对象转为普通 dict/list/str/int/float/bool。

    递归处理嵌套对象、列表、字典等数据结构，将所有自定义对象转换为 JSON 可序列化的类型。
    """
    if value is None:
        return None
    if isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, list):
        return [_to_plain(item) for item in value]
    if isinstance(value, tuple):
        return [_to_plain(item) for item in value]
    if isinstance(value, dict):
        return {str(key): _to_plain(item) for key, item in value.items()}
    if hasattr(value, "__dict__"):
        return {str(key): _to_plain(item) for key, item in vars(value).items() if not key.startswith("_")}
    return str(value)


def asset_filename(url: str) -> str:
    suffix = Path(_filename_from_url(url)).suffix.lower()
    if not re.fullmatch(r'\.[a-z0-9]{1,10}', suffix):
        suffix = '.bin'
    return 'url-' + hashlib.sha256(url.encode('utf-8')).hexdigest()[:32] + suffix


def recorded_asset_filename(url: str, stored_path: str | Path) -> str:
    name = Path(str(stored_path).replace('\\', '/')).name
    if name.startswith('url-') and name == asset_filename(url):
        return name
    return _filename_from_url(url)


def _filename_from_url(url: str) -> str:
    """从 URL 中提取文件名，用于保存下载的资源。"""
    path = urlparse(url).path
    name = Path(path).name
    # L8: Path("/foo/..").name == ".."，直接落盘会造成一级目录穿越；
    # 纯 . / .. 以及夹带分隔符的名字一律回退到安全默认名。
    if name in ("", ".", "..") or "/" in name or "\\" in name:
        return "asset.bin"
    return name


def _empty_stats() -> dict[str, int]:
    """创建空的统计字典"""
    return {
        "users": 0,
        "novels": 0,
        "texts_updated": 0,
        "assets_downloaded": 0,
        "failed": 0,
        "skipped": 0,
        "following_users_scanned": 0,
    }


def _merge_stats(stats: dict[str, int], counters: dict[str, int]) -> None:
    """合并统计计数"""
    for key, value in counters.items():
        stats[key] = stats.get(key, 0) + value

