# Multi-Starboard Bot v3.2.2

Discord Starboard bot，支援多組表情符號各自對應不同的 Starboard 頻道。

---

## 功能

- 多組 emoji 各自對應不同頻道、不同門檻、不同 embed 顏色
- 多圖畫廊：同一則訊息有多張圖片時，最多並排顯示 4 張
- 影片支援：YouTube、TikTok 等影片連結自動 unfurl；fxtwitter 影片推文也會正確展開
- 自踩保護：可設定全域或個別 emoji 是否允許作者自己踩自己的訊息上榜
- 撤回機制：在 Starboard 頻道對貼文按指定表情（預設 👎），管理員可將其下架
- 黑名單頻道：指定頻道的訊息不會被送上 Starboard
- 日誌 & 報錯頻道：上榜、撤回事件可記錄到指定頻道，錯誤通知單獨發到另一個頻道
- 以 Slash 指令管理，設定儲存在 `multi_starboard_config.json`

---

## 設定

### `.env`

```
BOT_TOKEN=   # bot token
GUILD_ID=    # 伺服器 ID（用於快速同步 Slash 指令；不填則全域同步）
```

### `requirements.txt`

```
pip install -r requirements.txt
```

---

## 啟動

```bash
python multi_starboard_bot.py
```

長期運行建議用 systemd，範例設定見 `starboard-bot.service.example`。

---

## Slash 指令

| 指令 | 說明 |
|------|------|
| `/starboard_add` | 新增 emoji → 頻道的對應，可設門檻與顏色 |
| `/starboard_remove` | 移除一組設定 |
| `/starboard_threshold` | 修改上榜門檻 |
| `/starboard_color` | 修改 embed 顏色 |
| `/starboard_list` | 查看目前所有設定 |
| `/starboard_settings` | 查看全域設定 |
| `/starboard_self_star` | 設定是否允許自踩（全域或個別 emoji） |
| `/starboard_withdraw_emoji` | 設定撤回用表情（預設 👎） |
| `/starboard_blacklist_add/remove` | 管理黑名單頻道 |
| `/starboard_log_channel` | 設定日誌頻道 |
| `/starboard_error_channel` | 設定報錯頻道 |
| `/starboard_gallery` | 開關多圖畫廊 |

所有指令需要管理員權限。

---

`.env` 包含 bot token，不要 commit（`.gitignore` 已設定）。
