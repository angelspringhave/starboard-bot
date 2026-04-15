"""
╔══════════════════════════════════════════════════════════════════╗
║                    Multi-Starboard Bot  v2                       ║
╠══════════════════════════════════════════════════════════════════╣
║  新功能（v2）                                                     ║
║  ・ID 對照表取代 history 掃描（O(1) 查詢）                        ║
║  ・非同步 I/O + Lock 防止並發寫入衝突                              ║
║  ・記憶體 config 快取，寫入時同步更新                              ║
║  ・平行處理多個 API 請求（asyncio.gather）                         ║
║  ・智慧縮圖等待（Exponential Backoff）                             ║
║  ・支援多圖畫廊（最多 4 張，超過用 embed fields 列連結）           ║
║  ・自訂每個 emoji 的 embed 顏色                                    ║
║  ・黑名單頻道（排除不想被收錄的頻道）                              ║
║  ・防自踩設定（可全域或個別 emoji 開關）                           ║
║  ・報錯頻道（Bot 發生錯誤時自動發訊息通知）                        ║
║  ・日誌頻道（每次上榜/撤回事件都發一則紀錄）                       ║
╚══════════════════════════════════════════════════════════════════╝
"""

from __future__ import annotations

import asyncio
import datetime
import io
import json
import os
import re
import sys
import traceback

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

# ════════════════════════════════════════════════
# Regex
# ════════════════════════════════════════════════

_URL_RE = re.compile(r"https?://[^\s<>]+", re.IGNORECASE)

_VIDEO_DOMAINS = (
    "fxtwitter.com", "vxtwitter.com",
    "x.com", "twitter.com",
    "youtu.be", "youtube.com", "m.youtube.com",
    "tiktok.com", "vm.tiktok.com",
    "instagram.com", "www.instagram.com",
    "reddit.com", "v.redd.it",
    "clips.twitch.tv", "twitch.tv", "kick.com",
    "streamable.com", "gfycat.com", "tenor.com",
)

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

def _index_set(config: dict, orig_id: int, star_id: int, preview_id: int | None) -> None:
    config[INDEX_KEY][str(orig_id)] = {"star_id": star_id, "preview_id": preview_id}

def _index_del(config: dict, orig_id: int) -> None:
    config[INDEX_KEY].pop(str(orig_id), None)


async def _fetch_starboard_msgs(
    star_channel: discord.TextChannel,
    orig_id: int,
    config: dict,
) -> tuple[discord.Message | None, discord.Message | None]:
    """
    平行 fetch 主貼文與 preview 訊息，減少等待時間。
    回傳 (main_msg, preview_msg)。
    """
    entry = _index_get(config, orig_id)
    if not entry:
        return None, None

    tasks = [_safe_fetch(star_channel, entry["star_id"])]
    if entry.get("preview_id"):
        tasks.append(_safe_fetch(star_channel, entry["preview_id"]))

    results    = await asyncio.gather(*tasks)
    main_msg   = results[0]
    preview_msg= results[1] if len(results) > 1 else None
    return main_msg, preview_msg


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
        super().__init__(command_prefix="!", intents=discord.Intents.all())

    async def setup_hook(self):
        get_config()   # 啟動時預熱快取
        if GUILD_ID:
            guild = discord.Object(id=int(GUILD_ID))
            self.tree.copy_global_to(guild=guild)
            await self.tree.sync(guild=guild)
            print(f"✅ Slash 指令已同步到 Guild：{GUILD_ID}")
        else:
            await self.tree.sync()
            print("✅ Slash 指令已同步（全域）")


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
    檢查影片附件或影片連結。
    故意不看 embed.video：fxtwitter 靜態圖也帶此欄位，會誤觸發。
    """
    if any((a.content_type or "").lower().startswith("video/") for a in msg.attachments):
        return True
    return any(d in (msg.content or "").lower() for d in _VIDEO_DOMAINS)

def _extract_unfurl_url(msg: discord.Message) -> str | None:
    """取得最適合 unfurl 的單一 URL（影片附件優先，其次連結）。"""
    for a in msg.attachments:
        if (a.content_type or "").lower().startswith("video/"):
            return a.url
    for m in _URL_RE.finditer(msg.content or ""):
        if any(d in m.group(0).lower() for d in _VIDEO_DOMAINS):
            return m.group(0)
    return None

def _collect_image_urls(msg: discord.Message) -> list[str]:
    """收集訊息中所有靜態圖片 URL，供多圖畫廊使用。"""
    urls: list[str] = []
    for a in msg.attachments:
        ct = (a.content_type or "").lower()
        if ct.startswith("image/") or (not ct and not ct.startswith("video/")):
            urls.append(a.url)
    if not urls:
        for e in msg.embeds:
            try:
                if e.image and e.image.url:
                    urls.append(e.image.url)
                elif e.thumbnail and e.thumbnail.url:
                    urls.append(e.thumbnail.url)
            except Exception:
                continue
    return urls


async def _wait_for_images(
    channel: discord.TextChannel,
    message_id: int,
) -> tuple[discord.Message, list[str]]:
    """
    等待圖片 embed 載入，使用 Exponential Backoff。

    為什麼用指數退避：
    - 固定 sleep(2)*3 最多等 6 秒，但圖片可能 0.5 秒就好了
    - 指數退避第一次只等 1 秒，有圖就立刻回傳，沒圖再等 2 秒、4 秒
    - 最壞情況等 7 秒（1+2+4），比固定等法稍長但命中率更高
    """
    msg  = await channel.fetch_message(message_id)
    urls = _collect_image_urls(msg)
    if urls:
        return msg, urls

    delay = 1
    for _ in range(3):
        await asyncio.sleep(delay)
        delay *= 2   # 1 → 2 → 4 秒
        try:
            msg = await channel.fetch_message(message_id)
        except Exception:
            break
        urls = _collect_image_urls(msg)
        if urls:
            break

    return msg, urls


# ════════════════════════════════════════════════
# 工具：Footer 格式化 & 解析
# ════════════════════════════════════════════════
# 格式（時間永遠第一）：
#   {時間} | Channel ID: {頻道ID} | Message ID: {訊息ID} [| Preview ID: {預覽ID}]

def _build_footer(channel_id: int, message_id: int, preview_id: int | None = None, dt: datetime.datetime | None = None) -> str:
    ts   = (dt or datetime.datetime.now()).strftime("%Y-%m-%d %H:%M:%S")
    base = f"{ts} | Channel ID: {channel_id} | Message ID: {message_id}"
    return f"{base} | Preview ID: {preview_id}" if preview_id else base

def _parse_footer_int(footer: str | None, key: str) -> int | None:
    if not footer:
        return None
    m = re.search(rf"{re.escape(key)}:\s*(\d+)", footer)
    return int(m.group(1)) if m else None

def _parse_channel_id(f: str | None) -> int | None: return _parse_footer_int(f, "Channel ID")
def _parse_message_id(f: str | None) -> int | None: return _parse_footer_int(f, "Message ID")
def _parse_preview_id(f: str | None) -> int | None: return _parse_footer_int(f, "Preview ID")

def _get_footer_text(msg: discord.Message) -> str | None:
    if msg.embeds and msg.embeds[0].footer:
        return msg.embeds[0].footer.text
    return None


# ════════════════════════════════════════════════
# 工具：Starboard 貼文格式化
# ════════════════════════════════════════════════

def _format_content(emoji_str: str, star_count: int, channel_mention: str, min_count: int) -> str:
    if min_count == 1 and star_count == 1:
        return f"{emoji_str} | {channel_mention}"
    return f"{emoji_str} **{star_count}** | {channel_mention}"


def _build_embeds(
    msg: discord.Message,
    image_urls: list[str],
    color: int,
    channel_id: int,
    message_id: int,
    preview_id: int | None,
    now: datetime.datetime,
) -> list[discord.Embed]:
    """
    建立多圖畫廊 embed 清單。

    - 1 張圖：放主 embed 的 set_image
    - 2–4 張：第 1 張主 embed，其餘各建一個只含圖的空 embed（Discord 會並排顯示）
    - 超過 4 張：前 4 張顯示，剩餘用 field 列連結
    """
    footer = _build_footer(channel_id, message_id, preview_id, now)

    main = discord.Embed(description=msg.content or "（無文字內容）", color=color)
    main.timestamp = msg.created_at
    main.set_author(name=msg.author.display_name, icon_url=msg.author.display_avatar.url)
    main.add_field(name="原文連結", value=f"[點我跳轉]({msg.jump_url})", inline=False)
    main.set_footer(text=footer)

    embeds = [main]

    if not image_urls:
        return embeds

    show_urls  = image_urls[:MAX_GALLERY_EMBEDS]
    extra_urls = image_urls[MAX_GALLERY_EMBEDS:]

    main.set_image(url=show_urls[0])

    for url in show_urls[1:]:
        e = discord.Embed(color=color)
        e.set_image(url=url)
        embeds.append(e)

    if extra_urls:
        links = "\n".join(f"[圖片 {i + MAX_GALLERY_EMBEDS + 1}]({u})" for i, u in enumerate(extra_urls))
        main.add_field(name=f"另外 {len(extra_urls)} 張圖片", value=links, inline=False)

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

    # 推斷 orig_id：按主貼文或按 preview 都要能找到
    orig_id: int | None = None

    footer = _get_footer_text(reacted_msg)
    if reacted_msg.author == bot.user and _parse_message_id(footer):
        orig_id = _parse_message_id(footer)

    if orig_id is None:
        for raw_id, entry in config[INDEX_KEY].items():
            if entry.get("preview_id") == payload.message_id:
                orig_id = int(raw_id)
                break

    if orig_id is None:
        return True

    main_msg, preview_msg = await _fetch_starboard_msgs(star_channel, orig_id, config)

    # 平行刪除
    await asyncio.gather(*[_safe_delete(m) for m in (preview_msg, main_msg) if m])

    # 清除原始反應（需 Manage Messages 權限）
    orig_emoji      = _get_emoji_for_channel(config, payload.channel_id)
    footer_text     = _get_footer_text(main_msg) if main_msg else footer
    orig_channel_id = _parse_channel_id(footer_text)

    if orig_channel_id and orig_emoji:
        orig_ch = bot.get_channel(orig_channel_id)
        if orig_ch:
            try:
                orig_msg = await orig_ch.fetch_message(orig_id)
                await orig_msg.clear_reaction(orig_emoji)
                print(f"  🧹 已清除原始反應 {orig_emoji}")
            except Exception as e:
                await _send_error("清除原始反應失敗", str(e))

    _index_del(config, orig_id)
    await save_config(config)

    await _send_log(discord.Embed(
        title=f"🗑️ Starboard 撤回",
        description=f"原始訊息 ID：`{orig_id}`",
        color=0x888888,
        timestamp=datetime.datetime.now(),
    ))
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
        f"- 黑名單：{' '.join(f'<#{c}>' for c in bl) if bl else '（無）'}",
        "- 日誌頻道：" + (f"<#{s['log_channel_id']}>" if s.get("log_channel_id") else "（未設定）"),
        "- 報錯頻道：" + (f"<#{s['error_channel_id']}>" if s.get("error_channel_id") else "（未設定）"),
    ]
    await interaction.response.send_message("\n".join(lines), ephemeral=True)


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
        print(f"[{log}] 🚫 防自踩：{msg.author.display_name}")
        return

    star_count = sum(r.count for r in msg.reactions if str(r.emoji) == emoji_str)
    print(f"[{log}] 📥 {emoji_str} {star_count}/{min_count} | {msg.author.display_name} → #{channel.name}")

    if star_count < min_count:
        return

    # 等待圖片載入（Exponential Backoff）
    msg, image_urls = await _wait_for_images(channel, payload.message_id)

    unfurl_url = _extract_unfurl_url(msg) if _has_video_media(msg) else None

    old_entry      = _index_get(config, msg.id)
    old_star_id    = old_entry["star_id"]    if old_entry else None
    old_preview_id = old_entry["preview_id"] if old_entry else None

    content_text = _format_content(emoji_str, star_count, channel.mention, min_count)
    embeds       = _build_embeds(msg, image_urls, color, channel.id, msg.id, old_preview_id, now)

    try:
        if old_star_id:
            existing = await _safe_fetch(star_channel, old_star_id)
            if existing:
                await existing.edit(content=content_text, embeds=embeds)
                print(f"[{log}] ✏️  更新貼文")

                if unfurl_url and not old_preview_id:
                    preview    = await star_channel.send(unfurl_url)
                    new_embeds = _build_embeds(msg, image_urls, color, channel.id, msg.id, preview.id, now)
                    await existing.edit(embeds=new_embeds)
                    _index_set(config, msg.id, old_star_id, preview.id)
                    await save_config(config)
                    print(f"[{log}] 🎬 補送影片預覽")
                return

        # 新發模式
        star_msg   = await star_channel.send(content=content_text, embeds=embeds)
        preview_id : int | None = None
        print(f"[{log}] 🚀 新發 Starboard 貼文")

        if unfurl_url:
            preview    = await star_channel.send(unfurl_url)
            preview_id = preview.id
            new_embeds = _build_embeds(msg, image_urls, color, channel.id, msg.id, preview_id, now)
            await star_msg.edit(embeds=new_embeds)
            print(f"[{log}] 🎬 補送影片預覽")

        _index_set(config, msg.id, star_msg.id, preview_id)
        await save_config(config)

    except Exception:
        await _send_error("發送/更新 Starboard 失敗", traceback.format_exc())
        return

    await _send_log(discord.Embed(
        title=f"⭐ 已收藏 {msg.author.mention} 的訊息到 {star_channel.mention}",
        description=f"{msg.author.mention} 的訊息在 {channel.mention} 獲得 {star_count} 個 {emoji_str}",
        color=color,
        timestamp=now,
    ).add_field(name="原文", value=f"[跳轉]({msg.jump_url})"))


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
    log        = datetime.datetime.now().strftime("%H:%M:%S")
    print(f"[{log}] 📤 移除反應 {emoji_str} | 剩餘：{star_count}/{min_count}")

    main_msg, preview_msg = await _fetch_starboard_msgs(star_channel, msg.id, config)
    if not main_msg:
        return

    if star_count < min_count:
        print(f"[{log}] 🗑️ 低於門檻，刪除貼文")
        await asyncio.gather(*[_safe_delete(m) for m in (preview_msg, main_msg) if m])
        _index_del(config, msg.id)
        await save_config(config)
    else:
        await main_msg.edit(content=_format_content(emoji_str, star_count, channel.mention, min_count))


# ════════════════════════════════════════════════
# 事件：Bot 就緒
# ════════════════════════════════════════════════

@bot.event
async def on_ready():
    print(f"✅ 已登入：{bot.user}（ID: {bot.user.id}）")


bot.run(BOT_TOKEN)