from __future__ import annotations

import re
import uuid
from typing import ClassVar
from urllib.parse import parse_qs, parse_qsl, urlencode, urlparse, urlunparse

from streamlink.logger import getLogger
from streamlink.options import Options
from streamlink.plugin import Plugin, PluginError, pluginargument, pluginmatcher
from streamlink.plugin.api import validate


log = getLogger(__name__)


@pluginmatcher(
    name="live",
    pattern=re.compile(
        r"https?://(?:www\.)?7plus\.com\.au/live-tv(?:[?#].*)?$",
        re.IGNORECASE,
    ),
)
@pluginmatcher(
    name="vod",
    pattern=re.compile(
        r"""
        https?://(?:www\.)?7plus\.com\.au/
        (?!live-tv(?:[/?#]|$))[^?#]+
        (?=\?(?:[^&#]*&)*episode-id=[^&#]+(?:&|\#|$))
        \?[^#]*(?:\#.*)?$
        """,
        re.IGNORECASE | re.VERBOSE,
    ),
)
@pluginargument(
    "username",
    metavar="EMAIL",
    help="7plus account email address.",
    requires=["password"],
)
@pluginargument(
    "password",
    metavar="PASSWORD",
    help="7plus account password.",
    sensitive=True,
)
@pluginargument(
    "widevine-device",
    help="Path to the Widevine device (.wvd) file.",
)
class SevenPlus(Plugin):
    _BASE_URL = "https://7plus.com.au"
    _BOOTSTRAP_URL = "https://login.7plus.com.au/accounts.webSdkBootstrap"
    _LOGIN_URL = "https://login.7plus.com.au/accounts.login"
    _JWT_URL = "https://login.7plus.com.au/accounts.getJWT"
    _TOKEN_URL = f"{_BASE_URL}/auth/token"
    _COMPONENT_URL = "https://component-cdn.swm.digital/content/{slug}"
    _HEADERS: ClassVar[dict[str, str]] = {
        "Origin": _BASE_URL,
        "Referer": f"{_BASE_URL}/",
    }
    _API_KEY = "3_kQ8RSBuBxTSP0b9TM3s3hH015iMCbIbj0NwqdUYzTTAWG1t2kjQgW4AE894-FRBk"
    _PLAYER_VERSIONS = (
        "eyJzd21QbGF5ZXIiOiIxLjAuMCIsImJjIjoiNy4zNS4wIiwidmlkZW9qcyI6IjguMjMuMiIs"
        + "InRodW1ibmFpbHMiOiIxLjAuMCIsImludGVncmFsIjoiMS4wLjAiLCJuaWVsc2VuIjoiMS4wLjAi"
        + "LCJhZEhvbGlkYXkiOiIxLjAuMCIsInNub3dwbG93IjoiMS4wLjAiLCJzd20tbXV4IjoiMS4wLjAi"
        + "LCJkcm0iOiIxLjAuMCIsInlvc3BhY2UiOiIxLjAuMCIsImFkYXB0ZXIiOiJCcmlnaHRjb3ZlUmVh"
        + "Y3RBZGFwdGVyIn0="
    )

    _VERSION_SCHEMA = validate.Schema(
        re.compile(r'versionNumber:\s*"(?P<version>[^"]+)"'),
        validate.transform(lambda match: match.group("version")),
    )

    _BOOTSTRAP_SCHEMA = validate.Schema(
        validate.parse_json(),
        {
            "errorCode": int,
            validate.optional("errorMessage"): str,
        },
    )

    _LOGIN_SCHEMA = validate.Schema(
        validate.parse_json(),
        {
            "errorCode": int,
            validate.optional("errorMessage"): str,
            validate.optional("sessionInfo"): {
                "login_token": str,
            },
            validate.optional("profile"): dict,
            validate.optional("userInfo"): dict,
        },
    )

    _JWT_SCHEMA = validate.Schema(
        validate.parse_json(),
        {
            "errorCode": int,
            validate.optional("errorMessage"): str,
            validate.optional("id_token"): str,
        },
    )

    _TOKEN_SCHEMA = validate.Schema(
        validate.parse_json(),
        {
            "token": str,
        },
        validate.get("token"),
    )

    _VIDEO_URL_SCHEMA = validate.Schema(
        validate.get(("items", 0, "buttonPanel", "items")),
        validate.filter(lambda item: item.get("type") == "playerButton"),
        validate.get(0),
        {
            "videoUrl": validate.url(
                scheme="https",
                hostname="videoservice.swm.digital",
                path="/playback",
            ),
        },
        validate.get("videoUrl"),
    )

    _LIVE_VIDEO_URL_SCHEMA = validate.Schema(
        validate.get(("items", 0)),
        {
            "videoUrl": validate.url(
                scheme="https",
                hostname="videoservice.swm.digital",
                path="/playback",
            ),
        },
        validate.get("videoUrl"),
    )

    _PLAYBACK_SCHEMA = validate.Schema(
        validate.parse_json(),
        {
            "media": {
                "sources": [dict],
                validate.optional("name"): str,
                validate.optional("custom_fields"): dict,
            },
        },
        validate.get("media"),
    )

    def _get_bearer_token(self, page_url: str) -> tuple[str, str]:
        username = self.get_option("username")
        password = self.get_option("password")

        if not username or not password:
            raise PluginError("7plus requires an account. Set --7plus-username and --7plus-password.")

        log.debug("Initialising Gigya web SDK")
        bootstrap = self.session.http.get(
            self._BOOTSTRAP_URL,
            params={
                "apiKey": self._API_KEY,
                "pageURL": page_url,
                "sdk": "js_latest",
                "sdkBuild": "2491",
                "format": "json",
            },
            headers=self._HEADERS,
            schema=self._BOOTSTRAP_SCHEMA,
        )

        if bootstrap["errorCode"] != 0:
            raise PluginError(f"7plus SDK bootstrap failed: {bootstrap.get('errorMessage', 'unknown error')}")

        login = self.session.http.post(
            self._LOGIN_URL,
            data={
                "loginID": username,
                "password": password,
                "sessionExpiration": "7776000",
                "targetEnv": "jssdk",
                "include": "profile,data",
                "includeUserInfo": "true",
                "lang": "en",
                "APIKey": self._API_KEY,
                "sdk": "js_latest",
                "authMode": "cookie",
                "pageURL": page_url,
                "sdkBuild": "2491",
                "format": "json",
            },
            headers=self._HEADERS,
            schema=self._LOGIN_SCHEMA,
        )

        if login["errorCode"] != 0:
            raise PluginError(f"7plus login failed: {login.get('errorMessage', 'unknown error')}")

        login_token = login.get("sessionInfo", {}).get("login_token")
        if not login_token:
            raise PluginError("7plus login did not return a session token")

        postcode = login.get("profile", {}).get("zip") or login.get("userInfo", {}).get("zip")
        if not isinstance(postcode, (str, int)) or not str(postcode).strip():
            raise PluginError("7plus login did not return a profile postcode")

        jwt = self.session.http.post(
            self._JWT_URL,
            data={
                "APIKey": self._API_KEY,
                "sdk": "js_latest",
                "login_token": login_token,
                "authMode": "cookie",
                "pageURL": page_url,
                "sdkBuild": "2491",
                "format": "json",
            },
            headers=self._HEADERS,
            schema=self._JWT_SCHEMA,
        )

        if jwt["errorCode"] != 0:
            raise PluginError(f"7plus JWT request failed: {jwt.get('errorMessage', 'unknown error')}")

        id_token = jwt.get("id_token")
        if not id_token:
            raise PluginError("7plus JWT request did not return an ID token")

        token = self.session.http.post(
            self._TOKEN_URL,
            json={
                "idToken": id_token,
                "platformId": "web",
                "regSource": "7plus",
            },
            headers=self._HEADERS,
            schema=self._TOKEN_SCHEMA,
        )
        return token, str(postcode)

    @staticmethod
    def _prepare_playback_url(video_url: str, postcode: str, *, is_live: bool = False) -> str:
        parsed_url = urlparse(video_url)
        query = parse_qsl(parsed_url.query, keep_blank_values=True)
        device_id = str(uuid.uuid4())
        replacements = {
            "ppId": "",
            "deviceId": device_id,
            "pc": postcode,
            "advertid": "null",
            "deliveryId": "csai",
        }
        query = [(key, replacements.get(key, value.strip("{}[]"))) for key, value in query]
        if "tvid" not in dict(query):
            query.append(("tvid", "null"))
        if "ozid" not in dict(query):
            query.append(("ozid", str(uuid.uuid4())))
        if is_live:
            query.extend(
                (key, value)
                for key, value in {
                    "cp.encryptionType": "cbcs",
                    "cp.drmSystems": "widevine",
                    "cp.containerFormat": "cmaf",
                    "cp.supportedCodecs": "avc",
                    "deviceSubType": "desktop",
                    "cp.drmAuth": "true",
                }.items()
                if key not in dict(query)
            )
        return str(urlunparse(parsed_url._replace(query=urlencode(query))))

    def _get_streams(self):
        parsed_url = urlparse(self.url)
        query = parse_qs(parsed_url.query)

        is_live = self.matches["live"]
        if is_live:
            self.id = query.get("channel-id", [None])[0]
            if not self.id:
                raise PluginError("7plus live URL is missing the channel-id query parameter")
            log.debug("Resolved 7plus live channel: %s", self.id)
        elif self.matches["vod"]:
            self.id = query.get("episode-id", [None])[0]
            if not self.id:
                raise PluginError("7plus episode URL is missing the episode-id query parameter")

            log.debug("Resolved 7plus episode ID: %s", self.id)
        else:
            raise PluginError("Unsupported 7plus URL")

        platform_version = self.session.http.get(
            self.url,
            schema=self._VERSION_SCHEMA,
        )

        page_url = str(urlunparse(parsed_url._replace(query="", fragment="")))
        token, postcode = self._get_bearer_token(page_url)

        component_path = "live-tv" if is_live else parsed_url.path.strip("/")
        if not component_path:
            raise PluginError("7plus episode URL is missing a page slug")

        component_params = {
            "platform-id": "web",
            "market-id": "15",
            "platform-version": platform_version,
            "api-version": "4.11",
            "signedup": "true",
        }
        if is_live:
            component_params["channel-id"] = self.id
        else:
            component_params.update(
                {
                    "episode-id": self.id,
                    "autoplay": query.get("autoplay", ["false"])[0],
                },
            )

        component_headers = {
            **self._HEADERS,
            "X-Client-Capabilities": "drm-auth",
        }
        if not is_live:
            component_headers["Authorization"] = f"Bearer {token}"

        component = self.session.http.get(
            self._COMPONENT_URL.format(slug=component_path),
            params=component_params,
            headers=component_headers,
            schema=validate.Schema(validate.parse_json()),
        )
        video_url = self._LIVE_VIDEO_URL_SCHEMA.validate(component) if is_live else self._VIDEO_URL_SCHEMA.validate(component)
        playback_url = self._prepare_playback_url(
            video_url,
            postcode,
            is_live=is_live,
        )

        playback = self.session.http.get(
            playback_url,
            headers={
                **self._HEADERS,
                "Authorization": f"Bearer {token}",
                "X-Player-Versions": self._PLAYER_VERSIONS,
            },
            schema=self._PLAYBACK_SCHEMA,
        )
        self.title = playback.get("name")
        self.author = playback.get("custom_fields", {}).get("content_showname")

        widevine_source = None
        for source in playback["sources"]:
            key_systems = source.get("key_systems", {})
            license_url = key_systems.get("com.widevine.alpha", {}).get("license_url")
            if source.get("type") in ("application/dash+xml", "application/vnd.apple.mpegurl") and license_url:
                widevine_source = source
                break

        if not widevine_source:
            raise PluginError("7plus playback response did not include a supported Widevine source")

        key_systems = widevine_source["key_systems"]
        license_url = key_systems["com.widevine.alpha"]["license_url"]
        manifest_url = widevine_source["src"]
        license_token = key_systems.get("authorization", {}).get("token")
        if not license_token:
            raise PluginError("7plus playback response did not include a Widevine authorization token")

        license_headers = {
            **self._HEADERS,
            "Authorization": f"Bearer {license_token}",
            "Content-Type": "application/octet-stream",
        }

        license_options = {
            "license-url": license_url,
            "license-header": license_headers,
        }

        if device := self.get_option("widevine-device"):
            license_options["device"] = device

        yield from self.session.streams(
            f"widevine://{manifest_url}",
            options=Options(license_options),
        ).items()


__plugin__ = SevenPlus
