"""Read-only GitLab REST client: GET only, one host, per-caller project allow-list, no redirects."""

import json
import os
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request

import certifi

GITLAB_URL = os.environ.get("GITLAB_URL", "https://gitlab.com").rstrip("/")
TIMEOUT = 30
MAX_PAGES = 10
RETRIES = 3  # on 429 (rate limit) and 5xx, waiting Retry-After (capped) or 1s, 2s, ...


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None  # a 3xx becomes an HTTPError instead of a request to another host


# Mozilla's current CA list (certifi), so TLS doesn't depend on how old the base image's ca-certificates are.
TLS = ssl.create_default_context(cafile=certifi.where())
_opener = urllib.request.build_opener(_NoRedirect, urllib.request.HTTPSHandler(context=TLS))


def check_project(project, allowed):
    """Return the URL-encoded id of a project the caller may read, or raise."""
    if project not in allowed:
        raise PermissionError(f"project '{project}' is not available to you (allowed: {', '.join(allowed)})")
    return urllib.parse.quote(project, safe="")


def get(path, **query):
    """GET one page. Returns (decoded JSON, response headers)."""
    url = f"{GITLAB_URL}/api/v4/{path}"
    if query:
        url += "?" + urllib.parse.urlencode(query, doseq=True)
    request = urllib.request.Request(url, method="GET", headers={"PRIVATE-TOKEN": os.environ["GITLAB_TOKEN"]})
    for attempt in range(RETRIES + 1):
        try:
            with _opener.open(request, timeout=TIMEOUT) as response:
                return json.load(response), response.headers
        except urllib.error.HTTPError as exc:
            if attempt == RETRIES or (exc.code != 429 and exc.code < 500):
                raise
            time.sleep(min(float(exc.headers.get("Retry-After") or attempt + 1), 10))


class IncompletePaginationError(RuntimeError):
    """GitLab pagination could not be completed safely (too many pages, or an invalid page/header)."""

    def __init__(self, path, fetched, next_page=None, reason="truncated_pagination"):
        self.path = path
        self.fetched = fetched
        self.next_page = next_page
        self.reason = reason
        if reason == "invalid_pagination":
            message = f"invalid GitLab pagination for {path} after {fetched} items (next page {next_page!r})"
        else:
            message = f"incomplete GitLab listing for {path}: {fetched} items fetched, more pages exist"
        super().__init__(message)


def _pages(path, stop=None, **query):
    """Fetch pages newest-first until `stop(item)` matches or GitLab has no more pages.

    Raises IncompletePaginationError when MAX_PAGES is reached with pages still left, or when GitLab
    returns an invalid page or X-Next-Page header: silently returning a prefix would make the caller
    treat partial data as complete. Non-list pages raise ValueError.
    """
    items, page = [], 1
    while page and page <= MAX_PAGES:
        data, headers = get(path, per_page=100, page=page, **query)
        if not isinstance(data, list):
            raise ValueError(f"GitLab returned an invalid page for {path}")
        items.extend(data)
        if stop is not None and any(stop(item) for item in data):
            return items
        raw_next = headers.get("X-Next-Page") if hasattr(headers, "get") else None
        if raw_next in (None, ""):
            page = 0
            break
        try:
            next_page = int(raw_next)
        except (TypeError, ValueError):
            raise IncompletePaginationError(path, len(items), raw_next, reason="invalid_pagination") from None
        if next_page == 0:
            page = 0
            break
        if next_page < 0 or next_page <= page:
            raise IncompletePaginationError(path, len(items), next_page, reason="invalid_pagination")
        page = next_page
    if page:
        raise IncompletePaginationError(path, len(items), page)
    return items


def get_all(path, **query):
    """GET every page, or raise IncompletePaginationError instead of returning a partial listing."""
    return _pages(path, **query)


def get_recent(path, stop, **query):
    """GET newest-first pages until `stop(item)` matches on a page, or raise if that needs too many pages.

    The caller's query must sort newest-first; items at/after the stop boundary may be included for the caller
    to filter. This reads only the pages needed for the requested time window.
    """
    return _pages(path, stop=stop, **query)


def mr_path(project, iid, allowed):
    return f"projects/{check_project(project, allowed)}/merge_requests/{int(iid)}"
