"""A tiny stand-in for the yt_dlp module used by service/server tests.

`FAKE.info` is the dict returned by extract_info; tests mutate it (for example
flipping live_status from post_live to was_live) between calls.
`FAKE.hook_events`, when set, is a list of progress-hook payloads emitted in
order during a download (to simulate multi-stream downloads).
"""

import sys
import types
from pathlib import Path


class FakeYoutubeDL:
    def __init__(self, options):
        self.options = options

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def extract_info(self, url, download=False):
        FAKE.calls.append(("extract_info", download))
        info = dict(FAKE.info)
        info["webpage_url"] = url
        if not download:
            return info
        match_filter = self.options.get("match_filter")
        if match_filter is not None:
            match_filter(info, incomplete=False)
        home = Path(self.options["paths"]["home"])
        home.mkdir(parents=True, exist_ok=True)
        target = home / f"{info['id']}.mp4"
        target.write_bytes(b"\x00" * 16)
        events = FAKE.hook_events or [
            {"status": "finished", "filename": str(target), "downloaded_bytes": 16}
        ]
        for hook in self.options.get("progress_hooks", []):
            for event in events:
                hook(dict(event))
        info["requested_downloads"] = [{"filepath": str(target)}]
        return info

    def sanitize_info(self, info):
        return info


FAKE = types.SimpleNamespace(info={}, calls=[], hook_events=None, YoutubeDL=FakeYoutubeDL)

BASE_INFO = {
    "id": "abc",
    "extractor_key": "Youtube",
    "extractor": "youtube",
    "duration": 3388,
    "title": "t",
}


class fake_yt_dlp_module:
    """Context manager that installs FAKE as sys.modules['yt_dlp']."""

    def __enter__(self):
        self._previous = sys.modules.get("yt_dlp")
        FAKE.info = dict(BASE_INFO)
        FAKE.calls = []
        FAKE.hook_events = None
        sys.modules["yt_dlp"] = FAKE
        return FAKE

    def __exit__(self, *exc):
        if self._previous is not None:
            sys.modules["yt_dlp"] = self._previous
        else:
            sys.modules.pop("yt_dlp", None)
        return False
