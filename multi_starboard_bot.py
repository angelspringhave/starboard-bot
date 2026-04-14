"""
╔══════════════════════════════════════════════════════════════════╗
║              Multi-Starboard Bot  —  優化版                      ║
║                                                                  ║
║  功能說明：                                                       ║
║  - 支援多組 emoji → 頻道 的 Starboard 對應                        ║
║  - 支援設定每組 emoji 的上榜最低反應數（min_count）                ║
║  - 反應數低於門檻時自動從 Starboard 移除                           ║
║  - 在 Starboard 頻道對貼文按「撤回表情」可刪除該貼文               ║
║  - 有影片附件才補送 unfurl；純圖片不再多餘送一則                   ║
║  - 設定存在 JSON 檔，重開機不會消失                                ║
║                                                                  ║
║  ⚠️  請使用「獨立的 Discord Application」的 BOT_TOKEN             ║
║     勿與其他機器人共用，否則 Slash 指令會互相覆蓋                  ║
╚══════════════════════════════════════════════════════════════════╝
"""

from __future__ import annotations

import sys
import io
sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8', line_buffering=True)

import asyncio
import json
import os
import re
import datetime

import discord
from discord import app_commands
from discord.ext import commands
from dotenv import load_dotenv

# ────────────────────────────────────────────────
# 環境變數 & 常數
# ────────────────────────────────────────────────
load_dotenv()

# .env 必須包含 BOT_TOKEN=你的token
BOT_TOKEN = os.getenv("BOT_TOKEN")

# 可選：填了就用「伺服器同步」，指令幾秒內出現；留空則「全域同步」，最長 1 小時才出現
GUILD_ID = os.getenv("GUILD_ID")

# 設定檔路徑（和程式同目錄）
CONFIG_FILE = "multi_starboard_config.json"

# JSON 內存放全域設定（撤回 emoji 等）的 key，不可和 emoji key 撞名
SETTINGS_KEY = "__settings__"

# 撤回表情的預設值（管理員可透過指令改掉）
DEFAULT_WITHDRAW_EMOJI = "👎"

# ────────────────────────────────────────────────
# Regex 預先編譯（只需要編譯一次，效能較好）
# ────────────────────────────────────────────────

# 比對所有 http/https URL
_PREVIEW_URL_RE = re.compile(r"https?://[^\s<>]+", re.IGNORECASE)

# 這些網域的連結貼出去會被 Discord 自動展開預覽（unfurl）
_UNFURL_VIDEO_DOMAINS = (
    "fxtwitter.com",
    "vxtwitter.com",
    "x.com",
    "twitter.com",
    "youtu.be",
    "youtube.com",
    "m.youtube.com",
    "tiktok.com",
    "vm.tiktok.com",
    "instagram.com",
    "www.instagram.com",
    "reddit.com",
    "v.redd.it",
    "clips.twitch.tv",
    "twitch.tv",
    "kick.com",
    "streamable.com",
    "gfycat.com",
    "tenor.com",
)


# ════════════════════════════════════════════════
# 設定檔讀寫
# ════════════════════════════════════════════════

def load_config() -> dict:
    """
    從 CONFIG_FILE 讀取設定並回傳 dict。

    資料格式（新版）：
    {
        "__settings__": { "withdraw_emoji": "👎" },
        "⭐": { "channel_id": 123456789, "min_count": 3 },
        "🔥": { "channel_id": 987654321, "min_count": 1 },
        ...
    }

    同時處理舊格式（{"emoji": channel_id}）的自動遷移，
    讓從舊版升級的使用者不需要手動改 JSON。
    """
    if not os.path.exists(CONFIG_FILE):
        # 檔案不存在：回傳含預設設定的空設定
        return {SETTINGS_KEY: {"withdraw_emoji": DEFAULT_WITHDRAW_EMOJI}}

    with open(CONFIG_FILE, "r", encoding="utf-8") as f:
        data: dict = json.load(f)

    migrated = False  # 標記是否有做過遷移，決定最後要不要存檔

    # 確保 __settings__ 區塊存在且格式正確
    if SETTINGS_KEY not in data or not isinstance(data.get(SETTINGS_KEY), dict):
        data[SETTINGS_KEY] = {"withdraw_emoji": DEFAULT_WITHDRAW_EMOJI}
        migrated = True
    else:
        settings: dict = data[SETTINGS_KEY]
        if "withdraw_emoji" not in settings:
            settings["withdraw_emoji"] = DEFAULT_WITHDRAW_EMOJI
            migrated = True

    # 把舊格式 {"emoji": channel_id（int）} 遷移到新格式
    for k, v in list(data.items()):
        if k == SETTINGS_KEY:
            continue
        if isinstance(v, int):
            # 舊：直接存 channel_id
            data[k] = {"channel_id": v, "min_count": 1}
            migrated = True
        elif isinstance(v, dict) and "channel_id" in v and "min_count" not in v:
            # 半新：有 channel_id 但沒 min_count
            v["min_count"] = 1
            migrated = True

    if migrated:
        save_config(data)

    return data


def save_config(data: dict) -> None:
    """將設定 dict 以 UTF-8 JSON 寫回 CONFIG_FILE。"""
    with open(CONFIG_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=4)


# ════════════════════════════════════════════════
# Bot 初始化
# ════════════════════════════════════════════════

class MyBot(commands.Bot):
    def __init__(self):
        super().__init__(
            command_prefix="!",
            intents=discord.Intents.all(),
        )

    async def setup_hook(self):
        """
        Bot 啟動時執行一次：同步 Slash 指令到 Discord。
        - 有填 GUILD_ID → 伺服器同步，幾秒內生效（適合開發測試）
        - 沒填 GUILD_ID → 全域同步，最長需 1 小時才顯示
        """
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
# 工具函數：媒體偵測 & URL 擷取
# ════════════════════════════════════════════════

def _get_withdraw_emoji(config: dict) -> str:
    """從 config 取出撤回表情符號，若無設定則回傳預設值。"""
    settings = config.get(SETTINGS_KEY)
    if isinstance(settings, dict):
        v = (settings.get("withdraw_emoji") or "").strip()
        if v:
            return v
    return DEFAULT_WITHDRAW_EMOJI


def _has_video_media(msg: discord.Message) -> bool:
    """
    判斷訊息是否包含影片（無論是直接上傳的附件，還是連結產生的 Embed 影片）
    """
    # 1. 檢查真實的影片附件 (例如 .mp4)
    for a in msg.attachments or []:
        if (a.content_type or "").lower().startswith("video/"):
            return True
            
    # 2. 檢查 Embeds 裡面有沒有影片播放器 (例如 Twitter, TikTok, YouTube 連結)
    for e in msg.embeds or []:
        if e.video and e.video.url:
            return True
            
    return False


def _extract_unfurl_urls(msg: discord.Message) -> list[str]:
    """
    從訊息中找出「應該補送 unfurl」的 URL 清單（最多一條）。

    優先級：
    1. 影片附件（直接貼附件 URL，Discord 通常能播放）
    2. 訊息文字中包含已知可展開預覽的網域連結
    """
    urls: list[str] = []

    # 1) 影片附件
    for a in msg.attachments or []:
        ct = (a.content_type or "").lower()
        if ct.startswith("video/"):
            urls.append(a.url)
            break  # 只取第一個，夠用了

    # 2) 文字連結（只抓會展開的網域）
    if not urls:
        for m in _PREVIEW_URL_RE.finditer(msg.content or ""):
            url = m.group(0)
            if any(d in url.lower() for d in _UNFURL_VIDEO_DOMAINS):
                urls.append(url)
                break

    return urls


def _pick_preview_media_url(msg: discord.Message) -> str | None:
    """
    嘗試從訊息中取得一張「可以放進 embed 圖片欄位」的靜態圖片 URL。

    優先順序：
    1. 附件中的圖片（最直接）
    2. 附件中的第一個（沒標 content_type 的情況）
    3. embed 的 image / thumbnail（例如 fxtwitter 回傳的預覽圖）

    若都找不到，回傳 None（呼叫方再決定要不要 unfurl）。
    """
    if msg.attachments:
        for a in msg.attachments:
            if (a.content_type or "").lower().startswith("image/"):
                return a.url
        # 沒有 content_type 就退而求其次
        return msg.attachments[0].url

    for e in msg.embeds or []:
        try:
            if e.image and e.image.url:
                return e.image.url
            if e.thumbnail and e.thumbnail.url:
                return e.thumbnail.url
        except Exception:
            continue

    return None


# ════════════════════════════════════════════════
# 工具函數：Starboard 訊息 footer 解析
# ════════════════════════════════════════════════

def _parse_original_message_id(footer_text: str | None) -> int | None:
    """從 footer 文字解析原始訊息 ID（Message ID: XXXXX）。"""
    if not footer_text:
        return None
    m = re.search(r"Message ID:\s*(\d+)", footer_text)
    return int(m.group(1)) if m else None


def _parse_preview_message_id(footer_text: str | None) -> int | None:
    """從 footer 文字解析 unfurl preview 訊息 ID（Preview ID: XXXXX）。"""
    if not footer_text:
        return None
    m = re.search(r"Preview ID:\s*(\d+)", footer_text)
    return int(m.group(1)) if m else None


def _format_starboard_content(
    emoji_str: str, star_count: int, channel_mention: str, min_count: int
) -> str:
    """
    產生 Starboard 訊息的顯示文字。

    min_count == 1 且 star_count == 1 時不顯示數字（避免「⭐ 1 | #頻道」看起來多餘）；
    其他情況顯示粗體數字。
    """
    if min_count == 1 and star_count == 1:
        return f"{emoji_str} | {channel_mention}"
    return f"{emoji_str} **{star_count}** | {channel_mention}"


# ════════════════════════════════════════════════
# 工具函數：Starboard 頻道訊息查詢
# ════════════════════════════════════════════════

async def get_starboard_message(
    star_channel: discord.TextChannel,
    original_message_id: int,
) -> discord.Message | None:
    """
    在 Starboard 頻道的歷史訊息中，找到對應「原始訊息 ID」的那則 Bot 貼文。

    ⚠️ 目前用 history(limit=500) 線性掃描。
       若 Starboard 頻道非常活躍（幾千則），建議改用 config 存 ID 對應表。
    """
    async for msg in star_channel.history(limit=500):
        if msg.author != bot.user or not msg.embeds:
            continue
        footer_text = (
            msg.embeds[0].footer.text if msg.embeds[0].footer else None
        ) or ""
        if _parse_original_message_id(footer_text) == original_message_id:
            return msg
    return None


async def _find_starboard_main_by_preview_id(
    star_channel: discord.TextChannel,
    preview_id: int,
) -> discord.Message | None:
    """
    在 Starboard 頻道反查「Preview ID 對應的主貼文」。
    用於：使用者按撤回表情的是 unfurl 訊息，需反查主貼文才能一起刪。
    """
    async for m in star_channel.history(limit=500):
        if m.author != bot.user or not m.embeds:
            continue
        footer_text = (
            m.embeds[0].footer.text if m.embeds[0].footer else None
        ) or ""
        if f"Preview ID: {preview_id}" in footer_text:
            return m
    return None


# ════════════════════════════════════════════════
# 撤回邏輯
# ════════════════════════════════════════════════

async def _handle_thumbdown_withdraw(payload: discord.RawReactionActionEvent) -> bool:
    """
    當使用者在 Starboard 頻道對貼文按下「撤回表情」時，
    自動刪除主貼文與對應的 unfurl preview 訊息。

    回傳 True 表示「這個事件已被撤回邏輯處理，不需要再繼續往下跑」。
    回傳 False 表示「不是撤回事件，繼續走 Starboard 上榜邏輯」。
    """
    config = load_config()
    withdraw_emoji = _get_withdraw_emoji(config)

    # 不是撤回表情 → 交給後續處理
    if str(payload.emoji) != withdraw_emoji:
        return False

    # 收集所有 Starboard 頻道 ID
    star_channel_ids: set[int] = set()
    for k, entry in config.items():
        if k == SETTINGS_KEY:
            continue
        try:
            cid = entry if isinstance(entry, int) else int(entry.get("channel_id", 0))
            if cid:
                star_channel_ids.add(cid)
        except Exception:
            continue

    # 不在 Starboard 頻道內 → 交給後續處理
    if payload.channel_id not in star_channel_ids:
        return False

    star_channel = bot.get_channel(payload.channel_id)
    if not isinstance(star_channel, discord.TextChannel):
        return False

    try:
        reacted_msg = await star_channel.fetch_message(payload.message_id)
    except Exception:
        return True  # 找不到訊息，但仍視為撤回事件，不往下跑上榜邏輯

    main_msg: discord.Message | None = None
    preview_msg: discord.Message | None = None

    # 情況 A：使用者按在主貼文上（footer 有 Message ID）
    if reacted_msg.author == bot.user and reacted_msg.embeds:
        footer_text = (
            reacted_msg.embeds[0].footer.text if reacted_msg.embeds[0].footer else None
        ) or ""
        if _parse_original_message_id(footer_text):
            main_msg = reacted_msg
            preview_id = _parse_preview_message_id(footer_text)
            if preview_id:
                try:
                    preview_msg = await star_channel.fetch_message(preview_id)
                except Exception:
                    preview_msg = None

    # 情況 B：使用者按在 unfurl preview 那則上（反查主貼文）
    if not main_msg:
        main_msg = await _find_starboard_main_by_preview_id(star_channel, reacted_msg.id)
        preview_msg = reacted_msg

    # 嘗試刪除（兩則一起刪，任一失敗不影響另一則）
    for m in (preview_msg, main_msg):
        if not m:
            continue
        try:
            await m.delete()
        except Exception:
            pass

    return True


# ════════════════════════════════════════════════
# Slash 指令
# ════════════════════════════════════════════════

@bot.tree.command(
    name="starboard_add",
    description="新增一個表情符號對應的 Starboard 頻道",
)
@app_commands.describe(
    emoji="輸入表情符號（例如 ⭐ 或自訂表情）",
    channel="訊息達標後要傳送到哪個頻道",
    min_count="至少幾個反應才上榜（預設 1）",
)
async def starboard_add(
    interaction: discord.Interaction,
    emoji: str,
    channel: discord.TextChannel,
    min_count: app_commands.Range[int, 1, 100] = 1,
):
    """管理員可用此指令新增（或覆蓋）一組 emoji→頻道 的 Starboard 設定。"""
    if not interaction.user.guild_permissions.administrator:
        return await interaction.response.send_message("❌ 需要管理員權限", ephemeral=True)

    config = load_config()
    config[emoji] = {"channel_id": channel.id, "min_count": int(min_count)}
    save_config(config)

    await interaction.response.send_message(
        f"✅ 已設定：訊息收到 {emoji} 且反應數 ≥ **{min_count}** 時，"
        f"會傳送到 {channel.mention}"
    )


@bot.tree.command(
    name="starboard_remove",
    description="移除某個表情符號的 Starboard 設定",
)
@app_commands.describe(emoji="要移除設定的表情符號")
async def starboard_remove(interaction: discord.Interaction, emoji: str):
    """移除某個 emoji 的 Starboard 設定，但不會刪除已發布到頻道的貼文。"""
    if not interaction.user.guild_permissions.administrator:
        return await interaction.response.send_message("❌ 需要管理員權限", ephemeral=True)

    config = load_config()
    if emoji in config:
        del config[emoji]
        save_config(config)
        await interaction.response.send_message(f"🗑️ 已移除 {emoji} 的 Starboard 設定")
    else:
        await interaction.response.send_message(
            f"❓ 找不到 {emoji} 的相關設定", ephemeral=True
        )


@bot.tree.command(
    name="starboard_threshold",
    description="更新某個表情符號的上榜門檻",
)
@app_commands.describe(
    emoji="要調整門檻的表情符號",
    min_count="新門檻（至少 1）",
)
async def starboard_threshold(
    interaction: discord.Interaction,
    emoji: str,
    min_count: app_commands.Range[int, 1, 100] = 1,
):
    """單獨調整門檻，不影響已設定的頻道。"""
    if not interaction.user.guild_permissions.administrator:
        return await interaction.response.send_message("❌ 需要管理員權限", ephemeral=True)

    config = load_config()
    if emoji not in config:
        return await interaction.response.send_message(
            f"❓ 找不到 {emoji} 的相關設定", ephemeral=True
        )

    entry = config[emoji]
    if isinstance(entry, int):
        entry = {"channel_id": entry, "min_count": 1}
    entry["min_count"] = int(min_count)
    config[emoji] = entry
    save_config(config)

    await interaction.response.send_message(
        f"✅ 已更新：{emoji} 的上榜門檻為 **{min_count}**"
    )


@bot.tree.command(
    name="starboard_list",
    description="查看目前所有 Starboard 設定",
)
async def starboard_list(interaction: discord.Interaction):
    """列出每組 emoji → 頻道 + 門檻，只有自己看得到（ephemeral）。"""
    config = load_config()

    # 過濾掉 __settings__，只看 emoji 設定
    entries = {k: v for k, v in config.items() if k != SETTINGS_KEY}
    if not entries:
        return await interaction.response.send_message(
            "（目前沒有任何 Starboard 設定）", ephemeral=True
        )

    lines = []
    for emoji, entry in entries.items():
        if isinstance(entry, int):
            channel_id, min_count = entry, 1
        else:
            channel_id = entry.get("channel_id")
            min_count = entry.get("min_count", 1)
        lines.append(f"- {emoji} → <#{channel_id}>（門檻：{min_count}）")

    await interaction.response.send_message("\n".join(lines), ephemeral=True)


@bot.tree.command(
    name="starboard_withdraw_emoji",
    description="設定在 Starboard 頻道按哪個表情符號會自動撤回貼文（預設 👎）",
)
@app_commands.describe(emoji="要用來撤回的表情符號")
async def starboard_withdraw_emoji(interaction: discord.Interaction, emoji: str):
    """
    設定撤回表情符號。
    設定後，任何人在 Starboard 頻道對 Bot 發的主貼文或 unfurl 按這個表情，
    主貼文和對應的 unfurl 訊息都會被刪除。
    """
    if not interaction.user.guild_permissions.administrator:
        return await interaction.response.send_message("❌ 需要管理員權限", ephemeral=True)

    emoji = (emoji or "").strip()
    if not emoji:
        return await interaction.response.send_message("❌ 表情符號不可為空", ephemeral=True)

    config = load_config()
    settings = config.get(SETTINGS_KEY)
    if not isinstance(settings, dict):
        settings = {}
        config[SETTINGS_KEY] = settings
    settings["withdraw_emoji"] = emoji
    save_config(config)

    await interaction.response.send_message(
        f"✅ 已設定：在 Starboard 頻道按 {emoji} 會自動撤回主貼文與 unfurl"
    )


@bot.tree.command(
    name="starboard_settings",
    description="查看 Starboard 全域設定",
)
async def starboard_settings(interaction: discord.Interaction):
    """顯示目前的全域設定（撤回表情符號等）。"""
    config = load_config()
    withdraw_emoji = _get_withdraw_emoji(config)
    await interaction.response.send_message(
        f"- 撤回表情符號：{withdraw_emoji}\n"
        "（在任何 Starboard 頻道對主貼文或 unfurl 按該表情即可撤回）",
        ephemeral=True,
    )


# ════════════════════════════════════════════════
# 事件：新增反應
# ════════════════════════════════════════════════

@bot.event
async def on_raw_reaction_add(payload: discord.RawReactionActionEvent):
    """
    每次有人在任何頻道加上反應時觸發。

    流程：
    1. 先確認是不是「在 Starboard 頻道按撤回表情」→ 是的話刪文並結束
    2. 確認這個 emoji 有沒有設定 Starboard 目標頻道
    3. 計算目前反應數
    4. 達標 → 在 Starboard 頻道建立或更新貼文
    5. 若是影片附件 → 補送一則 unfurl preview
    """

    # ── Step 1：撤回檢查 ──
    if await _handle_thumbdown_withdraw(payload):
        return

    # ── Step 2：確認 emoji 有設定 ──
    config = load_config()
    emoji_str = str(payload.emoji)
    if emoji_str not in config:
        return

    entry = config[emoji_str]
    if isinstance(entry, int):
        star_channel_id, min_count = entry, 1
    else:
        star_channel_id = entry.get("channel_id")
        min_count = int(entry.get("min_count", 1))

    # 不計算在 Starboard 頻道本身發生的反應
    if payload.channel_id == star_channel_id:
        return

    # ── Step 3：取得反應數 ──
    star_channel: discord.TextChannel = bot.get_channel(star_channel_id)
    channel: discord.TextChannel = bot.get_channel(payload.channel_id)
    msg = await channel.fetch_message(payload.message_id)
    star_count = sum(r.count for r in msg.reactions if str(r.emoji) == emoji_str)

    #(印出目前反應狀況)
    now = datetime.datetime.now().strftime('%H:%M:%S')
    print(f"[{now}] 📥 收到反應 {emoji_str} | 目前: {star_count}/{min_count} | 來自: {msg.author.display_name}")

    # ── Step 4a：未達門檻，什麼都不做 ──
    if star_count < min_count:
        return

    # ── Step 4b：嘗試抓圖片預覽 URL（最多重試 3 次，等待 fxtwitter 等平台塞入 embed）──
    media_url = _pick_preview_media_url(msg)
    if not media_url:
        for _ in range(3):
            await asyncio.sleep(2)
            try:
                msg = await channel.fetch_message(payload.message_id)
            except Exception:
                break
            media_url = _pick_preview_media_url(msg)
            if media_url:
                break

    # ── Step 4c：決定是否需要補送 unfurl ──
    # 1. 檢查是否真的有影片 (附件或 Embed 影片)
    is_video = _has_video_media(msg)
    
    # 2. 檢查文字中是否包含「已知是影片類」的網域連結
    has_video_link = any(d in (msg.content or "").lower() for d in _UNFURL_VIDEO_DOMAINS)

    # 只有當「確定是影片」或是「為了補救沒抓到圖的影片連結」時才 True
    # 如果只是純文字貼文 (沒有影片網域連結)，就不會觸發
    needs_unfurl = is_video or (has_video_link and media_url is None)
    
    preview_urls = _extract_unfurl_urls(msg) if needs_unfurl else []

    # ── Step 4d：建立 embed ──
    embed = discord.Embed(
        description=msg.content or "（無文字內容）",
        color=0xFFAC33,
    )
    embed.timestamp = msg.created_at
    embed.set_author(
        name=msg.author.display_name,
        icon_url=msg.author.display_avatar.url,
    )
    embed.add_field(name="原文連結", value=f"[點我跳轉]({msg.jump_url})")
    if media_url:
        embed.set_image(url=media_url)

    content_text = _format_starboard_content(emoji_str, star_count, channel.mention, min_count)

    # ── Step 5：更新或新建 Starboard 貼文 ──
    existing_msg = await get_starboard_message(star_channel, msg.id)

    # 取出舊的 preview_id（若存在）
    old_preview_id: int | None = None
    if existing_msg and existing_msg.embeds and existing_msg.embeds[0].footer:
        old_preview_id = _parse_preview_message_id(existing_msg.embeds[0].footer.text)

    # footer 預設不含 Preview ID
    footer = f"Message ID: {msg.id}"

    if existing_msg:
        # 已有舊貼文 → 只更新 content 和 embed
        print(f"[{now}] ✏️  更新現有 Starboard 貼文 (Message ID: {msg.id})")
        if preview_urls and old_preview_id:
            # 舊的 preview 訊息仍存在，沿用 ID
            footer += f" | Preview ID: {old_preview_id}"
        embed.set_footer(text=footer)
        await existing_msg.edit(content=content_text, embed=embed)

        # 若需要 unfurl 但舊貼文還沒有 → 補送並把 ID 寫回 footer
        if preview_urls and not old_preview_id:
            preview_msg = await star_channel.send(preview_urls[0])
            embed.set_footer(text=f"Message ID: {msg.id} | Preview ID: {preview_msg.id}")
            await existing_msg.edit(embed=embed)
    else:
        # 全新貼文
        print(f"[{now}] 🚀 達標！發送全新 Starboard 貼文 (Message ID: {msg.id})")
        # 取得現在時間並格式化
        time_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        # 將時間放在最前面，後面接著原本的 ID 資訊
        footer = f"{time_str} | Message ID: {msg.id}"
        if preview_urls and old_preview_id:
            footer += f" | Preview ID: {old_preview_id}"
        star_msg = await star_channel.send(content=content_text, embed=embed)

        # 若需要 unfurl → 補送並把 ID 寫回主貼文 footer
        if preview_urls:
            print(f"[{time_str}] 🎬 補送影片 Unfurl 連結")
            preview_msg = await star_channel.send(preview_urls[0])
            embed.set_footer(text=f"Message ID: {msg.id} | Preview ID: {preview_msg.id}")
            await star_msg.edit(embed=embed)


# ════════════════════════════════════════════════
# 事件：移除反應
# ════════════════════════════════════════════════

@bot.event
async def on_raw_reaction_remove(payload: discord.RawReactionActionEvent):
    """
    每次有人移除反應時觸發。

    流程：
    1. 確認這個 emoji 有設定 Starboard
    2. 重新計算反應數
    3. 反應數 == 0 或低於門檻 → 從 Starboard 刪除貼文（含 unfurl）
    4. 反應數仍在門檻以上 → 只更新顯示數字
    """
    config = load_config()
    emoji_str = str(payload.emoji)

    if emoji_str not in config:
        return

    entry = config[emoji_str]
    if isinstance(entry, int):
        star_channel_id, min_count = entry, 1
    else:
        star_channel_id = entry.get("channel_id")
        min_count = int(entry.get("min_count", 1))

    star_channel: discord.TextChannel = bot.get_channel(star_channel_id)
    channel: discord.TextChannel = bot.get_channel(payload.channel_id)

    try:
        msg = await channel.fetch_message(payload.message_id)
    except Exception:
        return

    star_count = sum(r.count for r in msg.reactions if str(r.emoji) == emoji_str)
    existing_msg = await get_starboard_message(star_channel, msg.id)
    now = datetime.datetime.now().strftime('%H:%M:%S')
    print(f"[{now}] 📤 移除反應 {emoji_str} | 剩餘: {star_count}/{min_count}")

    if not existing_msg:
        return  # Starboard 上根本沒有這則，不用處理

    # 取出 preview 訊息 ID（如果有）
    preview_id: int | None = None
    if existing_msg.embeds and existing_msg.embeds[0].footer:
        preview_id = _parse_preview_message_id(existing_msg.embeds[0].footer.text)

    if star_count < min_count:
        # ── 低於門檻（含歸零） → 刪除 Starboard 貼文 ──
        print(f"[{now}] 🗑️ 反應低於門檻，刪除 Starboard 貼文 (Message ID: {msg.id})")
        # 修正前的 bug：只有 star_count == 0 才刪，
        # 導致反應數掉到 min_count 以下但不為零時，貼文仍留在 Starboard。
        if preview_id:
            try:
                preview_msg = await star_channel.fetch_message(preview_id)
                await preview_msg.delete()
            except Exception:
                pass
        try:
            await existing_msg.delete()
        except Exception:
            pass
    else:
        # ── 仍在門檻以上 → 只更新數字 ──
        await existing_msg.edit(
            content=_format_starboard_content(emoji_str, star_count, channel.mention, min_count)
        )


# ════════════════════════════════════════════════
# 事件：Bot 就緒
# ════════════════════════════════════════════════

@bot.event
async def on_ready():
    print(f"✅ 已登入：{bot.user}（ID: {bot.user.id}）")


# ════════════════════════════════════════════════
# 啟動
# ════════════════════════════════════════════════

bot.run(BOT_TOKEN)