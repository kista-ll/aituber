import json
import msvcrt
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

import requests


class TwitchAuthorizationError(Exception):
    pass


class TwitchOAuthUnavailable(Exception):
    pass


class TwitchTokens:
    def __init__(self, config, path):
        self.path = Path(path)
        self.client_id = getattr(config, "TWITCH_CLIENT_ID", "").strip()
        self.login = config.TWITCH_BOT_USERNAME.strip().lower()
        self.access_token = getattr(config, "TWITCH_ACCESS_TOKEN", "").strip().removeprefix("oauth:")
        self.refresh_token = getattr(config, "TWITCH_REFRESH_TOKEN", "").strip()

    def _load(self):
        if not self.path.exists():
            return
        try:
            record = json.loads(self.path.read_text(encoding="utf-8"))
            if record["client_id"] == self.client_id and record["login"] == self.login:
                access, refresh = record["access_token"], record["refresh_token"]
                if not isinstance(access, str) or not access or not isinstance(refresh, str) or not refresh:
                    raise ValueError
                self.access_token, self.refresh_token = access, refresh
        except (OSError, ValueError, TypeError, KeyError):
            raise TwitchAuthorizationError("Cannot read the local OAuth token file.") from None

    def _save(self, access, refresh):
        temp_path = None
        try:
            with NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=self.path.parent,
                prefix=".twitch-oauth-", suffix=".tmp", delete=False,
            ) as stream:
                temp_path = Path(stream.name)
                json.dump(dict(client_id=self.client_id, login=self.login,
                               access_token=access, refresh_token=refresh), stream)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp_path, self.path)
        finally:
            if temp_path is not None:
                temp_path.unlink(missing_ok=True)

    def _validate(self):
        if not self.access_token:
            return False
        try:
            response = requests.get(
                "https://id.twitch.tv/oauth2/validate",
                headers={"Authorization": "OAuth " + self.access_token},
                timeout=10, allow_redirects=False,
            )
            if response.status_code == 401:
                return False
            if response.status_code != 200:
                raise TwitchOAuthUnavailable(f"Token validation HTTP {response.status_code}")
            info = response.json()
        except (requests.RequestException, ValueError):
            raise TwitchOAuthUnavailable("Token validation unavailable") from None
        if str(info.get("login", "")).lower() != self.login:
            raise TwitchAuthorizationError("The token belongs to a different Twitch login.")
        if "chat:read" not in (info.get("scopes") or []):
            raise TwitchAuthorizationError("The token lacks chat:read.")
        if self.client_id and (self.refresh_token or self.path.exists()) and info.get("client_id") != self.client_id:
            raise TwitchAuthorizationError("The token belongs to a different Twitch Client ID.")
        return True

    def _refresh(self):
        try:
            response = requests.post(
                "https://id.twitch.tv/oauth2/token",
                data=dict(grant_type="refresh_token", client_id=self.client_id,
                          refresh_token=self.refresh_token),
                timeout=10, allow_redirects=False,
            )
            if response.status_code in (400, 401, 403):
                raise TwitchAuthorizationError("Twitch rejected the refresh token.")
            if response.status_code != 200:
                raise TwitchOAuthUnavailable(f"Token refresh HTTP {response.status_code}")
            tokens = response.json()
            access, refresh = tokens["access_token"], tokens["refresh_token"]
            if not isinstance(access, str) or not access or not isinstance(refresh, str) or not refresh:
                raise ValueError
        except (requests.RequestException, ValueError, TypeError, KeyError):
            raise TwitchOAuthUnavailable("Token refresh unavailable") from None
        self.access_token, self.refresh_token = access, refresh
        try:
            self._save(access, refresh)
        except OSError:
            raise TwitchAuthorizationError("Could not save the rotated refresh token.") from None

    def valid_access_token(self):
        self._load()
        if self._validate():
            return self.access_token
        if not self.client_id or not self.refresh_token:
            raise TwitchAuthorizationError("Configure a valid token or set TWITCH_CLIENT_ID and TWITCH_REFRESH_TOKEN.")
        try:
            with self.path.with_suffix(".lock").open("a+b") as lock:
                lock.seek(0)
                try:
                    msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                except OSError:
                    raise TwitchOAuthUnavailable("Another process is updating the Twitch token") from None
                try:
                    previous_access = self.access_token
                    self._load()
                    if self.access_token != previous_access and self._validate():
                        return self.access_token
                    self._refresh()
                    if not self._validate():
                        raise TwitchAuthorizationError("The refreshed access token is invalid.")
                    return self.access_token
                finally:
                    lock.seek(0)
                    msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
        except OSError:
            raise TwitchAuthorizationError("Could not access the local OAuth token lock.") from None
