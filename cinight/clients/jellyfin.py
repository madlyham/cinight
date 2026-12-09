from __future__ import annotations

from typing import Any

import httpx


EMBY_AUTH_HEADER = (
    'MediaBrowser Client="Cinight", Device="CinightWeb", DeviceId="cinight-web", Version="0.1.0"'
)


class JellyfinUnreachableError(RuntimeError):
    pass


class JellyfinAuthError(RuntimeError):
    pass


class JellyfinClient:
    def __init__(self, base_url: str, api_key: str, http: httpx.AsyncClient) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.http = http

    def _service_headers(self) -> dict[str, str]:
        return {
            "Authorization": f'MediaBrowser Token="{self.api_key}"',
            "Accept": "application/json",
        }

    async def authenticate_user(self, username: str, password: str) -> dict[str, Any]:
        try:
            resp = await self.http.post(
                f"{self.base_url}/Users/AuthenticateByName",
                json={"Username": username, "Pw": password},
                headers={"Authorization": EMBY_AUTH_HEADER, "Accept": "application/json"},
                timeout=10.0,
            )
        except httpx.HTTPError as exc:
            raise JellyfinUnreachableError(f"Jellyfin unreachable: {exc}") from exc

        if resp.status_code in (400, 401, 403):
            raise JellyfinAuthError("Invalid Jellyfin username or password")
        if resp.status_code >= 500:
            raise JellyfinUnreachableError(f"Jellyfin returned {resp.status_code}")
        resp.raise_for_status()
        data = resp.json()

        # Immediately revoke the temporary Jellyfin device session so sessions never accumulate
        temp_token = data.get("AccessToken")
        if temp_token:
            try:
                await self.http.post(
                    f"{self.base_url}/Sessions/Logout",
                    headers={"Authorization": f'MediaBrowser Token="{temp_token}"'},
                    timeout=5.0,
                )
            except httpx.HTTPError:
                pass

        user = data.get("User") or {}
        policy = user.get("Policy") or {}
        if policy.get("IsDisabled"):
            raise JellyfinAuthError("Jellyfin account is disabled")
        return {
            "jellyfin_user_id": str(user["Id"]),
            "username": str(user["Name"]),
            "is_admin": bool(policy.get("IsAdministrator", False)),
        }

    async def list_users(self) -> list[dict[str, Any]]:
        resp = await self.http.get(
            f"{self.base_url}/Users",
            headers=self._service_headers(),
            timeout=10.0,
        )
        resp.raise_for_status()
        return resp.json()

    async def _paginated_items(self, path: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        all_items: list[dict[str, Any]] = []
        start = 0
        limit = 500
        while True:
            page_params = {**params, "StartIndex": start, "Limit": limit}
            resp = await self.http.get(
                f"{self.base_url}{path}",
                params=page_params,
                headers=self._service_headers(),
                timeout=15.0,
            )
            resp.raise_for_status()
            payload = resp.json()
            batch = payload.get("Items") or []
            all_items.extend(batch)
            total = int(payload.get("TotalRecordCount", len(all_items)))
            start += len(batch)
            if not batch or start >= total:
                break
        return all_items

    async def list_library_items(self, item_type: str, fields: str) -> list[dict[str, Any]]:
        return await self._paginated_items(
            "/Items",
            {"Recursive": "true", "IncludeItemTypes": item_type, "Fields": fields},
        )

    async def list_user_watch_items(self, jellyfin_user_id: str) -> list[dict[str, Any]]:
        return await self._paginated_items(
            f"/Users/{jellyfin_user_id}/Items",
            {
                "Recursive": "true",
                "IncludeItemTypes": "Movie,Episode",
                "Fields": "ProviderIds,UserData,RunTimeTicks",
            },
        )
