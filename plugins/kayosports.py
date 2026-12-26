from __future__ import annotations

import base64
import random
import re
import secrets
import uuid
from datetime import datetime, timezone
from hashlib import sha256
from time import time
from typing import ClassVar

import urllib3
from requests.adapters import HTTPAdapter
from streamlink.logger import getLogger
from streamlink.plugin import Plugin, PluginError, pluginargument, pluginmatcher
from streamlink.plugin.api import validate


log = getLogger(__name__)

# Avoid rejection by WAF
# Credit: https://github.com/matthuisman/slyguy.addons
_SSL_CIPHERS = [
    "ECDHE-ECDSA-AES128-GCM-SHA256",
    "ECDHE-ECDSA-AES256-GCM-SHA384",
    "ECDHE-ECDSA-CHACHA20-POLY1305",
    "ECDHE-RSA-AES128-GCM-SHA256",
    "ECDHE-RSA-AES256-GCM-SHA384",
    "ECDHE-RSA-CHACHA20-POLY1305",
    "ECDHE-ECDSA-AES128-SHA",
    "ECDHE-ECDSA-AES256-SHA",
    "ECDHE-RSA-AES128-SHA",
    "ECDHE-RSA-AES256-SHA",
    "AES128-GCM-SHA256",
    "AES256-GCM-SHA384",
    "AES128-SHA",
    "AES256-SHA",
]
random.shuffle(_SSL_CIPHERS)
_SSL_CIPHERS = ":".join(_SSL_CIPHERS) + "@SECLEVEL=0"

_SSL_OPTIONS = (
    urllib3.util.ssl_.OP_NO_SSLv2
    | urllib3.util.ssl_.OP_NO_SSLv3
    | urllib3.util.ssl_.OP_NO_COMPRESSION
    | urllib3.util.ssl_.OP_NO_TICKET
)


class KayoSportsAdapter(HTTPAdapter):
    def init_poolmanager(self, *args, **kwargs):
        kwargs["ssl_context"] = urllib3.util.ssl_.create_urllib3_context(
            ciphers=_SSL_CIPHERS,
            options=_SSL_OPTIONS,
        )
        return super().init_poolmanager(*args, **kwargs)


@pluginmatcher(
    name="kayosports",
    pattern=re.compile(r"https?://(?:www\.)?kayosports\.com\.au(?:[/?#]|$)", re.IGNORECASE),
)
@pluginargument(
    "username",
    metavar="EMAIL",
    sensitive=True,
    help="Kayo Sports account email address.",
)
@pluginargument(
    "password",
    metavar="PASSWORD",
    sensitive=True,
    help="Kayo Sports account password.",
)
@pluginargument(
    "profile",
    metavar="NAME_OR_ID",
    help="Kayo Sports profile name or ID. Defaults to the sole profile or the root profile.",
)
class KayoSports(Plugin):
    _BASE_URL = "https://kayosports.com.au"
    _AUTH_URL = "https://authentication-prod.ar.indazn.com"
    _SIGN_IN_URL = f"{_AUTH_URL}/v5/SignIn"
    _USER_PROFILE_URL = "https://user-profile.ar.indazn.com/v4/UserProfile"
    _SWITCH_PROFILE_URL = f"{_AUTH_URL}/v1/SwitchProfile"
    _REFRESH_URL = "https://ott-authz-bff-prod.ar.indazn.com/v5/RefreshAccessToken"

    _BRAND = "kayo"
    _USER_AGENT = "Dalvik/2.1.0 (Linux; U; Android 12; SHIELD Android TV Build/SR1A.211012.001)"
    _HEADERS: ClassVar[dict[str, str]] = {
        "Origin": _BASE_URL,
        "User-Agent": _USER_AGENT,
        "x-brand": _BRAND,
    }

    _CACHE_EXPIRES_AT = datetime.max.replace(tzinfo=timezone.utc)
    _REFRESH_MARGIN = 300

    _UUID_REGEX = re.compile(
        r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
        re.IGNORECASE,
    )

    _JWT_SCHEMA = validate.all(
        validate.regex(
            re.compile(r"[A-Za-z0-9_-]+\.(?P<payload>[A-Za-z0-9_-]+)\.[A-Za-z0-9_-]+"),
            method="fullmatch",
        ),
        validate.get("payload"),
        lambda payload: len(payload) % 4 != 1,
        validate.transform(lambda payload: base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4))),
        validate.parse_json(),
        {
            "user": validate.all(str, validate.regex(_UUID_REGEX, method="fullmatch"), validate.get(0)),
            "exp": int,
            validate.optional("profileId"): validate.any(None, str),
            validate.optional("productStatus"): validate.any(None, {
                validate.optional("KAYO"): str,
            }),
        },
    )

    _TOKEN_SCHEMA = validate.all(
        str,
        validate.union((str, _JWT_SCHEMA)),
    )

    _AUTH_SCHEMA = validate.Schema(
        validate.parse_json(),
        validate.get("AuthToken"),
        {
            "Token": _TOKEN_SCHEMA,
            validate.optional("TokenType"): "UserAccount",
            validate.optional("IsRefreshable"): bool,
        },
        validate.union_get("Token", "IsRefreshable"),
    )

    _CACHED_AUTH_SCHEMA = validate.Schema(
        {
            "account": str,
            "device_id": validate.all(
                str,
                lambda value: bool(re.fullmatch(r"[0-9a-f]{10}", value)),
            ),
            "token": _TOKEN_SCHEMA,
            "refreshable": bool,
        },
    )

    _PROFILES_SCHEMA = validate.Schema(
        validate.parse_json(),
        validate.get("profiles"),
        [dict],
        validate.filter(lambda profile: profile.get("brand") == "kayo"),
        [
            {
                "profileId": validate.all(str, lambda value: bool(value.strip())),
                validate.optional("profileName"): validate.any(None, str),
                validate.optional("isRootProfile"): bool,
            },
        ],
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.session.http.headers.update(self._HEADERS)
        self.session.http.mount("https://", KayoSportsAdapter())

    def _get_device_id(self) -> str:
        device_id = self.cache.get("device_id")
        if not isinstance(device_id, str) or not re.fullmatch(r"[0-9a-f]{10}", device_id):
            device_id = secrets.token_hex(5)

        self.cache.set("device_id", device_id, expires_at=self._CACHE_EXPIRES_AT)
        return device_id

    @staticmethod
    def _account_key(username: str) -> str:
        return sha256(username.strip().casefold().encode()).hexdigest()

    def _set_authentication(self, auth: dict) -> None:
        self.session.http.headers.update({
            "Authorization": f"Bearer {auth['token']}",
            "X-DaznId": auth["claims"]["user"],
        })

    def _clear_authentication(self) -> None:
        self.cache.set("auth", None, expires=0)

        for name in ("Authorization", "X-DaznId"):
            self.session.http.headers.pop(name, None)

    def _load_authentication(self, username: str) -> dict | None:
        cached = self.cache.get("auth")
        if cached is None:
            return None

        try:
            auth = self._CACHED_AUTH_SCHEMA.validate(cached)
        except (PluginError, ValueError):
            self._clear_authentication()
            return None

        if username and auth["account"] != self._account_key(username):
            return None

        token, claims = auth["token"]
        auth.update({
            "token": token,
            "claims": claims,
        })

        self._set_authentication(auth)
        return auth

    def _save_authentication(
            self,
            response,
            account: str,
            device_id: str,
            previous: dict | None = None,
    ) -> dict:
        (token, claims), refreshable = response

        if claims["exp"] <= time():
            raise PluginError("Kayo Sports returned an expired access token.")

        if previous and claims["user"] != previous["claims"]["user"]:
            raise PluginError("Kayo Sports returned a token for a different account.")

        status = (claims.get("productStatus") or {}).get("KAYO")
        if status is not None and not status.startswith("Active"):
            raise PluginError("The Kayo Sports subscription is inactive.")

        if refreshable is None:
            refreshable = previous["refreshable"] if previous else False

        record = {
            "account": account,
            "device_id": device_id,
            "token": token,
            "refreshable": refreshable,
        }

        self.cache.set("auth", record, expires_at=self._CACHE_EXPIRES_AT)

        auth = {**record, "claims": claims}
        self._set_authentication(auth)
        return auth

    @staticmethod
    def _http_status(error: PluginError) -> int | None:
        response = getattr(getattr(error, "err", None), "response", None)
        return response.status_code if response is not None else None

    def _refresh_authentication(self, auth: dict) -> dict | None:
        log.debug("Refreshing Kayo Sports authentication")

        try:
            response = self.session.http.post(
                self._REFRESH_URL,
                json={"DeviceId": auth["device_id"]},
                allow_redirects=False,
                schema=self._AUTH_SCHEMA,
            )
        except PluginError as error:
            if self._http_status(error) not in (400, 401):
                raise

            self._clear_authentication()
            log.debug("Kayo Sports session could not be refreshed")
            return None

        return self._save_authentication(
            response,
            auth["account"],
            auth["device_id"],
            previous=auth,
        )

    def _select_profile(self, profiles: list[dict]) -> str:
        if not profiles:
            raise PluginError("No Kayo Sports profiles were available on the account.")

        if requested := self.get_option("profile"):
            matches = [p for p in profiles if p["profileId"] == requested] or [
                p for p in profiles if (p.get("profileName") or "").casefold() == requested.casefold()
            ]
        else:
            matches = profiles if len(profiles) == 1 else [p for p in profiles if p.get("isRootProfile")]

        if len(matches) != 1:
            raise PluginError("Kayo Sports profile not found or ambiguous. Specify a unique --kayosports-profile.")

        return matches[0]["profileId"]

    def _sign_in(self, username: str, password: str | None) -> dict:
        if not username or not password:
            raise PluginError(
                "No usable Kayo Sports session. "
                "Supply --kayosports-username and --kayosports-password.",
            )

        device_id = self._get_device_id()

        log.debug("Signing in to Kayo Sports")
        response = self.session.http.post(
            self._SIGN_IN_URL,
            headers={"brand": self._BRAND.upper()},
            json={
                "Brand": self._BRAND.upper(),
                "DeviceId": device_id,
                "Email": username,
                "Password": password,
                "Platform": "web",
            },
            allow_redirects=False,
            schema=self._AUTH_SCHEMA,
        )

        return self._save_authentication(
            response,
            self._account_key(username),
            device_id,
        )

    def _ensure_authenticated(self) -> tuple[str, str, str]:
        headers = self.session.http.headers
        previous_headers = {
            name: headers.pop(name, None)
            for name in ("Authorization", "X-DaznId")
        }

        try:
            username = (self.get_option("username") or "").strip()
            password = self.get_option("password")

            auth = self._load_authentication(username)
            refreshed = False
            fresh = False

            if auth:
                expires_in = auth["claims"]["exp"] - time()

                if auth["refreshable"] and expires_in <= self._REFRESH_MARGIN:
                    auth = self._refresh_authentication(auth)
                    refreshed = auth is not None
                elif expires_in <= 0:
                    self._clear_authentication()
                    auth = None
                else:
                    log.debug("Using cached Kayo Sports authentication")

            if auth is None:
                auth = self._sign_in(username, password)
                fresh = True

            log.debug("Retrieving Kayo Sports user profiles")

            for attempt in range(2):
                try:
                    profiles = self.session.http.get(
                        self._USER_PROFILE_URL,
                        allow_redirects=False,
                        schema=self._PROFILES_SCHEMA,
                    )
                except PluginError as error:
                    if self._http_status(error) != 401:
                        raise

                    if attempt or fresh:
                        self._clear_authentication()
                        raise

                    if auth["refreshable"] and not refreshed:
                        auth = self._refresh_authentication(auth)
                    else:
                        self._clear_authentication()
                        auth = None

                    if auth is None:
                        auth = self._sign_in(username, password)
                        fresh = True
                else:
                    break

            profile_id = self._select_profile(profiles)

            if fresh or auth["claims"].get("profileId") != profile_id:
                log.debug("Selecting Kayo Sports profile")
                response = self.session.http.post(
                    self._SWITCH_PROFILE_URL,
                    headers={"X-Session-Id": str(uuid.uuid4())},
                    json={
                        "brand": self._BRAND,
                        "profileId": profile_id,
                    },
                    allow_redirects=False,
                    schema=self._AUTH_SCHEMA,
                )

                if response[0][1].get("profileId", profile_id) != profile_id:
                    raise PluginError(
                        "Kayo Sports profile token did not match the selected profile.",
                    )

                auth = self._save_authentication(
                    response,
                    auth["account"],
                    auth["device_id"],
                    previous=auth,
                )

            return auth["token"], auth["claims"]["user"], profile_id
        finally:
            for name, value in previous_headers.items():
                if value is None:
                    headers.pop(name, None)
                else:
                    headers[name] = value

    def _get_streams(self):
        token, dazn_id, profile_id = self._ensure_authenticated()
        log.info("Kayo Sports authentication and profile selection successful")
        return {}


__plugin__ = KayoSports