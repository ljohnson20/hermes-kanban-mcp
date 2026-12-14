"""Thin async HTTP client for the Hermes Kanban dashboard plugin API.

All routes live under ``{base_url}/api/plugins/kanban`` (see
``plugins/kanban/dashboard/plugin_api.py`` in hermes-agent). Every ``/api/``
route is gated by the dashboard auth middleware, which accepts the deployment
session token (``HERMES_DASHBOARD_SESSION_TOKEN``) as ``Authorization: Bearer``.
"""

from __future__ import annotations

from typing import Any, Optional

import httpx

API_PREFIX = "/api/plugins/kanban"


class HermesError(Exception):
    """A non-2xx response (or transport failure) from Hermes, with its ``detail``."""

    def __init__(self, status: Optional[int], detail: str):
        self.status = status
        self.detail = detail
        prefix = f"Hermes returned {status}" if status is not None else "Hermes request failed"
        super().__init__(f"{prefix}: {detail}")


class HermesClient:
    def __init__(
        self,
        base_url: str,
        token: Optional[str] = None,
        default_board: Optional[str] = None,
        timeout: float = 30.0,
        transport: Optional[httpx.AsyncBaseTransport] = None,
    ):
        if not base_url:
            raise ValueError("Hermes base URL is required (set HERMES_URL or pass --hermes-url)")
        # Keep any path prefix the operator mounted Hermes under (e.g. behind a reverse proxy).
        self.base_url = base_url.rstrip("/")
        self.default_board = default_board or None
        headers = {"Accept": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        self._http = httpx.AsyncClient(
            base_url=self.base_url + API_PREFIX,
            headers=headers,
            timeout=timeout,
            transport=transport,
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    # --- plumbing ---------------------------------------------------------

    def _params(self, board: Optional[str], **extra: Any) -> dict[str, Any]:
        params = {k: v for k, v in extra.items() if v is not None}
        b = board or self.default_board
        if b:
            params["board"] = b
        return params

    async def _request(self, method: str, path: str, *, board: Optional[str] = None,
                       params: Optional[dict[str, Any]] = None, json: Any = None) -> Any:
        try:
            resp = await self._http.request(method, path, params=self._params(board, **(params or {})), json=json)
        except httpx.HTTPError as exc:
            raise HermesError(None, f"{type(exc).__name__}: {exc}") from exc
        if resp.status_code >= 400:
            detail: Any
            try:
                detail = resp.json().get("detail", resp.text)
            except Exception:
                detail = resp.text
            if not isinstance(detail, str):
                detail = str(detail)
            raise HermesError(resp.status_code, detail or resp.reason_phrase)
        try:
            return resp.json()
        except ValueError as exc:
            raise HermesError(resp.status_code, f"non-JSON response: {resp.text[:200]}") from exc

    # --- endpoints --------------------------------------------------------

    async def get_board(self, *, board: Optional[str] = None, tenant: Optional[str] = None,
                        include_archived: bool = False) -> dict[str, Any]:
        """``GET /board`` — full board grouped by status column."""
        params: dict[str, Any] = {"tenant": tenant}
        if include_archived:
            params["include_archived"] = "true"
        return await self._request("GET", "/board", board=board, params=params)

    async def get_task(self, task_id: str, *, board: Optional[str] = None) -> dict[str, Any]:
        """``GET /tasks/{id}`` — task, comments, events, attachments, links, runs."""
        return await self._request("GET", f"/tasks/{_seg(task_id)}", board=board)

    async def create_task(self, payload: dict[str, Any], *, board: Optional[str] = None) -> dict[str, Any]:
        """``POST /tasks``."""
        return await self._request("POST", "/tasks", board=board, json=payload)

    async def add_comment(self, task_id: str, body: str, author: Optional[str] = None, *,
                          board: Optional[str] = None) -> dict[str, Any]:
        """``POST /tasks/{id}/comments``."""
        payload: dict[str, Any] = {"body": body}
        if author:
            payload["author"] = author
        return await self._request("POST", f"/tasks/{_seg(task_id)}/comments", board=board, json=payload)

    async def patch_task(self, task_id: str, payload: dict[str, Any], *,
                         board: Optional[str] = None) -> dict[str, Any]:
        """``PATCH /tasks/{id}``."""
        return await self._request("PATCH", f"/tasks/{_seg(task_id)}", board=board, json=payload)


def _seg(value: str) -> str:
    """Encode a path segment so an id can never escape its route."""
    from urllib.parse import quote

    value = (value or "").strip()
    if not value:
        raise HermesError(None, "task_id is required")
    return quote(value, safe="")
