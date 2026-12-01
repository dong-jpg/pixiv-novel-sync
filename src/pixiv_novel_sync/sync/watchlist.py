from __future__ import annotations

from .utils import positive_pixiv_id


def _count(value):
    if isinstance(value, str) and value.isascii() and value.isdecimal():
        value = int(value)
    if type(value) is not int or not 0 <= value <= 10000:
        raise ValueError("追更清单计数无效")
    return value


def read_watchlist_page(payload):
    if not isinstance(payload, dict) or payload.get("error") is not False:
        raise ValueError("追更清单返回错误页")
    body = payload.get("body")
    page = body.get("page") if isinstance(body, dict) else None
    if not isinstance(page, dict):
        raise ValueError("追更清单缺少分页状态")
    total, pages = _count(page.get("total")), _count(page.get("maxPage"))
    identifiers = page.get("watchedSeriesIds")
    if not isinstance(identifiers, list):
        raise ValueError("追更清单缺少系列列表")
    identifiers = [positive_pixiv_id(value) for value in identifiers]
    if len(set(identifiers)) != len(identifiers) or (total and (not identifiers or not pages)):
        raise ValueError("追更清单不完整或重复")
    if not total and (identifiers or pages > 1):
        raise ValueError("空追更清单分页不一致")
    thumbnails = body.get("thumbnails") or {}
    covers = thumbnails.get("novelSeries") if isinstance(thumbnails, dict) else None
    return identifiers, total, max(1, pages), covers if isinstance(covers, dict) else {}


def fetch_watchlist(settings, get, refresh_cookie, wait, check_cancel):
    if not settings.web_cookie:
        return None
    headers = {"User-Agent": "Mozilla/5.0", "Accept": "application/json",
               "Referer": "https://www.pixiv.net/following/watchlist/novels", "Cookie": settings.web_cookie}
    proxies = {"http": settings.proxy, "https": settings.proxy} if settings.proxy else None
    result, seen = [], set()
    expected_total = expected_pages = None
    page_number, renewed = 1, False
    while expected_pages is None or page_number <= expected_pages:
        check_cancel()
        wait()
        response = get(f"https://www.pixiv.net/ajax/watch_list/novel?p={page_number}&lang=zh",
                       headers=headers, proxies=proxies, timeout=settings.timeout, verify=settings.verify_ssl)
        if response.status_code in (401, 403) and not renewed:
            renewed = True
            cookie = refresh_cookie()
            if cookie:
                headers["Cookie"] = cookie
                continue
        check_cancel()
        if response.status_code != 200:
            raise ValueError("追更清单请求失败")
        identifiers, total, pages, covers = read_watchlist_page(response.json())
        if expected_total is None:
            expected_total, expected_pages = total, pages
        if total != expected_total or pages != expected_pages or seen.intersection(identifiers):
            raise ValueError("追更清单在分页期间发生变化")
        seen.update(identifiers)
        if len(seen) > total:
            raise ValueError("追更清单超过声明总数")
        result.extend({"series_id": str(identity), "cover_url": covers.get(str(identity), "")}
                      for identity in identifiers)
        page_number += 1
    if len(seen) != expected_total:
        raise ValueError("追更清单数量不完整")
    check_cancel()
    return result
