"""Страховка от опечаток: неопределённое имя в коде (например, случайно удалённая функция) — падение теста,
а не ошибка у людей. Так однажды пропала функция ссылки на YouTube, и скачивание сломалось."""
import copy
import os
import subprocess
import sys

import pytest
import yt_dlp

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def test_no_undefined_names_in_code():
    pytest.importorskip("pyflakes")
    out = subprocess.run([sys.executable, "-m", "pyflakes", "app"], cwd=ROOT, capture_output=True, text=True).stdout
    bad = [line for line in out.splitlines() if "undefined name" in line or "referenced before assignment" in line]
    assert bad == []


INFO = {"id": "dQw4w9WgXcQ", "title": "Тест", "duration": 60, "formats": [
    {"format_id": "140", "vcodec": "none", "acodec": "mp4a", "ext": "m4a", "filesize": 1_000_000, "protocol": "https"},
    {"format_id": "134", "vcodec": "avc1.4d401e", "acodec": "none", "ext": "mp4", "height": 360, "filesize": 5_000_000,
     "protocol": "https"},
]}


@pytest.fixture
def fake_ytdlp(monkeypatch):
    """Настоящий загрузчик, подменён только сетевой разбор yt-dlp: ссылки, форматы, имя файла — как в жизни."""
    from app.services import downloader
    seen = []

    class FakeYDL(yt_dlp.YoutubeDL):
        def extract_info(self, url, download=False, **kw):
            seen.append(url)
            info = copy.deepcopy(INFO)
            info["requested_formats"] = [info["formats"][1], info["formats"][0]]
            return info

        def process_ie_result(self, info, download=True, **kw):
            tmpl = self.params["outtmpl"]
            tmpl = tmpl.get("default") if isinstance(tmpl, dict) else tmpl
            path = tmpl % {"ext": "mp4"}
            with open(path, "wb") as f:
                f.write(b"x" * 1000)
            return {**info, "requested_downloads": [{"filepath": path}]}
    monkeypatch.setattr(downloader.yt_dlp, "YoutubeDL", FakeYDL)
    return seen


async def test_real_downloader_probe_and_download(tmp_path, fake_ytdlp):
    from app.services.downloader import Downloader, reserved_space
    d = Downloader(str(tmp_path), 10**9)
    p = await d.probe("dQw4w9WgXcQ")
    assert fake_ytdlp[-1] == "https://www.youtube.com/watch?v=dQw4w9WgXcQ" and p.sizes["360"] == 6_000_000
    f = await d.download("dQw4w9WgXcQ", "360", "orig")
    assert os.path.exists(f.path) and f.size == 1000 and f.reserved > 0 and reserved_space() >= f.reserved
    from app.services.downloader import release_space
    release_space(f.reserved)

    url = "https://rutube.ru/video/0123456789abcdef0123456789abcdef/"
    await d.probe(".rabcdefghi", url=url)
    f = await d.download(".rabcdefghi", "360", "orig", url=url)
    assert fake_ytdlp[-1] == url and os.path.basename(f.path).startswith("rabcdefghi-360")
    release_space(f.reserved)


async def test_real_playlist_listing(tmp_path, monkeypatch):
    from app.services import downloader
    seen = []

    class FakeYDL(yt_dlp.YoutubeDL):
        def extract_info(self, url, download=False, **kw):
            seen.append((url, self.params.get("extract_flat"), self.params.get("playlistend")))
            if "gone" in url:
                raise yt_dlp.utils.DownloadError("ERROR: [youtube:tab] gone: The playlist does not exist.")
            return {"title": "Мой плейлист", "entries": [{"id": "aaaaaaaaaaa"}, {"id": "aaaaaaaaaaa"}, None,
                                                         {"id": "bbbbbbbbbbb"}, {"id": "short"}]}
    monkeypatch.setattr(downloader.yt_dlp, "YoutubeDL", FakeYDL)
    d = downloader.Downloader(str(tmp_path), 10**9)
    assert await d.playlist("PLabcdefghij") == ("Мой плейлист", ["aaaaaaaaaaa", "bbbbbbbbbbb"])
    assert seen[0] == ("https://www.youtube.com/playlist?list=PLabcdefghij", "in_playlist", 500)
    with pytest.raises(downloader.PlaylistGone):
        await d.playlist("gone")
