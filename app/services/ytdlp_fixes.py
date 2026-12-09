"""Заплатки к yt-dlp — для его ошибок, которые ещё не исправлены в нём самом.

Каждая заплатка маленькая и безопасная: если yt-dlp изменится и заплатка перестанет подходить, она просто
не применится, а yt-dlp будет работать как есть. Когда исправление появится в yt-dlp, заплатку можно убрать.

- VK: у видео с автоматическими субтитрами VK присылает субтитры без названия (title: null), и yt-dlp падает
  на `sub.get('title', '.srt').split('.')` с «'NoneType' object has no attribute 'split'» — видео не скачать вовсе.
  Подставляем название по ссылке на субтитры (.vtt/.srt) до того, как yt-dlp его разберёт.
"""
import logging

log = logging.getLogger(__name__)


def fix_vk_subs(obj, depth: int = 0) -> int:
    """В ответе VK найти субтитры без названия и подставить расширение. Возвращает, сколько исправлено."""
    if depth > 8:
        return 0
    fixed = 0
    if isinstance(obj, dict):
        subs = obj.get("subs")
        if isinstance(subs, list):
            for sub in subs:
                if isinstance(sub, dict) and not isinstance(sub.get("title"), str):
                    url = sub.get("url") if isinstance(sub.get("url"), str) else ""
                    sub["title"] = ".srt" if url.split("?")[0].endswith(".srt") else ".vtt"
                    fixed += 1
        for value in obj.values():
            if isinstance(value, (dict, list)):
                fixed += fix_vk_subs(value, depth + 1)
    elif isinstance(obj, list):
        for value in obj:
            if isinstance(value, (dict, list)):
                fixed += fix_vk_subs(value, depth + 1)
    return fixed


def _patch_vk() -> bool:
    try:
        from yt_dlp.extractor import vk
    except Exception:  # noqa: BLE001
        return False
    base = getattr(vk, "VKBaseIE", None)
    orig = getattr(base, "_download_payload", None)
    if base is None or orig is None:
        return False
    if getattr(orig, "_infobot_fixed", False):
        return True
    base._infobot_orig_download_payload = orig

    def _download_payload(self, *args, **kwargs):
        payload = self._infobot_orig_download_payload(*args, **kwargs)
        try:
            fix_vk_subs(payload)
        except Exception:  # noqa: BLE001 — заплатка не должна мешать
            log.exception("vk subs fix failed")
        return payload

    _download_payload._infobot_fixed = True
    base._download_payload = _download_payload
    return True


def apply() -> dict[str, bool]:
    """Применить все заплатки (повторный вызов ничего не меняет)."""
    return {"vk_subs": _patch_vk()}
