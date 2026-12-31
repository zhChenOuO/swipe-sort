# swipe-sort

用滑動的方式整理 NAS 或任何資料夾裡的圖片和影片：**左滑刪除、右滑保留、上滑還原、下滑搬移**。也可以切到純瀏覽模式，只看不處理。

刪除時檔案不會真的消失，而是先移到垃圾桶，隨時可以救回來，最後再一次批次清掉。這是一個自己架設的網頁工具，手機和電腦都能用，不需要相簿系統，也不需要建立索引資料庫，直接讀資料夾就好。

<p align="center">
  <img src="docs/desktop.png" width="72%" alt="桌面版：左邊是資料夾樹，右邊是滑動區">
  <img src="docs/mobile.png" width="24%" alt="手機版：左滑刪除">
</p>

## 功能

- **只要指定一個父資料夾**，就會掃描底下所有子資料夾。左側的資料夾樹可以展開或收合，並顯示每個資料夾「待處理數／總數」，點一下就只整理那個資料夾（包含它的子資料夾）
- **四個方向的操作**

  | 動作 | 手機 | 鍵盤 | 按鈕 |
  |---|---|---|---|
  | 刪除（移到垃圾桶） | 左滑 | `D` / `Delete` | ✕ |
  | 保留 | 右滑 | `K` | ✓ |
  | 還原上一步 | 上滑 | `↑` / `U` / `Backspace` | ↶，或點縮圖列最左邊的上一個決定 |
  | 搬移到其他資料夾 | 下滑 | `↓` / `M` | 📁 |
  | 看上一張、下一張（不做決定） | 點縮圖 | `←` / `→`，或滑鼠滾輪上下 | ‹ › |
  | 播放或暫停影片 | 點一下 | `Space` | |

- **純瀏覽模式**：按頂部的 👁 切換。可以前後翻看資料夾裡所有的檔案（包含已經保留的，會標上 ✓），翻看時不會做任何決定。左滑或 `→` 看下一張，右滑或 `←` 看上一張，也可以用滑鼠滾輪，或點縮圖直接跳過去。再按 ✋ 就回到整理模式
- **圖示檢視**：兩種模式都可以切換單張、大圖示、中圖示、小圖示，預設是大圖示。用上方的按鈕切換時，會各自記住選擇。整理模式的 ✕、✓、`D`、`K` 會作用在選到的圖示。點圖示會打開單張，按 `Esc` 回到圖示。鍵盤可以用方向鍵選圖示、`Enter` 打開
- **右鍵選單**：在圖片或圖示上按右鍵，可以刪除或還原，整理模式還可以保留和搬移。瀏覽模式也能刪除已經保留的檔案，還原後仍然是已保留。壓縮檔也能在瀏覽模式刪除，分卷會一起移走；裡面的檔案不能單獨刪除
- **查看壓縮檔**：瀏覽模式會列出 ZIP、RAR、7z（和 CBZ、CBR、CB7），打開就能看裡面的圖片和影片。只能看，不會修改壓縮檔，也不會解壓到你的資料夾。影片翻到那一支才解開，要等整支解完才會播放，也沒有縮圖；固實壓縮檔要從頭解，會更久。admin 可以在 👤 裡設定密碼清單，打開有密碼的壓縮檔時會自動逐一嘗試（密碼以原文存在 `archive-passwords.json`，檔案權限 600；解開的檔案會放在快取裡）
- **排序**：可以依名稱、大小、時間排序，兩種模式和壓縮檔裡面都適用
- **重複檔案**：按「⧉ 重複檔案」，或在資料夾上按右鍵，找出內容完全相同的圖片和影片（比對整個檔案的 SHA-256，檔名不同也找得到；縮小過或重新壓縮過的不算）。每組預設保留一個，其他的可以一次移到垃圾桶。第一次要讀取檔案，會比較久，之後會使用 `hashes.db` 裡的紀錄。不包含壓縮檔
- **從路徑找到資料夾**：看單張時，點畫面下方路徑的任何一段，左側目錄會展開並標出那個資料夾。目前看的檔案不會改變，要進入那個資料夾再點一下
- **拖拉搬移**：把圖示拖到左側的資料夾，或把左側的資料夾拖到另一個資料夾。按住 `Ctrl`（Mac 是 `⌘`）點選多個，按住 `Shift` 點選一段，圖示也可以按「☑ 選取」。停在收合的資料夾上會自動展開，按 `Esc` 取消。手機用「搬移…」。同名時會自動改名，不會覆蓋；按一次還原就整批撤回
  - 整理模式搬走的檔案會標成保留。瀏覽模式搬走的檔案，以及資料夾裡的檔案，維持原本待處理或保留的狀態
  - 搬移資料夾會連同裡面所有檔案（包含隱藏檔）一起搬。壓縮檔不能單獨搬，可以跟著資料夾搬
- **移除資料夾**：在左側的資料夾上按右鍵，或按選取的資料夾旁邊的 ⋯，把整個資料夾移到垃圾桶。**圖片和影片以外的檔案也會移走**，隱藏檔和系統檔會留在原位。按一次還原就整批撤回（原本就空的子資料夾不會重建）
- **還原可以一直往回退**，保留、刪除、搬移都能撤回
- **整批處理**：「✓ 全留」或「✕ 全刪」會一次處理目前資料夾剩下的所有檔案，按一次還原就整批撤回
- **刪除進度**：全刪、移除資料夾、刪除重複檔案和永久刪除都在背景分批執行，每批最多 50 個。畫面上方會顯示進度，可以按「停止」，剩下的檔案不會動。同一時間只能執行一次；這時可以繼續整理其他資料夾，關掉網頁也會繼續刪除。重新啟動伺服器會中斷，剩下的檔案留在原位
- **搬移**：可以篩選資料夾，最近用過的排在最前面。輸入不存在的路徑會自動建立資料夾。目標資料夾已經有同名檔案時，會自動改名，不會覆蓋
- **垃圾桶頁**：用縮圖列出已刪除的檔案，可以逐個還原、全部還原，或永久刪除（**只有這一步會真的刪檔**）
- **上下張預覽**：下方縮圖列會顯示上一個決定、目前這張和前後幾張，點縮圖可以直接跳過去。下一張也會預先載入，換張時不會閃
- **預覽圖**：大圖會先縮小再傳，支援 HEIC，並依照 EXIF 自動轉正
- **影片**：MP4、MOV、WebM 直接播放。AVI、MKV、WMV、MTS 等瀏覽器不能播的格式，會用 ffmpeg 轉成 H.264 MP4 預覽版（有 NVIDIA 顯卡時用 NVENC），原檔不動
- **排隊**：正在看的優先處理，已經翻過去的會取消。載入比較久時，上方會用 ⏳ 顯示排隊的數量，影片會顯示前面還有幾個
- **進度會保存**：每個決定都會立刻寫進 SQLite，重新整理、換裝置或重開機都能接著做
- **帳號登入**：第一次啟動時會建立 `admin` 並輸出隨機密碼。admin 可以在網頁上新增使用者
- **自動略過系統檔**：隱藏檔、macOS 的 `._*`，以及 Synology 的 `@eaDir`、`#recycle`、`#snapshot`

## 需要的環境

- Python 3.11 以上（後端只用標準函式庫）
- 選用：`Pillow`、`pillow-heif`，用來產生圖片預覽和支援 HEIC
- 選用：`ffmpeg`，用來產生影片縮圖和轉檔
- 選用：`7z`（7-Zip）和 `unrar`，用來查看 7z 和 RAR。ZIP 不需要另外安裝。有 `bwrap`（bubblewrap）時，解壓工具和 `ffmpeg` 會在沒有網路的沙箱裡執行。請保持這些工具在最新版

沒裝選用套件也能跑，只是圖片會直接傳原檔、看不了 HEIC，也播不了 AVI 這類影片。

## 快速開始

```sh
git clone https://github.com/zhChenOuO/swipe-sort.git
cd swipe-sort
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python -m swipesort --root /path/to/photos --port 8090
```

第一次啟動時，終端機會輸出管理員的帳號和隨機密碼：

```
swipe-sort: 管理員帳號: admin
swipe-sort: 管理員密碼: <隨機密碼>
swipe-sort: 密碼只會顯示這一次,登入後請更改
```

用瀏覽器打開 `http://localhost:8090`，用這組帳號登入。

`--root` 可以是本機資料夾，也可以是已經掛載的 NAS（SMB 或 NFS）。建議在**跟 NAS 同一個區網、效能較好的機器**上執行，掃描和產生預覽都會快很多，遠端只需要傳縮小過的預覽圖。

## 設定

參數和環境變數擇一使用即可，參數的優先順序比較高。

| 環境變數 | 參數 | 預設值 | 說明 |
|---|---|---|---|
| `SWIPE_ROOT` | `--root` | （必填） | 要整理的父資料夾 |
| `SWIPE_DATA` | `--data` | `./data` | 資料庫（`swipe.db`）和預覽快取（`cache/`）放的位置 |
| `SWIPE_HOST` | `--host` | `0.0.0.0` | 監聽位址，只給本機用的話設成 `127.0.0.1` |
| `SWIPE_PORT` | `--port` | `8080` | |
| `SWIPE_PASSWORD` | | （空） | 第一次啟動時 `admin` 的密碼，不設就隨機產生。已經有 `users.json` 之後就不會再讀取 |
| | `--reset-admin` | | 重設 `admin` 的密碼，輸出新密碼後結束 |
| `SWIPE_VIDEO_SECONDS` | | `600` | 影片預覽只轉前面幾秒 |
| `SWIPE_TRANSCODE_JOBS` | | `3` | 同時最多轉幾支影片 |
| `SWIPE_ARCHIVE_CACHE_GB` | | `8` | 壓縮檔解開後的快取上限，超過時先清掉最久沒看的。也是單支影片的大小上限 |
| `SWIPE_ARCHIVE_MAX_GB` | | `8` | 固實壓縮檔從頭解到要看的檔案，超過這個大小就不開啟 |
| `SWIPE_ARCHIVE_JOBS` | | `2` | 同時最多執行幾個解壓工具 |
| `SWIPE_TRANSCODE_QUEUE` | | `5` | 最多幾支影片排隊等轉檔，超過時丟掉最舊的 |
| `SWIPE_PREVIEW_JOBS` | | `4` | 同時產生幾張預覽圖 |
| `SWIPE_PREVIEW_QUEUE` | | `100` | 最多幾張預覽圖排隊 |
| `SWIPE_SCAN_MINUTES` | | `5` | 網頁開著時，每隔幾分鐘自動重新掃描。設成 `0` 就只在啟動時和按 ⟳ 時掃描 |
| `SWIPE_LOG` | | （空） | 設定任意值就會印出每個 HTTP 請求 |

## 帳號

按左側資料夾選單最下面的 👤，可以更改密碼或登出。用 admin 登入時，還可以新增使用者、刪除使用者和重設使用者的密碼。

- **所有使用者共用同一份進度和垃圾桶。** 一般使用者除了不能管理帳號，其他操作都跟 admin 一樣，包括永久刪除
- 登入後 30 天內不用再輸入密碼。更改密碼會登出這個帳號的其他裝置
- 同一個 IP 在 1 分鐘內失敗 5 次，就要等 1 分鐘才能再試
- 忘記 admin 密碼時，先停止服務，執行下面的指令，再重新啟動。其他使用者不受影響

```sh
.venv/bin/python -m swipesort --data ./data --reset-admin
```

**從舊版升級**：舊版沒有設定密碼時不用登入，新版一律要登入。HTTP Basic 認證已經移除。如果原本有設定 `SWIPE_PASSWORD`，用 `admin` 加上原本的密碼登入。

## 部署

### Linux：systemd 使用者服務

```ini
# ~/.config/systemd/user/swipe-sort.service
[Unit]
Description=swipe-sort
After=network-online.target

[Service]
WorkingDirectory=%h/swipe-sort
ExecStart=%h/swipe-sort/.venv/bin/python -m swipesort --root %h/nas --data %h/swipe-sort/data --port 8090
# Environment=SWIPE_PASSWORD=...  建議改用 EnvironmentFile 指向權限 600 的檔案
Restart=on-failure

[Install]
WantedBy=default.target
```

```sh
systemctl --user daemon-reload
systemctl --user enable --now swipe-sort
journalctl --user -u swipe-sort -f   # 第一次啟動時，admin 的密碼會出現在這裡
```

如果要在沒登入時也繼續執行，記得執行 `loginctl enable-linger $USER`。

#### 用 SMB 掛載 NAS 的範例

```sh
mkdir -p ~/nas
printf 'username=<帳號>\npassword=<密碼>\n' > ~/.smb-nas && chmod 600 ~/.smb-nas
echo "//<NAS IP>/<共用資料夾> $HOME/nas cifs credentials=$HOME/.smb-nas,uid=$(id -u),gid=$(id -g),iocharset=utf8,vers=3.0,_netdev,x-systemd.automount 0 0" | sudo tee -a /etc/fstab
sudo systemctl daemon-reload && sudo mount ~/nas
```

### Docker／Synology Container Manager

1. 把這個 repo 放到 NAS 上，例如 `/volume1/docker/swipe-sort`
2. 修改 `docker-compose.yml`：
   - `volumes` 的 `/volume1/photo` 改成要整理的父資料夾
   - `user` 改成對這個資料夾有讀寫權限的帳號 `uid:gid`（SSH 進 NAS 執行 `id <帳號>` 查詢）
3. 在 Container Manager → 專案 → 新增，選這個資料夾，然後建置並啟動
4. 在容器的日誌裡找到 `admin` 的密碼（或執行 `docker logs swipe-sort`）
5. 用瀏覽器打開 `http://<NAS IP>:8080`

映像檔裡已經包含 ffmpeg，但容器裡沒有 GPU，所以影片轉檔會用 CPU。NAS 的 CPU 通常比較弱，轉 HEVC 會很慢。

## 運作方式

### 檔案會被怎麼處理

| 動作 | 對檔案做的事 |
|---|---|
| 保留 | 不動檔案，只記錄下來 |
| 刪除 | 搬到 `<root>/.swipe-trash/<原本的相對路徑>`。同一個磁碟區裡只是改名，幾乎不花時間，也不會多佔空間 |
| 搬移 | 搬到 `<root>/<目標資料夾>/<檔名>` |
| 還原 | 搬回原位。如果原位置已經有檔案，會停下來，不會覆蓋 |
| 永久刪除 | 真正刪除垃圾桶裡的檔案，**這一步無法還原** |

### 資料存在哪裡

```
data/
├── swipe.db          # 所有決定（SQLite）
├── users.json        # 使用者，密碼只存 scrypt 雜湊（權限 600）
├── sessions.json     # 登入狀態，刪掉後所有人要重新登入（權限 600）
└── cache/
    ├── xx/*.jpg      # 圖片預覽、影片縮圖
    └── video/xx/*.mp4  # 影片轉檔後的預覽版
```

`cache/` 可以隨時整個刪掉，需要時會重新產生。`swipe.db` 刪掉的話，進度會歸零，但垃圾桶裡的檔案還留在 `.swipe-trash/`，只能自己手動搬回去。

查詢進度的例子：

```sh
sqlite3 data/swipe.db "SELECT decision, COUNT(*) FROM decisions GROUP BY 1"
sqlite3 data/swipe.db "SELECT path, decision, datetime(at, 'unixepoch', 'localtime') FROM decisions ORDER BY seq DESC LIMIT 20"
```

`decisions` 資料表的欄位：

| 欄位 | 說明 |
|---|---|
| `path` | 原本的相對路徑 |
| `decision` | `keep`、`trash` 或 `move` |
| `trash_path` | 刪除時是垃圾桶裡的路徑，搬移時是新路徑 |
| `seq` | 還原的順序。整批操作共用同一個 `seq`，所以會整批撤回 |

### 影片轉檔

| 原始格式 | 處理方式 |
|---|---|
| MP4、MOV、M4V、WebM | 直接播放 |
| 其他外殼，影像已經是 H.264 | 只換成 MP4 外殼，幾秒內完成，畫質不變 |
| 其他（DivX/Xvid、HEVC、VP9…） | 轉成 720p H.264。依序嘗試 CUDA 解碼加 NVENC，失敗時改用 libx264 |

- 第一次看到某支影片時才會轉，背景預先載入的下一張也會觸發轉檔
- 轉檔失敗會留下 `.fail` 記號，之後不會重試。刪掉這個記號就會重新嘗試

## 注意事項

- **連線本身沒有加密。** 要開放到外網的話，請在前面加一層 HTTPS 反向代理，並傳送 `X-Forwarded-Proto: https`，登入 cookie 才會加上 `Secure`。或者只監聽 `127.0.0.1` 再搭配 SSH 隧道
- 隨機密碼會留在日誌裡，第一次登入後請更改
- 網頁開著時，每 5 分鐘自動重新掃描一次（`SWIPE_SCAN_MINUTES`）。沒有人開著網頁時不會掃描，下次打開網頁時才會掃描。按 ⟳ 可以立刻掃描
- 在外部搬走檔案，或把資料夾改名時，「保留」的決定會跟著檔案走。掃描時用檔名、大小和修改時間比對，舊位置不見的和新位置出現的都剛好只有一個，才算同一個檔案。檔案本身改名、修改時間改變，或同時搬走好幾個相同的檔案時認不出來，會當成新檔案
- 掃描時如果 NAS 斷線，或根目錄是空的，會保留原本的清單
- 如果手機或電腦有自動備份到 NAS 的資料夾，在這些資料夾裡刪除或搬移檔案，備份程式可能會重新上傳
- 搬到新建的資料夾後再還原，那個空資料夾會留著，不會自動刪除

## API

所有路徑都是相對於 `--root`，使用 `/` 分隔。除了 `/api/login`，都需要登入後的 cookie。POST 的 `Content-Type` 必須是 `application/json`。

| 方法 | 路徑 | 說明 |
|---|---|---|
| POST | `/api/login` | `{username, password}`，成功時設定 cookie |
| POST | `/api/logout` | 登出 |
| GET | `/api/me` | 目前的使用者 |
| POST | `/api/password` | `{old, new}`，更改自己的密碼 |
| GET | `/api/users` | 使用者清單（限 admin） |
| POST | `/api/users` | `{username, password}`，新增使用者（限 admin） |
| POST | `/api/users/delete` | `{username}`（限 admin） |
| POST | `/api/users/password` | `{username, password}`，重設密碼（限 admin） |
| GET | `/api/folders` | 資料夾清單和統計 |
| GET | `/api/queue?folder=&after=&limit=` | 待處理的檔案，依路徑排序。`after` 是分頁游標 |
| GET | `/api/preview?path=&size=&trash=1` | JPEG 預覽圖，影片會回傳縮圖 |
| GET | `/api/video?path=&trash=1` | 可以播放的影片，需要時會先轉檔。支援 Range |
| GET | `/api/file?path=&trash=1` | 原檔，支援 Range |
| GET | `/api/list?folder=&after=&limit=` | 瀏覽模式用，列出所有還在原位的檔案，附上 `decision` |
| GET | `/api/trash` | 垃圾桶清單 |
| POST | `/api/decide` | `{path, decision: keep\|trash\|move, target?}` |
| POST | `/api/decide-all` | `{folder, decision: keep\|trash}`。`trash` 在背景執行，回傳進度 |
| GET | `/api/bulk` | 背景刪除的進度：`running`、`done`、`total`、`count`、`failed` 等 |
| POST | `/api/bulk/stop` | 停止背景刪除 |
| POST | `/api/undo` | 撤回最後一個決定，或最後一批 |
| POST | `/api/restore` | `{path}` 或 `{all: true}` |
| POST | `/api/purge` | `{confirm: "DELETE"}`，永久刪除垃圾桶，在背景執行，回傳進度 |
| POST | `/api/reset-kept` | `{folder}`，把「保留」清掉，讓這些檔案重新出現 |
| POST | `/api/rescan` | 重新掃描資料夾。`followed` 是認出幾個在外部搬走的檔案 |
| GET | `/api/changes` | `rev` 改變表示掃描發現檔案有變更。離上次掃描夠久時，會在背景重新掃描 |

## 開發

```
swipesort/
├── core.py        # 掃描、決定、垃圾桶、還原（不碰 HTTP）
├── bulk.py        # 在背景分批刪除，記錄進度（不碰 HTTP）
├── auth.py        # 使用者、密碼雜湊、登入狀態（不碰 HTTP）
├── server.py      # 標準函式庫的 HTTP 伺服器和 API
├── preview.py     # 圖片預覽、影片縮圖
├── transcode.py   # ffmpeg 影片轉檔
└── static/        # 前端（原生 HTML/CSS/JS，不需要打包）
tests/
```

```sh
python -m unittest discover -s tests -t .
```

沒裝 ffmpeg 時，影片轉檔的測試會自動跳過。

## 授權

Copyright (C) 2026 zhChenOuO

本專案採用 [GNU Affero General Public License v3.0](LICENSE)（AGPL-3.0）授權。你可以自由使用、修改和散布，包括商業用途。但如果你散布修改過的版本，**或把修改過的版本架成網路服務給其他人使用**，就必須以相同授權公開完整的原始碼。
