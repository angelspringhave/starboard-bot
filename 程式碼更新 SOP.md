# 標準作業流程

---
使用 Systemd 後：
'

cd ~/starboard-bot
git pull

# 讓 Systemd 重新啟動該服務，它會自動抓新的程式碼跑
sudo systemctl restart starboard

'
---

1. 在 VS Code：直接修改程式碼。

2. 在 VS Code：按下 Commit 和 Sync Changes（Push），把修改推上 GitHub。

3. VM 裡：一律先輸入 `cd starboard-bot` 或 `cd ~/starboard-bot`。

4. VM 裡：輸入 `git pull` 或 `git pull origin main` 更新檔案，然後重開吹雪，執行 `
pkill -f multi_starboard_bot.py
nohup python3 -u multi_starboard_bot.py &
tail -f nohup.out
`

5. VM 裡：若不想看 log，則 4. 可不執行 `tail -f nohup.out`。

6. 若想在 VM 裡用前景跑：先用 `pkill -f multi_starboard_bot.py` 把背景執行停止，再執行 `python3 multi_starboard_bot.py`。但須注意一旦關掉 VM 的 SSH 連線視窗， multi_starboard_bot.py 也會直接跟著停止。
當確定測試都沒問題後，記得要用 Ctrl + C 停止，並改回 `nohup python3 -u multi_starboard_bot.py &` 使其回背景執行。
