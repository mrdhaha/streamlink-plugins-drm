from __future__ import annotations

import base64
import random
import re
import secrets
import uuid
from contextlib import ExitStack, contextmanager, suppress
from datetime import datetime, timezone
from hashlib import sha256
from threading import Event, Lock, Thread
from time import time
from typing import TYPE_CHECKING, Any, ClassVar
from urllib.parse import parse_qsl, unquote_plus, urlencode, urlsplit

import urllib3
from requests.adapters import HTTPAdapter
from streamlink import StreamError
from streamlink.logger import getLogger
from streamlink.options import Options
from streamlink.plugin import Plugin, PluginError, pluginargument, pluginmatcher
from streamlink.plugin.api import validate
from streamlink.stream.dash import DASHStream
from streamlink.stream.stream import Stream, StreamIO


if TYPE_CHECKING:
    from collections.abc import Mapping


log = getLogger(__name__)

# Avoid rejection by WAF
# Credit: https://github.com/matthuisman/slyguy.addons
_SSL_CIPHERS_LIST = [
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
random.shuffle(_SSL_CIPHERS_LIST)
_SSL_CIPHERS = ":".join(_SSL_CIPHERS_LIST) + "@SECLEVEL=0"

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


class KayoSportsStreamIO(StreamIO):
    def __init__(self, fd, resources: ExitStack, failed: Event):
        super().__init__()
        self._fd = fd
        self._resources = resources
        self._failed = failed
        self._close_lock = Lock()
        self._closing = False

    def readable(self):
        return not self.closed

    def read(self, size=-1):
        if self.closed or self._closing:
            return b""

        try:
            if self._failed.is_set():
                raise OSError("Playback lock refresh failed")

            data = self._fd.read(size)

            if self._failed.is_set():
                raise OSError("Playback lock refresh failed")

        except BaseException:
            with suppress(Exception):
                self.close()
            raise

        if not data and size != 0:
            self.close()

        return data

    def close(self):
        with self._close_lock:
            if self.closed or self._closing:
                return

            self._closing = True

        try:
            self._resources.close()
        finally:
            super().close()


class KayoSportsStream(Stream):
    __shortname__ = "dash"

    def __init__(
        self,
        plugin: KayoSports,
        asset_id: str,
        name: str,
        dazn_id: str,
        profile_id: str,
    ):
        super().__init__(plugin.session)
        self.plugin = plugin
        self.asset_id = asset_id
        self.name = name
        self.dazn_id = dazn_id
        self.profile_id = profile_id

    def open(self):
        try:
            return self._open()
        except PluginError as error:
            message = self.plugin._get_http_error_message(error) or str(error)
            raise StreamError(message) from error

    def _open(self):
        auth, profile_id = self.plugin._ensure_authenticated()
        dazn_id = auth["claims"]["user"]

        if (dazn_id, profile_id) != (self.dazn_id, self.profile_id):
            raise StreamError("Kayo Sports account or profile changed")

        with ExitStack() as resources:
            streams, failed = resources.enter_context(
                self.plugin._playback_streams(
                    self.asset_id,
                    auth,
                    profile_id,
                ),
            )

            if failed.is_set():
                raise StreamError("Playback lock refresh failed")

            if self.name not in streams:
                raise StreamError("Selected quality no longer available")

            fd = streams[self.name].open()
            resources.callback(fd.close)

            return KayoSportsStreamIO(
                fd,
                resources.pop_all(),
                failed,
            )


@pluginmatcher(
    name="kayosports",
    pattern=re.compile(
        r"https?://(?:www\.)?kayosports\.com\.au/en-AU/home/(?P<event_id>[a-z0-9]+)(?:/(?P<asset_id>[a-z0-9]+))?/?(?:[?#].*)?$",
        re.IGNORECASE,
    ),
)
@pluginargument(
    "username",
    metavar="EMAIL",
    help="Kayo Sports account email address.",
    sensitive=True,
)
@pluginargument(
    "password",
    metavar="PASSWORD",
    help="Kayo Sports account password.",
    sensitive=True,
)
@pluginargument(
    "profile",
    metavar="PROFILE",
    help="Kayo Sports profile name or ID. Defaults to the sole profile or the root profile.",
)
@pluginargument(
    "capabilities",
    metavar="CAPABILITY[,CAPABILITY,...]",
    type="comma_list",
    default=["hevc", "dd", "ddp"],
    help="Optional playback capabilities (mta is always enabled; defaults match Kodi's H265, AC3, and EC3 settings).",
)
@pluginargument(
    "widevine-device",
    help="Path to the Widevine device (.wvd) file.",
)
class KayoSports(Plugin):
    _BASE_URL = "https://kayosports.com.au"
    _AUTH_URL = "https://authentication-prod.ar.indazn.com"
    _LOGIN_URL = f"{_AUTH_URL}/v5/SignIn"
    _USER_PROFILE_URL = "https://user-profile.ar.indazn.com/v4/UserProfile"
    _SWITCH_PROFILE_URL = f"{_AUTH_URL}/v1/SwitchProfile"
    _REFRESH_URL = "https://ott-authz-bff-prod.ar.indazn.com/v5/RefreshAccessToken"
    _CONFIG_URL = "https://startup.core.indazn.com/v1/main/web"
    _EVENT_URL = "https://event.discovery.indazn.com/jp/v7/Event"
    _PLAYBACK_URL = "https://api.playback.indazn.com/v5/Playback"
    _LOCK_URL = "https://concurrency-v2.playback.indazn.com/v3/concurrency/lock/"

    _BRAND = "kayo"
    _USER_AGENT = "Dalvik/2.1.0 (Linux; U; Android 12; SHIELD Android TV Build/SR1A.211012.001)"
    _HEADERS: ClassVar[dict[str, str]] = {
        "Origin": _BASE_URL,
        "User-Agent": _USER_AGENT,
        "x-brand": _BRAND,
    }
    _API_ERRORS: ClassVar[dict[str, str]] = {
        "10000": "The requested content is unavailable.",
        "10049": "Sign-in failed. Check your username and password.",
        "10400": "Additional authentication is required.",
        "10401": "Additional authentication is pending.",
        "10802": "This device is not authorized to receive a playback licence.",
        "135888": "The request was rejected by Kayo Sports' security policy.",
    }
    _PLAYER_PARAMS: ClassVar[dict[str, str]] = {
        "AppVersion": "0.150.3",
        "DrmType": "WIDEVINE",
        "Format": "MPEG-DASH",
        "PlayerId": "@dazn/peng-html5-core/web/web",
        "Platform": "web",
        "Model": "unknown",
        "Secure": "true",
        "Manufacturer": "unknown",
        "PlayReadyInitiator": "false",
        "LanguageCode": "en",
    }
    _DEFAULT_CAPABILITIES = ("hevc", "dd", "ddp")
    _SUPPORTED_CAPABILITIES = frozenset(("mta", "hevc", "dd", "ddp"))
    _LICENSE_USER_AGENT = "Mozilla/5.0 ({platform}) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/156.0.0.0 Safari/537.36"
    _LICENSE_CLIENT_HINTS: ClassVar[dict[str, str]] = {
        "sec-ch-ua": '"Not:A-Brand";v="8", "Chromium";v="156", "Google Chrome";v="156"',
        "sec-ch-ua-mobile": "?0",
    }
    _LICENSE_UA_FAMILIES: ClassVar[dict[str, tuple[str, str | None]]] = {
        "Linux": ("X11; Linux {arch}", '"Linux"'),
        "ChromeOS": ("X11; CrOS {arch} 14541.0.0", '"Chrome OS"'),
        "Windows": ("Windows NT 10.0; Win64; x64", '"Windows"'),
        "MacOSX": ("Macintosh; Intel Mac OS X 10_15_7", None),
    }
    _LICENSE_UA_ARCHS: ClassVar[dict[str, str]] = {
        "x86_64": "x86_64",
        "amd64": "x86_64",
        "i386": "i686",
        "i686": "i686",
        "aarch64": "aarch64",
        "arm64": "aarch64",
        "armv7": "armv7l",
        "armv7l": "armv7l",
        "armv6l": "armv7l",
    }

    _CACHE_EXPIRES_AT = datetime(9999, 12, 31, tzinfo=timezone.utc)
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
            validate.optional("productStatus"): validate.any(
                None,
                {
                    validate.optional("KAYO"): str,
                },
            ),
        },
    )

    _TOKEN_SCHEMA = validate.all(
        str,
        validate.union((str, _JWT_SCHEMA)),
    )

    _AUTH_SCHEMA = validate.Schema(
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

    _REGION_SCHEMA = validate.Schema(
        validate.parse_json(),
        validate.get("Region"),
        {
            "isAllowed": bool,
            validate.optional("disallowedReason"): validate.any(None, str),
        },
    )

    _API_ERROR_SCHEMA = validate.Schema(
        validate.get("odata.error"),
        {
            validate.optional("code"): validate.all(
                validate.any(int, str),
                validate.transform(str),
            ),
            validate.optional("message"): validate.all(
                {"value": str},
                validate.get("value"),
            ),
            validate.optional("meta"): validate.any(None, dict),
        },
    )

    _EVENT_SCHEMA = validate.Schema(
        validate.parse_json(),
        {
            "AssetId": str,
        },
        validate.get("AssetId"),
    )

    _JSON_SCHEMA = validate.Schema(
        validate.parse_json(),
        dict,
    )

    _PLAYBACK_SCHEMA = validate.Schema(
        {
            "Asset": {
                "Title": str,
                validate.optional("IsLinear"): bool,
                validate.optional("Competition"): validate.any(
                    None,
                    {
                        validate.optional("Title"): validate.any(None, str),
                    },
                ),
                validate.optional("Sport"): validate.any(
                    None,
                    {
                        validate.optional("Title"): validate.any(None, str),
                    },
                ),
                validate.optional("Categories"): validate.any(
                    None,
                    [
                        {
                            validate.optional("Name"): validate.any(None, str),
                        },
                    ],
                ),
            },
            "PlaybackDetails": validate.all(
                [
                    {
                        "CdnName": str,
                        "ManifestUrl": validate.url(),
                        validate.optional("LaUrl"): validate.any(None, validate.url()),
                        validate.optional("Resolution"): validate.any(None, str, int),
                        validate.optional("CdnToken"): validate.any(
                            None,
                            {
                                "Name": str,
                                "Value": str,
                            },
                        ),
                    },
                ],
                validate.length(1),
            ),
        },
    )

    _PLAYBACK_LOCK_SCHEMA = validate.Schema(
        {
            validate.optional("PlaybackLock"): validate.any(
                None,
                {
                    "LockId": validate.all(
                        str,
                        lambda value: bool(value.strip()),
                    ),
                    validate.optional("UpdateLockIntervalSeconds"): object,
                },
            ),
        },
        validate.transform(lambda response: response.get("PlaybackLock")),
    )

    _PLAYBACK_LOCK_INTERVAL_SCHEMA = validate.Schema(
        validate.any(int, str),
        validate.transform(str),
        lambda value: value.isascii() and value.isdecimal(),
        validate.transform(int),
        lambda value: value > 0,
    )

    _PLAYBACK_LOCK_REFRESH_SCHEMA = validate.Schema(
        validate.parse_json(),
        {
            "LockId": validate.all(
                str,
                lambda value: bool(value.strip()),
            ),
        },
        validate.get("LockId"),
    )

    _MANIFEST_SCHEMA = validate.Schema(
        validate.parse_xml(ignore_ns=True),
        lambda root: root.tag == "MPD",
        validate.union({
            "type": validate.transform(
                lambda root: root.get("type", "static"),
            ),
            "protected": validate.transform(
                lambda root: bool(root.xpath(".//ContentProtection")),
            ),
        }),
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

    def _clear_authentication(self) -> None:
        self.cache.set("auth", None, expires=0)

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

        return auth

    def _get_region(self) -> dict | None:
        try:
            return self.session.http.get(
                self._CONFIG_URL,
                params={
                    "Platform": "web",
                    "LandingPageKey": "generic",
                    "Languages": "en-US,en",
                    "Brand": self._BRAND,
                },
                allow_redirects=False,
                schema=self._REGION_SCHEMA,
            )
        except PluginError as error:
            log.debug(
                "Unable to determine regional availability (HTTP status: %s)",
                self._http_status(error),
            )
            return None

    def _get_api_error_message(
        self,
        data: dict,
        status: int | None = None,
    ) -> str | None:
        details = {}

        with suppress(PluginError):
            details = self._API_ERROR_SCHEMA.validate(data)

        code = details.get("code")

        if code == "10801":
            limits = (details.get("meta") or {}).get("limits")

            if isinstance(limits, dict) and (maximum := limits.get("maxDevices")):
                return f"Maximum simultaneous stream limit reached ({maximum})."

            return "Maximum simultaneous stream limit reached."

        if isinstance(code, str) and (message := self._API_ERRORS.get(code)):
            return message

        if status == 403:
            region = self._get_region()

            if region is not None and not region["isAllowed"]:
                message = "Kayo Sports is not available in your region."

                if reason := region.get("disallowedReason"):
                    message = f"{message} Reason: {reason}"

                return message

        if code == "132986":
            return (
                "Kayo Sports rejected the request due to its security policy (132986). "
                + "This may indicate a geographic restriction."
            )

        if message := details.get("message"):
            return f"Kayo Sports API error {code}: {message}" if code else message

        return None

    def _get_http_error_message(self, error: PluginError) -> str | None:
        response = getattr(getattr(error, "err", None), "response", None)

        if response is None:
            return None

        data = {}

        with suppress(PluginError):
            data = self._JSON_SCHEMA.validate(response.text)

        return self._get_api_error_message(data, response.status_code)

    def _parse_authentication(self, data: dict):
        if not data.get("AuthToken"):
            if message := self._get_api_error_message(data):
                raise PluginError(message)

            raise PluginError(
                f"Authentication failed: {data.get('Result') or 'No authentication token returned'}",
            )

        return self._AUTH_SCHEMA.validate(data)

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

        return {**record, "claims": claims}

    def _sign_in(self, username: str, password: str | None) -> dict:
        if not username or not password:
            raise PluginError(
                "No usable Kayo Sports session. Supply --kayosports-username and --kayosports-password.",
            )

        device_id = self._get_device_id()

        log.debug("Signing in to Kayo Sports")
        response = self.session.http.post(
            self._LOGIN_URL,
            headers={"brand": self._BRAND.upper()},
            json={
                "Brand": self._BRAND.upper(),
                "DeviceId": device_id,
                "Email": username,
                "Password": password,
                "Platform": "web",
            },
            allow_redirects=False,
            schema=self._JSON_SCHEMA,
        )
        response = self._parse_authentication(response)

        return self._save_authentication(
            response,
            self._account_key(username),
            device_id,
        )

    @staticmethod
    def _http_status(error: PluginError) -> int | None:
        response = getattr(getattr(error, "err", None), "response", None)
        return response.status_code if response is not None else None

    @staticmethod
    def _auth_headers(auth: dict) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {auth['token']}",
            "X-DaznId": auth["claims"]["user"],
        }

    def _refresh_authentication(
        self,
        auth: dict,
        *,
        profile_id: str | None = None,
    ) -> dict | None:
        log.debug("Refreshing authentication")

        try:
            response = self.session.http.post(
                self._REFRESH_URL,
                headers=self._auth_headers(auth),
                json={"DeviceId": auth["device_id"]},
                allow_redirects=False,
                schema=self._JSON_SCHEMA,
            )
            response = self._parse_authentication(response)
        except PluginError as error:
            if self._http_status(error) not in (400, 401):
                raise

            self._clear_authentication()
            log.debug("Session could not be refreshed")
            return None

        if profile_id is not None and response[0][1].get("profileId") != profile_id:
            raise PluginError("Refreshed token did not match the active profile")

        return self._save_authentication(
            response,
            auth["account"],
            auth["device_id"],
            previous=auth,
        )

    def _select_profile(self, profiles: list[dict]) -> str:
        if not profiles:
            raise PluginError("No profiles were available on the account.")

        if requested := self.get_option("profile"):
            matches = [p for p in profiles if p["profileId"] == requested] or [
                p for p in profiles if (p.get("profileName") or "").casefold() == requested.casefold()
            ]
        else:
            matches = profiles if len(profiles) == 1 else [p for p in profiles if p.get("isRootProfile")]

        if len(matches) != 1:
            raise PluginError("Profile not found or ambiguous. Specify a unique --kayosports-profile.")

        return matches[0]["profileId"]

    def _renew_authentication(
        self,
        auth: dict,
        *,
        force: bool = False,
        profile_id: str | None = None,
    ) -> dict | None:
        expires_in = auth["claims"]["exp"] - time()

        if auth["refreshable"] and (force or expires_in <= self._REFRESH_MARGIN):
            return self._refresh_authentication(
                auth,
                profile_id=profile_id,
            )

        if force or expires_in <= 0:
            self._clear_authentication()
            return None

        return auth

    def _ensure_authenticated(self) -> tuple[dict, str]:
        username = (self.get_option("username") or "").strip()
        password = self.get_option("password")

        cached = self._load_authentication(username)
        candidate: dict | None = self._renew_authentication(cached) if cached is not None else None

        refreshed = False
        auth: dict

        if candidate is not None:
            auth = candidate
            fresh = False
            refreshed = auth is not cached

            if not refreshed:
                log.debug("Using cached authentication")
        else:
            auth = self._sign_in(username, password)
            fresh = True

        log.debug("Retrieving user profiles")

        for attempt in range(2):
            try:
                profiles = self.session.http.get(
                    self._USER_PROFILE_URL,
                    headers=self._auth_headers(auth),
                    allow_redirects=False,
                    schema=self._PROFILES_SCHEMA,
                )
            except PluginError as error:
                if self._http_status(error) != 401:
                    raise

                if attempt or fresh:
                    self._clear_authentication()
                    raise

                if not refreshed:
                    candidate = self._renew_authentication(auth, force=True)
                else:
                    self._clear_authentication()
                    candidate = None

                if candidate is None:
                    auth = self._sign_in(username, password)
                    fresh = True
                else:
                    auth = candidate
            else:
                break
        else:
            raise PluginError("Unable to retrieve user profiles")

        profile_id = self._select_profile(profiles)

        if fresh or auth["claims"].get("profileId") != profile_id:
            log.debug("Selecting profile")

            response = self.session.http.post(
                self._SWITCH_PROFILE_URL,
                headers=self._auth_headers(auth),
                json={
                    "brand": self._BRAND,
                    "profileId": profile_id,
                },
                allow_redirects=False,
                schema=self._JSON_SCHEMA,
            )
            response = self._parse_authentication(response)

            if response[0][1].get("profileId") != profile_id:
                raise PluginError("Profile token did not match the selected profile.")

            auth = self._save_authentication(
                response,
                auth["account"],
                auth["device_id"],
                previous=auth,
            )

        return auth, profile_id

    def _get_capabilities(self) -> str:
        selected = self.get_option("capabilities") or self._DEFAULT_CAPABILITIES
        if isinstance(selected, str):
            selected = [selected]

        capabilities = [capability.strip().lower() for capability in selected if capability.strip()]
        unsupported = set(capabilities) - self._SUPPORTED_CAPABILITIES
        if unsupported:
            raise PluginError(
                f"Unsupported Kayo playback capabilities: {', '.join(sorted(unsupported))}",
            )

        return ",".join(dict.fromkeys(("mta", *capabilities)))

    def _get_playback(
        self,
        asset_id: str,
        profile_id: str,
        auth: dict,
    ) -> dict:
        log.debug("Requesting playback for asset: %s", asset_id)

        session_id = f"{int(time() * 1000)}-{profile_id}-{asset_id}-{uuid.uuid4().hex[:6].upper()}"

        return self.session.http.post(
            self._PLAYBACK_URL,
            params={
                **self._PLAYER_PARAMS,
                "Capabilities": self._get_capabilities(),
                "AssetId": asset_id,
                "SessionId": session_id,
            },
            headers={
                **self._auth_headers(auth),
                "X-Dazn-Device": auth["device_id"],
                "X-Correlation-Id": str(uuid.uuid4()),
            },
            json={},
            allow_redirects=False,
            schema=self._JSON_SCHEMA,
        )

    def _set_metadata(self, asset: dict) -> None:
        is_linear = asset.get("IsLinear", False) or any(
            category.get("Name") == "Linear Channel" for category in asset.get("Categories") or []
        )

        self.title = asset["Title"]

        if is_linear:
            self.author = self.title
            self.category = "Live"
        else:
            self.author = (asset.get("Competition") or {}).get("Title")
            self.category = (asset.get("Sport") or {}).get("Title")

    def _select_cdn(self, playback_details: list[dict]) -> tuple[dict, bool]:
        for details in playback_details:
            token = details.get("CdnToken") or {}
            params = {token["Name"]: token["Value"]} if token.get("Name") else {}

            log.debug("Checking CDN: %s", details["CdnName"])

            try:
                manifest = self.session.http.get(
                    details["ManifestUrl"],
                    params=params,
                    timeout=10,
                    schema=self._MANIFEST_SCHEMA,
                )
            except PluginError as err:
                log.debug(
                    "CDN %s failed (HTTP status: %s)",
                    details["CdnName"],
                    self._http_status(err),
                )
                continue

            if manifest["protected"] and not details.get("LaUrl"):
                log.debug("Skipping CDN %s: protected manifest has no license URL", details["CdnName"])
                continue

            log.debug("Selected CDN: %s", details["CdnName"])
            log.debug("Manifest type: %s", manifest["type"])
            log.debug("DRM protected: %s", manifest["protected"])

            return details, manifest["protected"]

        raise PluginError("No available CDN returned a valid DASH manifest.")

    def _refresh_playback_lock(
        self,
        lock_id: str,
        headers: dict[str, str],
    ) -> str:
        log.debug("Refreshing playback lock")

        return self.session.http.put(
            f"{self._LOCK_URL}refresh/{lock_id}",
            headers=headers,
            allow_redirects=False,
            schema=self._PLAYBACK_LOCK_REFRESH_SCHEMA,
        )

    def _release_playback_lock(
        self,
        lock_id: str,
        headers: dict[str, str],
    ) -> None:
        log.debug("Releasing playback lock")

        try:
            self.session.http.delete(
                self._LOCK_URL + lock_id,
                headers=headers,
                allow_redirects=False,
            )
        except PluginError as err:
            if self._http_status(err) != 404:
                log.warning(
                    "Failed to release playback lock (HTTP status: %s)",
                    self._http_status(err),
                )

    @staticmethod
    def _uncap_manifest(url: str, max_height: int = 32767) -> str:
        parsed = urlsplit(url)
        query = [
            (
                key,
                re.sub(r"(video_height:\d+)-\d+", rf"\g<1>-{max_height}", value) if key == "aws.manifestfilter" else value,
            )
            for key, value in parse_qsl(parsed.query, keep_blank_values=True)
        ]

        return parsed._replace(query=urlencode(query)).geturl()

    @staticmethod
    def _without_query_param(url: str, name: str) -> str:
        parsed = urlsplit(url)

        query = "&".join(part for part in parsed.query.split("&") if unquote_plus(part.partition("=")[0]) != name)

        return parsed._replace(query=query).geturl()

    @classmethod
    def _license_headers(cls, dazn_id: str) -> dict[str, str]:
        return {
            "User-Agent": cls._USER_AGENT,
            "X-BRAND": cls._BRAND.upper(),
            "X-DAZNID": dazn_id,
        }

    @classmethod
    def _transform_license_request(
        cls,
        request: dict[str, Any],
        context: Mapping[str, Any],
    ) -> dict[str, Any]:
        headers = request.get("headers", {})

        cdm = context.get("cdm", {})
        client_info = cdm.get("client_info", {})

        family = client_info.get("platform_name")
        architecture = client_info.get("architecture_name")
        platform = cls._LICENSE_UA_FAMILIES.get(family)

        if platform is None:
            return request

        platform_token, hint_platform = platform

        headers["User-Agent"] = cls._LICENSE_USER_AGENT.format(
            platform=platform_token.format(
                arch=cls._LICENSE_UA_ARCHS.get(architecture, "x86_64"),
            ),
        )
        if hint_platform:
            headers.update(cls._LICENSE_CLIENT_HINTS)
            headers["sec-ch-ua-platform"] = hint_platform

        return request

    def _resolve_asset_id(self, dazn_id: str) -> str:
        if asset_id := self.match.group("asset_id"):
            return asset_id

        event_id = self.match.group("event_id")
        log.debug("Resolving event: %s", event_id)

        return self.session.http.get(
            self._EVENT_URL,
            params={
                "id": event_id,
                "country": "au",
                "languageCode": "en",
                "openBrowse": "false",
                "brand": self._BRAND,
            },
            headers={
                "X-DaznId": dazn_id,
            },
            schema=self._EVENT_SCHEMA,
        )

    @contextmanager
    def _maintain_playback_lock(
        self,
        lock: dict | None,
        auth: dict,
        profile_id: str,
    ):
        failed = Event()

        if not lock:
            yield failed
            return

        lock_id = lock["LockId"]
        stop = Event()
        worker = None

        def refresh():
            nonlocal auth, lock_id

            while not stop.wait(refresh_interval):
                try:
                    renewed = self._renew_authentication(
                        auth,
                        profile_id=profile_id,
                    )

                    if renewed is None:
                        raise PluginError("Authentication could not be renewed")

                    auth = renewed
                    lock_id = self._refresh_playback_lock(
                        lock_id,
                        self._auth_headers(auth),
                    )

                except PluginError:
                    log.warning("Playback lock refresh failed")
                    failed.set()
                    return

        try:
            interval = self._PLAYBACK_LOCK_INTERVAL_SCHEMA.validate(
                lock.get("UpdateLockIntervalSeconds"),
            )
            refresh_interval = max(1, interval - 15)

            worker = Thread(
                target=refresh,
                name="KayoSportsPlaybackLock",
                daemon=True,
            )
            worker.start()

            yield failed

        finally:
            stop.set()

            if worker is not None and worker.is_alive():
                worker.join()

            self._release_playback_lock(
                lock_id,
                self._auth_headers(auth),
            )

    def _get_dash_streams(self, details: dict, dazn_id: str, *, protected: bool) -> dict:
        token = details.get("CdnToken") or {}
        token_name: str | None = token.get("Name")
        params = {token_name: token["Value"]} if token_name else {}
        url = self._uncap_manifest(details["ManifestUrl"])

        if protected:
            if not details.get("LaUrl"):
                raise PluginError("Kayo Sports DRM playback response did not include a license URL")

            if token_name:
                url = self._without_query_param(url, token_name)

            options = {
                "license-url": details["LaUrl"],
                "license-header": self._license_headers(dazn_id),
                "license-request-transformer": self._transform_license_request,
            }
            if device := self.get_option("widevine-device"):
                options["device"] = device

            stream_url = f"widevine://{url}"
            if params:
                stream_url += f" params={params!r}"

            log.debug("Delegating playback to Widevine plugin")
            return self.session.streams(
                stream_url,
                options=Options(options),
            )

        if token_name:
            url = self._without_query_param(url, token_name)

        streams = DASHStream.parse_manifest(
            self.session,
            url,
            params=params,
        )

        if token_name and streams:
            mpd = next(iter(streams.values())).mpd
            if mpd.url:
                mpd.url = self._without_query_param(mpd.url, token_name)

        return streams

    @contextmanager
    def _playback_streams(
        self,
        asset_id: str,
        auth: dict,
        profile_id: str,
    ):
        try:
            data = self._get_playback(
                asset_id,
                profile_id,
                auth,
            )
        except PluginError as error:
            if self._http_status(error) != 401:
                raise

            renewed = self._renew_authentication(
                auth,
                force=True,
                profile_id=profile_id,
            )

            if renewed is None:
                raise PluginError(
                    "Authentication expired. Reauthenticate with --kayosports-username and --kayosports-password."
                ) from error

            auth = renewed

            data = self._get_playback(
                asset_id,
                profile_id,
                auth,
            )

        lock = self._PLAYBACK_LOCK_SCHEMA.validate(data)

        with self._maintain_playback_lock(
            lock,
            auth,
            profile_id,
        ) as failed:
            if not data.get("PlaybackDetails"):
                raise PluginError(
                    self._get_api_error_message(data) or "Kayo Sports playback did not return any available sources",
                )

            playback = self._PLAYBACK_SCHEMA.validate(data)
            self._set_metadata(playback["Asset"])

            # Existing CDN selection and stream resolution.
            details, protected = self._select_cdn(
                playback["PlaybackDetails"],
            )
            streams = self._get_dash_streams(
                details,
                auth["claims"]["user"],
                protected=protected,
            )

            if failed.is_set():
                raise PluginError("Playback lock refresh failed")

            yield streams, failed

    def _get_streams(self):
        try:
            auth, profile_id = self._ensure_authenticated()
            dazn_id = auth["claims"]["user"]

            self.id = asset_id = self._resolve_asset_id(dazn_id)

            with self._playback_streams(
                asset_id,
                auth,
                profile_id,
            ) as (streams, _):
                return {
                    name: KayoSportsStream(
                        self,
                        asset_id,
                        name,
                        dazn_id,
                        profile_id,
                    )
                    for name in streams
                }

        except PluginError as error:
            if message := self._get_http_error_message(error):
                raise PluginError(message) from error

            raise


__plugin__ = KayoSports
