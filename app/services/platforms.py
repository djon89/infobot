"""Видео с других площадок — RuTube, VK Видео, Instagram: только скачивание (конспекты — пока для YouTube).

Скачивает тот же yt-dlp, что и YouTube, поэтому лимиты, выбор качества, кэш готовых файлов и отправка частями —
общие. Внутри бота такое видео получает свой номер из 11 знаков, как у YouTube, но начинающийся с точки
(«.r…» — RuTube, «.v…» — VK, «.i…» — Instagram): с YouTube его не спутать, а ссылка хранится в ext_videos.
"""
import base64
import hashlib
import re
from dataclasses import dataclass

from app.db.models import ExtVideo

PLATFORMS = {"r": ("rutube", "RuTube"), "v": ("vk", "VK Видео"), "i": ("instagram", "Instagram")}
LETTER = {code: letter for letter, (code, _) in PLATFORMS.items()}

_RUTUBE = re.compile(r"(?:https?://)?(?:www\.|m\.)?rutube\.ru/(?:video(?:/private)?|shorts|play/embed)/"
                     r"([0-9a-f]{32})/?(\?p=[\w-]+)?", re.I)
_VK = re.compile(r"(?:https?://)?(?:www\.|m\.|new\.)?(?:vk\.com|vk\.ru|vkvideo\.ru)/"
                 r"(?:[^\s?#]*\?(?:[^\s#]*&)?z=)?(?:video|clip)(-?\d+_\d+)", re.I)
_INSTAGRAM = re.compile(r"(?:https?://)?(?:www\.|m\.)?(?:instagram\.com|instagr\.am)/(?:[\w.]+/)?(?:p|reels?|tv)/"
                        r"([\w-]{5,64})", re.I)


@dataclass(frozen=True)
class Link:
    platform: str     # rutube | vk | instagram
    key: str          # номер видео на площадке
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


def name_of(video_id: str) -> str:
    """«RuTube», «VK Видео», «Instagram»; для YouTube — «YouTube»."""
    if is_ext(video_id) and len(video_id) > 1 and video_id[1] in PLATFORMS:
        return PLATFORMS[video_id[1]][1]
    return "YouTube"


def extract_links(text: str) -> list[Link]:
    """Ссылки на видео RuTube, VK и Instagram в порядке появления, без повторов."""
    found: list[tuple[int, Link]] = []
    for m in _RUTUBE.finditer(text or ""):
        key, private = m.group(1).lower(), m.group(2)
        url = f"https://rutube.ru/video/{'private/' if private else ''}{key}/" + (private or "")
        found.append((m.start(), Link("rutube", key, url)))
    for m in _VK.finditer(text or ""):
        found.append((m.start(), Link("vk", m.group(1), f"https://vk.com/video{m.group(1)}")))
    for m in _INSTAGRAM.finditer(text or ""):
        found.append((m.start(), Link("instagram", m.group(1), f"https://www.instagram.com/p/{m.group(1)}/")))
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
    return row


async def url_of(s, video_id: str) -> str | None:
    row = await s.get(ExtVideo, video_id)
    return row.url if row else None
