from __future__ import annotations

import re
from typing import ClassVar

from streamlink.logger import getLogger
from streamlink.options import Options
from streamlink.plugin import Plugin, pluginargument, pluginmatcher
from streamlink.plugin.api import validate
from streamlink.utils.url import url_concat


log = getLogger(__name__)


@pluginmatcher(re.compile(r"https?://(?:www\.)?canalrcn\.com/[^/]+/player/(?P<id>[^/?#]+)"))
@pluginargument(
    "widevine-device",
    help="Path to the Widevine device (.wvd) file.",
)
class CanalRCN(Plugin):
    _BASE_URL = "https://www.canalrcn.com"
    _CONFIG_URL = f"{_BASE_URL}/env-config.js"
    _HEADERS: ClassVar[dict[str, str]] = {
        "Origin": _BASE_URL,
        "Referer": f"{_BASE_URL}/",
    }

    _CONFIG_SCHEMA = validate.Schema(
        re.compile(
            r"""
            TBX_CLIENT_KEY:\s*'(?P<client_key>[^']+)'.*?
            TBX_UNITY_API:\s*'(?P<unity_api>[^']+)'
            """,
            re.DOTALL | re.VERBOSE,
        ),
        validate.transform(
            lambda match: {
                "client_key": match.group("client_key"),
                "unity_api": match.group("unity_api"),
            },
        ),
        {
            "client_key": str,
            "unity_api": validate.url(
                hostname="unity.tbxapis.com",
            ),
        },
        validate.union_get(
            "client_key",
            "unity_api",
        ),
    )

    _TOKEN_SCHEMA = validate.Schema(
        validate.parse_json(),
        {
            "token": {
                "access_token": str,
            },
        },
        validate.get(("token", "access_token")),
    )

    _PLAYBACK_SCHEMA = validate.Schema(
        validate.parse_json(),
        {
            "content": {
                "title": str,
            },
            "entitlements": [dict],
        },
        validate.union_get(
            ("content", "title"),
            "entitlements",
        ),
    )

    _ENTITLEMENT_SCHEMA = validate.Schema(
        validate.filter(
            lambda e: e.get("contentType") == "application/dash+xml",
        ),
        validate.get(0),
        {
            "url": validate.url(
                hostname=validate.endswith(".cdn.broadpeak.io"),
                path=validate.endswith(".mpd"),
            ),
            "drm": {
                "widevine": {
                    "licenseAcquisitionUrl": validate.url(
                        hostname="cpix.tbxdrm.com",
                    ),
                },
            },
        },
        validate.union_get(
            "url",
            ("drm", "widevine", "licenseAcquisitionUrl"),
        ),
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.session.http.headers.update(self._HEADERS)

    def _get_config(self) -> tuple[str, str]:
        log.debug("Loading site configuration")

        return self.session.http.get(
            self._CONFIG_URL,
            schema=self._CONFIG_SCHEMA,
        )

    def _get_public_token(self, client_key: str, unity_api: str) -> str:
        log.debug("Requesting public API token")

        payload = {
            "auth": {
                "sub": client_key,
                "country": "CO",
                "language": "es",
            },
        }

        return self.session.http.post(
            url_concat(unity_api, "auth", "public"),
            json=payload,
            schema=self._TOKEN_SCHEMA,
        )

    def _get_playback(
        self,
        content_id: str,
        unity_api: str,
        token: str,
    ) -> tuple[str, list[dict]]:
        log.debug("Requesting metadata for content ID: %s", content_id)

        return self.session.http.get(
            url_concat(unity_api, "contents", content_id, "url"),
            headers={
                "Authorization": f"JWT {token}",
            },
            schema=self._PLAYBACK_SCHEMA,
        )

    def _get_streams(self):
        content_id = self.match["id"]
        self.id = content_id

        client_key, unity_api = self._get_config()
        token = self._get_public_token(client_key, unity_api)

        title, entitlements = self._get_playback(
            content_id,
            unity_api,
            token,
        )

        self.author = title
        mpd_url, license_url = self._ENTITLEMENT_SCHEMA.validate(entitlements)

        log.debug("Delegating to Widevine plugin")
        options = {
            "license-url": license_url,
        }
        if device := self.get_option("widevine-device"):
            options["device"] = device

        return self.session.streams(
            f"widevine://{mpd_url}",
            options=Options(options),
        )


__plugin__ = CanalRCN
