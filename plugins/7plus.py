from __future__ import annotations

import json
import re
import uuid
from datetime import datetime, timezone
from hashlib import sha256
from time import time
from typing import Any, ClassVar, cast
from urllib.parse import parse_qs, parse_qsl, urlencode, urlparse

from streamlink.logger import getLogger
from streamlink.options import Options
from streamlink.plugin import Plugin, PluginError, pluginargument, pluginmatcher
from streamlink.plugin.api import validate


log = getLogger(__name__)


def _has_item(items, predicate) -> bool:
    return isinstance(items, list) and any(isinstance(item, dict) and predicate(item) for item in items)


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
    sensitive=True,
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
    help="Choose which regional stream to receive using a postcode (e.g. 2000 for Sydney or 3000 for Melbourne).",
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
    _REFRESH_URL = f"{_BASE_URL}/auth/refresh"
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
    _CACHE_EXPIRES_AT = datetime(9999, 12, 31, tzinfo=timezone.utc)
    _REFRESH_MARGIN = 300

    _NULLABLE_STR = validate.any(None, str)
    _NULLABLE_STR_LIST = validate.any(None, [str])

    _PAGE_SCHEMA = validate.Schema(
        validate.parse_html(),
        validate.union({
            "version": validate.all(
                validate.xml_xpath_string(
                    ".//script[contains(text(), 'versionNumber')][1]/text()",
                ),
                validate.regex(
                    re.compile(r"""versionNumber\s*:\s*(?P<q>["'])(?P<version>.+?)(?P=q)"""),
                ),
                validate.get("version"),
                str,
            ),
            "open_graph_url": validate.all(
                validate.xml_xpath_string(".//meta[@property='og:url'][1]/@content"),
                validate.url(),
            ),
            "geolocation_url": validate.all(
                validate.xml_xpath_string(
                    ".//script[contains(text(), 'geolocation_ip')][1]",
                ),
                validate.regex(
                    re.compile(r'"geolocation_ip"\s*:\s*"(?P<url>https://market-cdn\.swm\.digital/[^"]+)"'),
                ),
                validate.get("url"),
                validate.url(),
            ),
        }),
    )

    _MARKET_SCHEMA = validate.Schema(
        validate.parse_json(),
        {
            validate.optional("_id"): int,
            validate.optional("message"): str,
        },
    )

    _AUTH_RESPONSE_FIELDS: ClassVar[dict] = {
        "errorCode": int,
        validate.optional("errorMessage"): str,
    }

    _BOOTSTRAP_SCHEMA = validate.Schema(
        validate.parse_json(),
        _AUTH_RESPONSE_FIELDS,
    )

    _LOGIN_SCHEMA = validate.Schema(
        validate.parse_json(),
        {
            **_AUTH_RESPONSE_FIELDS,
            validate.optional("sessionInfo"): {
                "login_token": str,
            },
            validate.optional("profile"): dict,
        },
    )

    _JWT_SCHEMA = validate.Schema(
        validate.parse_json(),
        {
            **_AUTH_RESPONSE_FIELDS,
            validate.optional("id_token"): str,
        },
    )

    _TOKEN_SCHEMA = validate.Schema(
        validate.parse_json(),
        {
            "token": str,
            "refreshToken": str,
            "exp": int,
        },
    )

    _CACHED_AUTH_SCHEMA = validate.Schema(
        {
            "account": str,
            "token": str,
            "refreshToken": str,
            "exp": int,
            "postcode": str,
        },
    )

    _FIRST_VIDEO_URL_SCHEMA = validate.all(
        validate.filter(lambda item: "videoUrl" in item),
        validate.get((0, "videoUrl")),
        str,
    )

    _LIVE_VIDEO_URL_SCHEMA = validate.all(
        validate.get("items"),
        [dict],
        validate.any(
            validate.all(
                validate.filter(
                    lambda item: (
                        item.get("type") == "mediaPlayer"
                        and (
                            "videoUrl" in item
                            or _has_item(
                                item.get("items"),
                                lambda child: "videoUrl" in child,
                            )
                        )
                    ),
                ),
                validate.get(0),
                validate.any(
                    validate.all(validate.get("videoUrl"), str),
                    validate.all(
                        validate.get("items"),
                        [dict],
                        _FIRST_VIDEO_URL_SCHEMA,
                    ),
                ),
            ),
            _FIRST_VIDEO_URL_SCHEMA,
        ),
        validate.url(),
    )

    _VIDEO_URL_SCHEMA = validate.all(
        validate.get("items"),
        [dict],
        validate.any(
            validate.all(
                validate.filter(
                    lambda item: (
                        isinstance(panel := item.get("buttonPanel"), dict)
                        and _has_item(
                            panel.get("items"),
                            lambda button: button.get("type") == "playerButton",
                        )
                    ),
                ),
                validate.get(0),
                validate.get(("buttonPanel", "items")),
                [dict],
                validate.filter(lambda item: item.get("type") == "playerButton"),
                validate.get((0, "videoUrl")),
                str,
            ),
            _FIRST_VIDEO_URL_SCHEMA,
        ),
        validate.url(),
    )

    _LIVE_COMPONENT_SCHEMA = validate.all(
        validate.get("items"),
        [
            {
                validate.optional("title"): _NULLABLE_STR,
                validate.optional("analytics"): validate.any(
                    None,
                    {
                        validate.optional("channelName"): _NULLABLE_STR,
                    },
                ),
            },
        ],
        validate.length(1),
        validate.get(0),
        validate.union({
            "title": validate.get("title"),
            "author": validate.all(
                validate.get("analytics"),
                validate.none_or_all(validate.get("channelName")),
            ),
        }),
    )

    _VOD_COMPONENT_SCHEMA: ClassVar[dict] = {
        validate.optional("title"): _NULLABLE_STR,
        "items": [
            {
                validate.optional("title"): _NULLABLE_STR,
                validate.optional("subtitle"): _NULLABLE_STR,
                validate.optional("episodePlayerId"): _NULLABLE_STR,
                validate.optional("videoMetadata"): validate.any(
                    None,
                    {
                        validate.optional("videoBref"): _NULLABLE_STR,
                        validate.optional("showTitle"): _NULLABLE_STR,
                        validate.optional("videoTitle"): _NULLABLE_STR,
                        validate.optional("genres"): _NULLABLE_STR_LIST,
                    },
                ),
                validate.optional("analytics"): validate.any(
                    None,
                    {
                        validate.optional("seriesTitle"): _NULLABLE_STR,
                    },
                ),
                validate.optional("genre"): _NULLABLE_STR_LIST,
            },
        ],
    }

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

    _PLAYBACK_ERROR_SCHEMA = validate.Schema(
        validate.parse_json(),
        validate.any(
            {
                "error": str,
                validate.optional("description"): str,
            },
            validate.all(
                [
                    {
                        "error_code": validate.any(str, int),
                    },
                ],
                validate.get(0),
                validate.union({
                    "error": validate.all(
                        validate.get("error_code"),
                        validate.transform(str),
                    ),
                }),
            ),
        ),
    )

    @staticmethod
    def _http_status(error: PluginError) -> int | None:
        response = getattr(getattr(error, "err", None), "response", None)
        return response.status_code if response is not None else None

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
            response: dict,
            account: str,
            postcode: str,
    ) -> dict:
        if response["exp"] <= time():
            raise PluginError("7plus returned an expired access token")

        auth = {
            **response,
            "account": account,
            "postcode": postcode,
        }

        self.cache.set(
            "auth",
            auth,
            expires_at=self._CACHE_EXPIRES_AT,
        )

        return auth

    def _refresh_authentication(self, auth: dict) -> dict | None:
        log.debug("Refreshing authentication")

        try:
            response = self.session.http.post(
                self._REFRESH_URL,
                json={
                    "refreshToken": auth["refreshToken"],
                    "platformId": "web",
                    "regSource": "7plus",
                },
                headers=self._HEADERS,
                allow_redirects=False,
                schema=self._TOKEN_SCHEMA,
            )
        except PluginError as error:
            if self._http_status(error) != 401:
                raise

            self._clear_authentication()
            log.debug("7plus session could not be refreshed")
            return None

        return self._save_authentication(
            response,
            auth["account"],
            auth["postcode"],
        )

    def _ensure_authenticated(self, page_url: str) -> tuple[str, str]:
        username = (self.get_option("username") or "").strip()
        password = self.get_option("password")

        auth = self._load_authentication(username)

        if auth is not None:
            if auth["exp"] - time() <= self._REFRESH_MARGIN:
                auth = self._refresh_authentication(auth)
            else:
                log.debug("Using cached authentication")

        if auth is None:
            auth = self._sign_in(page_url, username, password)

        return auth["token"], auth["postcode"]

    @staticmethod
    def _check_auth_response(response, operation: str) -> None:
        if response["errorCode"] != 0:
            raise PluginError(
                f"{operation} failed ({response['errorCode']}): "
                + (response.get("errorMessage") or "unknown error"),
            )

    def _sign_in(
        self,
        page_url: str,
        username: str,
        password: str | None,
    ) -> dict:
        if not username or not password:
            raise PluginError(
                "No usable session. Supply --7plus-username and --7plus-password.",
            )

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

        self._check_auth_response(bootstrap, "SDK bootstrap")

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

        self._check_auth_response(login, "login")

        login_token = login.get("sessionInfo", {}).get("login_token")
        if not login_token:
            raise PluginError("Login did not return a session token")

        postcode = (login.get("profile") or {}).get("zip")
        if not isinstance(postcode, (str, int)) or not str(postcode).strip():
            raise PluginError("Login did not return a profile postcode")

        log.debug("Account authentication successful")
        log.debug("Requesting playback token")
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

        self._check_auth_response(jwt, "JWT request")

        id_token = jwt.get("id_token")
        if not id_token:
            raise PluginError("JWT request did not return an ID token")

        response = self.session.http.post(
            self._TOKEN_URL,
            json={
                "idToken": id_token,
                "platformId": "web",
                "regSource": "7plus",
            },
            headers=self._HEADERS,
            schema=self._TOKEN_SCHEMA,
        )

        log.debug("Resolved playback token")

        return self._save_authentication(
            response,
            self._account_key(username),
            str(postcode),
        )

    def _prepare_playback_url(self, video_url: str, postcode: str, *, is_live: bool = False) -> str:
        parsed_url = urlparse(video_url)
        query = parse_qsl(parsed_url.query, keep_blank_values=True)
        device_id = self._get_device_id()
        replacements = {
            "ppId": "",
            "deviceId": device_id,
            "pc": postcode,
            "advertid": "null",
            "deliveryId": "csai",
        }
        query = [(key, replacements.get(key, value)) for key, value in query]
        keys = {key for key, _ in query}
        if "tvid" not in keys:
            query.append(("tvid", "null"))
        if "ozid" not in keys:
            query.append(("ozid", str(uuid.uuid4())))

        query.extend(
            (key, value)
            for key, value in {
                "deviceSubType": "desktop",
            }.items()
            if key not in keys
        )
        #if is_live:
        if not is_live:
            query.extend(
                (key, value)
                for key, value in {
                    # "cp.encryptionType": "cbcs",
                    "cp.encryptionType": "cenc",
                    "cp.drmSystems": "widevine",
                    "cp.containerFormat": "cmaf",
                    "cp.supportedCodecs": "avc",
                    "cp.drmAuth": "true",
                }.items()
                if key not in keys
            )

        return parsed_url._replace(query=urlencode(query)).geturl()

    def _set_metadata(
        self,
        component,
        *,
        is_live: bool,
        channel_id: str | None,
        component_params: dict[str, str],
        video_url: str,
    ) -> None:
        if is_live:
            self.id = channel_id
            self.title = component.get("title")
            self.author = component["author"]
            self.category = "LIVE"
            return

        reference_id = parse_qs(urlparse(video_url).query).get("referenceId", [None])[0]
        episode_id = component_params.get("episode-id") or (reference_id.removeprefix("ref:") if reference_id else None)
        metadata_item: dict[str, Any] = next(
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
        self.id = (
                video_metadata.get("videoBref")
                or metadata_item.get("episodePlayerId")
                or episode_id
        )
        self.title = (
            video_metadata.get("videoTitle")
            or metadata_item.get("title")
            or metadata_item.get("subtitle")
            or component.get("title")
        )
        self.author = video_metadata.get("showTitle") or (metadata_item.get("analytics") or {}).get("seriesTitle")
        genres = video_metadata.get("genres")
        if not genres:
            episode_title = metadata_item.get("title")
            info_panel: dict[str, Any] = next(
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

    def _get_playback(self, playback_url: str, token: str, *, is_live: bool = False) -> dict:
        drm_systems = [{
            "system": "widevine",
        }]
        if is_live:
            drm_systems.append({
                "system": "playready",
                "maxSL": "SL3000",
            })
            capabilities = {
                "drmSystems": drm_systems,
            }
        else:
            capabilities = {
                "encryptionType": "cenc",
                "drmSystems": drm_systems,
                "containerFormat": ["cmaf"],
                "codecs": ["avc"],
                "drmAuth": True,
            }

        response = self.session.http.get(
            playback_url,
            headers={
                **self._HEADERS,
                "Authorization": f"Bearer {token}",
                "X-Client-Capabilities": json.dumps(capabilities),
                "X-Player-Versions": self._PLAYER_VERSIONS,
            },
            raise_for_status=False,
        )

        if response.ok:
            try:
                return self._PLAYBACK_SCHEMA.validate(response.text)
            except PluginError as error:
                playback_error = error
        else:
            playback_error = PluginError(
                f"Playback request failed (HTTP {response.status_code})",
            )

        try:
            details = self._PLAYBACK_ERROR_SCHEMA.validate(response.text)
        except PluginError:
            if response.status_code == 403:
                raise PluginError("7plus denied playback access (HTTP 403)") from None
            raise playback_error from None

        code = details["error"]
        message = {
            "location_verification_required": "Verify your device location through 7plus.",
            "video_not_in_market": "This video is unavailable in your verified market.",
        }.get(code)

        description = details.get("description")
        if message and description:
            message = f"{message} ({description})"

        raise PluginError(
            f"Playback error ({code}): {message or description or 'Request rejected'}",
        )

    def _get_playback_streams(self, playback, *, is_live: bool):
        sources = playback["sources"]

        stream_url: str
        stream_options = Options()
        if playback.get("stream_type_drm"):
            for source in sources:
                key_systems = source.get("key_systems", {})
                if widevine_key_system := key_systems.get("com.widevine.alpha"):
                    break
            else:
                raise PluginError("DRM playback response did not include a supported Widevine source")

            log.debug("Resolved Widevine source")
            license_url = widevine_key_system["license_url"]
            stream_url = f"widevine://{source['src']}"

            license_headers = {
                **self._HEADERS,
                # "Content-Type": "application/octet-stream",
            }
            if is_live:
                authorization = key_systems.get("authorization")
                license_token = authorization.get("token") if authorization else None
                if not license_token:
                    raise PluginError("Live playback response did not include a Widevine authorisation token")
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
                raise PluginError("Playback response did not include a supported source")
            stream_url = sources[0]["src"]
            log.debug("Resolved playback source")

        yield from self.session.streams(stream_url, options=stream_options).items()

    def _get_streams(self):
        parsed_url = urlparse(self.url)

        log.debug("Loading page metadata")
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

        log.debug("Resolving market from %s", market_source)
        market_response = self.session.http.get(
            market_url,
            params=market_params,
            acceptable_status=market_acceptable_status,
            schema=self._MARKET_SCHEMA,
        )
        if "_id" not in market_response:
            message = market_response.get("message", "no matching market")
            raise PluginError(f"Market lookup failed for {market_source}: {message}")
        market_id = str(market_response["_id"])
        log.debug("Resolved market ID: %s", market_id)

        open_graph_url = urlparse(cast("str", page["open_graph_url"]))
        component_path = open_graph_url.path.strip("/")
        if not component_path:
            raise PluginError("Episode URL is missing a page slug")

        is_live = component_path == "live-tv"
        channel_id = None
        if is_live:
            channel_id = parse_qs(open_graph_url.query).get("channel-id", [None])[0]
            if not channel_id:
                raise PluginError("Live page is missing the channel-id in its Open Graph URL")
            log.debug("Resolved live channel: %s", channel_id)

        page_url = parsed_url._replace(query="", fragment="").geturl()
        token, account_postcode = self._ensure_authenticated(page_url)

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
            log.debug("Requesting playback metadata for live channel: %s", channel_id)
        else:
            log.debug("Requesting playback metadata for VOD page: %s", component_path)
        component, video_url = self.session.http.get(
            self._COMPONENT_URL.format(slug=component_path),
            params=component_params,
            headers=component_headers,
            schema=validate.Schema(
                validate.parse_json(),
                validate.union((
                    self._LIVE_COMPONENT_SCHEMA if is_live else self._VOD_COMPONENT_SCHEMA,
                    self._LIVE_VIDEO_URL_SCHEMA if is_live else self._VIDEO_URL_SCHEMA,
                )),
            ),
        )
        self._set_metadata(
            component,
            is_live=is_live,
            channel_id=channel_id,
            component_params=component_params,
            video_url=video_url,
        )

        playback_url = self._prepare_playback_url(
            video_url,
            account_postcode,
            is_live=is_live,
        )

        playback = self._get_playback(playback_url, token, is_live=is_live)
        yield from self._get_playback_streams(playback, is_live=is_live)


__plugin__ = SevenPlus
