# 台股 124 產業觀測系統（GitHub 自動化部署包）

本專案已直接整合你最新核對完成的 **`industries.json`（①～⑬ 共 124 個產業項目、1,401 筆歸屬、647 檔去重台股，已對照 2026-12-22 上市櫃官方清單並排除已下市股）**，搭配 GitHub Actions 每日盤後自動抓取與互動式觀測網頁。

---

## 專案檔案結構

```text
tw-sector-observer-124/
├── index.html                           # 互動式觀測網頁（支援產業觀測、產業動態、個股動態、124 產業目錄、自選清單）
├── requirements.txt                     # Python 套件清單（requests）
├── .github/
│   └── workflows/
│       └── daily_update.yml             # 週一～五 16:00 & 16:40（台灣時間）自動排程
├── data/
│   ├── industries.json                  # 你的 124 產業完整結構化分類檔（網頁與 Python 腳本直接讀取）
│   ├── industries.xlsx                  # 對應之 Excel 編輯留存版
│   ├── latest.json                      # 每日盤後產出結果（內附 2026/12/22 初始快照）
│   └── history.json                     # 滾動保存近 25 個交易日歷史（供計算 5/10/20 日報酬與連買天數）
└── scripts/
    └── fetch_daily.py                   # TWSE + TPEx + TDCC 免費公開 API 抓取與 124 產業等權平均運算腳本
```

---

## 步驟一：建立 GitHub 專案並上傳檔案（公開／私密共用）

1. 登入 [GitHub](https://github.com/) → 右上角 **`+`** → **`New repository`**。
2. 命名專案（例如 `tw-sector-observer-124`），依需求選 **`Public`**（公開路線）或 **`Private`**（私密路線）→ 點 **`Create repository`**。
3. 在空白專案頁面點 **`uploading an existing file`**。
4. 解壓縮本 ZIP 後，將內部所有檔案與資料夾（含隱藏資料夾 **`.github`**、`data`、`scripts`、`index.html`、`requirements.txt`、`README.md`）一次拖曳上傳並點 **`Commit changes`**。
   > macOS 顯示隱藏檔快捷鍵：`Cmd + Shift + .`；Windows 請於檔案總管勾選「顯示隱藏的項目」，務必確認 `.github/workflows/daily_update.yml` 有一起上傳。

---

## 步驟二：確認權限並手動執行第一次回補（公開／私密共用）

1. 進入專案 **`Settings → Actions → General`** → 最下方 **`Workflow permissions`** 勾選 **`Read and write permissions`** → **`Save`**。
2. 切到 **`Actions`** 分頁 → 左側點 **`Daily Taiwan Stock Update (124 Sectors)`** → 右側點 **`Run workflow`**。
3. 首次執行會自動往回補抓近 35 個日曆天（約 22 個交易日）的上市櫃收盤價與三大法人資料，讓 124 個細產業的 5 日／10 日／20 日相對強弱第一天就能算齊（首次約 3～5 分鐘，之後每天約 1～2 分鐘）。

---

## 步驟三：發佈網頁（二選一）

### 路線 A｜公開免費（GitHub Pages）
1. 專案 **`Settings → Pages`** → Source 選 **`Deploy from a branch`** → Branch 選 **`main`**、資料夾選 **`/ (root)`** → **`Save`**。
2. 等約 1 分鐘即可開啟 `https://<你的帳號>.github.io/tw-sector-observer-124/`。

### 路線 B｜私密免費（Private Repo + Cloudflare Pages）
1. 登入 [Cloudflare Dashboard](https://dash.cloudflare.com/) → **`Workers & Pages → Create → Pages → Connect to Git`**。
2. 授權並選擇你的 Private Repo，Build command **留空**、Build output directory 填 **`/`** → **`Save and Deploy`**。
3. 若需鎖定僅限本人檢視，到左側 **`Zero Trust → Access → Applications → Add an application → Self-hosted`**，綁定你的 `*.pages.dev` 網域並設定僅允許自己的 Email 收取一次性驗證碼即可。

---

## 口徑與維護提醒

- **計算口徑**：與你 `industries.json` 註記一致，各細產業強弱採「上市＋上櫃台股成分等權平均」，近 5 日法人買賣超為成分股合計（興櫃 6 檔因法人買賣超口徑不同，已自動排除於法人合計外，並保留於分類目錄中標示 `興櫃`）。
- **日後修改分類**：直接在 GitHub 編輯 `data/industries.json` 的 `master_124` 即可，網頁與每日排程腳本都會自動同步套用。
