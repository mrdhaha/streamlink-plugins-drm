from __future__ import annotations

import re
import uuid
from typing import ClassVar, cast
from urllib.parse import parse_qs, parse_qsl, urlencode, urlparse, urlunparse

from streamlink.logger import getLogger
from streamlink.options import Options
from streamlink.plugin import Plugin, PluginError, pluginargument, pluginmatcher
from streamlink.plugin.api import validate


log = getLogger(__name__)


@pluginmatcher(
    name="7plus",
    pattern=re.compile(
        r"https?://(?:www\.)?7plus\.com\.au/[^?#]+(?:[?#].*)?$",
        re.IGNORECASE,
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
    "postcode",
    metavar="POSTCODE",
    help=(
        "Choose which regional stream to receive using a postcode "
        + "(e.g. 2000 for Sydney or 3000 for Melbourne)."
    ),
)
@pluginargument(
    "widevine-device",
    help="Path to the Widevine device (.wvd) file.",
)
class SevenPlus(Plugin):
    _BASE_DOMAIN = "7plus.com.au"
    _BASE_URL = f"https://{_BASE_DOMAIN}"
    _BOOTSTRAP_URL = f"https://login.{_BASE_DOMAIN}/accounts.webSdkBootstrap"
    _LOGIN_URL = f"https://login.{_BASE_DOMAIN}/accounts.login"
    _JWT_URL = f"https://login.{_BASE_DOMAIN}/accounts.getJWT"
    _TOKEN_URL = f"{_BASE_URL}/auth/token"
    _COMPONENT_URL = "https://component-cdn.swm.digital/content/{slug}"
    _HEADERS: ClassVar[dict[str, str]] = {
        "Origin": _BASE_URL,
        "Referer": f"{_BASE_URL}/",
    }
    _API_KEY = "3_kQ8RSBuBxTSP0b9TM3s3hH015iMCbIbj0NwqdUYzTTAWG1t2kjQgW4AE894-FRBk"
    # _PLAYER_VERSIONS = (
    #     "eyJzd21QbGF5ZXIiOiIxLjAuMCIsImJjIjoiNy4zNS4wIiwidmlkZW9qcyI6IjguMjMuMiIs"
    #     + "InRodW1ibmFpbHMiOiIxLjAuMCIsImludGVncmFsIjoiMS4wLjAiLCJuaWVsc2VuIjoiMS4wLjAi"
    #     + "LCJhZEhvbGlkYXkiOiIxLjAuMCIsInNub3dwbG93IjoiMS4wLjAiLCJzd20tbXV4IjoiMS4wLjAi"
    #     + "LCJkcm0iOiIxLjAuMCIsInlvc3BhY2UiOiIxLjAuMCIsImFkYXB0ZXIiOiJCcmlnaHRjb3ZlUmVh"
    #     + "Y3RBZGFwdGVyIn0="
    # )

    _PAGE_SCHEMA = validate.Schema(
        validate.parse_html(),
        validate.transform(
            lambda page: {
                "version": validate.Schema(
                    validate.xml_xpath_string(
                        ".//script[contains(text(), 'versionNumber')][1]/text()",
                    ),
                    validate.regex(
                        re.compile(r"""versionNumber\s*:\s*(?P<q>["'])(?P<version>.+?)(?P=q)"""),
                    ),
                    validate.get("version"),
                    str,
                ).validate(page),
                "canonical_url": validate.Schema(
                    validate.xml_xpath_string(".//link[@rel='canonical'][1]/@href"),
                    validate.url(),
                ).validate(page),
                "geolocation_url": validate.Schema(
                    validate.xml_xpath_string(
                        ".//script[contains(text(), 'geolocation_ip')][1]",
                    ),
                    validate.regex(
                        re.compile(r'"geolocation_ip"\s*:\s*"(?P<url>https://market-cdn\.swm\.digital/[^"]+)"'),
                    ),
                    validate.get("url"),
                    validate.url(
                        scheme="https",
                        hostname="market-cdn.swm.digital",
                        path="/v1/market/ip/",
                    ),
                ).validate(page),
            },
        ),
    )

    _BOOTSTRAP_SCHEMA = validate.Schema(
        validate.parse_json(),
        {
            "errorCode": int,
            validate.optional("errorMessage"): str,
        },
    )

    _MARKET_SCHEMA = validate.Schema(
        validate.parse_json(),
        {
            "_id": int,
        },
        validate.get("_id"),
        validate.transform(str),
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

    _PLAYBACK_URL_SCHEMA = validate.url(
        scheme="https",
        hostname="videoservice.swm.digital",
        path="/playback",
    )

    _LIVE_VIDEO_URL_SCHEMA = validate.Schema(
        validate.get("items"),
        [dict],
        validate.any(
            validate.Schema(
                validate.filter(
                    lambda item: item.get("type") == "mediaPlayer"
                    and (
                        "videoUrl" in item
                        or (
                            isinstance(item.get("items"), list)
                            and any(
                                isinstance(media_item, dict) and "videoUrl" in media_item
                                for media_item in item["items"]
                            )
                        )
                    ),
                ),
                validate.get(0),
                validate.any(
                    validate.Schema(
                        validate.get("videoUrl"),
                        str,
                    ),
                    validate.Schema(
                        validate.get("items"),
                        [dict],
                        validate.filter(lambda item: "videoUrl" in item),
                        validate.get((0, "videoUrl")),
                        str,
                    ),
                ),
            ),
            validate.Schema(
                validate.filter(lambda item: "videoUrl" in item),
                validate.get((0, "videoUrl")),
                str,
            ),
        ),
        _PLAYBACK_URL_SCHEMA,
    )

    _VIDEO_URL_SCHEMA = validate.Schema(
        validate.get("items"),
        [dict],
        validate.any(
            validate.Schema(
                validate.filter(
                    lambda item: (
                        isinstance(item.get("buttonPanel"), dict)
                        and isinstance(item["buttonPanel"].get("items"), list)
                        and any(
                            isinstance(button, dict) and button.get("type") == "playerButton"
                            for button in item["buttonPanel"]["items"]
                        )
                    ),
                ),
                validate.get(0),
                validate.Schema(
                    validate.get(("buttonPanel", "items")),
                    [dict],
                    validate.filter(lambda item: item.get("type") == "playerButton"),
                    validate.get((0, "videoUrl")),
                    str,
                ),
            ),
            validate.Schema(
                validate.filter(lambda item: "videoUrl" in item),
                validate.get((0, "videoUrl")),
                str,
            ),
        ),
        _PLAYBACK_URL_SCHEMA,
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

        log.debug("Requesting 7plus account authentication")
        bootstrap = self.session.http.get(
            self._BOOTSTRAP_URL,
            params={
                "apiKey": self._API_KEY,
                "pageURL": page_url,
                # "sdk": "js_latest",
                # "sdkBuild": "2491",
                # "format": "json",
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
                # "sessionExpiration": "7776000",
                "targetEnv": "jssdk",
                # "include": "profile,data",
                # "includeUserInfo": "true",
                # "lang": "en",
                "APIKey": self._API_KEY,
                # "sdk": "js_latest",
                # "authMode": "cookie",
                "pageURL": page_url,
                # "sdkBuild": "2491",
                # "format": "json",
            },
            headers=self._HEADERS,
            schema=self._LOGIN_SCHEMA,
        )

        if login["errorCode"] != 0:
            raise PluginError(f"7plus login failed: {login.get('errorMessage', 'unknown error')}")

        login_token = login.get("sessionInfo", {}).get("login_token")
        if not login_token:
            raise PluginError("7plus login did not return a session token")

        postcode = login.get("profile", {}).get("zip")
        if not isinstance(postcode, (str, int)) or not str(postcode).strip():
            raise PluginError("7plus login did not return a profile postcode")

        log.debug("7plus account authentication successful")
        log.debug("Requesting 7plus playback token")
        jwt = self.session.http.post(
            self._JWT_URL,
            data={
                "APIKey": self._API_KEY,
                # "sdk": "js_latest",
                "login_token": login_token,
                # "authMode": "cookie",
                "pageURL": page_url,
                # "sdkBuild": "2491",
                # "format": "json",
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
        log.debug("Resolved 7plus playback token")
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

        log.debug("Loading 7plus page metadata")
        page = self.session.http.get(
            self.url,
            schema=self._PAGE_SCHEMA,
        )
        platform_version = page["version"]
        market_postcode = self.get_option("postcode")
        if market_postcode is not None:
            log.debug("Resolving 7plus market from provided postcode")
            geolocation_url = urlparse(str(page["geolocation_url"]))
            postcode_url = urlunparse(
                geolocation_url._replace(path=geolocation_url.path.replace("/ip/", "/postcode/", 1)),
            )
            market_response = self.session.http.get(
                postcode_url,
                params={"postcode": market_postcode},
                acceptable_status=(200, 404, 422),
                schema=validate.Schema(validate.parse_json(), dict),
            )
            if "_id" not in market_response:
                message = market_response.get("message", "no matching market")
                raise PluginError(f"7plus market lookup failed for postcode {market_postcode}: {message}")
            market_id = self._MARKET_SCHEMA.validate(market_response)
            log.debug("Resolved 7plus market ID: %s", market_id)
        else:
            log.debug("Resolving 7plus market from IP geolocation")
            market_id = self.session.http.get(
                page["geolocation_url"],
                schema=self._MARKET_SCHEMA,
            )
            log.debug("Resolved 7plus market ID: %s", market_id)

        canonical_url = urlparse(cast(str, page["canonical_url"]))
        is_live = canonical_url.path.rstrip("/") == "/live-tv"
        if is_live:
            self.id = parse_qs(canonical_url.query).get("channel-id", [None])[0]
            if not self.id:
                raise PluginError("7plus live page is missing the channel-id in its canonical URL")
            log.debug("Resolved 7plus live channel: %s", self.id)

        page_url = str(urlunparse(parsed_url._replace(query="", fragment="")))
        token, account_postcode = self._get_bearer_token(page_url)

        component_path = "live-tv" if is_live else canonical_url.path.strip("/")
        if not component_path:
            raise PluginError("7plus episode URL is missing a page slug")

        component_params = {
            # "platform-id": "Web",
            "market-id": market_id,
            "platform-version": platform_version,
            # "api-version": "4.11",
            # "signedup": "true",
        }
        if is_live:
            component_params["channel-id"] = self.id

        component_headers = {
            **self._HEADERS,
            "X-Client-Capabilities": "drm-auth",
        }
        if not is_live:
            component_headers["Authorization"] = f"Bearer {token}"

        if is_live:
            log.debug("Requesting playback metadata for live channel: %s", self.id)
        else:
            log.debug("Requesting playback metadata for VOD page: %s", component_path)
        component = self.session.http.get(
            self._COMPONENT_URL.format(slug=component_path),
            params=component_params,
            headers=component_headers,
            schema=validate.Schema(validate.parse_json()),
        )
        video_url = (
            self._LIVE_VIDEO_URL_SCHEMA.validate(component)
            if is_live
            else self._VIDEO_URL_SCHEMA.validate(component)
        )
        playback_url = self._prepare_playback_url(
            video_url,
            account_postcode,
            is_live=is_live,
        )

        playback = self.session.http.get(
            playback_url,
            headers={
                **self._HEADERS,
                "Authorization": f"Bearer {token}",
                # "X-Player-Versions": self._PLAYER_VERSIONS,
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

        log.debug("Resolved 7plus Widevine source")
        key_systems = widevine_source["key_systems"]
        license_url = key_systems["com.widevine.alpha"]["license_url"]
        manifest_url = widevine_source["src"]

        license_headers = {
            **self._HEADERS,
            # "Content-Type": "application/octet-stream",
        }
        if is_live:
            authorization = key_systems.get("authorization", {})
            license_token = authorization.get("token") if isinstance(authorization, dict) else None
            if not license_token:
                raise PluginError("7plus live playback response did not include a Widevine authorisation token")
            license_headers["Authorization"] = f"Bearer {license_token}"

        license_options = {
            "license-url": license_url,
            "license-header": license_headers,
        }

        if device := self.get_option("widevine-device"):
            license_options["device"] = device

        log.debug("Delegating playback to Widevine plugin")
        yield from self.session.streams(
            f"widevine://{manifest_url}",
            options=Options(license_options),
        ).items()


__plugin__ = SevenPlus
