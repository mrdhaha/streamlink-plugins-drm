from __future__ import annotations

import re
import uuid
from datetime import datetime, timezone
from hashlib import sha256
from time import time
from urllib.parse import urlparse

from streamlink.logger import getLogger
from streamlink.options import Options
from streamlink.plugin import Plugin, PluginError, pluginargument, pluginmatcher
from streamlink.plugin.api import validate
from streamlink.stream.dash import DASHStream
from streamlink.stream.hls import HLSStream
from streamlink.stream.http import HTTPStream


log = getLogger(__name__)


@pluginmatcher(
    name="live",
    pattern=re.compile(
        r"https?://(?:www\.)?auvio\.rtbf\.be/live/(?P<slug>[^/?#]+)-(?P<video_id>\d+)(?:[/?#].*)?$",
        re.IGNORECASE,
    ),
)
@pluginmatcher(
    name="media",
    pattern=re.compile(
        r"https?://(?:www\.)?auvio\.rtbf\.be/media/(?P<slug>[^/?#]+)-(?P<video_id>\d+)(?:[/?#].*)?$",
        re.IGNORECASE,
    ),
)
@pluginargument(
    "username",
    metavar="EMAIL",
    help="RTBF/Auvio account email address.",
    sensitive=True,
)
@pluginargument(
    "password",
    metavar="PASSWORD",
    help="RTBF/Auvio account password.",
    sensitive=True,
)
@pluginargument(
    "widevine-cdm-device",
    help="Path to the Widevine device (.wvd) file.",
)
class RTBF(Plugin):
    _BASE_URL = "https://auvio.rtbf.be"

    _BOOTSTRAP_URL = "https://login.auvio.rtbf.be/accounts.webSdkBootstrap"
    _LOGIN_URL = "https://login.auvio.rtbf.be/accounts.login"
    _JWT_URL = "https://login.auvio.rtbf.be/accounts.getJWT"

    _RED_BEE_BASE_URL = "https://exposure.api.redbee.live/v2/customer/RTBF/businessunit/Auvio"
    _RED_BEE_SESSION_URL = f"{_RED_BEE_BASE_URL}/auth/gigyaLogin"
    _PLAYBACK_URL = f"{_RED_BEE_BASE_URL}/entitlement/{{stream_id}}/play"

    _LIVE_URL = "https://bff-service.rtbf.be/auvio/v1.23/pages/live/{slug}-{video_id}"

    _API_KEY = "4_Ml_fJ47GnBAW6FrPzMxh0w"
    _CACHE_EXPIRES_AT = datetime(9999, 12, 31, tzinfo=timezone.utc)
    _REFRESH_MARGIN = 300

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
            "statusCode": int,
            validate.optional("errorMessage"): str,
            validate.optional("errorDetails"): str,
            validate.optional("sessionInfo"): {
                validate.optional("login_token"): str,
            },
        },
    )

    _JWT_SCHEMA = validate.Schema(
        validate.parse_json(),
        {
            "errorCode": int,
            "statusCode": int,
            validate.optional("errorMessage"): str,
            validate.optional("errorDetails"): str,
            validate.optional("id_token"): str,
        },
    )

    _CACHED_AUTH_SCHEMA = validate.Schema(
        {
            "account": str,
            "login_token": str,
            "token": str,
            "exp": int,
        },
    )

    _LIVE_SCHEMA = validate.Schema(
        validate.parse_json(),
        {
            "data": {
                "content": {
                    "streamId": str,
                },
            },
        },
        validate.get(("data", "content", "streamId")),
    )

    _SESSION_SCHEMA = validate.Schema(
        validate.parse_json(),
        {
            "sessionToken": str,
            validate.optional("expirationDateTime"): str,
        },
    )

    _PLAYBACK_SCHEMA = validate.Schema(
        validate.parse_json(),
        {
            "formats": [dict],
        },
        validate.get("formats"),
    )

    def _get_device_id(self) -> str:
        device_id = self.cache.get("device_id")

        if not isinstance(device_id, str) or not device_id:
            device_id = str(uuid.uuid4())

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
        token: str,
        expiration: str | None,
    ) -> str:
        try:
            expiration = re.sub(
                r"(\.\d{6})\d+(?=Z$|[+-]\d{2}:\d{2}$)",
                r"\1",
                expiration or "",
            )
            if "." in expiration:
                expires_at = datetime.strptime(expiration, "%Y-%m-%dT%H:%M:%S.%f%z")
            else:
                expires_at = datetime.strptime(expiration, "%Y-%m-%dT%H:%M:%S%z")
        except ValueError:
            log.debug("Session token expiry unavailable; not caching authentication")
            return token

        expires = int(expires_at.timestamp())

        if expires <= time():
            raise PluginError("Red Bee returned an expired session token")

        self.cache.set(
            "auth",
            {
                **auth,
                "token": token,
                "exp": expires,
            },
            expires_at=self._CACHE_EXPIRES_AT,
        )

        return token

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
            raise PluginError("RTBF requires an account. Supply --rtbf-username and --rtbf-password.")

        self._bootstrap()

        log.debug("Requesting account authentication")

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
                "Origin": self._BASE_URL,
                "Referer": f"{self._BASE_URL}/",
            },
            acceptable_status=(400, 401, 403, 429),
            schema=self._LOGIN_SCHEMA,
        )

        login_token = (login.get("sessionInfo") or {}).get("login_token")

        if not isinstance(login_token, str) or not login_token:
            code = login["errorCode"]
            status = login["statusCode"]

            if code or status != 200:
                message = login.get("errorDetails") or login.get("errorMessage") or "unknown error"
                raise PluginError(f"Login failed ({code or status}): {message}")

            raise PluginError("Login did not return a session token")

        log.debug("Account authentication successful")

        return {
            "account": self._account_key(username),
            "login_token": login_token,
        }

    def _get_id_token(self, login_token: str) -> str | None:
        log.debug("Requesting identity token")

        token_response = self.session.http.post(
            self._JWT_URL,
            data={
                "APIKey": self._API_KEY,
                "sdk": "js_latest",
                "login_token": login_token,
                "authMode": "cookie",
                "pageURL": f"{self._BASE_URL}/",
                "sdkBuild": "2491",
                "format": "json",
            },
            headers={
                "Origin": self._BASE_URL,
                "Referer": f"{self._BASE_URL}/",
            },
            cookies={
                f"glt_{self._API_KEY}": login_token,
            },
            acceptable_status=(400, 401, 403, 429),
            schema=self._JWT_SCHEMA,
        )

        id_token = token_response.get("id_token")

        if not isinstance(id_token, str) or not id_token:
            code = token_response["errorCode"]
            status = token_response["statusCode"]

            if code in (403009, 403011, 403012):
                log.debug("Gigya session expired")
                return None

            if code or status != 200:
                message = token_response.get("errorDetails") or token_response.get("errorMessage") or "unknown error"
                raise PluginError(f"JWT request failed ({code or status}): {message}")

            raise PluginError("JWT request did not return an ID token")

        return id_token

    def _get_session_token(self, id_token: str) -> tuple[str, str | None]:
        log.debug("Requesting Red Bee session token")

        session = self.session.http.post(
            self._RED_BEE_SESSION_URL,
            json={
                "device": {
                    "deviceId": self._get_device_id(),
                    "name": "Browser",
                    "type": "WEB",
                },
                "jwt": id_token,
            },
            schema=self._SESSION_SCHEMA,
        )

        token = session["sessionToken"]

        if not isinstance(token, str) or not token:
            raise PluginError("Red Bee did not return a session token")

        return token, session.get("expirationDateTime")

    def _ensure_authenticated(self) -> str:
        username = (self.get_option("username") or "").strip()
        password = self.get_option("password")

        auth = self._load_authentication(username)

        if auth is not None:
            if auth["exp"] - time() > self._REFRESH_MARGIN:
                log.debug("Using cached authentication")
                return auth["token"]

            log.debug("Renewing authentication token")

            id_token = self._get_id_token(auth["login_token"])

            if id_token is not None:
                token, expiration = self._get_session_token(id_token)

                return self._save_authentication(auth, token, expiration)

            self._clear_authentication()

        auth = self._sign_in(username, password)
        id_token = self._get_id_token(auth["login_token"])

        if id_token is None:
            raise PluginError("RTBF rejected the account authentication")

        token, expiration = self._get_session_token(id_token)

        return self._save_authentication(auth, token, expiration)

    def _get_live_stream_id(
        self,
        slug: str,
        video_id: str,
    ) -> str:
        return self.session.http.get(
            self._LIVE_URL.format(slug=slug, video_id=video_id),
            params={"userAgent": "Chrome-web-3.0"},
            schema=self._LIVE_SCHEMA,
        )

    def _get_playback(
        self,
        stream_id: str,
        session_token: str,
    ) -> list[dict]:
        params = {
            "supportedFormats": "hls,dash,mss,mp3",
            "supportedDrms": "widevine",
        }

        log.debug("Requesting playback information")

        return self.session.http.get(
            self._PLAYBACK_URL.format(stream_id=stream_id),
            params=params,
            headers={"Authorization": f"Bearer {session_token}"},
            schema=self._PLAYBACK_SCHEMA,
        )

    @staticmethod
    def _select_format(formats: list[dict]) -> tuple[dict | None, str | None]:
        priority = {
            "": 0,
            "mss": 1,
            "aac": 2,
            "mp3": 3,
            "dash": 4,
            "hls": 5,
        }

        formats = sorted(
            formats,
            key=lambda fmt: priority.get(
                fmt.get("format", "").lower(),
                0,
            ),
            reverse=True,
        )

        for fmt in formats:
            if not fmt.get("format"):
                continue

            url = fmt.get("mediaLocator")
            if not isinstance(url, str) or not url:
                continue

            drm = fmt.get("drm") or {}

            if not drm:
                if (
                    urlparse(url)
                    .path.lower()
                    .endswith((
                        ".m3u8",
                        ".mpd",
                        ".mp3",
                    ))
                ):
                    return fmt, None

                continue

            if not isinstance(drm, dict):
                continue

            for key, value in drm.items():
                if "widevine" not in key.lower() or not isinstance(value, dict):
                    continue

                license_url = value.get("licenseServerUrl")
                if isinstance(license_url, str) and license_url:
                    return fmt, license_url

        return None, None

    def _get_streams(self):
        video_id = self.match["video_id"]
        self.id = video_id

        if self.matches["live"]:
            stream_id = self._get_live_stream_id(
                self.match["slug"],
                video_id,
            )
        else:
            stream_id = video_id

        session_token = self._ensure_authenticated()
        formats = self._get_playback(stream_id, session_token)

        if not formats:
            raise PluginError("No playable formats returned by Red Bee")

        video_format, license_url = self._select_format(formats)

        if not video_format:
            raise PluginError("Could not find a supported stream")

        url = video_format.get("mediaLocator")

        if not isinstance(url, str) or not url:
            raise PluginError("RTBF returned a format without a media locator")

        format_name = video_format.get("format", "").lower()

        log.debug("Selected RTBF format: %s", format_name)

        if license_url:
            options = {
                "license-url": license_url,
            }

            if device := self.get_option("widevine-cdm-device"):
                options["cdm-device"] = device

            yield from self.session.streams(
                f"widevine://{url}",
                options=Options(options),
            ).items()
        else:
            path = urlparse(url).path.lower()

            if path.endswith(".m3u8"):
                log.debug("Resolved HLS stream")
                streams = HLSStream.parse_variant_playlist(self.session, url).items()
            elif path.endswith(".mpd"):
                log.debug("Resolved DASH stream")
                streams = DASHStream.parse_manifest(self.session, url).items()
            elif path.endswith(".mp3"):
                log.debug("Resolved MP3 stream")
                streams = [("audio", HTTPStream(self.session, url))]
            else:
                raise PluginError(f"Unsupported stream URL format: {format_name}")

            yield from streams


__plugin__ = RTBF
