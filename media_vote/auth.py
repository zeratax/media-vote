"""Sign-in, behind one narrow interface so another identity source (forward auth, OIDC) can
replace this module without touching the web app:

    SignIn.password(username, password) -> Identity        (raises AuthFailed)
    SignIn.quick_connect_start() -> (code, secret, device_id)
    SignIn.quick_connect_poll(secret, device_id) -> Identity | None   (None: not approved yet)
    SignIn.logout(identity_token, device_id)

An Identity carries the Jellyfin user id (every stored per-user row is keyed by it, never by the
name), the display name, whether the user is an admin of this app (listed in `admin_users` AND a
Jellyfin administrator), and the user's own Jellyfin token, which the web uses for everything it
does in Jellyfin on that user's behalf.
"""

from __future__ import annotations

import secrets
from dataclasses import dataclass

from .clients import Jellyfin
from .model import norm_id
from .snapshot import is_privileged
from .http import HttpError


class AuthFailed(Exception):
    pass


@dataclass
class Identity:
    user_id: str
    name: str
    is_admin: bool
    token: str
    device_id: str
    # Jellyfin admin or allowed to delete content: the web must not keep this user's token.
    privileged: bool = False


def new_device_id() -> str:
    # One Jellyfin device per sign-in: Jellyfin replaces a device's token on every new login, and
    # the jobs can revoke exactly this sign-in later (DELETE /Devices?id=; jobs.DEVICE_RE).
    return "media-vote-" + secrets.token_hex(12)


class SignIn:
    def __init__(self, jellyfin_url: str, admin_users: list[str]):
        self.url = jellyfin_url
        self.admin_users = {a.lower() for a in admin_users}

    def _client(self, device_id: str, token: str | None = None) -> Jellyfin:
        return Jellyfin(self.url, token=token, device_id=device_id, allow_write=True, timeout=20)

    def _identity(self, res: dict, device_id: str) -> Identity:
        user = res.get("User") or {}
        token = res.get("AccessToken")
        if not token or not user.get("Id"):
            raise AuthFailed("no token")
        name = user.get("Name") or ""
        policy = user.get("Policy") or {}
        is_admin = name.lower() in self.admin_users and bool(policy.get("IsAdministrator"))
        return Identity(norm_id(user["Id"]), name, is_admin, token, device_id, privileged=is_privileged(policy))

    def password(self, username: str, password: str) -> Identity:
        device_id = new_device_id()
        try:
            res = self._client(device_id).authenticate_by_name(username, password)
        except HttpError as e:
            raise AuthFailed(str(e.status)) from e
        return self._identity(res, device_id)

    def quick_connect_start(self) -> tuple[str, str, str]:
        device_id = new_device_id()
        try:
            res = self._client(device_id).qc_initiate()
        except HttpError as e:
            raise AuthFailed(str(e.status)) from e
        return str(res["Code"]), str(res["Secret"]), device_id

    def quick_connect_poll(self, secret: str, device_id: str) -> Identity | None:
        c = self._client(device_id)
        try:
            state = c.qc_state(secret)
        except HttpError as e:
            raise AuthFailed(str(e.status)) from e
        if not state.get("Authenticated"):
            return None
        try:
            res = c.qc_authenticate(secret)
        except HttpError as e:
            raise AuthFailed(str(e.status)) from e
        return self._identity(res, device_id)

    def logout(self, token: str, device_id: str) -> None:
        try:
            self._client(device_id, token).logout()
        except HttpError:
            pass
