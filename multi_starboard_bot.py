"""
Starboard 專用機器人（請使用「另一個 Discord Application」的 BOT_TOKEN）。
勿與吹雪翻譯器／染岡 Tweetcord 共用同一顆 token，否則 Slash 指令會互相覆蓋。
"""
import discord
from discord.ext import commands
from discord import app_commands
import json
import os
import re
from dotenv import load_dotenv

# --- 設定檔管理 (確保重開機後設定不會不見) ---
load_dotenv()
BOT_TOKEN = os.getenv('BOT_TOKEN')
GUILD_ID = os.getenv("GUILD_ID")  # 可選：填了就用伺服器同步（指令幾秒內出現）
CONFIG_FILE = "multi_starboard_config.json"

SETTINGS_KEY = "__settings__"
DEFAULT_WITHDRAW_EMOJI = "👎"

def load_config():
    if os.path.exists(CONFIG_FILE):
        with open(CONFIG_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            # 向後相容：舊格式 {"emoji": channel_id}
            # 新格式 {"emoji": {"channel_id": int, "min_count": int}}
            migrated = False
            if isinstance(data, dict):
                # 確保設定區存在
                if SETTINGS_KEY not in data or not isinstance(data.get(SETTINGS_KEY), dict):
                    data[SETTINGS_KEY] = {"withdraw_emoji": DEFAULT_WITHDRAW_EMOJI}
                    migrated = True
                else:
                    settings = data[SETTINGS_KEY]
                    if "withdraw_emoji" not in settings:
                        settings["withdraw_emoji"] = DEFAULT_WITHDRAW_EMOJI
                        migrated = True

                for k, v in list(data.items()):
                    if k == SETTINGS_KEY:
                        continue
                    if isinstance(v, int):
                        data[k] = {"channel_id": v, "min_count": 1}
                        migrated = True
                    elif isinstance(v, dict):
                        if "channel_id" in v and "min_count" not in v:
                            v["min_count"] = 1
                            migrated = True
            if migrated:
                save_config(data)
            return data
    # 格式會是 {"emoji": {"channel_id": int, "min_count": int}}
    return {SETTINGS_KEY: {"withdraw_emoji": DEFAULT_WITHDRAW_EMOJI}}

def save_config(data):
    with open(CONFIG_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=4)

class MyBot(commands.Bot):
    def __init__(self):
        super().__init__(command_prefix="!", intents=discord.Intents.all())

    async def setup_hook(self):
        # 全域同步可能會延遲顯示；若提供 GUILD_ID 則改用伺服器同步（幾秒內生效）
        if GUILD_ID:
            guild = discord.Object(id=int(GUILD_ID))
            self.tree.copy_global_to(guild=guild)
            await self.tree.sync(guild=guild)
            print(f"✅ Slash 指令已同步到 Guild：{GUILD_ID}")
        else:
            await self.tree.sync()
            print("✅ Slash 指令已同步（全域）！")

bot = MyBot()

_PREVIEW_URL_RE = re.compile(r"https?://[^\s<>]+", re.IGNORECASE)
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

def _get_withdraw_emoji(config: dict) -> str:
    settings = config.get(SETTINGS_KEY)
    if isinstance(settings, dict):
        v = (settings.get("withdraw_emoji") or "").strip()
        if v:
            return v
    return DEFAULT_WITHDRAW_EMOJI

def _extract_unfurl_urls(msg: discord.Message) -> list[str]:
    """
    回傳「貼出去就能讓 Discord 自動展開預覽」的 URL 清單。

    - Twitter/X 原站通常不會好好展開影片，所以優先抓 fxtwitter / vxtwitter
    - Discord 影片附件：貼出 attachment.url 通常可直接顯示播放器（視客戶端/權限而定）
    """
    urls: list[str] = []

    # 1) 影片附件
    for a in msg.attachments or []:
        ct = (a.content_type or "").lower()
        if ct.startswith("video/"):
            urls.append(a.url)
            break

    # 2) 文字中的連結（只挑會展開影片的網域）
    for m in _PREVIEW_URL_RE.finditer(msg.content or ""):
        url = m.group(0)
        lowered = url.lower()
        if any(d in lowered for d in _UNFURL_VIDEO_DOMAINS):
            urls.append(url)
            break

    return urls

def _has_video_media(msg: discord.Message) -> bool:
    # Discord 附件影片
    for a in msg.attachments or []:
        ct = (a.content_type or "").lower()
        if ct.startswith("video/"):
            return True
    # 某些連結預覽會以 embed.video 出現（不保證每種平台都有）
    for e in msg.embeds or []:
        try:
            if e.video and e.video.url:
                return True
        except Exception:
            continue
    return False

def _parse_preview_message_id(footer_text: str | None) -> int | None:
    if not footer_text:
        return None
    m = re.search(r"Preview ID:\s*(\d+)", footer_text)
    return int(m.group(1)) if m else None

def _pick_preview_media_url(msg: discord.Message) -> str | None:
    # 1) 優先：原訊息附件圖片
    if msg.attachments:
        for a in msg.attachments:
            ct = (a.content_type or "").lower()
            if ct.startswith("image/"):
                return a.url
        # 沒標 content_type 就退而求其次用第一個附件
        return msg.attachments[0].url

    # 2) 其次：原訊息的 embed 圖片/縮圖（例如 fxtwitter 預覽）
    for e in msg.embeds or []:
        try:
            if e.image and e.image.url:
                return e.image.url
            if e.thumbnail and e.thumbnail.url:
                return e.thumbnail.url
        except Exception:
            continue

    return None

# 尋找特定 Starboard 頻道中的訊息
async def get_starboard_message(star_channel, original_message_id):
    async for msg in star_channel.history(limit=100):
        if msg.author == bot.user and msg.embeds:
            if f"Message ID: {original_message_id}" in msg.embeds[0].footer.text:
                return msg
    return None

def _parse_original_message_id(footer_text: str | None) -> int | None:
    if not footer_text:
        return None
    m = re.search(r"Message ID:\s*(\d+)", footer_text)
    return int(m.group(1)) if m else None

async def _find_starboard_main_by_preview_id(star_channel: discord.TextChannel, preview_id: int) -> discord.Message | None:
    # 反查：在 starboard 頻道內找 footer 含 Preview ID 的主貼文
    async for m in star_channel.history(limit=200):
        if m.author != bot.user or not m.embeds:
            continue
        footer_text = (m.embeds[0].footer.text if m.embeds[0].footer else None) or ""
        if f"Preview ID: {preview_id}" in footer_text:
            return m
    return None

async def _handle_thumbdown_withdraw(payload: discord.RawReactionActionEvent) -> bool:
    config = load_config()
    withdraw_emoji = _get_withdraw_emoji(config)

    # 只處理設定的撤回表情
    if str(payload.emoji) != withdraw_emoji:
        return False

    # 只在「任何被設定成 starboard 的頻道」內生效
    star_channel_ids: set[int] = set()
    for k, entry in config.items():
        if k == SETTINGS_KEY:
            continue
        if isinstance(entry, int):
            star_channel_ids.add(entry)
        elif isinstance(entry, dict) and "channel_id" in entry:
            try:
                star_channel_ids.add(int(entry["channel_id"]))
            except Exception:
                continue

    if payload.channel_id not in star_channel_ids:
        return False

    star_channel = bot.get_channel(payload.channel_id)
    if not isinstance(star_channel, discord.TextChannel):
        return False

    try:
        reacted_msg = await star_channel.fetch_message(payload.message_id)
    except Exception:
        return True  # 反正只處理撤回，不要再往下跑

    main_msg: discord.Message | None = None
    preview_msg: discord.Message | None = None

    # 情況 A：你按到的是主貼文（embed footer 有 Message ID / Preview ID）
    if reacted_msg.author == bot.user and reacted_msg.embeds:
        footer_text = (reacted_msg.embeds[0].footer.text if reacted_msg.embeds[0].footer else None) or ""
        if _parse_original_message_id(footer_text):
            main_msg = reacted_msg
            preview_id = _parse_preview_message_id(footer_text)
            if preview_id:
                try:
                    preview_msg = await star_channel.fetch_message(preview_id)
                except Exception:
                    preview_msg = None

    # 情況 B：你按到的是 unfurl 連結那則（反查主貼文）
    if not main_msg:
        main_msg = await _find_starboard_main_by_preview_id(star_channel, reacted_msg.id)
        preview_msg = reacted_msg

    # 刪除（盡量兩則一起刪）
    for m in (preview_msg, main_msg):
        if not m:
            continue
        try:
            await m.delete()
        except Exception:
            pass

    return True

def _format_starboard_content(emoji_str: str, star_count: int, channel_mention: str, min_count: int) -> str:
    if min_count == 1 and star_count == 1:
        return f"{emoji_str} | {channel_mention}"
    return f"{emoji_str} **{star_count}** | {channel_mention}"

# --- ✨ Slash 指令 1：新增/更新 Starboard 設定 ---
@bot.tree.command(name="starboard_add", description="新增一個表情符號對應的 Starboard 頻道")
@app_commands.describe(emoji="輸入表情符號", channel="選擇對應的頻道", min_count="幾個反應才上榜（預設 1）")
async def starboard_add(
    interaction: discord.Interaction,
    emoji: str,
    channel: discord.TextChannel,
    min_count: app_commands.Range[int, 1, 100] = 1,
):
    if not interaction.user.guild_permissions.administrator:
        return await interaction.response.send_message("❌ 需要管理員權限", ephemeral=True)

    config = load_config()
    config[emoji] = {"channel_id": channel.id, "min_count": int(min_count)}  # 建立對應關係
    save_config(config)

    await interaction.response.send_message(
        f"✅ 已設定：當訊息收到 {emoji} 且反應數 ≥ **{min_count}** 時，會傳送到 {channel.mention}"
    )

# --- ✨ Slash 指令 2：移除 Starboard 設定 ---
@bot.tree.command(name="starboard_remove", description="移除某個表情符號的 Starboard 設定")
async def starboard_remove(interaction: discord.Interaction, emoji: str):
    if not interaction.user.guild_permissions.administrator:
        return await interaction.response.send_message("❌ 需要管理員權限", ephemeral=True)

    config = load_config()
    if emoji in config:
        del config[emoji]
        save_config(config)
        await interaction.response.send_message(f"🗑️ 已移除 {emoji} 的 Starboard 設定")
    else:
        await interaction.response.send_message(f"❓ 找不到 {emoji} 的相關設定", ephemeral=True)

# --- ✨ Slash 指令 3：更新上榜門檻 ---
@bot.tree.command(name="starboard_threshold", description="更新某個表情符號的上榜門檻（預設 1）")
@app_commands.describe(emoji="輸入表情符號", min_count="幾個反應才上榜（最少 1）")
async def starboard_threshold(
    interaction: discord.Interaction,
    emoji: str,
    min_count: app_commands.Range[int, 1, 100] = 1,
):
    if not interaction.user.guild_permissions.administrator:
        return await interaction.response.send_message("❌ 需要管理員權限", ephemeral=True)

    config = load_config()
    if emoji not in config:
        return await interaction.response.send_message(f"❓ 找不到 {emoji} 的相關設定", ephemeral=True)

    entry = config[emoji]
    if isinstance(entry, int):
        entry = {"channel_id": entry, "min_count": 1}
    entry["min_count"] = int(min_count)
    config[emoji] = entry
    save_config(config)

    await interaction.response.send_message(f"✅ 已更新：{emoji} 的上榜門檻為：**{min_count}**")

# --- ✨ Slash 指令 4：查看目前設定 ---
@bot.tree.command(name="starboard_list", description="查看目前已設定的 emoji 對應頻道與上榜門檻")
async def starboard_list(interaction: discord.Interaction):
    config = load_config()
    # 若只有 settings，視為沒有 starboard 設定
    if not config or (len(config) == 1 and SETTINGS_KEY in config):
        return await interaction.response.send_message("（目前沒有任何 Starboard 設定）", ephemeral=True)

    lines = []
    for emoji, entry in config.items():
        if emoji == SETTINGS_KEY:
            continue
        if isinstance(entry, int):
            channel_id = entry
            min_count = 1
        else:
            channel_id = entry.get("channel_id")
            min_count = entry.get("min_count", 1)
        lines.append(f"- {emoji} → <#{channel_id}>（門檻：{min_count}）")

    await interaction.response.send_message("\n".join(lines), ephemeral=True)

# --- ✨ Slash 指令 5：設定撤回用表情符號 ---
@bot.tree.command(name="starboard_withdraw_emoji", description="設定在 Starboard 頻道按哪個表情符號會自動撤回貼文（預設 👎）")
@app_commands.describe(emoji="要用來撤回的表情符號（例如 👎 或 🗑️ 或 自訂表情）")
async def starboard_withdraw_emoji(interaction: discord.Interaction, emoji: str):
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
        f"✅ 已設定：在 Starboard 頻道按 {emoji} 會自動撤回（刪除主貼文與 unfurl）"
    )

# --- ✨ Slash 指令 6：查看 Starboard 全域設定 ---
@bot.tree.command(name="starboard_settings", description="查看 Starboard 全域設定（例如撤回表情符號）")
async def starboard_settings(interaction: discord.Interaction):
    config = load_config()
    withdraw_emoji = _get_withdraw_emoji(config)
    await interaction.response.send_message(
        "\n".join(
            [
                f"- 撤回表情符號：{withdraw_emoji}",
                "（在任何 Starboard 頻道對主貼文或 unfurl 訊息按該表情即可撤回）",
            ]
        ),
        ephemeral=True,
    )

# --- 事件處理：新增反應 ---
@bot.event
async def on_raw_reaction_add(payload):
    # 在 starboard 頻道按 👎 直接撤回（主貼文或 unfurl 都算）
    if await _handle_thumbdown_withdraw(payload):
        return

    config = load_config()
    emoji_str = str(payload.emoji)
    
    # 檢查這個表情是否有在設定清單中
    if emoji_str not in config:
        return
        
    entry = config[emoji_str]
    if isinstance(entry, int):
        star_channel_id = entry
        min_count = 1
    else:
        star_channel_id = entry.get("channel_id")
        min_count = int(entry.get("min_count", 1))

    if payload.channel_id == star_channel_id:
        return

    star_channel = bot.get_channel(star_channel_id)
    channel = bot.get_channel(payload.channel_id)
    msg = await channel.fetch_message(payload.message_id)

    star_count = sum(r.count for r in msg.reactions if str(r.emoji) == emoji_str)

    if star_count >= min_count:
        existing_msg = await get_starboard_message(star_channel, msg.id)
        
        embed = discord.Embed(description=msg.content or "（無文字內容）", color=0xFFAC33)
        embed.timestamp = msg.created_at
        embed.set_author(name=msg.author.display_name, icon_url=msg.author.display_avatar.url)
        embed.add_field(name="原文連結", value=f"[點我跳轉]({msg.jump_url})")

        # fxtwitter / 其他連結預覽有時候會晚幾秒才把圖片塞進 embed，
        # 所以若抓不到媒體，稍微等一下再 refetch 降低「有時有、有時沒有」。
        media_url = _pick_preview_media_url(msg)
        if not media_url:
            for _ in range(3):  # 最多再等 6 秒
                await asyncio.sleep(2)
                try:
                    msg = await channel.fetch_message(payload.message_id)
                except Exception:
                    break
                media_url = _pick_preview_media_url(msg)
                if media_url:
                    break

        # 只有在「影片」或「第一則抓不到圖片預覽」時，才補第二則 unfurl
        needs_unfurl = _has_video_media(msg) or (media_url is None)
        preview_urls = _extract_unfurl_urls(msg) if needs_unfurl else []

        preview_id: int | None = None
        if existing_msg and existing_msg.embeds:
            preview_id = _parse_preview_message_id(existing_msg.embeds[0].footer.text)

        footer = f"Message ID: {msg.id}"
        if preview_urls and preview_id:
            footer += f" | Preview ID: {preview_id}"
        embed.set_footer(text=footer)

        if media_url:
            embed.set_image(url=media_url)

        content = _format_starboard_content(emoji_str, star_count, channel.mention, min_count)

        if existing_msg:
            await existing_msg.edit(content=content, embed=embed)

            # 如果需要影片預覽但還沒有 preview 訊息，就補一則並把 ID 寫回 footer
            if preview_urls and not preview_id:
                preview_msg = await star_channel.send(preview_urls[0])
                embed.set_footer(text=f"Message ID: {msg.id} | Preview ID: {preview_msg.id}")
                await existing_msg.edit(embed=embed)
        else:
            star_msg = await star_channel.send(content=content, embed=embed)
            if preview_urls:
                preview_msg = await star_channel.send(preview_urls[0])
                embed.set_footer(text=f"Message ID: {msg.id} | Preview ID: {preview_msg.id}")
                await star_msg.edit(embed=embed)

# --- 事件處理：移除反應 ---
@bot.event
async def on_raw_reaction_remove(payload):
    config = load_config()
    emoji_str = str(payload.emoji)
    
    if emoji_str not in config:
        return

    entry = config[emoji_str]
    if isinstance(entry, int):
        star_channel_id = entry
    else:
        star_channel_id = entry.get("channel_id")
    star_channel = bot.get_channel(star_channel_id)
    channel = bot.get_channel(payload.channel_id)
    msg = await channel.fetch_message(payload.message_id)

    star_count = sum(r.count for r in msg.reactions if str(r.emoji) == emoji_str)
    existing_msg = await get_starboard_message(star_channel, msg.id)
    
    if existing_msg:
        preview_id: int | None = None
        if existing_msg.embeds:
            preview_id = _parse_preview_message_id(existing_msg.embeds[0].footer.text)
        if star_count == 0:
            if preview_id:
                try:
                    preview_msg = await star_channel.fetch_message(preview_id)
                    await preview_msg.delete()
                except Exception:
                    pass
            await existing_msg.delete() # 歸零就刪除
        else:
            # min_count 只影響顯示「1」的格式；若未找到設定就當作 1
            entry = config.get(emoji_str)
            if isinstance(entry, int):
                min_count = 1
            elif isinstance(entry, dict):
                min_count = int(entry.get("min_count", 1))
            else:
                min_count = 1
            await existing_msg.edit(content=_format_starboard_content(emoji_str, star_count, channel.mention, min_count))

@bot.event
async def on_ready():
    print(f'Logged in as {bot.user}')

# 啟動機器人
bot.run(BOT_TOKEN)