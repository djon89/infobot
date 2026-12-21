"""Видео с других площадок (RuTube, VK, TikTok, Instagram, X, Дзен, Одноклассники, Likee, Pinterest, Facebook,
Twitch): скачивание, а конспект и текст — по речи (app/speech.py), субтитров там нет.

Скачивает тот же yt-dlp, что и YouTube, поэтому лимиты, выбор качества, кэш готовых файлов и отправка частями —
общие. Внутри бота такое видео получает свой номер из 11 знаков, как у YouTube, но начинающийся с точки и буквы
площадки («.r…» — RuTube, «.t…» — TikTok и т.д.): с YouTube его не спутать, а ссылка хранится в ext_videos.
Ссылки приводятся к виду, который понимает yt-dlp (проверено его же правилами в тестах); короткие ссылки
(vm.tiktok.com, pin.it, fb.watch…) отдаются как есть — yt-dlp сам пройдёт по переадресации.
"""
import base64
import hashlib
import re
from dataclasses import dataclass
from typing import Callable

from app.db.models import ExtVideo

# буква в номере → (код площадки, название для людей)
PLATFORMS = {
    "r": ("rutube", "RuTube"), "v": ("vk", "VK Видео"), "i": ("instagram", "Instagram"), "t": ("tiktok", "TikTok"),
    "x": ("x", "X (Twitter)"), "d": ("dzen", "Дзен"), "o": ("ok", "Одноклассники"), "l": ("likee", "Likee"),
    "p": ("pinterest", "Pinterest"), "f": ("facebook", "Facebook"), "w": ("twitch", "Twitch"),
    "u": ("file", "Файл"),     # видео, звук или голосовое, присланные боту (ссылка в ext_videos — «tg:file_id»)
    # тексты (app/reading.py): статья по ссылке, пересланный пост или сообщение, документ (PDF, DOCX, TXT…)
    "a": ("article", "Статья"), "m": ("message", "Пост"), "e": ("document", "Документ"),
}
LETTER = {code: letter for letter, (code, _) in PLATFORMS.items()}
# для текстов бота: «RuTube, VK, TikTok, …»
SUPPORTED = "RuTube, VK, TikTok, Instagram, X (Twitter), Дзен, Одноклассники, Likee, Pinterest, Facebook и Twitch"


def _rx(pattern: str) -> re.Pattern:
    # перед адресом — не буква и не точка: «box.com/…/status/1» не примем за x.com
    return re.compile(r"(?<![\w.-])(?:https?://)?" + pattern, re.I)


# (площадка, шаблон ссылки, (совпадение) → (номер на площадке, ссылка для yt-dlp))
_RULES: list[tuple[str, re.Pattern, Callable[[re.Match], tuple[str, str]]]] = [
    ("rutube", _rx(r"(?:www\.|m\.)?rutube\.ru/(?:video(?:/private)?|shorts|play/embed)/([0-9a-f]{32})/?(\?p=[\w-]+)?"),
     lambda m: (m.group(1).lower(), f"https://rutube.ru/video/{'private/' if m.group(2) else ''}{m.group(1).lower()}/"
                + (m.group(2) or ""))),
    ("vk", _rx(r"(?:www\.|m\.|new\.)?(?:vk\.com|vk\.ru|vkvideo\.ru)/(?:[^\s?#]*\?(?:[^\s#]*&)?z=)?(?:video|clip)"
               r"(-?\d+_\d+)(?:[^\s#]*?[?&/%]list=(ln-[\da-zA-Z]+|[\da-f]+))?"),
     # list= — ключ доступа: некоторые видео VK отдаёт только с ним
     lambda m: (m.group(1), f"https://vk.com/video{m.group(1)}" + (f"?list={m.group(2)}" if m.group(2) else ""))),
    ("instagram", _rx(r"(?:www\.|m\.)?(?:instagram\.com|instagr\.am)/(?:[\w.]+/)?(?:p|reels?|tv)/([\w-]{5,64})"),
     lambda m: (m.group(1), f"https://www.instagram.com/p/{m.group(1)}/")),
    ("tiktok", _rx(r"(?:www\.|m\.)?tiktok\.com/@[\w.-]*/video/(\d{8,25})"),
     lambda m: (m.group(1), f"https://www.tiktok.com/@/video/{m.group(1)}")),
    ("tiktok", _rx(r"m\.tiktok\.com/v/(\d{8,25})"),
     lambda m: (m.group(1), f"https://www.tiktok.com/@/video/{m.group(1)}")),
    ("tiktok", _rx(r"(vm|vt)\.tiktok\.com/([\w-]{4,32})"),
     lambda m: ("s:" + m.group(2), f"https://{m.group(1).lower()}.tiktok.com/{m.group(2)}/")),
    ("tiktok", _rx(r"(?:www\.)?tiktok\.com/t/([\w-]{4,32})"),
     lambda m: ("s:" + m.group(1), f"https://www.tiktok.com/t/{m.group(1)}/")),
    ("x", _rx(r"(?:www\.|mobile\.)?(?:twitter|x)\.com/(?:\w{1,30}|i(?:/web)?)/status(?:es)?/(\d{5,25})"),
     lambda m: (m.group(1), f"https://x.com/i/status/{m.group(1)}")),
    ("dzen", _rx(r"(?:dzen\.ru|zen\.yandex\.ru)/(?:video/watch|shorts)/([0-9a-f]{24})"),
     lambda m: (m.group(1).lower(), f"https://dzen.ru/video/watch/{m.group(1).lower()}")),
    ("ok", _rx(r"(?:www\.|m\.)?ok\.ru/(?:video|live|videoembed)/(\d{5,25})"),
     lambda m: (m.group(1), f"https://ok.ru/video/{m.group(1)}")),
    ("likee", _rx(r"(?:www\.)?likee\.(?:video|com)/@([\w.-]+)/video/(\d{8,25})"),
     lambda m: (m.group(2), f"https://likee.video/@{m.group(1)}/video/{m.group(2)}")),
    ("likee", _rx(r"l\.likee\.video/v/([\w-]{3,32})"),
     lambda m: ("s:" + m.group(1), f"https://l.likee.video/v/{m.group(1)}")),
    ("pinterest", _rx(r"(?:[a-z]{2}\.|www\.)?pinterest\.[a-z.]{2,6}/pin/(\d{5,25})"),
     lambda m: (m.group(1), f"https://www.pinterest.com/pin/{m.group(1)}/")),
    ("pinterest", _rx(r"pin\.it/([\w-]{3,32})"),
     lambda m: ("s:" + m.group(1), f"https://pin.it/{m.group(1)}")),
    ("facebook", _rx(r"(?:www\.|m\.|web\.)?facebook\.com/(?:watch/?\?(?:[^\s#]*&)?v=|reel/|[\w.]+/videos/(?:[\w.-]+/)?)"
                     r"(\d{5,25})"),
     lambda m: (m.group(1), f"https://www.facebook.com/watch/?v={m.group(1)}")),
    ("facebook", _rx(r"(?:www\.|m\.)?facebook\.com/share/([vr])/([\w-]{3,32})"),
     lambda m: (f"s:{m.group(1)}:{m.group(2)}", f"https://www.facebook.com/share/{m.group(1)}/{m.group(2)}/")),
    ("facebook", _rx(r"fb\.watch/([\w-]{3,32})"),
     lambda m: ("s:" + m.group(1), f"https://fb.watch/{m.group(1)}/")),
    ("twitch", _rx(r"(?:clips\.twitch\.tv/|(?:www\.|m\.)?twitch\.tv/(?:\w+/)?clip/)([\w-]{3,100})"),
     lambda m: ("c:" + m.group(1), f"https://clips.twitch.tv/{m.group(1)}")),
    ("twitch", _rx(r"(?:www\.|m\.)?twitch\.tv/videos/(\d{5,15})"),
     lambda m: (m.group(1), f"https://www.twitch.tv/videos/{m.group(1)}")),
]


@dataclass(frozen=True)
class Link:
    platform: str     # rutube | vk | instagram | tiktok | x | …
    key: str          # номер видео на площадке (у коротких ссылок — их код)
    url: str          # ссылка, по которой качаем

    @property
    def id(self) -> str:
        return ext_id(self.platform, self.key)

    @property
    def name(self) -> str:
        return PLATFORMS[LETTER[self.platform]][1]


def ext_id(platform: str, key: str) -> str:
    """Номер видео внутри бота: точка, буква площадки и 9 знаков от номера на площадке (всего 11, как у YouTube)."""
    digest = base64.b32encode(hashlib.sha1(f"{platform}:{key}".encode()).digest()).decode().lower()
    return "." + LETTER[platform] + digest[:9]


def is_ext(video_id: str | None) -> bool:
    return bool(video_id) and video_id.startswith(".")


def is_file(video_id: str | None) -> bool:
    """Файл, который прислали боту (видео, звук, голосовое), а не ссылка."""
    return bool(video_id) and video_id.startswith(".u")


def is_text(video_id: str | None) -> bool:
    """Статья, пост или документ — текст, а не видео: конспект по тексту, скачивать нечего."""
    return bool(video_id) and video_id[:2] in (".a", ".m", ".e")


def has_link(video_id: str | None) -> bool:
    """Есть ссылка на оригинал (у пересланного поста, документа и файла — нет)."""
    return not (bool(video_id) and video_id[:2] in (".u", ".m", ".e"))


def name_of(video_id: str) -> str:
    """«RuTube», «TikTok», «X (Twitter)»…; для YouTube — «YouTube»."""
    if is_ext(video_id) and len(video_id) > 1 and video_id[1] in PLATFORMS:
        return PLATFORMS[video_id[1]][1]
    return "YouTube"


def extract_links(text: str) -> list[Link]:
    """Ссылки на видео других площадок в порядке появления, без повторов."""
    found: list[tuple[int, Link]] = []
    taken: list[tuple[int, int]] = []
    for platform, rx, build in _RULES:
        for m in rx.finditer(text or ""):
            if any(a <= m.start() < b for a, b in taken):
                continue          # эту ссылку уже разобрало более точное правило
            key, url = build(m)
            found.append((m.start(), Link(platform, key, url)))
            taken.append((m.start(), m.end()))
    seen, out = set(), []
    for _, link in sorted(found, key=lambda x: x[0]):
        if link.id not in seen:
            seen.add(link.id)
            out.append(link)
    return out


async def remember(s, link: Link) -> ExtVideo:
    """Запомнить ссылку под номером видео (повторная ссылка на то же видео — та же запись)."""
    row = await s.get(ExtVideo, link.id)
    if row is None:
        row = ExtVideo(id=link.id, platform=link.platform, url=link.url)
        s.add(row)
        await s.flush()
    elif row.url != link.url and "list=" in link.url:
        row.url = link.url        # прислали ту же ссылку с ключом доступа — дальше качаем с ним
        await s.flush()
    return row


async def url_of(s, video_id: str) -> str | None:
    row = await s.get(ExtVideo, video_id)
    return row.url if row else None
