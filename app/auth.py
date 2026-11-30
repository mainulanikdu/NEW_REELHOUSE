"""Supabase GoTrue Auth client (100% free tier, zero extra SDK dependencies)."""
import hashlib
import threading
import time
from typing import Any, Dict, Optional, Tuple

import httpx


class AuthError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


def _extract_error(res: httpx.Response) -> str:
    try:
        data = res.json()
    except ValueError:
        return res.text.strip()[:240] or f"Authentication failed (HTTP {res.status_code})"
    if isinstance(data, dict):
        return (
            data.get("msg")
            or data.get("error_description")
            or data.get("message")
            or data.get("error")
            or f"Authentication failed (HTTP {res.status_code})"
        )
    return f"Authentication failed (HTTP {res.status_code})"


def _normalize_user(raw: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not isinstance(raw, dict) or not raw.get("id"):
        return None
    return {
        "id": str(raw["id"]),
        "email": str(raw.get("email") or ""),
        "created_at": raw.get("created_at"),
    }


class SupabaseAuthClient:
    """Thin client for Supabase Auth (GoTrue) with short-lived token verification caching."""

    def __init__(
        self,
        url: str,
        anon_key: str,
        timeout_s: float = 10.0,
        cache_ttl_s: float = 30.0,
    ) -> None:
        self.base_url = url.rstrip("/")
        self.anon_key = anon_key
        self.timeout_s = timeout_s
        self.cache_ttl_s = cache_ttl_s
        self._lock = threading.Lock()
        self._cache: Dict[str, Tuple[float, Dict[str, Any]]] = {}

    def _headers(self, token: Optional[str] = None) -> Dict[str, str]:
        h = {
            "apikey": self.anon_key,
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        if token:
            h["Authorization"] = f"Bearer {token}"
        return h

    def _cache_key(self, token: str) -> str:
        return hashlib.sha256(token.encode("utf-8")).hexdigest()

    def _cache_get(self, token: str) -> Optional[Dict[str, Any]]:
        key = self._cache_key(token)
        now = time.monotonic()
        with self._lock:
            entry = self._cache.get(key)
            if entry and entry[0] > now:
                return entry[1]
            if entry:
                self._cache.pop(key, None)
        return None

    def _cache_set(self, token: str, user: Dict[str, Any]) -> None:
        key = self._cache_key(token)
        now = time.monotonic()
        with self._lock:
            if len(self._cache) > 1000:
                self._cache = {k: v for k, v in self._cache.items() if v[0] > now}
            self._cache[key] = (now + self.cache_ttl_s, user)

    def _cache_evict(self, token: str) -> None:
        if not token:
            return
        key = self._cache_key(token)
        with self._lock:
            self._cache.pop(key, None)

    async def signup(self, email: str, password: str) -> Dict[str, Any]:
        try:
            async with httpx.AsyncClient(timeout=self.timeout_s) as client:
                res = await client.post(
                    f"{self.base_url}/auth/v1/signup",
                    headers=self._headers(),
                    json={"email": email, "password": password},
                )
        except httpx.HTTPError as exc:
            raise AuthError(502, "auth_unavailable", f"Could not reach authentication service: {exc}") from exc
        if res.status_code >= 400:
            status = 400 if res.status_code < 500 else 502
            raise AuthError(status, "signup_failed", _extract_error(res))
        data = res.json()
        access_token = data.get("access_token") or ""
        refresh_token = data.get("refresh_token") or ""
        user = _normalize_user(data.get("user") or data)
        if access_token and user:
            self._cache_set(access_token, user)
        return {
            "user": user,
            "access_token": access_token,
            "refresh_token": refresh_token,
            "expires_in": int(data.get("expires_in") or 3600),
            "needs_email_confirmation": not bool(access_token),
        }

    async def login(self, email: str, password: str) -> Dict[str, Any]:
        try:
            async with httpx.AsyncClient(timeout=self.timeout_s) as client:
                res = await client.post(
                    f"{self.base_url}/auth/v1/token",
                    params={"grant_type": "password"},
                    headers=self._headers(),
                    json={"email": email, "password": password},
                )
        except httpx.HTTPError as exc:
            raise AuthError(502, "auth_unavailable", f"Could not reach authentication service: {exc}") from exc
        if res.status_code >= 400:
            status = 401 if res.status_code in (400, 401) else 502
            raise AuthError(status, "invalid_credentials", _extract_error(res))
        data = res.json()
        access_token = data.get("access_token") or ""
        refresh_token = data.get("refresh_token") or ""
        user = _normalize_user(data.get("user"))
        if not access_token or not user:
            raise AuthError(502, "auth_error", "Authentication service returned an incomplete session.")
        self._cache_set(access_token, user)
        return {
            "user": user,
            "access_token": access_token,
            "refresh_token": refresh_token,
            "expires_in": int(data.get("expires_in") or 3600),
        }

    async def refresh(self, refresh_token: str) -> Dict[str, Any]:
        try:
            async with httpx.AsyncClient(timeout=self.timeout_s) as client:
                res = await client.post(
                    f"{self.base_url}/auth/v1/token",
                    params={"grant_type": "refresh_token"},
                    headers=self._headers(),
                    json={"refresh_token": refresh_token},
                )
        except httpx.HTTPError as exc:
            raise AuthError(502, "auth_unavailable", f"Could not reach authentication service: {exc}") from exc
        if res.status_code >= 400:
            raise AuthError(401, "session_expired", _extract_error(res))
        data = res.json()
        access_token = data.get("access_token") or ""
        new_refresh = data.get("refresh_token") or refresh_token
        user = _normalize_user(data.get("user"))
        if not access_token or not user:
            raise AuthError(401, "session_expired", "Could not refresh session.")
        self._cache_set(access_token, user)
        return {
            "user": user,
            "access_token": access_token,
            "refresh_token": new_refresh,
            "expires_in": int(data.get("expires_in") or 3600),
        }

    async def verify_token(self, access_token: str) -> Optional[Dict[str, Any]]:
        if not access_token:
            return None
        cached = self._cache_get(access_token)
        if cached is not None:
            return cached
        try:
            async with httpx.AsyncClient(timeout=self.timeout_s) as client:
                res = await client.get(
                    f"{self.base_url}/auth/v1/user",
                    headers=self._headers(access_token),
                )
        except httpx.HTTPError:
            return None
        if res.status_code != 200:
            return None
        user = _normalize_user(res.json())
        if user is not None:
            self._cache_set(access_token, user)
        return user

    async def logout(self, access_token: str) -> None:
        self._cache_evict(access_token)
        if not access_token:
            return
        try:
            async with httpx.AsyncClient(timeout=self.timeout_s) as client:
                await client.post(
                    f"{self.base_url}/auth/v1/logout",
                    headers=self._headers(access_token),
                )
        except httpx.HTTPError:
            pass
