"""Субтитры через youtube-transcript-api (+ резидентный прокси против банов YouTube)."""
import asyncio
import logging
from xml.etree.ElementTree import ParseError

from requests.exceptions import RequestException
from youtube_transcript_api import (
    AgeRestricted,
    IpBlocked,
    NoTranscriptFound,
    PoTokenRequired,
    RequestBlocked,
    TranscriptsDisabled,
    VideoUnavailable,
    VideoUnplayable,
    YouTubeRequestFailed,
    YouTubeTranscriptApi,
)
from youtube_transcript_api.proxies import GenericProxyConfig, WebshareProxyConfig

from .base import Blocked, NoTranscript, Segment, Transcript, TranscriptError

log = logging.getLogger(__name__)

# «Видео нельзя воспроизвести» — YouTube объясняет почему, иногда на языке прокси. Слова причины → что сказать
# человеку. None — субтитры не дали, но звук скачать, может, получится: пробуем распознать речь (Blocked).
_UNPLAYABLE = [
    (("not a bot", "не бот", "unusual traffic", "необычный трафик"), None),
    (("private", "приватн", "частн"), "Видео приватное — его видит только автор."),
    (("members", "join this channel", "спонсор", "участник"), "Видео только для спонсоров канала — бот его не видит."),
    (("live event", "premiere", "will begin", "трансляци", "премьер", "начнётся", "начнется"),
     "Это трансляция или премьера, которая ещё не началась. Пришлите ссылку, когда видео выйдет."),
    (("payment", "purchase", "rent", "оплат", "купить", "покуп", "прокат"), "Это платное видео — такие бот не обрабатывает."),
]


def unplayable(e: VideoUnplayable) -> TranscriptError:
    """Ошибка «нельзя воспроизвести» → понятная причина, а если она временная или непонятная (блокировка по стране,
    «докажите, что вы не бот») — Blocked: тогда бот попробует скачать звук и распознать речь сам."""
    text = " ".join([e.reason or "", *(e.sub_reasons or [])]).lower()
    for words, message in _UNPLAYABLE:
        if any(w in text for w in words):
            return Blocked("YouTube не отдал субтитры серверу.") if message is None else TranscriptError(message)
    return Blocked("YouTube не отдал субтитры этого видео.")


def pick_transcript(transcripts: list, preferred: list[str]):
    """Выбор дорожки:
    1) ручные субтитры на языке оригинала (язык авто-субтитров = язык речи);
    2) ручные на предпочитаемом языке; 3) авто-субтитры; 4) что есть."""
    manual = [t for t in transcripts if not t.is_generated]
    generated = [t for t in transcripts if t.is_generated]
    original = generated[0].language_code if generated else None
    for t in manual:
        if original and t.language_code.split("-")[0] == original.split("-")[0]:
            return t
    for lang in preferred:
        for t in manual:
            if t.language_code.split("-")[0] == lang:
                return t
    if generated:
        return generated[0]
    if manual:
        return manual[0]
    return None


class YTATranscriptProvider:
    name = "youtube-transcript-api"

    def __init__(self, preferred_languages: list[str], webshare_user=None, webshare_pass=None, proxy_url=None):
        if webshare_user and webshare_pass:
            proxy = WebshareProxyConfig(proxy_username=webshare_user, proxy_password=webshare_pass)
        elif proxy_url:
            proxy = GenericProxyConfig(http_url=proxy_url, https_url=proxy_url)
        else:
            proxy = None
        self._preferred = preferred_languages
        self._proxy = proxy

    def _get_sync(self, video_id: str) -> Transcript:
        api = YouTubeTranscriptApi(proxy_config=self._proxy)
        try:
            tl = list(api.list(video_id))
            chosen = pick_transcript(tl, self._preferred)
            if chosen is None:
                raise NoTranscript("У этого видео нет субтитров.")
            fetched = chosen.fetch()
        except (TranscriptsDisabled, NoTranscriptFound):
            raise NoTranscript("У этого видео нет субтитров.")
        except (IpBlocked, RequestBlocked, PoTokenRequired):
            raise Blocked("YouTube временно ограничил запросы с сервера.")
        except (RequestException, YouTubeRequestFailed, ParseError) as e:
            # сеть и прокси: «слишком много запросов» (429, страница google.com/sorry), обрыв, таймаут, пустой ответ
            log.warning("youtube subtitles for %s: %s", video_id, str(e)[:300])
            raise Blocked("YouTube временно ограничил запросы с сервера.") from e
        except AgeRestricted:
            raise TranscriptError("Видео с возрастным ограничением — субтитры недоступны.")
        except VideoUnavailable:
            raise TranscriptError("Видео недоступно (удалено или приватное).")
        except VideoUnplayable as e:
            log.info("youtube unplayable %s: %s | %s", video_id, e.reason, "; ".join(e.sub_reasons or []))
            raise unplayable(e) from e
        segments = [Segment(s.start, s.text.replace("\n", " ").strip()) for s in fetched.snippets if s.text.strip()]
        return Transcript(video_id, chosen.language_code, chosen.is_generated, segments, self.name)

    async def get(self, video_id: str) -> Transcript:
        return await asyncio.to_thread(self._get_sync, video_id)
