from __future__ import annotations

import base64
import re
import uuid
from datetime import datetime, timezone
from hashlib import sha256
from time import time
from typing import ClassVar

from streamlink.logger import getLogger
from streamlink.options import Options
from streamlink.plugin import Plugin, PluginError, pluginargument, pluginmatcher
from streamlink.plugin.api import validate


log = getLogger(__name__)


@pluginmatcher(
    name="live",
    pattern=re.compile(r"https?://(?:www\.)?m6\.fr/(?P<channel>[^/?#]+)/direct/?(?:[?#].*)?$"),
)
@pluginmatcher(
    name="vod",
    pattern=re.compile(r"https?://(?:www\.)?m6\.fr/[^?#]*?c_(?P<video_id>\d+)(?=/?(?:[?#]|$))"),
)
@pluginargument(
    "username",
    metavar="EMAIL",
    help="M6 account email address.",
    sensitive=True,
)
@pluginargument(
    "password",
    metavar="PASSWORD",
    help="M6 account password.",
    sensitive=True,
)
@pluginargument(
    "widevine-device",
    help="Path to the Widevine device (.wvd) file.",
)
class M6(Plugin):
    _BASE_URL = "https://www.m6.fr"

    _BOOTSTRAP_URL = "https://login-gigya.m6.fr/accounts.webSdkBootstrap"
    _LOGIN_URL = "https://login-gigya.m6.fr/accounts.login"
    _ACCOUNT_INFO_URL = "https://login-gigya.m6.fr/accounts.getAccountInfo"
    _JWT_URL = "https://front-auth.6cloud.fr/v2/platforms/m6group_web/getJwt"
    _REPLAY_TOKEN_URL = (
        "https://drm.6cloud.fr/v1/customers/m6web/platforms/m6group_web/"
        + "services/m6replay/users/{account_id}/videos/{video_id}/upfront-token"
    )
    _LIVE_TOKEN_URL = (
        "https://drm.6cloud.fr/v1/customers/m6web/platforms/m6group_web/"
        + "services/6play/users/{account_id}/live/{channel}/upfront-token"
    )
    _VIDEO_URL = (
        "https://layout.6cloud.fr/front/v1/m6web/m6group_web/main/token-web-32/"
        + "video/clip_{video_id}/layout?blockPage=1&nbPages=2"
    )
    _LIVE_URL = (
        "https://layout.6cloud.fr/front/v1/m6web/m6group_web/main/token-web-32/" + "live/{channel}/layout?blockPage=1&nbPages=2"
    )
    _LICENSE_URL = "https://lic.drmtoday.com/license-proxy-widevine/cenc/"

    _API_HEADERS: ClassVar[dict[str, str]] = {
        "X-Customer-Name": "m6web",
        "X-Client-Release": "6.57.1",
    }
    _API_KEY = "3_hH5KBv25qZTd_sURpixbQW6a4OsiIzIEF2Ei_2H7TXTGLJb_1Hr4THKZianCQhWK"
    _PROFILE_ID = "_puid_{account_id}_DEFAULT0"
    _CACHE_EXPIRES_AT = datetime(9999, 12, 31, tzinfo=timezone.utc)
    _REFRESH_MARGIN = 300

    _CHANNELS: ClassVar[dict[str, str]] = {
        "m6": "M6",
        "w9": "W9",
        "6ter": "6T",
    }

    _BOOTSTRAP_SCHEMA = validate.Schema(
        validate.parse_json(),
        {
            "errorCode": int,
            validate.optional("hasGmid"): str,
            validate.optional("errorMessage"): str,
            validate.optional("errorDetails"): str,
        },
    )

    _LOGIN_SCHEMA = validate.Schema(
        validate.parse_json(),
        {
            "errorCode": int,
            validate.optional("UID"): str,
            validate.optional("UIDSignature"): str,
            validate.optional("signatureTimestamp"): str,
            validate.optional("errorMessage"): str,
            validate.optional("errorDetails"): str,
            validate.optional("sessionInfo"): {
                validate.optional("login_token"): str,
            },
        },
    )

    _TOKEN_SCHEMA = validate.Schema(
        validate.parse_json(),
        {
            "token": str,
        },
        validate.get("token"),
    )

    _JWT_EXPIRY_SCHEMA = validate.Schema(
        validate.regex(
            re.compile(r"[A-Za-z0-9_-]+\.(?P<payload>[A-Za-z0-9_-]+)\.[A-Za-z0-9_-]+"),
            method="fullmatch",
        ),
        validate.get("payload"),
        validate.transform(lambda payload: base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4))),
        validate.parse_json(),
        {
            "exp": int,
        },
        validate.get("exp"),
    )

    _CACHED_AUTH_SCHEMA = validate.Schema(
        {
            "account": str,
            "account_id": str,
            "login_token": str,
            "signature": str,
            "signature_timestamp": str,
            "token": str,
        },
    )

    _PLAYER_SCHEMA = validate.Schema(
        {
            "blocks": [dict],
        },
        validate.get("blocks"),
        validate.filter(
            lambda block: (block.get("content") or {}).get("contentTemplateId") == "Player",
        ),
        validate.get(0),
        validate.get(("content", "items", 0, "itemContent")),
        {
            "video": {
                "assets": [dict],
            },
            validate.optional("action"): validate.none_or_all(
                {
                    "target": {
                        "type": str,
                        validate.optional("value_lock"): {
                            "reason": str,
                        },
                    },
                },
            ),
        },
    )

    _METADATA_SCHEMA = validate.Schema(
        {
            validate.optional("seo"): {
                validate.optional("title"): validate.any(None, str),
                validate.optional("serviceName"): validate.any(None, str),
                validate.optional("video"): validate.none_or_all(
                    {
                        validate.optional("programType"): validate.any(None, str),
                    },
                ),
                validate.optional("structuredData"): {
                    validate.optional("content"): {
                        validate.optional("name"): str,
                    },
                },
            },
        },
        validate.get("seo"),
    )

    @classmethod
    def _auth_headers(cls, jwt: str) -> dict[str, str]:
        return {
            **cls._API_HEADERS,
            "Authorization": f"Bearer {jwt}",
        }

    def _get_device_id(self) -> str:
        device_id = self.cache.get("device_id")

        if not isinstance(device_id, str) or not device_id:
            device_id = f"_luid_{uuid.uuid4()}"
            self.cache.set(
                "device_id",
                device_id,
                expires_at=self._CACHE_EXPIRES_AT,
            )

        return device_id

    @staticmethod
    def _account_key(username: str) -> str:
        return sha256(username.strip().casefold().encode()).hexdigest()

    def _clear_authentication(self) -> None:
        self.cache.set("auth", None, expires=0)

    def _load_authentication(self, username: str) -> dict | None:
        cached = self.cache.get("auth")
        if cached is None:
            return None

        try:
            auth = self._CACHED_AUTH_SCHEMA.validate(cached)
        except PluginError:
            self._clear_authentication()
            return None

        if username and auth["account"] != self._account_key(username):
            return None

        return auth

    def _save_authentication(
        self,
        auth: dict,
        jwt: str,
    ) -> tuple[str, str]:
        try:
            expires = self._JWT_EXPIRY_SCHEMA.validate(jwt)
        except ValueError as err:
            raise PluginError("M6 returned an invalid authentication token") from err

        if expires <= time():
            raise PluginError("M6 returned an expired authentication token")

        self.cache.set(
            "auth",
            {
                **auth,
                "token": jwt,
            },
            expires_at=self._CACHE_EXPIRES_AT,
        )

        return auth["account_id"], jwt

    def _bootstrap(self) -> None:
        log.debug("Bootstrapping Gigya SDK")

        bootstrap = self.session.http.get(
            self._BOOTSTRAP_URL,
            params={
                "apiKey": self._API_KEY,
                "pageURL": f"{self._BASE_URL}/",
                "sdk": "js_latest",
                "sdkBuild": "2491",
                "format": "json",
            },
            headers={
                "Origin": self._BASE_URL,
                "Referer": f"{self._BASE_URL}/",
            },
            schema=self._BOOTSTRAP_SCHEMA,
        )

        if bootstrap["errorCode"]:
            message = bootstrap.get("errorDetails") or bootstrap.get("errorMessage") or "unknown error"
            log.warning(f"Gigya bootstrap error ({bootstrap['errorCode']}): {message}")

    def _sign_in(self, username: str, password: str | None) -> dict:
        if not username or not password:
            raise PluginError("M6 requires an account. Set --m6-username and --m6-password.")

        self._bootstrap()

        log.debug("Requesting M6 account authentication")

        login = self.session.http.post(
            self._LOGIN_URL,
            data={
                "loginID": username,
                "password": password,
                "sessionExpiration": "-2",
                "targetEnv": "jssdk",
                "APIKey": self._API_KEY,
                "sdk": "js_latest",
                "format": "json",
            },
            headers={
                "Origin": "https://auth.m6.fr",
                "Referer": "https://auth.m6.fr/",
            },
            schema=self._LOGIN_SCHEMA,
        )

        account_id = login.get("UID")
        signature = login.get("UIDSignature")
        timestamp = login.get("signatureTimestamp")
        login_token = (login.get("sessionInfo") or {}).get("login_token")

        if not all((account_id, signature, timestamp, login_token)):
            if login["errorCode"]:
                message = login.get("errorDetails") or login.get("errorMessage") or "unknown error"
                raise PluginError(f"Login failed ({login['errorCode']}): {message}")
            raise PluginError("M6 login returned incomplete authentication information")

        log.debug("Account authentication successful")

        return {
            "account": self._account_key(username),
            "account_id": account_id,
            "login_token": login_token,
            "signature": signature,
            "signature_timestamp": timestamp,
        }

    def _refresh_signature(self, auth: dict) -> dict | None:
        log.debug("Refreshing Gigya signature")

        info = self.session.http.post(
            self._ACCOUNT_INFO_URL,
            data={
                "include": "profile,data",
                "lang": "fr",
                "APIKey": self._API_KEY,
                "sdk": "js_latest",
                "login_token": auth["login_token"],
                "authMode": "cookie",
                "pageURL": self.url,
                "sdkBuild": "2491",
                "format": "json",
            },
            headers={
                "Origin": self._BASE_URL,
                "Referer": f"{self._BASE_URL}/",
            },
            cookies={
                "deviceId": self._get_device_id(),
                f"glt_{self._API_KEY}": auth["login_token"],
            },
            schema=self._LOGIN_SCHEMA,
        )

        signature = info.get("UIDSignature")
        timestamp = info.get("signatureTimestamp")

        if info.get("UID") != auth["account_id"] or not signature or not timestamp:
            if info["errorCode"] in (403009, 403011, 403012):
                self._clear_authentication()
                log.debug("Gigya session expired")
                return None
            if info["errorCode"]:
                message = info.get("errorMessage") or info.get("errorDetails") or "unknown error"
                raise PluginError(f"M6 account refresh failed ({info['errorCode']}): {message}")
            raise PluginError("M6 returned invalid account authentication information")

        return {
            **auth,
            "signature": signature,
            "signature_timestamp": timestamp,
            "login_token": ((info.get("sessionInfo") or {}).get("login_token") or auth["login_token"]),
        }

    def _get_jwt(self, auth: dict) -> str | None:
        log.debug("Requesting M6 authentication token")

        response = self.session.http.get(
            self._JWT_URL,
            headers={
                **self._API_HEADERS,
                "Origin": self._BASE_URL,
                "Referer": f"{self._BASE_URL}/",
                "X-Auth-device-id": self._get_device_id(),
                "X-Auth-gigya-signature": auth["signature"],
                "X-Auth-gigya-signature-timestamp": auth["signature_timestamp"],
                "X-Auth-gigya-uid": auth["account_id"],
                "X-Auth-profile-id": self._PROFILE_ID.format(
                    account_id=auth["account_id"],
                ),
            },
            acceptable_status=(401,),
            allow_redirects=False,
        )

        if response.status_code == 401:
            return None

        return self._TOKEN_SCHEMA.validate(response.text)

    def _ensure_authenticated(self) -> tuple[str, str]:
        username = (self.get_option("username") or "").strip()
        password = self.get_option("password")

        auth = self._load_authentication(username)

        if auth is not None:
            try:
                expires = self._JWT_EXPIRY_SCHEMA.validate(auth["token"])
            except (PluginError, ValueError):
                expires = 0

            if expires - time() > self._REFRESH_MARGIN:
                log.debug("Using cached authentication")
                return auth["account_id"], auth["token"]

            log.debug("Renewing authentication token")

            jwt = self._get_jwt(auth)

            if jwt is not None:
                return self._save_authentication(auth, jwt)

            auth = self._refresh_signature(auth)

            if auth is not None:
                jwt = self._get_jwt(auth)

                if jwt is None:
                    raise PluginError("M6 rejected the refreshed authentication")

                return self._save_authentication(auth, jwt)

        auth = self._sign_in(username, password)
        jwt = self._get_jwt(auth)

        if jwt is None:
            raise PluginError("M6 rejected the account authentication")

        return self._save_authentication(auth, jwt)

    def _get_upfront_token(self, url: str, jwt: str) -> str:
        log.debug("Requesting playback token")

        token = self.session.http.get(
            url,
            headers=self._auth_headers(jwt),
            schema=self._TOKEN_SCHEMA,
        )

        log.debug("Resolved playback token")

        return token

    def _set_metadata(self, data: dict, *, is_live: bool) -> None:
        try:
            metadata = self._METADATA_SCHEMA.validate(data) or {}
        except PluginError:
            log.debug("M6 programme metadata unavailable")
            metadata = {}

        self.title = metadata.get("title")
        self.author = metadata.get("serviceName")
        self.category = (metadata.get("video") or {}).get("programType")

        if is_live:
            content = (metadata.get("structuredData") or {}).get("content") or {}
            self.title = content.get("name") or self.title
            self.category = "Live"

    @staticmethod
    def _select_asset(assets, **filters):
        def matches(asset):
            for key, value in filters.items():
                actual = asset.get(key)

                if isinstance(value, (tuple, list, set, frozenset)):
                    if actual not in value:
                        return False
                elif actual != value:
                    return False

            return bool(asset.get("path"))

        candidates = [asset for asset in assets if matches(asset)]

        if not candidates:
            return None

        return max(
            candidates,
            key=lambda asset: {"sd": 0, "hd": 1}.get(
                str(asset.get("quality", "")).lower(),
                -1,
            ),
        )

    def _get_streams(self):
        account_id, jwt = self._ensure_authenticated()

        if self.matches["vod"]:
            self.id = self.matches["vod"]["video_id"]

            if not self.id:
                return

            token_url = self._REPLAY_TOKEN_URL.format(
                account_id=account_id,
                video_id=self.id,
            )
            url = self._VIDEO_URL.format(video_id=self.id)
            provider = "usp"

        elif self.matches["live"]:
            self.id = self.matches["live"]["channel"]

            if not self.id:
                return

            live_id = self._CHANNELS.get(self.id, self.id)

            token_url = self._LIVE_TOKEN_URL.format(
                account_id=account_id,
                channel=f"dashcenc_{live_id}",
            )
            url = self._LIVE_URL.format(channel=self.id)
            provider = "delta"

        else:
            return

        log.debug("Requesting M6 player layout")

        data = self.session.http.get(
            url,
            headers=self._auth_headers(jwt),
            schema=validate.Schema(validate.parse_json()),
        )

        self._set_metadata(data, is_live=self.matches["live"] is not None)

        player = self._PLAYER_SCHEMA.validate(data)
        target = (player.get("action") or {}).get("target", {})

        assets = player["video"]["assets"]

        asset = self._select_asset(
            assets,
            provider=provider,
            format=("dash", "dashcenc"),
            container="h264",
        )

        reason = None
        if target.get("type") == "lock":
            reason = target.get("value_lock", {}).get("reason")

        if not asset:
            error_msg = "Could not find a supported stream link"
            if reason:
                error_msg += f" ({reason})"
            raise PluginError(error_msg)

        manifest = asset["path"]

        drm_type = asset.get("drm", {}).get("type")

        if drm_type and drm_type != "none":
            token = self._get_upfront_token(token_url, jwt)

            options = {
                "license-url": self._LICENSE_URL,
                "license-header": {
                    "Host": "lic.drmtoday.com",
                    "x-dt-auth-token": token,
                },
                "license-format": "json",
                "license-path": ["license"],
            }

            if device := self.get_option("widevine-device"):
                options["device"] = device

            yield from self.session.streams(
                f"widevine://{manifest}",
                options=Options(options),
            ).items()
        else:
            yield from self.session.streams(manifest).items()


__plugin__ = M6
