"""
╔══════════════════════════════════════════════════════════════════╗
║                    Multi-Starboard Bot  v3.3                   ║
╚══════════════════════════════════════════════════════════════════╝
"""

from __future__ import annotations

import asyncio
import datetime
import io
import json
import mimetypes
import os
import re
import sys
import tempfile
import traceback
from urllib.parse import urlparse

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands
from dotenv import load_dotenv

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", line_buffering=True)

# ════════════════════════════════════════════════
# 環境變數 & 全域常數
# ════════════════════════════════════════════════

load_dotenv()
BOT_TOKEN = os.getenv("BOT_TOKEN")
GUILD_ID  = os.getenv("GUILD_ID")

CONFIG_FILE            = "multi_starboard_config.json"
SETTINGS_KEY           = "__settings__"
INDEX_KEY              = "__index__"     # {原始訊息ID(str): {"star_id": int, "preview_id": int|None}}
DEFAULT_WITHDRAW_EMOJI = "👎"
DEFAULT_COLOR          = 0xFFAC33
MAX_GALLERY_EMBEDS     = 4               # embed 最多顯示幾張圖（Discord 限制）
MAX_ARCHIVE_FILES      = 20              # 單則推文最多備份幾個媒體檔（X 單則推文最多 20 張圖）
MAX_FXTWITTER_LINKS    = 3               # 單則訊息最多查詢幾個 FixTweet 連結的媒體
MAX_EMBED_FIELD_CHARS  = 1000            # embed field value 上限 1024，保留一點餘裕
MAX_ARCHIVE_FILE_SIZE  = 25 * 1024 * 1024  # 25MB：獨立於伺服器實際上傳上限的硬上限，
                                            # 避免 Boost 過的伺服器（上限可達 500MB）在
                                            # 免費層小 VM 上下載/上傳超大檔案耗光頻寬與資源

# 媒體下載暫存檔目錄——刻意放在專案資料夾底下而非系統預設的 tempfile 目錄，
# 因為很多 Linux 發行版把 /tmp 掛載成 tmpfs（其實是用 RAM），
# 免費層 VM 記憶體本來就吃緊，用 tmpfs 等於沒有把資料從記憶體移出去。
# 放在專案資料夾則保證落在實際磁碟上。
_TEMP_MEDIA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".starboard_tmp")
os.makedirs(_TEMP_MEDIA_DIR, exist_ok=True)


def _cleanup_temp_media_dir() -> None:
    """清掉上次程式非正常結束（crash/kill）時來不及刪除的暫存媒體檔。"""
    for name in os.listdir(_TEMP_MEDIA_DIR):
        try:
            os.remove(os.path.join(_TEMP_MEDIA_DIR, name))
        except OSError:
            pass

# ════════════════════════════════════════════════
# Regex
# ════════════════════════════════════════════════

_URL_RE = re.compile(r"https?://[^\s<>]+", re.IGNORECASE)

# 「幾乎必定是影片」的網域——貼出連結本身就代表有影片要播放。
# fxtwitter / vxtwitter / twitter / x.com / reddit 等平台的連結
# 可能是純文字或圖片推文，不在這裡，改由 embed.video 動態判斷。
_ALWAYS_VIDEO_DOMAINS = (
    "youtu.be", "youtube.com", "m.youtube.com",
    "tiktok.com", "vm.tiktok.com",
    "clips.twitch.tv", "twitch.tv", "kick.com",
    "streamable.com", "gfycat.com",
    "v.redd.it",        # reddit 影片直連（非 reddit.com 貼文）
)

_FXTWITTER_DOMAINS = ("fxtwitter.com", "vxtwitter.com", "fixupx.com")

_FXTWITTER_STATUS_RE = re.compile(
    r"https?://(?:www\.)?(?:fxtwitter|vxtwitter|fixupx)\.com/([^/\s<>?#]+)/status(?:es)?/(\d+)",
    re.IGNORECASE,
)
_FXTWITTER_API_URL = "https://api.fxtwitter.com/{user}/status/{status_id}"

# 下載媒體時偽裝成瀏覽器 User-Agent，避免 Twitter/X 的 CDN
# 對預設的 aiohttp User-Agent 回傳 403。
_DOWNLOAD_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    )
}

# ════════════════════════════════════════════════
# Config 快取 & 非同步 Lock
# ════════════════════════════════════════════════

_config_cache: dict | None = None
_config_lock  = asyncio.Lock()


def _load_config_sync() -> dict:
    """同步讀取 JSON（僅供啟動時使用）。"""
    if not os.path.exists(CONFIG_FILE):
        return {
            SETTINGS_KEY: {
                "withdraw_emoji":   DEFAULT_WITHDRAW_EMOJI,
                "allow_self_star":  True,
                "blacklist":        [],
                "log_channel_id":   None,
                "error_channel_id": None,
                "gallery_enabled":  True,
                "archive_enabled":  True,
            },
            INDEX_KEY: {},
        }

    with open(CONFIG_FILE, "r", encoding="utf-8") as f:
        data: dict = json.load(f)

    _migrate(data)
    return data


def _migrate(data: dict) -> None:
    """就地補齊缺少的欄位，向後相容舊格式。"""
    if not isinstance(data.get(SETTINGS_KEY), dict):
        data[SETTINGS_KEY] = {}
    s = data[SETTINGS_KEY]
    s.setdefault("withdraw_emoji",   DEFAULT_WITHDRAW_EMOJI)
    s.setdefault("allow_self_star",  True)
    s.setdefault("blacklist",        [])
    s.setdefault("log_channel_id",   None)
    s.setdefault("error_channel_id", None)
    s.setdefault("gallery_enabled",  True)   # 多圖畫廊開關，預設開啟
    s.setdefault("archive_enabled",  True)   # FixTweet 媒體備份開關，預設開啟（關閉可省頻寬）

    data.setdefault(INDEX_KEY, {})

    for k, v in list(data.items()):
        if k in (SETTINGS_KEY, INDEX_KEY):
            continue
        if isinstance(v, int):
            data[k] = {"channel_id": v, "min_count": 1, "color": DEFAULT_COLOR, "allow_self_star": None}
        elif isinstance(v, dict):
            v.setdefault("min_count", 1)
            v.setdefault("color", DEFAULT_COLOR)
            v.setdefault("allow_self_star", None)   # None = 繼承全域設定


def get_config() -> dict:
    """取得快取中的設定（不讀磁碟）。若快取未初始化則同步載入。"""
    global _config_cache
    if _config_cache is None:
        _config_cache = _load_config_sync()
    return _config_cache


async def save_config(data: dict | None = None) -> None:
    """
    非同步安全寫入設定。
    - 傳入 data 時更新快取並寫磁碟
    - 不傳時直接把目前快取寫磁碟
    asyncio.Lock 確保同時間只有一個 coroutine 在寫入，防止資料競爭。
    run_in_executor 把 blocking I/O 丟到 thread pool，不阻塞 event loop。
    """
    global _config_cache
    async with _config_lock:
        if data is not None:
            _config_cache = data
        if _config_cache is None:
            return
        loop = asyncio.get_event_loop()
        await loop.run_in_executor(None, _write_json, _config_cache)


def _write_json(data: dict) -> None:
    """實際寫入 JSON 的同步函數，由 executor 呼叫。"""
    with open(CONFIG_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=4)


# ════════════════════════════════════════════════
# ID 對照表操作（O(1) 查詢，取代 history 掃描）
# ════════════════════════════════════════════════

def _index_get(config: dict, orig_id: int) -> dict | None:
    return config[INDEX_KEY].get(str(orig_id))

def _index_set(
    config: dict,
    orig_id: int,
    star_id: int,
    extra_ids: list[int],       # 按順序：[unfurl_id, img2_id, img3_id, ...]
    emoji_str: str,
) -> None:
    """
    寫入 index。

    extra_ids 按發送順序儲存所有「主貼文以外」的附屬訊息 ID：
      index 0 = unfurl 連結那則（若有）
      index 1+ = 圖二、圖三……的獨立訊息（若有）
    刪除時直接全部清掉，不需要分辨類型。

    emoji_str 記錄「當初是用哪個 emoji 上榜的」——撤回時要靠這個知道該去
    原始訊息清哪個 emoji 的反應。不能單靠 Starboard 頻道 ID 反推，因為
    同一個頻道可能同時被兩個不同 emoji 設定共用（例如 /starboard_add 設定
    ✍️ 和 🎷 都指到同一個頻道），這時反推會猜錯 emoji。
    """
    config[INDEX_KEY][str(orig_id)] = {
        "star_id":   star_id,
        "extra_ids": extra_ids,   # 取代舊的 preview_id（單一 int）
        "emoji":     emoji_str,
    }

def _index_del(config: dict, orig_id: int) -> None:
    config[INDEX_KEY].pop(str(orig_id), None)


async def _fetch_starboard_msgs(
    star_channel: discord.TextChannel,
    orig_id: int,
    config: dict,
) -> tuple[discord.Message | None, list[discord.Message]]:
    """
    平行 fetch 主貼文與所有附屬訊息。
    回傳 (main_msg, extra_msgs)。
    extra_msgs 順序與 extra_ids 相同（unfurl 在前，圖二以後在後）。
    """
    entry = _index_get(config, orig_id)
    if not entry:
        return None, []

    star_id   = entry["star_id"]
    extra_ids = entry.get("extra_ids") or []

    # 向後相容舊格式（preview_id 單一 int）
    if not extra_ids and entry.get("preview_id"):
        extra_ids = [entry["preview_id"]]

    tasks   = [_safe_fetch(star_channel, star_id)] + [_safe_fetch(star_channel, eid) for eid in extra_ids]
    results = await asyncio.gather(*tasks)

    main_msg   = results[0]
    extra_msgs = [m for m in results[1:] if m is not None]
    return main_msg, extra_msgs


async def _safe_fetch(channel: discord.TextChannel, msg_id: int) -> discord.Message | None:
    try:
        return await channel.fetch_message(msg_id)
    except Exception:
        return None


# ════════════════════════════════════════════════
# Bot 初始化
# ════════════════════════════════════════════════

class MyBot(commands.Bot):
    def __init__(self):
        # 只申請實際用到的 intents，而非 Intents.all()。
        # members/presences 這類特權 intent 會讓 Discord 針對伺服器內「每個成員」
        # 的上下線、typing 等事件持續推播給 bot，在成員數多的伺服器會大幅增加
        # gateway 流量與記憶體（member cache），對資源有限的 VM 不必要。
        # message_content 是唯一需要的特權 intent（判斷訊息是否為 fxtwitter 連結）。
        intents = discord.Intents.default()
        intents.message_content = True
        super().__init__(command_prefix="!", intents=intents)

    async def setup_hook(self):
        _cleanup_temp_media_dir()   # 清掉上次異常關閉可能留下的暫存檔
        get_config()   # 啟動時預熱快取
        if GUILD_ID:
            guild = discord.Object(id=int(GUILD_ID))
            self.tree.copy_global_to(guild=guild)
            await self.tree.sync(guild=guild)
            print(f"[BOOT] slash commands synced to guild {GUILD_ID}")
        else:
            await self.tree.sync()
            print("[BOOT] slash commands synced globally")


bot = MyBot()

# ════════════════════════════════════════════════
# 日誌 & 報錯頻道
# ════════════════════════════════════════════════

async def _send_log(embed: discord.Embed) -> None:
    """發送日誌 embed 到 log_channel（若有設定）。"""
    cid = get_config()[SETTINGS_KEY].get("log_channel_id")
    if not cid:
        return
    ch = bot.get_channel(int(cid))
    if isinstance(ch, discord.TextChannel):
        try:
            await ch.send(embed=embed)
        except Exception:
            pass


async def _send_error(title: str, detail: str) -> None:
    """
    發送錯誤通知到 error_channel（若有設定）。
    不管有沒有設定頻道，都會印在 console。
    """
    print(f"[ERROR] {title}: {detail}")
    cid = get_config()[SETTINGS_KEY].get("error_channel_id")
    if not cid:
        return
    ch = bot.get_channel(int(cid))
    if isinstance(ch, discord.TextChannel):
        embed = discord.Embed(
            title=f"⚠️ {title}",
            description=f"```{detail[:1900]}```",
            color=0xFF4444,
            timestamp=datetime.datetime.now(),
        )
        try:
            await ch.send(embed=embed)
        except Exception:
            pass


# ════════════════════════════════════════════════
# 工具：設定讀取
# ════════════════════════════════════════════════

def _settings(config: dict) -> dict:
    return config[SETTINGS_KEY]

def _get_withdraw_emoji(config: dict) -> str:
    return _settings(config).get("withdraw_emoji") or DEFAULT_WITHDRAW_EMOJI

def _is_blacklisted(config: dict, channel_id: int) -> bool:
    return channel_id in (_settings(config).get("blacklist") or [])

def _self_star_allowed(config: dict, emoji_str: str) -> bool:
    """
    判斷是否允許自踩。
    emoji 層級設定優先；None 表示繼承全域設定。
    """
    entry = config.get(emoji_str)
    if isinstance(entry, dict):
        per = entry.get("allow_self_star")
        if per is not None:
            return bool(per)
    return bool(_settings(config).get("allow_self_star", True))

def _get_emoji_for_channel(config: dict, star_channel_id: int) -> str | None:
    """根據 Starboard 頻道 ID 反查 emoji（撤回時用）。"""
    for k, entry in config.items():
        if k in (SETTINGS_KEY, INDEX_KEY):
            continue
        cid = entry if isinstance(entry, int) else entry.get("channel_id")
        if int(cid or 0) == star_channel_id:
            return k
    return None

def _get_color(config: dict, emoji_str: str) -> int:
    entry = config.get(emoji_str)
    if isinstance(entry, dict):
        return int(entry.get("color") or DEFAULT_COLOR)
    return DEFAULT_COLOR


# ════════════════════════════════════════════════
# 工具：媒體偵測 & URL 擷取
# ════════════════════════════════════════════════

def _has_video_media(msg: discord.Message) -> bool:
    """
    判斷訊息是否含有需要 unfurl 的影片。

    三個來源，任一成立就回傳 True：
    1. 直接上傳的影片附件（content_type: video/）
    2. 訊息 URL 屬於「幾乎必定是影片」的網域（YouTube、TikTok 等）
    3. Discord 已展開的 embed 中有 video 欄位
       → fxtwitter 影片推文 Discord 展開後 embed.video 會有值，
         純圖或純文字推文則不會，這樣才能準確區分。

    ⚠️ fxtwitter / twitter / reddit 不放進網域白名單，
       因為這些連結可能是文字或圖片，不一定是影片。
    """
    # 來源 1：影片附件
    if any((a.content_type or "").lower().startswith("video/") for a in msg.attachments):
        return True

    # 來源 2：URL 屬於必定是影片的網域
    for m in _URL_RE.finditer(msg.content or ""):
        if any(d in m.group(0).lower() for d in _ALWAYS_VIDEO_DOMAINS):
            return True

    # 來源 3：Discord embed 已偵測到影片（適用 fxtwitter 影片推文等）
    for e in msg.embeds:
        try:
            if e.video and e.video.url:
                return True
        except Exception:
            continue

    return False


def _extract_unfurl_url(msg: discord.Message) -> str | None:
    """
    取得最適合補送 unfurl 的單一 URL。

    優先順序：
    1. 影片附件直接用附件 URL
    2. 訊息文字中第一個屬於必定影片網域的 URL
    3. 訊息文字中第一個 http/https URL（fxtwitter 影片推文走這條，
       Discord 展開後 embed.video 有值但連結本身還是要靠原始 URL 拿）
    """
    # 來源 1：影片附件
    for a in msg.attachments:
        if (a.content_type or "").lower().startswith("video/"):
            return a.url

    # 來源 2 & 3：從訊息文字取第一個 URL
    # 先找必定是影片的網域，找不到就取第一個任意 URL（給 fxtwitter 等用）
    first_url: str | None = None
    for m in _URL_RE.finditer(msg.content or ""):
        url = m.group(0)
        if first_url is None:
            first_url = url
        if any(d in url.lower() for d in _ALWAYS_VIDEO_DOMAINS):
            return url   # 必定是影片的網域，優先回傳

    return first_url   # 回傳第一個 URL（可能是 fxtwitter 等），或 None

def _collect_image_urls(msg: discord.Message) -> list[str]:
    """
    收集訊息中所有靜態圖片 URL，供多圖畫廊使用。

    來源優先順序：
    1. 附件中明確標示為 image/* 的檔案
    2. 附件中未標示 content_type 且非影片的檔案（fallback）
    3. 訊息所有 embed 的 image / thumbnail（fxtwitter 多圖會產生多個 embed）
    """
    urls: list[str] = []

    # 1 & 2：附件
    for a in msg.attachments:
        ct = (a.content_type or "").lower()
        if ct.startswith("image/"):
            urls.append(a.url)
        elif not ct and not a.url.lower().split("?")[0].endswith((".mp4", ".mov", ".webm", ".avi")):
            # 沒有 content_type 且副檔名不像影片 → 當圖片處理
            urls.append(a.url)

    # 3：embed 圖（附件沒有才從 embed 抓，避免重複）
    if not urls:
        for e in msg.embeds:
            try:
                if e.video and e.video.url:
                    continue   # 影片的封面縮圖不算圖片，避免跟影片備份重複
                if e.image and e.image.url:
                    urls.append(e.image.url)
                elif e.thumbnail and e.thumbnail.url:
                    urls.append(e.thumbnail.url)
            except Exception:
                continue

    return urls


def _is_fxtwitter_message(msg: discord.Message) -> bool:
    """只對 FixTweet 系列連結做媒體備份，避免改變一般 Starboard 的行為。"""
    content = (msg.content or "").lower()
    return any(domain in content for domain in _FXTWITTER_DOMAINS)


async def _fetch_fxtwitter_media(
    msg: discord.Message,
    log: str,
) -> tuple[list[str], list[str]] | None:
    """
    用 FxTwitter API 取得推文完整的圖片與影片網址，回傳 (photos, videos)。

    為什麼不直接用 Discord 的 embed：一則訊息最多只有 10 個 embed，
    X 單則推文最多 20 張圖，用 embed 永遠看不到第 11 張以後。
    API 失敗（逾時、非 200、格式不符）回傳 None，由呼叫端退回 embed 的結果。
    """
    targets: list[tuple[str, str]] = []
    seen: set[str] = set()
    for m in _FXTWITTER_STATUS_RE.finditer(msg.content or ""):
        user, status_id = m.group(1), m.group(2)
        if status_id not in seen:
            seen.add(status_id)
            targets.append((user, status_id))
    targets = targets[:MAX_FXTWITTER_LINKS]
    if not targets:
        return None

    photos: list[str] = []
    videos: list[str] = []
    timeout = aiohttp.ClientTimeout(total=10)
    try:
        async with aiohttp.ClientSession(timeout=timeout, headers=_DOWNLOAD_HEADERS) as session:
            for user, status_id in targets:
                api_url = _FXTWITTER_API_URL.format(user=user, status_id=status_id)
                async with session.get(api_url) as response:
                    if response.status != 200:
                        print(f"[{log}] FXAPI-FAIL  HTTP {response.status}  {api_url}")
                        return None
                    data = await response.json(content_type=None)
                media = ((data or {}).get("tweet") or {}).get("media") or {}
                for item in media.get("all") or []:
                    url = item.get("url")
                    if not url:
                        continue
                    if item.get("type") == "photo":
                        photos.append(url)
                    elif item.get("type") in ("video", "gif"):
                        videos.append(url)
    except Exception as exc:
        print(f"[{log}] FXAPI-FAIL  {type(exc).__name__}")
        return None
    return photos, videos


def _collect_video_urls(msg: discord.Message) -> list[str]:
    """取得 Discord 從 FixTweet 展開後提供的實際影片網址。"""
    urls: list[str] = []
    for attachment in msg.attachments:
        if (attachment.content_type or "").lower().startswith("video/"):
            urls.append(attachment.url)

    for embed in msg.embeds:
        try:
            if embed.video:
                url = embed.video.url or embed.video.proxy_url
                if url:
                    urls.append(url)
        except Exception:
            continue
    return urls


def _media_filename(url: str, content_type: str | None, index: int) -> str:
    """為重新上傳的媒體產生安全且有副檔名的檔名。"""
    path_name = os.path.basename(urlparse(url).path)
    extension = os.path.splitext(path_name)[1]
    if not extension:
        extension = mimetypes.guess_extension((content_type or "").split(";", 1)[0]) or ".bin"
    return f"starboard-media-{index:02d}{extension[:10]}"


async def _archive_media(
    star_channel: discord.TextChannel,
    urls: list[str],
    max_file_size: int,
    guild_id: int | None,
    log: str,
) -> tuple[list[int], list[str]]:
    """
    下載媒體並以附件形式重新上傳。

    分兩階段：
    1. 逐一下載，直接串流寫入磁碟暫存檔（見 _TEMP_MEDIA_DIR），不整包讀進記憶體。
       這是真正解決記憶體問題的部分——用 io.BytesIO 整包讀進記憶體才會讓尖峰
       用量隨檔案大小/數量增加，在免費層小 VM（如 e2-micro/f1-micro）容易 OOM。
       磁碟暫存檔沒有這個問題，因為 discord.File 用路徑上傳時是用串流方式
       從磁碟讀取送出，不會整包塞進記憶體。
    2. 把下載好的檔案盡量合併成同一則訊息送出（附件總大小不超過該伺服器單則
       訊息的上傳上限才合併），只有真的遇到大量大檔案時才自動拆成下一則。
       這樣一般 1~4 張圖的推文仍然只會有一則「⬇ 媒體備份」訊息，不會像
       每個檔案都各自一則那樣把頻道洗版。
    """
    failures: list[str] = []
    unique_urls = list(dict.fromkeys(urls))[:MAX_ARCHIVE_FILES]
    per_file_max = min(max_file_size, MAX_ARCHIVE_FILE_SIZE)
    timeout = aiohttp.ClientTimeout(total=60)

    # 階段一：下載（串流寫入磁碟）
    downloaded: list[tuple[str, str, int]] = []   # (tmp_path, filename, size)
    async with aiohttp.ClientSession(timeout=timeout, headers=_DOWNLOAD_HEADERS) as session:
        for index, url in enumerate(unique_urls, start=1):
            tmp_path: str | None = None
            try:
                async with session.get(url, allow_redirects=True) as response:
                    if response.status != 200:
                        failures.append(f"媒體 {index} 下載失敗：HTTP {response.status}")
                        continue
                    if response.content_length is not None and response.content_length > per_file_max:
                        failures.append(f"媒體 {index} 超過 {per_file_max // (1024 * 1024)} MB 備份上限")
                        continue

                    fd, tmp_path = tempfile.mkstemp(prefix="media-", dir=_TEMP_MEDIA_DIR)
                    oversized = False
                    with os.fdopen(fd, "wb") as f:
                        async for chunk in response.content.iter_chunked(65536):
                            f.write(chunk)
                            if f.tell() > per_file_max:
                                oversized = True
                                break

                    if oversized:
                        failures.append(f"媒體 {index} 超過 {per_file_max // (1024 * 1024)} MB 備份上限")
                        os.remove(tmp_path)
                        continue

                    content_type = response.headers.get("Content-Type")
            except Exception as exc:
                failures.append(f"媒體 {index} 下載失敗：{type(exc).__name__}")
                if tmp_path and os.path.exists(tmp_path):
                    os.remove(tmp_path)
                continue

            size = os.path.getsize(tmp_path)
            filename = _media_filename(url, content_type, index)
            downloaded.append((tmp_path, filename, size))

    if len(urls) > MAX_ARCHIVE_FILES:
        failures.append(f"僅備份前 {MAX_ARCHIVE_FILES} 個媒體檔")

    # 階段二：依「附件總大小不超過該伺服器單則訊息上傳上限」分批送出
    message_ids: list[int] = []
    batch: list[tuple[str, str]] = []
    batch_size = 0

    async def flush() -> None:
        nonlocal batch, batch_size
        if not batch:
            return
        try:
            archive_msg = await star_channel.send(
                content="⬇ 媒體備份（原推文刪除後仍可查看）" if not message_ids else None,
                files=[discord.File(p, filename=fn) for p, fn in batch],
            )
            message_ids.append(archive_msg.id)
            print(
                f"[{log}] ARCHIVE    {_msg_url(guild_id, star_channel.id, archive_msg.id)}"
                f"  files={len(batch)}"
            )
        except Exception as exc:
            failures.append(f"上傳失敗：{type(exc).__name__}")
        finally:
            for p, _ in batch:
                os.remove(p)
            batch = []
            batch_size = 0

    for tmp_path, filename, size in downloaded:
        if batch and (batch_size + size > max_file_size or len(batch) >= 10):
            await flush()
        batch.append((tmp_path, filename))
        batch_size += size
    await flush()

    return message_ids, failures


def _media_fully_loaded(msg: discord.Message) -> bool:
    """
    判斷 embed 媒體是否已經載入完成（image 或 video 任一有值）。

    刻意不看 thumbnail：影片推文的封面縮圖通常比 embed.video 更早出現，
    若把 thumbnail 也當作「已載入」的訊號，會導致等待提前結束，
    這時 embed.video 可能還是空的，_collect_video_urls() 就抓不到影片網址。
    """
    if msg.attachments:
        return True
    for e in msg.embeds:
        try:
            if (e.image and e.image.url) or (e.video and e.video.url):
                return True
        except Exception:
            continue
    return False


async def _wait_for_images(
    channel: discord.TextChannel,
    message_id: int,
) -> tuple[discord.Message, list[str]]:
    """
    等待圖片/影片 embed 載入，使用 Exponential Backoff。

    為什麼用指數退避：
    - 固定 sleep(2)*3 最多等 6 秒，但圖片可能 0.5 秒就好了
    - 指數退避第一次只等 1 秒，有圖就立刻回傳，沒圖再等 2 秒、4 秒
    - 最壞情況等 7 秒（1+2+4），比固定等法稍長但命中率更高
    """
    msg = await channel.fetch_message(message_id)
    if _media_fully_loaded(msg):
        return msg, _collect_image_urls(msg)

    delay = 1
    for _ in range(3):
        await asyncio.sleep(delay)
        delay *= 2   # 1 → 2 → 4 秒
        try:
            msg = await channel.fetch_message(message_id)
        except Exception:
            break
        if _media_fully_loaded(msg):
            break

    return msg, _collect_image_urls(msg)


# ════════════════════════════════════════════════
# 工具：Footer 格式化 & 解析
# ════════════════════════════════════════════════
# 格式：Channel ID: {頻道ID} | Message ID: {訊息ID} [| Extra IDs: id1,id2,...]
#
# 時間不放 footer——embed.timestamp 已讓 Discord 在右下角顯示原訊息時間，
# footer 重複放時間字串反而雜亂。

def _build_footer(
    channel_id: int,
    message_id: int,
    extra_ids: list[int] | None = None,
    dt: datetime.datetime | None = None,   # 保留參數避免改動所有呼叫處，但不再使用
) -> str:
    base = f"Channel ID: {channel_id} | Message ID: {message_id}"
    if extra_ids:
        return f"{base} | Extra IDs: {','.join(str(i) for i in extra_ids)}"
    return base

def _parse_footer_int(footer: str | None, key: str) -> int | None:
    if not footer:
        return None
    m = re.search(rf"{re.escape(key)}:\s*(\d+)", footer)
    return int(m.group(1)) if m else None

def _parse_channel_id(f: str | None) -> int | None: return _parse_footer_int(f, "Channel ID")
def _parse_message_id(f: str | None) -> int | None: return _parse_footer_int(f, "Message ID")

def _parse_extra_ids(footer: str | None) -> list[int]:
    """從 footer 解析 Extra IDs 欄位，回傳 list[int]（找不到回傳空 list）。
    同時向後相容舊格式的 Preview ID 單一值。"""
    if not footer:
        return []
    # 新格式：Extra IDs: 123,456,789
    m = re.search(r"Extra IDs:\s*([\d,]+)", footer)
    if m:
        return [int(x) for x in m.group(1).split(",") if x.strip().isdigit()]
    # 舊格式向後相容：Preview ID: 123
    m = re.search(r"Preview ID:\s*(\d+)", footer)
    return [int(m.group(1))] if m else []

def _get_footer_text(msg: discord.Message) -> str | None:
    if msg.embeds and msg.embeds[0].footer:
        return msg.embeds[0].footer.text
    return None


def _msg_url(guild_id: int | None, channel_id: int, message_id: int) -> str:
    """Discord 訊息直連。guild_id 未知時退回 ch=.../msg=... 純文字。"""
    if guild_id:
        return f"https://discord.com/channels/{guild_id}/{channel_id}/{message_id}"
    return f"ch={channel_id}/msg={message_id}"


# ════════════════════════════════════════════════
# 工具：Starboard 貼文格式化
# ════════════════════════════════════════════════

def _format_content(
    emoji_str: str,
    star_count: int,
    channel_mention: str,
    min_count: int,
    image_count: int = 0,
    has_video: bool = False,
) -> str:
    """
    產生 Starboard 貼文第一行文字。

    格式：{emoji} [count |] {channel} [| 含 N 張圖] [| 含影片]

    image_count / has_video 在更新數字時（on_raw_reaction_remove）不傳，
    保持預設值 0 / False，避免需要重新 fetch 原始訊息。
    數字更新路徑下媒體標示會消失，是可接受的取捨——
    若要保留需要額外儲存媒體 metadata，超出目前架構範圍。
    """
    count_part  = "" if (min_count == 1 and star_count == 1) else f" **{star_count}**"
    media_parts = []
    if image_count > 1:
        media_parts.append(f"含 {image_count} 張圖")
    elif image_count == 1:
        pass   # 單張不提示，避免廢話
    if has_video:
        media_parts.append("含影片")
    media_str = "  |  " + "  ·  ".join(media_parts) if media_parts else ""
    return f"{emoji_str}{count_part}  |  {channel_mention}{media_str}"


def _build_embeds(
    msg: discord.Message,
    image_urls: list[str],
    color: int,
    channel_id: int,
    message_id: int,
    extra_ids: list[int],
    now: datetime.datetime,
    has_unfurl: bool = False,
) -> list[discord.Embed]:
    """
    建立主貼文的 embed 清單。

    有 unfurl 時的順序設計：
      訊息一（本函數負責）：主 embed，只含圖一
      訊息二：unfurl 連結          ← 由呼叫方送出
      訊息三+：圖二、圖三……       ← 由呼叫方送出
    這樣 Discord 頻道中的視覺順序就是：原訊息 → unfurl → 圖二 → 圖三…

    無 unfurl 時（純圖片附件，沒有影片連結）：
      所有圖片並排在同一則訊息的 embeds 陣列裡（最多 4 張）。

    gallery_enabled=False：永遠只顯示第一張。

    extra_ids：所有附屬訊息 ID（unfurl + 圖二以後），供 footer 記錄。
    """
    config          = get_config()
    gallery_enabled = _settings(config).get("gallery_enabled", True)
    # footer 記錄所有附屬訊息 ID（以空格分隔，方便解析）
    footer          = _build_footer(channel_id, message_id, extra_ids, now)

    main = discord.Embed(description=msg.content or "（無文字內容）", color=color)
    main.timestamp = msg.created_at
    main.set_author(name=msg.author.display_name, icon_url=msg.author.display_avatar.url)
    main.add_field(name="原訊息", value=f"[點擊跳轉]({msg.jump_url})", inline=False)
    main.set_footer(text=footer)

    embeds = [main]

    if not image_urls:
        return embeds

    if not gallery_enabled:
        main.set_image(url=image_urls[0])
        return embeds

    if has_unfurl:
        # 有 unfurl：主貼文只放圖一，圖二以後由呼叫方作為獨立訊息送出
        main.set_image(url=image_urls[0])
        return embeds

    # 無 unfurl：全部並排在同一則訊息（最多 4 張）
    show_urls  = image_urls[:MAX_GALLERY_EMBEDS]
    extra_urls = image_urls[MAX_GALLERY_EMBEDS:]

    main.set_image(url=show_urls[0])
    for url in show_urls[1:]:
        e = discord.Embed(color=color)
        e.set_image(url=url)
        embeds.append(e)

    if extra_urls:
        # field value 上限 1024 字元，張數多（例如 20 張）時全列出來會超過，
        # 導致整則 Starboard 貼文送出失敗，所以超過就截斷。
        lines: list[str] = []
        used = 0
        for i, u in enumerate(extra_urls):
            line = f"[圖片 {i + MAX_GALLERY_EMBEDS + 1}]({u})"
            if used + len(line) + 1 > MAX_EMBED_FIELD_CHARS - 20:
                lines.append(f"…另有 {len(extra_urls) - i} 張")
                break
            lines.append(line)
            used += len(line) + 1
        main.add_field(name=f"另外 {len(extra_urls)} 張圖片", value="\n".join(lines), inline=False)

    return embeds


# ════════════════════════════════════════════════
# 撤回邏輯
# ════════════════════════════════════════════════

async def _handle_withdraw(payload: discord.RawReactionActionEvent) -> bool:
    """
    撤回流程：
    1. 確認是撤回表情 & 在 Starboard 頻道
    2. 從 index 反查 orig_id（O(1)）
    3. 平行 fetch & 平行刪除主貼文 + preview
    4. 清除原始訊息的 emoji 反應
    5. 更新 index & 存檔
    6. 送日誌
    """
    config = get_config()

    if str(payload.emoji) != _get_withdraw_emoji(config):
        return False

    star_channel_ids = {
        int((e if isinstance(e, int) else e.get("channel_id")) or 0)
        for k, e in config.items()
        if k not in (SETTINGS_KEY, INDEX_KEY)
    }
    if payload.channel_id not in star_channel_ids:
        return False

    star_channel = bot.get_channel(payload.channel_id)
    if not isinstance(star_channel, discord.TextChannel):
        return False

    try:
        reacted_msg = await star_channel.fetch_message(payload.message_id)
    except Exception:
        return True

    # 推斷 orig_id：按主貼文或任何附屬訊息（unfurl/圖片）都要能找到
    orig_id: int | None = None

    footer = _get_footer_text(reacted_msg)
    if reacted_msg.author == bot.user and _parse_message_id(footer):
        orig_id = _parse_message_id(footer)

    if orig_id is None:
        # 被按的是附屬訊息（unfurl 或圖二以後）→ 從 index 反查
        for raw_id, entry in config[INDEX_KEY].items():
            extra_ids = entry.get("extra_ids") or []
            # 向後相容舊格式
            if not extra_ids and entry.get("preview_id"):
                extra_ids = [entry["preview_id"]]
            if payload.message_id in extra_ids:
                orig_id = int(raw_id)
                break

    if orig_id is None:
        return True

    main_msg, extra_msgs = await _fetch_starboard_msgs(star_channel, orig_id, config)

    # index 裡沒有這筆紀錄時（例如貼文是另一台機器上的 bot 發的、config 被換過），
    # 改用被按的主貼文本身，以及它 footer 記錄的附屬訊息 ID 來刪。
    if main_msg is None and reacted_msg.author == bot.user and _parse_message_id(footer) == orig_id:
        main_msg = reacted_msg
        fetched = await asyncio.gather(*[_safe_fetch(star_channel, i) for i in _parse_extra_ids(footer)])
        extra_msgs = [m for m in fetched if m is not None]

    # 平行刪除主貼文與所有附屬訊息
    await asyncio.gather(*[_safe_delete(m) for m in ([main_msg] + extra_msgs) if m])

    # 清除原始反應（需 Manage Messages 權限）
    # 優先用 index 裡記錄的「當初實際用哪個 emoji 上榜」，
    # 而不是用頻道 ID 反推——因為兩個不同 emoji 設定可能共用同一個
    # Starboard 頻道（例如 ✍️ 和 🎷 都指到同一頻道），反推會猜錯 emoji，
    # 導致 clear_reaction 對著錯的 emoji 呼叫而失敗（Unknown Emoji）。
    # 舊格式的 index 項目沒有這個欄位時，才 fallback 回原本的反推方式。
    index_entry_before_del = _index_get(config, orig_id)
    orig_emoji = (
        (index_entry_before_del or {}).get("emoji")
        or _get_emoji_for_channel(config, payload.channel_id)
    )
    footer_text     = _get_footer_text(main_msg) if main_msg else footer
    orig_channel_id = _parse_channel_id(footer_text)

    if orig_channel_id and orig_emoji:
        orig_ch = bot.get_channel(orig_channel_id)
        if orig_ch:
            try:
                orig_msg = await orig_ch.fetch_message(orig_id)
                await orig_msg.clear_reaction(orig_emoji)
                print(f"  CLEAR-RXN  emoji={orig_emoji}  {orig_msg.jump_url}")
            except Exception as e:
                await _send_error("清除原始反應失敗", str(e))

    _index_del(config, orig_id)
    await save_config(config)

    # console log
    now_str = datetime.datetime.now().strftime("%H:%M:%S")
    print(f"[{now_str}] WITHDRAW  orig={_msg_url(payload.guild_id, orig_channel_id or payload.channel_id, orig_id)}  by=uid:{payload.user_id}")

    # Discord 日誌
    orig_url = _msg_url(payload.guild_id, orig_channel_id or payload.channel_id, orig_id)
    log_embed = discord.Embed(
        title       = f"撤回自 {star_channel.mention}",
        description = (
            f"**操作者** <@{payload.user_id}>\n"
            f"**原訊息** [點擊跳轉]({orig_url})\n"
            f"**原訊息ID** `{orig_id}`"
        ),
        color     = 0x888888,
        timestamp = datetime.datetime.now(),
    )
    await _send_log(log_embed)
    return True


async def _safe_delete(msg: discord.Message) -> None:
    try:
        await msg.delete()
    except Exception:
        pass


# ════════════════════════════════════════════════
# Slash 指令
# ════════════════════════════════════════════════

def _is_admin(i: discord.Interaction) -> bool:
    return i.user.guild_permissions.administrator

def _hex_to_int(hex_str: str) -> int | None:
    try:
        return int(hex_str.strip().lstrip("#"), 16)
    except ValueError:
        return None


@bot.tree.command(name="starboard_add", description="新增表情符號對應的 Starboard 頻道")
@app_commands.describe(emoji="表情符號", channel="目標頻道", min_count="最低反應數（預設 1）", color="Embed 顏色 #RRGGBB（預設 #FFAC33）")
async def starboard_add(interaction: discord.Interaction, emoji: str, channel: discord.TextChannel,
                        min_count: app_commands.Range[int, 1, 100] = 1, color: str = "#FFAC33"):
    if not _is_admin(interaction):
        return await interaction.response.send_message("❌ 需要管理員權限", ephemeral=True)
    color_int = _hex_to_int(color)
    if color_int is None:
        return await interaction.response.send_message("❌ 顏色格式錯誤，請用 #RRGGBB", ephemeral=True)
    config = get_config()
    config[emoji] = {"channel_id": channel.id, "min_count": int(min_count), "color": color_int, "allow_self_star": None}
    await save_config(config)
    await interaction.response.send_message(f"✅ {emoji} ≥ **{min_count}** 反應 → {channel.mention}（{color}）")


@bot.tree.command(name="starboard_remove", description="移除表情符號的 Starboard 設定")
@app_commands.describe(emoji="要移除的表情符號")
async def starboard_remove(interaction: discord.Interaction, emoji: str):
    if not _is_admin(interaction):
        return await interaction.response.send_message("❌ 需要管理員權限", ephemeral=True)
    config = get_config()
    if emoji not in config:
        return await interaction.response.send_message(f"❓ 找不到 {emoji}", ephemeral=True)
    del config[emoji]
    await save_config(config)
    await interaction.response.send_message(f"🗑️ 已移除 {emoji}")


@bot.tree.command(name="starboard_threshold", description="更新上榜門檻")
@app_commands.describe(emoji="表情符號", min_count="新門檻")
async def starboard_threshold(interaction: discord.Interaction, emoji: str, min_count: app_commands.Range[int, 1, 100] = 1):
    if not _is_admin(interaction):
        return await interaction.response.send_message("❌ 需要管理員權限", ephemeral=True)
    config = get_config()
    if emoji not in config:
        return await interaction.response.send_message(f"❓ 找不到 {emoji}", ephemeral=True)
    config[emoji]["min_count"] = int(min_count)
    await save_config(config)
    await interaction.response.send_message(f"✅ {emoji} 門檻更新為 **{min_count}**")


@bot.tree.command(name="starboard_color", description="更新 Embed 顏色")
@app_commands.describe(emoji="表情符號", color="顏色 #RRGGBB")
async def starboard_color(interaction: discord.Interaction, emoji: str, color: str):
    if not _is_admin(interaction):
        return await interaction.response.send_message("❌ 需要管理員權限", ephemeral=True)
    color_int = _hex_to_int(color)
    if color_int is None:
        return await interaction.response.send_message("❌ 顏色格式錯誤", ephemeral=True)
    config = get_config()
    if emoji not in config:
        return await interaction.response.send_message(f"❓ 找不到 {emoji}", ephemeral=True)
    config[emoji]["color"] = color_int
    await save_config(config)
    await interaction.response.send_message(f"✅ {emoji} 顏色更新為 {color}")


@bot.tree.command(name="starboard_list", description="查看所有 Starboard 設定")
async def starboard_list(interaction: discord.Interaction):
    config  = get_config()
    entries = {k: v for k, v in config.items() if k not in (SETTINGS_KEY, INDEX_KEY)}
    if not entries:
        return await interaction.response.send_message("（目前沒有設定）", ephemeral=True)
    lines = []
    for emoji, entry in entries.items():
        cid   = entry if isinstance(entry, int) else entry.get("channel_id")
        mc    = 1 if isinstance(entry, int) else entry.get("min_count", 1)
        color = hex(_get_color(config, emoji))
        lines.append(f"- {emoji} → <#{cid}>（門檻：{mc}，顏色：{color}）")
    await interaction.response.send_message("\n".join(lines), ephemeral=True)


@bot.tree.command(name="starboard_blacklist_add", description="將頻道加入黑名單")
@app_commands.describe(channel="要加入黑名單的頻道")
async def blacklist_add(interaction: discord.Interaction, channel: discord.TextChannel):
    if not _is_admin(interaction):
        return await interaction.response.send_message("❌ 需要管理員權限", ephemeral=True)
    config = get_config()
    bl: list = _settings(config).setdefault("blacklist", [])
    if channel.id in bl:
        return await interaction.response.send_message(f"❓ {channel.mention} 已在黑名單", ephemeral=True)
    bl.append(channel.id)
    await save_config(config)
    await interaction.response.send_message(f"✅ {channel.mention} 已加入黑名單")


@bot.tree.command(name="starboard_blacklist_remove", description="從黑名單移除頻道")
@app_commands.describe(channel="要移除的頻道")
async def blacklist_remove(interaction: discord.Interaction, channel: discord.TextChannel):
    if not _is_admin(interaction):
        return await interaction.response.send_message("❌ 需要管理員權限", ephemeral=True)
    config = get_config()
    bl: list = _settings(config).get("blacklist", [])
    if channel.id not in bl:
        return await interaction.response.send_message(f"❓ {channel.mention} 不在黑名單", ephemeral=True)
    bl.remove(channel.id)
    await save_config(config)
    await interaction.response.send_message(f"✅ {channel.mention} 已從黑名單移除")


@bot.tree.command(name="starboard_self_star", description="設定是否允許自踩")
@app_commands.describe(allow="True=允許，False=不允許", emoji="指定 emoji（不填=設定全域）")
async def self_star(interaction: discord.Interaction, allow: bool, emoji: str = ""):
    if not _is_admin(interaction):
        return await interaction.response.send_message("❌ 需要管理員權限", ephemeral=True)
    config = get_config()
    emoji  = emoji.strip()
    if emoji:
        if emoji not in config:
            return await interaction.response.send_message(f"❓ 找不到 {emoji}", ephemeral=True)
        config[emoji]["allow_self_star"] = allow
        msg = f"✅ {emoji} 防自踩：{'允許' if allow else '不允許'}"
    else:
        _settings(config)["allow_self_star"] = allow
        msg = f"✅ 全域防自踩：{'允許' if allow else '不允許'}"
    await save_config(config)
    await interaction.response.send_message(msg)


@bot.tree.command(name="starboard_withdraw_emoji", description="設定撤回表情符號（預設 👎）")
@app_commands.describe(emoji="撤回用表情")
async def set_withdraw_emoji(interaction: discord.Interaction, emoji: str):
    if not _is_admin(interaction):
        return await interaction.response.send_message("❌ 需要管理員權限", ephemeral=True)
    emoji = (emoji or "").strip()
    if not emoji:
        return await interaction.response.send_message("❌ 不可為空", ephemeral=True)
    config = get_config()
    _settings(config)["withdraw_emoji"] = emoji
    await save_config(config)
    await interaction.response.send_message(f"✅ 撤回表情設為 {emoji}")


@bot.tree.command(name="starboard_log_channel", description="設定日誌頻道")
@app_commands.describe(channel="日誌頻道（不填則關閉）")
async def set_log_channel(interaction: discord.Interaction, channel: discord.TextChannel | None = None):
    if not _is_admin(interaction):
        return await interaction.response.send_message("❌ 需要管理員權限", ephemeral=True)
    config = get_config()
    _settings(config)["log_channel_id"] = channel.id if channel else None
    await save_config(config)
    await interaction.response.send_message(f"✅ 日誌頻道：{channel.mention if channel else '已關閉'}")


@bot.tree.command(name="starboard_error_channel", description="設定報錯頻道")
@app_commands.describe(channel="報錯頻道（不填則關閉）")
async def set_error_channel(interaction: discord.Interaction, channel: discord.TextChannel | None = None):
    if not _is_admin(interaction):
        return await interaction.response.send_message("❌ 需要管理員權限", ephemeral=True)
    config = get_config()
    _settings(config)["error_channel_id"] = channel.id if channel else None
    await save_config(config)
    await interaction.response.send_message(f"✅ 報錯頻道：{channel.mention if channel else '已關閉'}")


@bot.tree.command(name="starboard_settings", description="查看全域設定")
async def starboard_settings(interaction: discord.Interaction):
    config = get_config()
    s      = _settings(config)
    bl     = s.get("blacklist", [])
    lines  = [
        f"- 撤回表情：{_get_withdraw_emoji(config)}",
        f"- 允許自踩：{'✅' if s.get('allow_self_star', True) else '❌'}（全域預設）",
        f"- 多圖畫廊：{'✅ 開啟' if s.get('gallery_enabled', True) else '❌ 關閉'}",
        f"- FixTweet 媒體備份：{'✅ 開啟' if s.get('archive_enabled', True) else '❌ 關閉'}",
        f"- 黑名單：{' '.join(f'<#{c}>' for c in bl) if bl else '（無）'}",
        "- 日誌頻道：" + (f"<#{s['log_channel_id']}>" if s.get("log_channel_id") else "（未設定）"),
        "- 報錯頻道：" + (f"<#{s['error_channel_id']}>" if s.get("error_channel_id") else "（未設定）"),
    ]
    await interaction.response.send_message("\n".join(lines), ephemeral=True)


@bot.tree.command(name="starboard_gallery", description="開啟或關閉多圖畫廊（預設開啟）")
@app_commands.describe(enabled="True=開啟，False=關閉")
async def starboard_gallery(interaction: discord.Interaction, enabled: bool):
    """
    多圖畫廊開啟時：同一則訊息的多張圖片會各自建一個 embed 並排顯示（最多 4 張）。
    關閉時：只顯示第一張圖片，其餘忽略。
    """
    if not _is_admin(interaction):
        return await interaction.response.send_message("❌ 需要管理員權限", ephemeral=True)
    config = get_config()
    _settings(config)["gallery_enabled"] = enabled
    await save_config(config)
    status = "✅ 開啟" if enabled else "❌ 關閉"
    await interaction.response.send_message(f"多圖畫廊已設為：{status}")


@bot.tree.command(name="starboard_archive", description="開啟或關閉 FixTweet 媒體備份（下載圖片/影片另存成附件）")
@app_commands.describe(enabled="True=開啟，False=關閉")
async def starboard_archive(interaction: discord.Interaction, enabled: bool):
    """
    媒體備份開啟時：FixTweet 系列連結（fxtwitter/vxtwitter/fixupx）上榜後，
    會把圖片與影片下載並以附件形式重新上傳，原推文刪除後仍可觀看，
    但會增加頻寬用量（下載 + 重新上傳）。
    關閉時：只保留原本的 embed 連結預覽，不下載也不重新上傳，可節省頻寬。
    """
    if not _is_admin(interaction):
        return await interaction.response.send_message("❌ 需要管理員權限", ephemeral=True)
    config = get_config()
    _settings(config)["archive_enabled"] = enabled
    await save_config(config)
    status = "✅ 開啟" if enabled else "❌ 關閉（節省頻寬）"
    await interaction.response.send_message(f"FixTweet 媒體備份已設為：{status}")


# ════════════════════════════════════════════════
# 事件：新增反應
# ════════════════════════════════════════════════

@bot.event
async def on_raw_reaction_add(payload: discord.RawReactionActionEvent):
    now = datetime.datetime.now()
    log = now.strftime("%H:%M:%S")

    if await _handle_withdraw(payload):
        return

    config    = get_config()
    emoji_str = str(payload.emoji)

    if emoji_str not in config:
        return
    if _is_blacklisted(config, payload.channel_id):
        return

    entry           = config[emoji_str]
    star_channel_id = entry if isinstance(entry, int) else entry.get("channel_id")
    min_count       = 1 if isinstance(entry, int) else int(entry.get("min_count", 1))
    color           = _get_color(config, emoji_str)

    if payload.channel_id == star_channel_id:
        return

    star_channel: discord.TextChannel = bot.get_channel(star_channel_id)
    channel: discord.TextChannel      = bot.get_channel(payload.channel_id)

    try:
        msg = await channel.fetch_message(payload.message_id)
    except Exception as e:
        await _send_error("fetch 原始訊息失敗", str(e))
        return

    # 防自踩檢查
    if not _self_star_allowed(config, emoji_str) and payload.user_id == msg.author.id:
        print(f"[{log}] SELF-STAR  blocked  user={payload.user_id}  {msg.jump_url}")
        return

    star_count = sum(r.count for r in msg.reactions if str(r.emoji) == emoji_str)
    print(f"[{log}] REACTION+  emoji={emoji_str}  count={star_count}/{min_count}  author={msg.author.display_name}  {msg.jump_url}")

    if star_count < min_count:
        return

    # 等待圖片載入（Exponential Backoff）
    msg, image_urls = await _wait_for_images(channel, payload.message_id)

    unfurl_url = _extract_unfurl_url(msg) if _has_video_media(msg) else None

    old_entry    = _index_get(config, msg.id)
    old_star_id  = old_entry["star_id"]   if old_entry else None
    old_extra_ids: list[int] = (old_entry.get("extra_ids") or []) if old_entry else []
    # 向後相容
    if not old_extra_ids and old_entry and old_entry.get("preview_id"):
        old_extra_ids = [old_entry["preview_id"]]

    # FixTweet 的 embed URL 會在原推文刪除後失效，因此上榜時把所有圖與影片
    # 重新上傳至 Starboard。主 embed 仍保留，作為原始訊息當下的預覽。
    # 媒體清單優先用 FxTwitter API（不受 Discord 單則訊息 10 個 embed 的限制），
    # API 失敗才退回 Discord embed 抓到的結果。
    archive_urls: list[str] = []
    if _is_fxtwitter_message(msg) and _settings(config).get("archive_enabled", True):
        api_media = await _fetch_fxtwitter_media(msg, log)
        if api_media is not None:
            api_photos, api_videos = api_media
            image_urls   = api_photos or image_urls
            archive_urls = api_photos + api_videos
        else:
            archive_urls = image_urls + _collect_video_urls(msg)

    content_text = _format_content(
        emoji_str, star_count, channel.mention, min_count,
        image_count=len(image_urls),
        has_video=bool(unfurl_url),
    )
    embeds = _build_embeds(
        msg, image_urls, color, channel.id, msg.id,
        extra_ids=old_extra_ids,
        now=now,
        has_unfurl=bool(unfurl_url),
    )

    try:
        if old_star_id:
            # ── 更新模式 ──
            existing = await _safe_fetch(star_channel, old_star_id)
            if existing:
                await existing.edit(content=content_text, embeds=embeds)
                print(f"[{log}] UPDATE     {_msg_url(payload.guild_id, star_channel_id, old_star_id)}")
                # 數字更新不重建附屬訊息（避免重複送出），直接 return
                return

        # ── 新發模式 ──
        # 步驟一：主貼文（embed 含圖一，footer 的 extra_ids 等補完後再 edit 回來）
        star_msg = await star_channel.send(content=content_text, embeds=embeds)
        print(f"[{log}] POST       {_msg_url(payload.guild_id, star_channel_id, star_msg.id)}  images={len(image_urls)}")

        extra_ids: list[int] = []

        # 步驟二：unfurl（若有）
        if unfurl_url:
            unfurl_msg = await star_channel.send(unfurl_url)
            extra_ids.append(unfurl_msg.id)
            print(f"[{log}] UNFURL     {_msg_url(payload.guild_id, star_channel_id, unfurl_msg.id)}")

        # 步驟三：FixTweet 所有圖片與影片都上傳成 Discord 附件。
        # 這些檔案不依賴原推文／FixTweet 的 URL，日後原文刪除仍可查看。
        if archive_urls:
            max_file_size = int(star_channel.guild.filesize_limit)
            archive_msg_ids, archive_failures = await _archive_media(
                star_channel, archive_urls, max_file_size, payload.guild_id, log,
            )
            extra_ids.extend(archive_msg_ids)
            for failure in archive_failures:
                print(f"[{log}] ARCHIVE-SKIP  {failure}")
            if archive_urls and not archive_msg_ids:
                await _send_error(
                    "媒體備份全部下載失敗",
                    f"原訊息 {msg.jump_url}\n" + ("\n".join(archive_failures) or "無詳細原因"),
                )

        # 步驟四：把 extra_ids 寫回主貼文的 footer
        if extra_ids:
            final_embeds = _build_embeds(
                msg, image_urls, color, channel.id, msg.id,
                extra_ids=extra_ids,
                now=now,
                has_unfurl=bool(unfurl_url),
            )
            await star_msg.edit(embeds=final_embeds)

        _index_set(config, msg.id, star_msg.id, extra_ids, emoji_str)
        await save_config(config)

    except Exception:
        await _send_error("發送/更新 Starboard 失敗", traceback.format_exc())
        return

    # Discord 日誌
    log_embed = discord.Embed(
        title       = f"新增至 {star_channel.mention}",
        description = (
            f"**傳訊者** {msg.author.mention}\n"
            f"**來源** {channel.mention}\n"
            f"**反應** {star_count} {emoji_str}\n"
            f"**原訊息** [點擊跳轉]({msg.jump_url})\n"
            f"**原訊息ID** `{msg.id}`"
        ),
        color     = color,
        timestamp = now,
    )
    await _send_log(log_embed)


# ════════════════════════════════════════════════
# 事件：移除反應
# ════════════════════════════════════════════════

@bot.event
async def on_raw_reaction_remove(payload: discord.RawReactionActionEvent):
    config    = get_config()
    emoji_str = str(payload.emoji)

    if emoji_str not in config:
        return

    entry           = config[emoji_str]
    star_channel_id = entry if isinstance(entry, int) else entry.get("channel_id")
    min_count       = 1 if isinstance(entry, int) else int(entry.get("min_count", 1))

    star_channel: discord.TextChannel = bot.get_channel(star_channel_id)
    channel: discord.TextChannel      = bot.get_channel(payload.channel_id)

    try:
        msg = await channel.fetch_message(payload.message_id)
    except Exception:
        return

    star_count = sum(r.count for r in msg.reactions if str(r.emoji) == emoji_str)
    now        = datetime.datetime.now()
    log        = now.strftime("%H:%M:%S")
    print(f"[{log}] REACTION-  emoji={emoji_str}  remain={star_count}/{min_count}  {msg.jump_url}")

    main_msg, extra_msgs = await _fetch_starboard_msgs(star_channel, msg.id, config)
    if not main_msg:
        return

    if star_count < min_count:
        star_url = _msg_url(payload.guild_id, star_channel_id, main_msg.id)
        print(f"[{log}] DELETE     {star_url}  extras={len(extra_msgs)}")
        await asyncio.gather(*[_safe_delete(m) for m in ([main_msg] + extra_msgs) if m])
        _index_del(config, msg.id)
        await save_config(config)

        # 日誌：反應歸零/低於門檻導致的自動移除
        log_embed = discord.Embed(
            title       = f"自動移除自 {star_channel.mention}",
            description = (
                f"**傳訊者** {msg.author.mention}\n"
                f"**來源** {channel.mention}\n"
                f"**反應** {star_count}/{min_count} {emoji_str}\n"
                f"**原訊息** [點擊跳轉]({msg.jump_url})\n"
                f"**原訊息ID** `{msg.id}`"
            ),
            color     = 0x888888,
            timestamp = now,
        )
        await _send_log(log_embed)
    else:
        await main_msg.edit(content=_format_content(emoji_str, star_count, channel.mention, min_count))


# ════════════════════════════════════════════════
# 事件：Bot 就緒
# ════════════════════════════════════════════════

@bot.event
async def on_ready():
    print(f"[BOOT] logged in as {bot.user} (ID: {bot.user.id})")


bot.run(BOT_TOKEN)