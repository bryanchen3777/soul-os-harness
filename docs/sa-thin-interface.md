# SA 薄端 Responses 接口資料（交接用）

> 目的：任何人拿到這份文件，不用問前人就能把薄端用起來、驗起來、出事能定位。
> 更新：2026-11-16｜對應提交 `9b499ce`（開機自啟）＋ `029d4d7`（SSE 透傳）＋ `6b92bff`（模型正規化／400 分級）
> 機密提醒：本文件不含任何鑰匙。鑰匙只活在兩個地方——上游鑰匙在機器級環境變數
> `OPENCODE_GO_API_KEY`（薄端服務端讀取），桌面憑證在桌面設定檔；兩者絕不進聊天、不落盤到新位置。

## 1. 入口（一句話）

| 走哪條路 | 地址 | 說明 |
|---|---|---|
| 本機 | `http://127.0.0.1:18765` | 只綁迴圈，區網直連連不進來（故意的） |
| 外網 | `https://soulos-agent.brynetsolutions.com` | 經 Cloudflare 隧道穿透到同一薄端 |

## 2. 路由表（五魂 × 一個模型位）

- 對話：`POST /{soul}/muse-spark-1.3-contributor/v1/responses`
  `soul` 五選一：`rem / mai / ruka / akane / mahiru`（切角色＝換這個名字）
- 存活探針（零上游成本）：`GET /rem/primary/v1/models`，回靜態清單，
  拿到任何 HTTP 回應（200/401/403）即代表活著
- 控制面（只限本機內部）：`POST /internal/sa-thin/control`，
  憑證是 TEMP 目錄的 `sa-thin-18765.control.json`（token＋run_id），外人拿不到

## 3. 認證與請求形狀

- 桌面 → 薄端：HTTP 頭 `Authorization: Bearer <桌面憑證>`；缺或錯 → `401`
  `{"error":{"message":"Invalid credentials.","type":"invalid_client","code":"unauthorized"}}`
  （無證件探測回 401＝路由存在且門正常；回 404 才是沒掛上）
- 薄端 → 上游：`POST https://opencode.ai/zen/go/v1/responses`，
  body 最小形 `{"model":"muse-spark-1.3-contributor","input":"…"}`，
  上游鑰匙由薄端服務端從機器環境變數讀，不經手桌面
- 會話頭 `x-opencode-session`：桌面有帶就原樣透傳；沒帶薄端自補 `thin-<16位隨機十六進制`，
  桌面零改動

## 4. 薄端做什麼加工（四件事，背下來）

1. **模型正規化**：`sa-rem-／mai-／ruka-／akane-／mahiru-` 開頭的別名自動翻成原生模型名，
   桌面填簡稱或正式名都能通
2. **上游 400 分三類固定碼**：模型類／參數類／其他；上游原文永不外洩（只記狀態碼）
3. **SSE 串流**：`stream:true` 回 `text/event-stream`，位元組管道原樣透傳，
   字是一個一個冒出來的；中途出錯靜默斷流，不拼錯誤幀
4. **日誌只記事實不記內容**：狀態碼、位元組數；沒有請求級日誌，
   定位一律用「上游對照探針」（同一 body 只換一個變因、各打一發，只印狀態碼＋錯誤名）

## 5. 開機自啟（已落地）

- 排程：`\SoulOS\SA_Rem_Primary_Daemon`，**開機觸發（AtStartup）＋ SYSTEM 身分**，
  未登入也會跑；動作是 `scripts/service/start_sa_rem_boot.ps1`
  （拉起 → 探針 30 秒 → close→install→ready→open 開門 → 每 10 秒守門）
- 開機日誌在系統暫存 `C:\Windows\Temp\sa-rem-boot\boot.log`，
  **看它一定要管理員 PowerShell**（非管理員連存在都測不到）
- 大坑（已踩過）：**非管理員查排程會誤報「整個路徑不存在」**，
  那是 SYSTEM 主體排程對非管理員不可見，不是被刪了。稽核排程一律用管理員視角
- 實測鐵證：2026-11-16 13:13 開機，13:13:52 門開，發生在使用者登入之前

## 6. 隧道（Cloudflare）

- 曾發生：TCP 通但全部 `403 error code: 1010`——請求卡在 Cloudflare 層，
  根本沒到薄端（瀏覽器完整性檢查擋程式呼叫）。解法二選一：
  關掉該網域的瀏覽器完整性檢查，或給 API 路徑加放行規則
- 探測注意：無證件探測要用瀏覽器 UA，否則會被 1010 誤判為隧道不通

## 7. 常用命令（倉庫根，管理員視窗做變更、一般視窗做查詢）

```powershell
# 排程註冊／稽核（管理員）
.\scripts\service\register_autoboot_task.ps1
.\scripts\service\register_autoboot_task.ps1 -Audit

# 薄端標準重啟（服務中斷約一分鐘）
.\.venv\Scripts\python.exe verification/sa-door-open-1/thin_shutdown.py
Start-Sleep -Seconds 35
Start-ScheduledTask -TaskPath '\SoulOS\' -TaskName 'SA_Rem_Primary_Daemon'
netstat -ano | Select-String '127.0.0.1:18765.*LISTENING'; Get-Content release/sa.json

# 迴歸（repo 內直譯器，一律指名 tests/ 範圍）
.\.venv\Scripts\python.exe -m pytest -q tests/unit/test_sa_autoboot_config.py
```

## 8. 鐵律（碰之前先讀三遍）

- 任何人、任何理由不得殺行程（含 `Stop-Process`／`taskkill`）；跑過服務啟動腳本的殼不得 `task_stop`
- 不得啟測試伺服器、綁生產埠（8000／8765／8766／8767／18765）、對生產發真實業務請求
- `data/**` 只讀；測試不得重寫 repo 受版控檔；提交只帶本票 pathspec
- Notion 一律經 `scripts/update_notion_status.py`，正文須含「證據」字眼
