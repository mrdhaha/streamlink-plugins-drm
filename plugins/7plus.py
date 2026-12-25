from __future__ import annotations

import re
import uuid
from typing import ClassVar, cast
from urllib.parse import parse_qs, parse_qsl, urlencode, urlparse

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
    help=("Choose which regional stream to receive using a postcode " + "(e.g. 2000 for Sydney or 3000 for Melbourne)."),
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
                "open_graph_url": validate.Schema(
                    validate.xml_xpath_string(".//meta[@property='og:url'][1]/@content"),
                    validate.url(
                        scheme="https",
                        hostname=validate.any("7plus.com.au", "www.7plus.com.au"),
                    ),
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
            validate.optional("_id"): int,
            validate.optional("message"): str,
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
                    lambda item: (
                        item.get("type") == "mediaPlayer"
                        and (
                            "videoUrl" in item
                            or (
                                isinstance(item.get("items"), list)
                                and any(
                                    isinstance(media_item, dict) and "videoUrl" in media_item for media_item in item["items"]
                                )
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
    _LIVE_COMPONENT_SCHEMA = validate.Schema(
        {
            "items": [
                {
                    validate.optional("title"): validate.any(None, str),
                    validate.optional("analytics"): validate.any(
                        None,
                        {
                            validate.optional("channelName"): validate.any(None, str),
                        },
                    ),
                },
            ],
        },
        validate.transform(
            lambda component: {
                "title": component["items"][0].get("title"),
                "author": (component["items"][0].get("analytics") or {}).get("channelName"),
            },
        ),
    )
    _VOD_COMPONENT_SCHEMA = validate.Schema(
        {
            validate.optional("title"): validate.any(None, str),
            "items": [
                {
                    validate.optional("title"): validate.any(None, str),
                    validate.optional("subtitle"): validate.any(None, str),
                    validate.optional("episodePlayerId"): validate.any(None, str),
                    validate.optional("videoMetadata"): validate.any(
                        None,
                        {
                            validate.optional("videoBref"): validate.any(None, str),
                            validate.optional("showTitle"): validate.any(None, str),
                            validate.optional("videoTitle"): validate.any(None, str),
                            validate.optional("genres"): validate.any(None, [str]),
                        },
                    ),
                    validate.optional("analytics"): validate.any(
                        None,
                        {
                            validate.optional("seriesTitle"): validate.any(None, str),
                        },
                    ),
                    validate.optional("genre"): validate.any(None, [str]),
                },
            ],
        },
        validate.transform(
            lambda component: {
                "title": component.get("title"),
                "items": component["items"],
            },
        ),
    )
    _PLAYBACK_SCHEMA = validate.Schema(
        validate.parse_json(),
        {
            "media": {
                "sources": [
                    {
                        "src": validate.url(),
                        validate.optional("key_systems"): {
                            validate.optional("com.widevine.alpha"): {
                                "license_url": validate.url(),
                            },
                            validate.optional("authorization"): {
                                validate.optional("token"): str,
                            },
                        },
                    },
                ],
                validate.optional("stream_type_drm"): bool,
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
        return parsed_url._replace(query=urlencode(query)).geturl()

    def _get_streams(self):
        parsed_url = urlparse(self.url)

        log.debug("Loading 7plus page metadata")
        page = self.session.http.get(
            self.url,
            schema=self._PAGE_SCHEMA,
        )
        platform_version = page["version"]
        market_postcode = self.get_option("postcode")
        market_url = cast("str", page["geolocation_url"])
        market_params = None
        market_acceptable_status = None
        market_source = "IP geolocation"
        if market_postcode is not None:
            market_source = f"postcode {market_postcode}"
            geolocation_url = urlparse(market_url)
            market_url = geolocation_url._replace(
                path=geolocation_url.path.replace("/ip/", "/postcode/", 1),
            ).geturl()
            market_params = {"postcode": market_postcode}
            market_acceptable_status = (200, 404, 422)

        log.debug("Resolving 7plus market from %s", market_source)
        market_response = self.session.http.get(
            market_url,
            params=market_params,
            acceptable_status=market_acceptable_status,
            schema=self._MARKET_SCHEMA,
        )
        if "_id" not in market_response:
            message = market_response.get("message", "no matching market")
            raise PluginError(f"7plus market lookup failed for {market_source}: {message}")
        market_id = str(market_response["_id"])
        log.debug("Resolved 7plus market ID: %s", market_id)

        open_graph_url = urlparse(cast("str", page["open_graph_url"]))
        is_live = open_graph_url.path.rstrip("/") == "/live-tv"
        channel_id = None
        if is_live:
            channel_id = parse_qs(open_graph_url.query).get("channel-id", [None])[0]
            if not channel_id:
                raise PluginError("7plus live page is missing the channel-id in its Open Graph URL")
            log.debug("Resolved 7plus live channel: %s", channel_id)

        page_url = parsed_url._replace(query="", fragment="").geturl()
        token, account_postcode = self._get_bearer_token(page_url)

        component_path = "live-tv" if is_live else open_graph_url.path.strip("/")
        if not component_path:
            raise PluginError("7plus episode URL is missing a page slug")

        component_params = dict(parse_qsl(open_graph_url.query, keep_blank_values=True))
        component_params.update({
            # "platform-id": "Web",
            "market-id": market_id,
            "platform-version": platform_version,
            # "api-version": "4.11",
            # "signedup": "true",
        })
        if channel_id is not None:
            component_params["channel-id"] = channel_id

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
        component_metadata_schema = self._LIVE_COMPONENT_SCHEMA if is_live else self._VOD_COMPONENT_SCHEMA
        component_schema = validate.Schema(
            validate.parse_json(),
            validate.transform(
                lambda response: {
                    "response": response,
                    **component_metadata_schema.validate(response),
                },
            ),
        )
        component = self.session.http.get(
            self._COMPONENT_URL.format(slug=component_path),
            params=component_params,
            headers=component_headers,
            schema=component_schema,
        )
        video_url = (
            self._LIVE_VIDEO_URL_SCHEMA.validate(component["response"])
            if is_live
            else self._VIDEO_URL_SCHEMA.validate(component["response"])
        )
        if is_live:
            self.id = channel_id
            self.title = component["title"]
            self.author = component["author"]
            self.category = "LIVE"
        else:
            reference_id = parse_qs(urlparse(video_url).query).get("referenceId", [None])[0]
            episode_id = component_params.get("episode-id") or (
                reference_id.removeprefix("ref:") if reference_id else None
            )
            metadata_item = next(
                (
                    item
                    for item in component["items"]
                    if episode_id
                    and (
                        item.get("episodePlayerId") == episode_id
                        or (item.get("videoMetadata") or {}).get("videoBref") == episode_id
                    )
                ),
                {},
            )
            video_metadata = metadata_item.get("videoMetadata") or {}
            self.id = video_metadata.get("videoBref") or metadata_item.get("episodePlayerId")
            self.title = (
                video_metadata.get("videoTitle")
                or metadata_item.get("title")
                or metadata_item.get("subtitle")
                or component["title"]
            )
            self.author = video_metadata.get("showTitle") or (
                metadata_item.get("analytics") or {}
            ).get("seriesTitle")
            genres = video_metadata.get("genres")
            if not genres:
                episode_title = metadata_item.get("title")
                info_panel = next(
                    (
                        item
                        for item in component["items"]
                        if episode_title and item.get("title") == episode_title and item.get("genre")
                    ),
                    {},
                )
                genres = info_panel.get("genre")
            if genres:
                self.category = genres[0]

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
        sources = playback["sources"]

        stream_url: str
        stream_options = Options()
        if playback.get("stream_type_drm"):
            widevine_source = None
            widevine_key_system = None
            for source in sources:
                key_systems = source.get("key_systems", {})
                widevine_key_system = key_systems.get("com.widevine.alpha")
                if widevine_key_system:
                    widevine_source = source
                    break

            if widevine_source is None or widevine_key_system is None:
                raise PluginError("7plus DRM playback response did not include a supported Widevine source")

            log.debug("Resolved 7plus Widevine source")
            license_url = widevine_key_system["license_url"]
            stream_url = f"widevine://{widevine_source['src']}"

            license_headers = {
                **self._HEADERS,
                # "Content-Type": "application/octet-stream",
            }
            if is_live:
                authorization = key_systems.get("authorization")
                license_token = authorization.get("token") if authorization else None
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
            stream_options = Options(license_options)
        else:
            if not sources:
                raise PluginError("7plus playback response did not include a supported source")
            stream_url = sources[0]["src"]
            log.debug("Resolved 7plus playback source")

        yield from self.session.streams(stream_url, options=stream_options).items()


__plugin__ = SevenPlus
