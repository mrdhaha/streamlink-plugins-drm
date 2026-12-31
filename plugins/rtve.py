"""
Based on the Streamlink RTVE plugin. Streamlink copyright notice below.

Copyright (c) 2011-2016, Christopher Rosell
Copyright (c) 2016-2026, Streamlink Team
All rights reserved.

Redistribution and use in source and binary forms, with or without
modification, are permitted provided that the following conditions are met:

1. Redistributions of source code must retain the above copyright notice, this
   list of conditions and the following disclaimer.
2. Redistributions in binary form must reproduce the above copyright notice,
   this list of conditions and the following disclaimer in the documentation
   and/or other materials provided with the distribution.

THIS SOFTWARE IS PROVIDED BY THE COPYRIGHT HOLDERS AND CONTRIBUTORS "AS IS" AND
ANY EXPRESS OR IMPLIED WARRANTIES, INCLUDING, BUT NOT LIMITED TO, THE
IMPLIED WARRANTIES OF MERCHANTABILITY AND FITNESS FOR A PARTICULAR PURPOSE
ARE DISCLAIMED. IN NO EVENT SHALL THE COPYRIGHT OWNER OR CONTRIBUTORS BE
LIABLE FOR ANY DIRECT, INDIRECT, INCIDENTAL, SPECIAL, EXEMPLARY, OR
CONSEQUENTIAL DAMAGES (INCLUDING, BUT NOT LIMITED TO, PROCUREMENT OF
SUBSTITUTE GOODS OR SERVICES; LOSS OF USE, DATA, OR PROFITS; OR BUSINESS
INTERRUPTION) HOWEVER CAUSED AND ON ANY THEORY OF LIABILITY, WHETHER IN
CONTRACT, STRICT LIABILITY, OR TORT (INCLUDING NEGLIGENCE OR OTHERWISE)
ARISING IN ANY WAY OUT OF THE USE OF THIS SOFTWARE, EVEN IF ADVISED OF THE
POSSIBILITY OF SUCH DAMAGE.
"""

from __future__ import annotations

import re
from base64 import b64decode
from io import BytesIO
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

from streamlink.logger import getLogger
from streamlink.options import Options
from streamlink.plugin import Plugin, PluginError, pluginargument, pluginmatcher
from streamlink.plugin.api import validate
from streamlink.stream.dash import DASHStream
from streamlink.stream.dash.manifest import MPDParsingError, Representation
from streamlink.stream.ffmpegmux import MuxedStream
from streamlink.stream.hls import HLSStream
from streamlink.stream.http import HTTPStream
from streamlink.utils.url import update_scheme


if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping, Sequence

    from streamlink.stream.stream import Stream


log = getLogger(__name__)


_MISSING_BANDWIDTH_ERROR = "Could not find required attribute Representation@bandwidth"

_NONCONFORMANT_MPD_URLS: set[tuple[str, str, str]] = set()

_original_representation_init = Representation.__init__


def _manifest_key(url: str) -> tuple[str, str, str]:
    parsed = urlparse(url)
    return parsed.scheme, parsed.netloc, parsed.path


def _patch_nonconformant_manifest(*urls: str) -> None:
    """
    Work around RTVE DASH manifests where a text Representation is missing
    the required bandwidth attribute.
    """
    _NONCONFORMANT_MPD_URLS.update(_manifest_key(url) for url in urls)

    if Representation.__init__ is not _original_representation_init:
        return

    def _representation_init(
        self: Representation,
        node: Any,
        *args,
        **kwargs,
    ) -> None:
        manifest_url = getattr(kwargs.get("root"), "url", None)

        if (
            isinstance(manifest_url, str)
            and _manifest_key(manifest_url) in _NONCONFORMANT_MPD_URLS
            and "bandwidth" not in node.attrib
        ):
            node.set("bandwidth", "1")
            log.debug(
                "RTVE non-conformant MPD workaround: added missing bandwidth attribute to Representation %r",
                node.attrib.get("id"),
            )

        _original_representation_init(self, node, *args, **kwargs)

    Representation.__init__ = _representation_init  # type: ignore[method-assign, assignment]


class Base64Reader:
    def __init__(self, data: str):
        stream = BytesIO(b64decode(data))

        def _iterate() -> Iterator[int]:
            while True:
                chunk = stream.read(1)
                if len(chunk) == 0:
                    return
                yield ord(chunk)

        self._iterator: Iterator[int] = _iterate()

    def read(self, num: int) -> Sequence[int]:
        res = []
        for _ in range(num):
            item = next(self._iterator, None)
            if item is None:
                break
            res.append(item)
        return res

    def skip(self, num: int) -> None:
        self.read(num)

    def read_chars(self, num: int) -> str:
        return "".join(chr(item) for item in self.read(num))

    def read_int(self) -> int:
        a, b, c, d = self.read(4)
        return a << 24 | b << 16 | c << 8 | d

    def read_chunk(self) -> tuple[str, Sequence[int]]:
        size = self.read_int()
        chunktype = self.read_chars(4)
        chunkdata = self.read(size)
        if len(chunkdata) != size:  # pragma: no cover
            raise ValueError("Invalid chunk length")
        self.skip(4)
        return chunktype, chunkdata

    def __iter__(self) -> Iterator[tuple[str, Sequence[int]]]:
        self.skip(8)
        while True:
            try:
                yield self.read_chunk()
            except ValueError:
                return


class ZTNR:
    @staticmethod
    def _get_alphabet(text: str) -> str:
        res = []
        j = 0
        k = 0
        for char in text:
            if k > 0:
                k -= 1
            else:
                res.append(char)
                j = (j + 1) % 4
                k = j
        return "".join(res)

    @staticmethod
    def _get_url(text: str, alphabet: str) -> str:
        res = []
        j = 0
        n = 0
        k = 3
        cont = 0
        for char in text:
            if j == 0:
                n = int(char) * 10
                j = 1
            elif k > 0:
                k -= 1
            else:
                res.append(alphabet[n + int(char)])
                j = 0
                k = cont % 4
                cont += 1
        return "".join(res)

    @classmethod
    def _get_source(cls, alphabet: str, data: str) -> str:
        return cls._get_url(data, cls._get_alphabet(alphabet))

    @classmethod
    def translate(cls, data: str) -> Iterator[tuple[str, str]]:
        reader = Base64Reader(data.replace("\n", ""))
        for chunk_type, chunk_data in reader:
            if chunk_type == "IEND":
                break
            if chunk_type == "tEXt":
                content = "".join(chr(item) for item in chunk_data if item > 0)
                if "#" not in content:
                    continue
                alphabet, content = content.split("#", 1)
                if "%%" in content:
                    quality, content = content.split("%%", 1)
                else:
                    quality = ""
                yield quality, cls._get_source(alphabet, content)


@pluginmatcher(
    re.compile(r"https?://(?:www\.)?rtve\.es/play/(?:videos|clan)/.+"),
)
@pluginargument(
    "allow-nonconformant-mpd",
    action="store_true",
    help="Allow known non-conformant RTVE DASH manifests.",
)
@pluginargument(
    "widevine-device",
    help="Path to the Widevine device (.wvd) file.",
)
class RTVE(Plugin):
    _ZTNR_BASE_URL = "https://ztnr.rtve.es"
    _API_BASE_URL = "https://api.rtve.es"

    _HLS_URL = f"{_ZTNR_BASE_URL}/ztnr/{{id}}.m3u8"
    _DASH_URL = f"{_ZTNR_BASE_URL}/ztnr/{{id}}.mpd"
    _THUMBNAIL_URL = f"{_ZTNR_BASE_URL}/ztnr/movil/thumbnail/rtveplayw/videos/{{id}}.png?q=v2"

    _VIDEO_URL = f"{_API_BASE_URL}/api/videos/{{id}}.json"
    _TOKEN_URL = f"{_API_BASE_URL}/api/token/{{id}}"

    _PAGE_SCHEMA = validate.Schema(
        validate.parse_html(),
    )

    _TITLE_SCHEMA = validate.Schema(
        validate.xml_xpath_string(".//title[1]/text()"),
    )

    _ZTNR_SCHEMA = validate.Schema(
        validate.transform(ZTNR.translate),
        validate.transform(list),
        [(str, validate.url())],
        validate.length(1),
    )

    _DATA_SETUP_SCHEMA = validate.Schema(
        validate.xml_xpath_string(".//*[contains(@class,'videoPlayer')][@data-setup][1]/@data-setup"),
        validate.parse_json(),
        {
            "idAsset": validate.any(
                int,
                validate.all(str, validate.transform(int)),
            ),
            "hasDRM": bool,
        },
        validate.union_get("idAsset", "hasDRM"),
    )

    _IS_VOD_SCHEMA = validate.Schema(
        validate.xml_xpath_string(".//meta[@name='RTVE.tipology'][1]/@content"),
        validate.any(
            validate.all(
                "videos",
                validate.transform(lambda _: True),
            ),
            validate.all(
                "directos",
                validate.transform(lambda _: False),
            ),
        ),
    )

    _METADATA_SCHEMA = validate.Schema(
        validate.xml_xpath_string(".//script[@type='application/ld+json'][contains(text(),'VideoObject')][1]/text()"),
        validate.parse_json(),
        {
            "@type": str,
            validate.optional("name"): str,
            validate.optional("partOfSeries"): {
                validate.optional("genre"): str,
            },
        },
        validate.transform(
            lambda data: (
                data["@type"],
                data.get("name") if data["@type"] == "TelevisionChannel" else None,
                data.get("partOfSeries", {}).get("genre"),
            ),
        ),
    )

    _LICENSE_URL_SCHEMA = validate.Schema(
        validate.parse_json(),
        {
            "widevineURL": validate.url(),
        },
        validate.get("widevineURL"),
    )

    _SUBTITLE_REF_SCHEMA = validate.Schema(
        validate.parse_json(),
        {
            "page": {
                "items": [
                    {
                        validate.optional("subtitleRef"): validate.url(),
                    },
                ],
            },
        },
        validate.get(("page", "items", 0, "subtitleRef"), None),
    )

    _SUBTITLE_SCHEMA = validate.Schema(
        validate.parse_json(),
        {
            "page": {
                "items": [
                    {
                        "lang": str,
                        "src": validate.url(),
                    },
                ],
            },
        },
        validate.get(("page", "items")),
    )

    def _set_metadata(self, page: Any) -> None:
        try:
            self.title = self._TITLE_SCHEMA.validate(page)
        except PluginError:
            log.debug("Unable to resolve title")

        try:
            metadata_type, self.author, self.category = self._METADATA_SCHEMA.validate(page)
        except PluginError:
            log.debug("Unable to resolve additional metadata")
            return

        if metadata_type not in ("TelevisionChannel", "TVEpisode"):
            log.debug("Unexpected JSON-LD @type: %s", metadata_type)

    def _prepare_dash_manifest(self, url: str) -> None:
        """
        Validate the DASH manifest with Streamlink's normal parser.

        If the manifest is non-conformant in the known RTVE-specific way,
        require the user to explicitly enable the compatibility workaround.
        """
        manifest, mpd_params = DASHStream.fetch_manifest(
            self.session,
            url,
        )

        try:
            DASHStream.parse_mpd(manifest, mpd_params)
        except MPDParsingError as error:
            err_str = str(error).strip()
            if str(error).strip() != _MISSING_BANDWIDTH_ERROR:
                raise PluginError(
                    f"DASH manifest could not be parsed: {error}",
                ) from error

            if not self.get_option("allow-nonconformant-mpd"):
                raise PluginError(
                    "RTVE returned a non-conformant DASH manifest. "
                    "Enable --rtve-allow-nonconformant-mpd to allow "
                    "the compatibility workaround.",
                ) from error

            resolved_url = mpd_params.get("url")

            if isinstance(resolved_url, str):
                _patch_nonconformant_manifest(url, resolved_url)
            else:
                _patch_nonconformant_manifest(url)

            try:
                DASHStream.parse_mpd(manifest, mpd_params)
            except Exception as error:
                raise PluginError(
                    f"DASH manifest could not be parsed: {error}",
                ) from error

            log.warning(
                "Using compatibility workaround for non-conformant RTVE DASH manifest",
            )

        except Exception as error:
            raise PluginError(
                f"DASH manifest could not be parsed: {error}",
            ) from error

    def _get_hls_streams(self, asset_id: int) -> Mapping[str, Stream]:
        url = self._HLS_URL.format(id=asset_id)

        log.debug("Resolving HLS streams")

        return HLSStream.parse_variant_playlist(
            self.session,
            url,
        )

    def _get_dash_streams(self, asset_id: int) -> Mapping[str, Stream]:
        log.debug("Requesting Widevine license URL")

        license_url: str = self.session.http.get(
            self._TOKEN_URL.format(id=asset_id),
            schema=self._LICENSE_URL_SCHEMA,
        )

        url = self._DASH_URL.format(id=asset_id)

        log.debug("Validating DASH manifest")
        self._prepare_dash_manifest(url)

        options = {
            "license-url": license_url,
        }

        if device := self.get_option("widevine-device"):
            options["device"] = device

        log.debug("Delegating playback to Widevine plugin")

        return self.session.streams(
            f"widevine://{url}",
            options=Options(options),
        )

    def _get_vod_streams(self, asset_id: int) -> Mapping[str, Stream]:
        log.debug("Requesting ZTNR media metadata")

        try:
            urls: list[tuple[str, str]] = self.session.http.get(
                self._THUMBNAIL_URL.format(id=asset_id),
                schema=self._ZTNR_SCHEMA,
            )
        except (PluginError, ValueError, IndexError):
            log.debug(
                "ZTNR media metadata unavailable, falling back to HLS",
            )
            return self._get_hls_streams(asset_id)

        for quality, url in urls:
            path = urlparse(url).path.lower()

            if path.endswith(".m3u8"):
                log.debug("Resolved HLS stream")

                return HLSStream.parse_variant_playlist(
                    self.session,
                    url,
                )

            if path.endswith(".mpd"):
                log.debug("Resolved DASH stream")

                return DASHStream.parse_manifest(
                    self.session,
                    url,
                )

            if path.endswith(".mp4"):
                log.debug("Resolved MP4 stream")

                return {
                    quality or "vod": HTTPStream(self.session, url),
                }

        raise PluginError("Could not find a supported RTVE stream")

    def _get_subtitles(self, asset_id: int) -> dict[str, HTTPStream]:
        log.debug("Requesting video metadata for subtitles")

        try:
            subtitle_ref = self.session.http.get(
                self._VIDEO_URL.format(id=asset_id),
                schema=self._SUBTITLE_REF_SCHEMA,
            )
        except PluginError:
            log.warning("Unable to retrieve video metadata for subtitles")
            return {}

        if not isinstance(subtitle_ref, str) or not subtitle_ref:
            log.debug("No subtitle reference found")
            return {}

        parsed = urlparse(subtitle_ref)

        if not parsed.path.endswith(".json"):
            parsed = parsed._replace(
                path=f"{parsed.path.rstrip('/')}.json",
            )

        url = parsed.geturl()

        log.debug("Requesting subtitles")

        try:
            subs: list[dict[str, str]] = self.session.http.get(
                url,
                schema=self._SUBTITLE_SCHEMA,
            )
        except PluginError:
            log.warning("Unable to retrieve subtitles")
            return {}

        for sub in subs:
            log.debug(
                "Subtitle track: language=%s, path=%s",
                sub["lang"],
                urlparse(sub["src"]).path,
            )

        subtitles = {
            sub["lang"]: HTTPStream(
                self.session,
                update_scheme("https://", sub["src"], force=True),
            )
            for sub in subs
        }

        if not subtitles:
            log.debug("No subtitles available")
            return {}

        log.debug(
            "Resolved %d subtitle track(s): %s",
            len(subtitles),
            ", ".join(subtitles),
        )

        return subtitles

    def _mux_subtitles(
        self,
        streams: Mapping[str, Stream],
        asset_id: int,
    ) -> Mapping[str, Stream]:
        subtitles = self._get_subtitles(asset_id)

        if not subtitles:
            return streams

        log.debug(
            "Muxing %d subtitle track(s) into streams",
            len(subtitles),
        )

        return {
            quality: MuxedStream(
                self.session,
                stream,
                subtitles=subtitles,
            )
            for quality, stream in streams.items()
        }

    def _get_streams(self):
        log.debug("Requesting page metadata")

        page = self.session.http.get(
            self.url,
            schema=self._PAGE_SCHEMA,
        )

        asset_id, has_drm = self._DATA_SETUP_SCHEMA.validate(page)
        is_vod = self._IS_VOD_SCHEMA.validate(page)

        self.id = str(asset_id)
        self._set_metadata(page)

        log.debug(
            "Resolved asset: id=%s, DRM=%s, VOD=%s",
            asset_id,
            has_drm,
            is_vod,
        )

        if has_drm:
            streams = self._get_dash_streams(asset_id)
        elif is_vod:
            streams = self._get_vod_streams(asset_id)
        else:
            streams = self._get_hls_streams(asset_id)

        if streams and self.session.get_option("mux-subtitles"):
            streams = self._mux_subtitles(streams, asset_id)

        return streams


__plugin__ = RTVE
