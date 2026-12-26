# 4K120 到底在哪一段？

購買擷取卡前，先確認要的是送到螢幕的 HDMI 直通、PC 端每秒收到 120 張 3840×2160 影格，還是播放器補幀後提交 120 張。三者可以同時有不同的解析度、色深與幀率。

## 直接量測 DirectShow 的輸出

```powershell
python measure_capture.py
$card = "Live Gamer Ultra 2.1-Video"
python measure_capture.py --device $card --list
python measure_capture.py --device $card --size 3840x2160 --fps 120 --format nv12 --out measurements/4k120-nv12.json
python measure_capture.py --device $card --size 3840x2160 --fps 120 --format mjpeg --out measurements/4k120-mjpeg.json
```

把 `$card` 換成第一行列出的名稱。先關閉播放器。可用 `--fps 60000/1001` 或 `--fps 59.94`。YUY2 請用 `--format yuyv422`。工具略過開頭 1 秒，預設取 10 秒，使用到達時間計算封包率和間隔分位數。開啟失敗、逾時、格式不符或速率偏差超過 2% 都會回傳非零退出碼。結果只代表 DirectShow，不涵蓋播放器另用的 Media Foundation P010 路徑。

### 2026-12-26 · GC553G2 封包量測

Windows、PyAV 17.0.1，未獨立確認 HDMI 時序及影格內容。下表採 6 秒短測，數字僅反映本次每秒交付的視訊封包。沒有錄製影音。

| 要求 | 協商結果 | 封包／秒 | 封包大小中位數（bytes） |
|---|---|---:|---:|
| [4K120 NV12](samples/GC553G2-4k-nv12-120.json) | 開啟失敗 | — | — |
| [4K120 MJPEG](samples/GC553G2-4k-mjpeg-120.json) | 開啟失敗 | — | — |
| [4K60 NV12](samples/GC553G2-4k-nv12-60.json) | rawvideo / nv12 | 59.939 | 12,441,600 |
| [4K60 MJPEG](samples/GC553G2-4k-mjpeg-60.json) | mjpeg / yuvj420p | 59.947 | 875,245 |
| [1440p120 NV12](samples/GC553G2-1440p-nv12-120.json) | rawvideo / nv12 | 119.997 | 5,529,600 |
| [1080p60 YUY2](samples/GC553G2-1080p-yuy2-60.json) | rawvideo / yuyv422 | 59.978 | 4,147,200 |

## 同一張卡的不同結果

以下是 **GC553G2** 的觀察。其他硬體請另行量測。

| 問題 | 觀察 | 證據 |
|---|---|---|
| 能否以 NV12 取得 4K120？ | 先前探測中高於 60 fps 的 4K NV12 要求都被拒絕。 | [探測筆記第 14 節](GOTCHAS.md) · [探測程式](../probe_nv12.py) |
| 已驗證的 120 fps 未壓縮模式？ | 2560×1440，DirectShow 交付 rawvideo / NV12，約 119.97 fps。 | [SDR 取樣](../evidence/sdr_current_1440nv.json) |
| 4K60 呢？ | rawvideo / NV12 約 60.00 fps。未壓縮仍採 4:2:0 色度取樣。 | [SDR 取樣](../evidence/sdr_current_4knv.json) |
| 為何有 4K120 成功的紀錄？ | 早期遊戲測試走 MJPEG，GPU 解碼不會改變傳輸格式。另一次 PS5 選單測試未能打開相同模式。 | [當時筆記](GOTCHAS.md) · [失敗紀錄](../evidence/sdr_current_4kmj.json) |
| 4K HDR 120 fps 怎麼來的？ | P010 交付 30 fps，指定來源 PQ，GPU 補出每秒 90 張。 | [High 模式取樣](../results/nvidia_vfg/cached_high/live_high120.json) |

這些數據描述該次驅動、來源和主機的組合。公開紀錄中沒有 GC553G2 未壓縮 4K120 的成功樣本。NV12 4K120 僅有效像素就需要 3840 × 2160 × 120 × 12 = 11.94 Gbit/s，超出 USB 10 Gbit/s 的標稱速率。若只看到應用程式取得 NV12，仍需排除上游 MJPEG 解碼、轉色、補幀與重複影格，才能判斷傳輸內容。

## Elgato 官方規格與未確認項目

下列條目來自廠商文件，尚無 FrameSeat 的實機取樣。

- **Game Capture 4K Pro（PCIe）** 的[韌體更新紀錄](https://help.elgato.com/hc/en-us/articles/30190526146189-Elgato-Game-Capture-4K-Pro-Firmware-Update)與 [Studio 1.1 說明](https://help.elgato.com/hc/en-us/articles/46819009416337-Elgato-Studio-1-1-Release-Notes)指出韌體 250416 搭配驅動 1.1.0.203.5 加入完整 4K120、8-bit SDR 擷取。[格式細表](https://help.elgato.com/hc/en-us/articles/23479165158029-Elgato-Game-Capture-4K-Pro-Supported-Resolutions-and-Frame-Rates)的 4K NV12 等列仍寫 60 fps。8-bit SDR 無法判斷像素格式或是否有壓縮，4K120 的實際輸出格式待測。
- **Game Capture 4K X（USB）** 的[官方對照](https://www.elgato.com/us/en/explorer/products/capture/what-is-the-difference-between-elgato-game-capture-4k-x-and-4k-pro/)明列 4K120 / 144 採 MJPG。[各 USB 模式的格式表](https://help.elgato.com/hc/en-us/articles/23479175821069-Elgato-Game-Capture-4K-X-Supported-Resolutions-and-Frame-Rates)列出 10 Gbit/s 連線下 NV12 4K60。

## 如何重測

1. 記下卡片、韌體、驅動版本、USB 或 PCIe 連線、來源的實際 HDMI 輸出與 HDR 設定。使用每幀變動且有編號的測試圖能區分重複畫面。主機選單可能只送 60 Hz。
2. 關閉其他佔用擷取卡的程式。以 FFmpeg 列出 DirectShow 的視訊名稱和模式。列舉只作為候選資料。
3. 保留要求的解析度、分數幀率、格式，另記實際協商到的 codec、像素格式和尺寸。量取解碼前的封包交付速率，與播放端幀率分開。要求失敗也保留。
4. 同條件測未壓縮模式和 MJPEG 對照組。若裝置端或驅動已轉換格式，資料只能證明 API 邊界的輸出。無法直接觀察 HDMI 或匯流排時請標明未知。

```powershell
ffmpeg -hide_banner -f dshow -list_devices true -i dummy
ffmpeg -hide_banner -f dshow -list_options true -i video="Live Gamer Ultra 2.1-Video"
```

GC553G2 專用工具會嘗試不同模式。先確認裝置名稱和來源時序，並關閉播放器。

```powershell
New-Item -ItemType Directory -Force measurements | Out-Null
python probe_nv12.py
python bench_sdr_present.py --mode 4knv --seconds 8 --output measurements/4knv.json
python bench_sdr_present.py --mode 1440nv --seconds 8 --output measurements/1440nv.json
```

[播放器實測方法](HARDWARE_ACCEPTANCE.md) · [重新計算首頁數據](../tools/summarize_measurements.py) · [提交量測報告](https://github.com/os941356/FrameSeat/issues/new/choose)
