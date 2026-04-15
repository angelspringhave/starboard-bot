"""
───────────────────────────────────────────────────
Multi-Starboard Bot
───────────────────────────────────────────────────
  【功能亮點】
   ● 多維對應：多組 Emoji ↔ 獨立頻道對應
   ● 自訂門檻：每組 Emoji 獨立設定上榜點數 (min_count)
   ● 自動清理：點數不足門檻時，自動從 Starboard 移除
   ● 連動刪除：撤回特定表情可同步清理原始反應與貼文
   ● 媒體優化：僅影片附件補發連結，不重複發送圖片連結
   ● 數據持久：JSON 存儲所有設定，重啟不丟失

  ⚠️ 重要提示
     請使用獨立 Discord Bot Token，避免 Slash 指令衝突。
───────────────────────────────────────────────────
───────────────────────────────────────────────────
"""

from __future__ import annotations

import asyncio
import datetime
import io
import json
import os
import re
import sys

import discord
from discord import app_commands
from discord.ext import commands
from dotenv import load_dotenv

# 強制 stdout 使用 UTF-8，避免 Windows 環境的中文 log 亂碼
sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", line_buffering=True)

# ════════════════════════════════════════════════
# 環境變數 & 全域常數
# ════════════════════════════════════════════════

load_dotenv()

BOT_TOKEN  = os.getenv("BOT_TOKEN")   # 必填
GUILD_ID   = os.getenv("GUILD_ID")    # 選填：填了用伺服器同步（秒生效），留空用全域同步（最長 1 小時）

CONFIG_FILE          = "multi_starboard_config.json"
SETTINGS_KEY         = "__settings__"   # JSON 內存放全域設定的保留 key，不可與 emoji key 撞名
DEFAULT_WITHDRAW_EMOJI = "👎"

# ════════════════════════════════════════════════
# 預先編譯 Regex
# ════════════════════════════════════════════════

_URL_RE = re.compile(r"https?://[^\s<>]+", re.IGNORECASE)

# 貼出後 Discord 會自動展開影片播放器的網域清單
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
# 設定檔讀寫
# ════════════════════════════════════════════════

def load_config() -> dict:
    """
    從 CONFIG_FILE 讀取設定並回傳 dict。

    JSON 格式（新版）：
    {
        "__settings__": { "withdraw_emoji": "👎" },
        "⭐": { "channel_id": 123456789, "min_count": 3 },
        "🔥": { "channel_id": 987654321, "min_count": 1 }
    }

    舊格式 {"emoji": channel_id} 會在讀取時自動遷移，無需手動修改。
    """
    if not os.path.exists(CONFIG_FILE):
        # 檔案不存在：回傳含預設設定的空設定
        return {SETTINGS_KEY: {"withdraw_emoji": DEFAULT_WITHDRAW_EMOJI}}

    with open(CONFIG_FILE, "r", encoding="utf-8") as f:
        data: dict = json.load(f)

    migrated = False  # 標記是否有做過遷移，決定最後要不要存檔

    # 確保 __settings__ 存在且格式正確
    if not isinstance(data.get(SETTINGS_KEY), dict):
        data[SETTINGS_KEY] = {"withdraw_emoji": DEFAULT_WITHDRAW_EMOJI}
        migrated = True
    elif "withdraw_emoji" not in data[SETTINGS_KEY]:
        data[SETTINGS_KEY]["withdraw_emoji"] = DEFAULT_WITHDRAW_EMOJI
        migrated = True

    # 舊格式遷移：{"emoji": int} → {"emoji": {"channel_id": int, "min_count": 1}}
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
    """將設定 dict 寫回 CONFIG_FILE（UTF-8 JSON）。"""
    with open(CONFIG_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=4)


# ════════════════════════════════════════════════
# Bot 初始化
# ════════════════════════════════════════════════

class MyBot(commands.Bot):
    def __init__(self):
        super().__init__(command_prefix="!", intents=discord.Intents.all())

    async def setup_hook(self):
        """啟動時同步 Slash 指令。有 GUILD_ID 用伺服器同步，否則全域同步。"""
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
# 工具：設定讀取
# ════════════════════════════════════════════════

def _get_withdraw_emoji(config: dict) -> str:
    """從 config 取出撤回表情符號，若無設定則回傳預設值。"""
    s = config.get(SETTINGS_KEY)
    if isinstance(s, dict):
        v = (s.get("withdraw_emoji") or "").strip()
        if v:
            return v
    return DEFAULT_WITHDRAW_EMOJI


def _get_emoji_for_starboard_channel(config: dict, star_channel_id: int) -> str | None:
    """根據 Starboard 頻道 ID 反查對應的 emoji。用於撤回時清除原始反應。"""
    for k, entry in config.items():
        if k == SETTINGS_KEY:
            continue
        cid = entry if isinstance(entry, int) else entry.get("channel_id")
        if int(cid or 0) == star_channel_id:
            return k
    return None


# ════════════════════════════════════════════════
# 工具：媒體偵測 & URL 擷取
# ════════════════════════════════════════════════

def _has_video_media(msg: discord.Message) -> bool:
    """
    判斷訊息是否包含影片。

    檢查兩種來源：
    1. 直接上傳的影片附件（.mp4 / .mov 等）
    2. 訊息文字中包含已知影片網域的連結
    
    ⚠️ 故意不檢查 embed.video：
       fxtwitter 的靜態圖片貼文 embed 也常帶 video 欄位（只是縮圖），
       若把 embed.video 算進來會誤觸發 unfurl。
    """
    # 影片附件
    if any((a.content_type or "").lower().startswith("video/") for a in msg.attachments):
        return True
    # 影片連結
    if any(d in (msg.content or "").lower() for d in _VIDEO_DOMAINS):
        return True
    return False


def _extract_unfurl_url(msg: discord.Message) -> str | None:
    """
    從訊息中取得最適合補送 unfurl 的單一 URL。

    優先取影片附件 URL；其次從文字連結中找已知影片網域。
    """
    for a in msg.attachments:
        if (a.content_type or "").lower().startswith("video/"):
            return a.url

    for match in _URL_RE.finditer(msg.content or ""):
        url = match.group(0)
        if any(d in url.lower() for d in _VIDEO_DOMAINS):
            return url

    return None


def _pick_media_image_url(msg: discord.Message) -> str | None:
    """
    取得用於 embed 圖片欄位的靜態圖片 URL。

    優先順序：
    1. 附件中的圖片（最直接可靠）
    2. 附件中的第一個（未標示 content_type 的 fallback）
    3. embed 的 image / thumbnail（如 fxtwitter 預覽圖）
    """
    if msg.attachments:
        for a in msg.attachments:
            if (a.content_type or "").lower().startswith("image/"):
                return a.url
        return msg.attachments[0].url  # fallback：未標示 content_type

    for e in msg.embeds:
        try:
            if e.image and e.image.url:
                return e.image.url
            if e.thumbnail and e.thumbnail.url:
                return e.thumbnail.url
        except Exception:
            continue

    return None


# ════════════════════════════════════════════════
# 工具：Footer 格式化 & 解析
# ════════════════════════════════════════════════
#
# Footer 格式（固定欄位順序）：
#   {時間} | Channel ID: {頻道ID} | Message ID: {訊息ID} [| Preview ID: {預覽ID}]
#
# 時間永遠在最前面，Preview ID 僅在有 unfurl 時才附加。

def _build_footer(
    channel_id: int,
    message_id: int,
    preview_id: int | None = None,
    dt: datetime.datetime | None = None,
) -> str:
    """組合 footer 字串。時間固定在最前。"""
    ts = (dt or datetime.datetime.now()).strftime("%Y-%m-%d %H:%M:%S")
    base = f"{ts} | Channel ID: {channel_id} | Message ID: {message_id}"
    return f"{base} | Preview ID: {preview_id}" if preview_id else base


def _parse_footer_int(footer_text: str | None, key: str) -> int | None:
    """從 footer 文字解析指定 key 的整數值，找不到回傳 None。"""
    if not footer_text:
        return None
    m = re.search(rf"{re.escape(key)}:\s*(\d+)", footer_text)
    return int(m.group(1)) if m else None


# 語義化的 footer 解析捷徑
def _parse_channel_id(footer: str | None)  -> int | None: return _parse_footer_int(footer, "Channel ID")
def _parse_message_id(footer: str | None)  -> int | None: return _parse_footer_int(footer, "Message ID")
def _parse_preview_id(footer: str | None)  -> int | None: return _parse_footer_int(footer, "Preview ID")


def _get_footer_text(msg: discord.Message) -> str | None:
    """安全地取出訊息第一個 embed 的 footer 文字。"""
    if msg.embeds and msg.embeds[0].footer:
        return msg.embeds[0].footer.text
    return None


# ════════════════════════════════════════════════
# 工具：Starboard 頻道訊息查詢
# ════════════════════════════════════════════════

def _format_content(emoji_str: str, star_count: int, channel_mention: str, min_count: int) -> str:
    """
    產生 Starboard 貼文的第一行文字。
    min_count == 1 且 star_count == 1 時省略數字，避免「⭐ 1 | #頻道」的冗餘感。
    """
    if min_count == 1 and star_count == 1:
        return f"{emoji_str} | {channel_mention}"
    return f"{emoji_str} **{star_count}** | {channel_mention}"


async def get_starboard_message(
    star_channel: discord.TextChannel,
    original_message_id: int,
) -> discord.Message | None:
    """
    在 Starboard 頻道歷史中找到對應原始訊息 ID 的 Bot 貼文。

    ⚠️ 使用 history(limit=500) 線性掃描。
       若頻道訊息量龐大，建議改為在 config 中維護 {原始ID: StarboardID} 對應表。
    """
    async for m in star_channel.history(limit=500):
        if m.author != bot.user or not m.embeds:
            continue
        if _parse_message_id(_get_footer_text(m)) == original_message_id:
            return m
    return None


async def _find_main_by_preview_id(
    star_channel: discord.TextChannel,
    preview_id: int,
) -> discord.Message | None:
    """
    在 Starboard 頻道反查「含有指定 Preview ID 的主貼文」。
    用於：使用者按撤回表情的是 unfurl 那則，需反查主貼文一起刪除。
    """
    async for m in star_channel.history(limit=500):
        if m.author != bot.user or not m.embeds:
            continue
        if _parse_preview_id(_get_footer_text(m)) == preview_id:
            return m
    return None


# ════════════════════════════════════════════════
# 撤回邏輯
# ════════════════════════════════════════════════

async def _handle_withdraw(payload: discord.RawReactionActionEvent) -> bool:
    """
    處理在 Starboard 頻道按下撤回表情的事件。

    執行順序：
    1. 刪除 Starboard 主貼文與 unfurl preview（若有）
    2. 清除原始訊息上的所有對應 emoji 反應

    回傳 True  → 已處理，外層不需繼續跑上榜邏輯。
    回傳 False → 不是撤回事件，交給上榜邏輯繼續處理。
    """
    config = load_config()

    if str(payload.emoji) != _get_withdraw_emoji(config):
        return False

    # 確認反應發生在某個 Starboard 頻道內
    star_channel_ids = {
        int((entry if isinstance(entry, int) else entry.get("channel_id")) or 0)
        for k, entry in config.items()
        if k != SETTINGS_KEY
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

    main_msg: discord.Message | None = None
    preview_msg: discord.Message | None = None

    # 情況 A：按在主貼文上（footer 有 Message ID）
    if reacted_msg.author == bot.user and reacted_msg.embeds:
        footer = _get_footer_text(reacted_msg)
        if _parse_message_id(footer):
            main_msg = reacted_msg
            pid = _parse_preview_id(footer)
            if pid:
                try:
                    preview_msg = await star_channel.fetch_message(pid)
                except Exception:
                    pass

    # 情況 B：按在 unfurl 那則上 → 反查主貼文
    if not main_msg:
        main_msg = await _find_main_by_preview_id(star_channel, reacted_msg.id)
        preview_msg = reacted_msg

    # ── 刪除 Starboard 貼文（先刪 preview 再刪主貼文）──
    for m in (preview_msg, main_msg):
        if not m:
            continue
        try:
            await m.delete()
        except Exception:
            pass

    # ── 清除原始訊息的反應 ──
    # 從 footer 取出原始頻道 ID 與訊息 ID，
    # 再反查該 Starboard 頻道對應的 emoji，最後呼叫 clear_reaction。
    # ⚠️ Bot 需要 Manage Messages 權限才能清除他人的反應。
    if main_msg:
        footer = _get_footer_text(main_msg)
        orig_channel_id = _parse_channel_id(footer)
        orig_message_id = _parse_message_id(footer)
        orig_emoji      = _get_emoji_for_starboard_channel(config, payload.channel_id)

        if orig_channel_id and orig_message_id and orig_emoji:
            orig_channel = bot.get_channel(orig_channel_id)
            if orig_channel:
                try:
                    orig_msg = await orig_channel.fetch_message(orig_message_id)
                    await orig_msg.clear_reaction(orig_emoji)
                    print(f"  🧹 已清除原始訊息反應 {orig_emoji}（Message ID: {orig_message_id}）")
                except Exception as e:
                    print(f"  ⚠️ 清除原始反應失敗：{e}")

    return True


# ════════════════════════════════════════════════
# Slash 指令
# ════════════════════════════════════════════════

def _admin_only(interaction: discord.Interaction) -> bool:
    """檢查是否為管理員，供各指令共用。"""
    return interaction.user.guild_permissions.administrator


@bot.tree.command(name="starboard_add", description="新增一個表情符號對應的 Starboard 頻道")
@app_commands.describe(
    emoji="輸入表情符號（例如 ⭐ 或自訂表情）",
    channel="訊息達標後傳送到哪個頻道",
    min_count="至少幾個反應才上榜（預設 1）",
)
async def starboard_add(
    interaction: discord.Interaction,
    emoji: str,
    channel: discord.TextChannel,
    min_count: app_commands.Range[int, 1, 100] = 1,
):
    if not _admin_only(interaction):
        return await interaction.response.send_message("❌ 需要管理員權限", ephemeral=True)

    config = load_config()
    config[emoji] = {"channel_id": channel.id, "min_count": int(min_count)}
    save_config(config)
    await interaction.response.send_message(
        f"✅ 已設定：{emoji} 反應數 ≥ **{min_count}** 時傳送到 {channel.mention}"
    )


@bot.tree.command(name="starboard_remove", description="移除某個表情符號的 Starboard 設定")
@app_commands.describe(emoji="要移除設定的表情符號")
async def starboard_remove(interaction: discord.Interaction, emoji: str):
    if not _admin_only(interaction):
        return await interaction.response.send_message("❌ 需要管理員權限", ephemeral=True)

    config = load_config()
    if emoji not in config:
        return await interaction.response.send_message(f"❓ 找不到 {emoji} 的設定", ephemeral=True)

    del config[emoji]
    save_config(config)
    await interaction.response.send_message(f"🗑️ 已移除 {emoji} 的 Starboard 設定")


@bot.tree.command(name="starboard_threshold", description="更新某個表情符號的上榜門檻")
@app_commands.describe(emoji="要調整門檻的表情符號", min_count="新門檻（至少 1）")
async def starboard_threshold(
    interaction: discord.Interaction,
    emoji: str,
    min_count: app_commands.Range[int, 1, 100] = 1,
):
    if not _admin_only(interaction):
        return await interaction.response.send_message("❌ 需要管理員權限", ephemeral=True)

    config = load_config()
    if emoji not in config:
        return await interaction.response.send_message(f"❓ 找不到 {emoji} 的設定", ephemeral=True)

    entry = config[emoji]
    if isinstance(entry, int):
        entry = {"channel_id": entry, "min_count": 1}
    entry["min_count"] = int(min_count)
    config[emoji] = entry
    save_config(config)
    await interaction.response.send_message(f"✅ {emoji} 的上榜門檻已更新為 **{min_count}**")


@bot.tree.command(name="starboard_list", description="查看目前所有 Starboard 設定")
async def starboard_list(interaction: discord.Interaction):
    config = load_config()
    entries = {k: v for k, v in config.items() if k != SETTINGS_KEY}

    if not entries:
        return await interaction.response.send_message("（目前沒有任何 Starboard 設定）", ephemeral=True)

    lines = []
    for emoji, entry in entries.items():
        cid  = entry if isinstance(entry, int) else entry.get("channel_id")
        mc   = 1 if isinstance(entry, int) else entry.get("min_count", 1)
        lines.append(f"- {emoji} → <#{cid}>（門檻：{mc}）")

    await interaction.response.send_message("\n".join(lines), ephemeral=True)


@bot.tree.command(name="starboard_withdraw_emoji", description="設定撤回表情符號（預設 👎）")
@app_commands.describe(emoji="在 Starboard 頻道按此表情即撤回貼文並清除原始反應")
async def starboard_withdraw_emoji(interaction: discord.Interaction, emoji: str):
    if not _admin_only(interaction):
        return await interaction.response.send_message("❌ 需要管理員權限", ephemeral=True)

    emoji = (emoji or "").strip()
    if not emoji:
        return await interaction.response.send_message("❌ 表情符號不可為空", ephemeral=True)

    config = load_config()
    if not isinstance(config.get(SETTINGS_KEY), dict):
        config[SETTINGS_KEY] = {}
    config[SETTINGS_KEY]["withdraw_emoji"] = emoji
    save_config(config)
    await interaction.response.send_message(
        f"✅ 撤回表情已設為 {emoji}（同時清除原始訊息上的對應反應）"
    )


@bot.tree.command(name="starboard_settings", description="查看 Starboard 全域設定")
async def starboard_settings(interaction: discord.Interaction):
    config = load_config()
    await interaction.response.send_message(
        f"- 撤回表情符號：{_get_withdraw_emoji(config)}\n"
        "（在 Starboard 頻道對主貼文或 unfurl 按該表情即可撤回，並清除原始訊息反應）",
        ephemeral=True,
    )


# ════════════════════════════════════════════════
# 事件：新增反應
# ════════════════════════════════════════════════

@bot.event
async def on_raw_reaction_add(payload: discord.RawReactionActionEvent):
    """
    流程：
    1. 若為撤回表情 → 交給 _handle_withdraw 處理後結束
    2. 確認此 emoji 有設定 Starboard 目標頻道
    3. 計算目前反應數；未達門檻則結束
    4. 嘗試抓取預覽圖（最多等 6 秒讓 embed 載入）
    5. 判斷是否需要補送 unfurl（只有影片才需要）
    6. 建立 embed，新建或更新 Starboard 貼文
    """
    now = datetime.datetime.now()
    log = now.strftime("%H:%M:%S")

    # Step 1：撤回檢查
    if await _handle_withdraw(payload):
        return

    # Step 2：確認 emoji 有設定
    config    = load_config()
    emoji_str = str(payload.emoji)
    if emoji_str not in config:
        return

    entry = config[emoji_str]
    star_channel_id = entry if isinstance(entry, int) else entry.get("channel_id")
    min_count       = 1 if isinstance(entry, int) else int(entry.get("min_count", 1))

    if payload.channel_id == star_channel_id:
        return  # 不處理 Starboard 頻道本身的反應

    star_channel: discord.TextChannel = bot.get_channel(star_channel_id)
    channel: discord.TextChannel      = bot.get_channel(payload.channel_id)
    msg = await channel.fetch_message(payload.message_id)

    # Step 3：計算反應數
    star_count = sum(r.count for r in msg.reactions if str(r.emoji) == emoji_str)
    print(f"[{log}] 📥 {emoji_str} | {star_count}/{min_count} | {msg.author.display_name} → #{channel.name}")

    if star_count < min_count:
        return

    # Step 4：嘗試抓取預覽圖（fxtwitter 等平台的 embed 可能需要幾秒才載入）
    media_url = _pick_media_image_url(msg)
    if not media_url:
        for _ in range(3):
            await asyncio.sleep(2)
            try:
                msg = await channel.fetch_message(payload.message_id)
            except Exception:
                break
            media_url = _pick_media_image_url(msg)
            if media_url:
                break

    # Step 5：判斷是否補送 unfurl
    # 只要訊息含有影片（附件或連結）就補送，讓 Starboard 可以直接播放
    unfurl_url = _extract_unfurl_url(msg) if _has_video_media(msg) else None

    # Step 6：組建 embed
    embed = discord.Embed(description=msg.content or "（無文字內容）", color=0xFFAC33)
    embed.timestamp = msg.created_at
    embed.set_author(name=msg.author.display_name, icon_url=msg.author.display_avatar.url)
    embed.add_field(name="原文連結", value=f"[點我跳轉]({msg.jump_url})")
    if media_url:
        embed.set_image(url=media_url)

    content_text = _format_content(emoji_str, star_count, channel.mention, min_count)

    # Step 7：新建或更新 Starboard 貼文
    existing = await get_starboard_message(star_channel, msg.id)

    # 沿用舊 preview_id（若已存在）
    old_preview_id = _parse_preview_id(_get_footer_text(existing)) if existing else None

    embed.set_footer(text=_build_footer(channel.id, msg.id, old_preview_id, now))

    if existing:
        await existing.edit(content=content_text, embed=embed)
        print(f"[{log}] ✏️  更新 Starboard 貼文（Message ID: {msg.id}）")

        # 舊貼文沒有 preview 但現在需要 → 補送
        if unfurl_url and not old_preview_id:
            preview = await star_channel.send(unfurl_url)
            embed.set_footer(text=_build_footer(channel.id, msg.id, preview.id, now))
            await existing.edit(embed=embed)
            print(f"[{log}] 🎬 補送影片預覽連結")
    else:
        star_msg = await star_channel.send(content=content_text, embed=embed)
        print(f"[{log}] 🚀 發送新 Starboard 貼文（Message ID: {msg.id}）")

        if unfurl_url:
            preview = await star_channel.send(unfurl_url)
            embed.set_footer(text=_build_footer(channel.id, msg.id, preview.id, now))
            await star_msg.edit(embed=embed)
            print(f"[{log}] 🎬 補送影片預覽連結")


# ════════════════════════════════════════════════
# 事件：移除反應
# ════════════════════════════════════════════════

@bot.event
async def on_raw_reaction_remove(payload: discord.RawReactionActionEvent):
    """
    流程：
    1. 確認此 emoji 有設定 Starboard
    2. 重新計算反應數
    3. 低於門檻 → 刪除 Starboard 貼文（含 unfurl）
    4. 仍達門檻 → 只更新顯示數字
    """
    config    = load_config()
    emoji_str = str(payload.emoji)

    if emoji_str not in config:
        return

    entry = config[emoji_str]
    star_channel_id = entry if isinstance(entry, int) else entry.get("channel_id")
    min_count       = 1 if isinstance(entry, int) else int(entry.get("min_count", 1))

    star_channel: discord.TextChannel = bot.get_channel(star_channel_id)
    channel: discord.TextChannel      = bot.get_channel(payload.channel_id)

    try:
        msg = await channel.fetch_message(payload.message_id)
    except Exception:
        return

    star_count = sum(r.count for r in msg.reactions if str(r.emoji) == emoji_str)
    existing   = await get_starboard_message(star_channel, msg.id)
    log        = datetime.datetime.now().strftime("%H:%M:%S")

    print(f"[{log}] 📤 移除反應 {emoji_str} | 剩餘：{star_count}/{min_count}")

    if not existing:
        return

    preview_id = _parse_preview_id(_get_footer_text(existing))

    if star_count < min_count:
        # 低於門檻 → 刪除 Starboard 貼文與 unfurl
        print(f"[{log}] 🗑️ 低於門檻，刪除 Starboard 貼文（Message ID: {msg.id}）")
        if preview_id:
            try:
                await (await star_channel.fetch_message(preview_id)).delete()
            except Exception:
                pass
        try:
            await existing.delete()
        except Exception:
            pass
    else:
        # 仍達門檻 → 只更新數字
        await existing.edit(content=_format_content(emoji_str, star_count, channel.mention, min_count))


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