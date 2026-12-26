# FrameSeat

**用 Windows 電腦玩 HDMI 主機遊戲。每個模式都分開列出擷取格式、實收幀率與播放幀率。**

A low-latency HDMI capture card player for Windows with measured capture modes, HDR, optional GPU frame generation and browser viewing over LAN.

目前以 **AVerMedia Live Gamer ULTRA 2.1（GC553G2）** 為實測基準。可直接播放原畫、聽 HDMI 音訊，也可在相容的 GPU 上開啟補幀。本分支加入通用 DirectShow 模式列舉、分數幀率與 YUY2、UYVY、I420、RGB/BGR 播放。初次選擇其他卡時，優先試接近 1080p60 的模式。依裝置名稱記住最後成功的設定，同名裝置仍無法分開識別。GC553G2 保留既有最佳化和未列舉的 MJPEG 選項。其他品牌仍待實機驗證。

**想知道你的卡能否交付未壓縮 4K120？** 執行 `python measure_capture.py` 找到裝置名稱，再依[實測步驟與六份新樣本](docs/CAPTURE_MODES.md#直接量測-directshow-的輸出)核對要求與協商結果。

## 這張卡能擷取未壓縮的 4K120 嗎？

在這組 GC553G2 測試中，**沒有驗證到未壓縮的 4K120**。以下把 PC 收到的資料和播放器送出的畫面分開記錄。點選每列可查看原始資料。

| 要看什麼 | PC 端格式 | 實收 fps | 播放結果或限制 |
|---|---|---:|---|
| [1440p120 原畫](evidence/sdr_current_1440nv.json) | NV12 · 8-bit 4:2:0 未壓縮 | 119.97 | Qt 交換緩衝 119.97 次／秒 |
| [4K60 原畫](evidence/sdr_current_4knv.json) | NV12 · 8-bit 4:2:0 未壓縮 | 60.00 | Qt 交換緩衝 60.00 次／秒 |
| [4K60 GPU 解碼](evidence/sdr_current_4kmjgpu60.json) | MJPEG · 有損壓縮 | 59.85 | 雙 NVDEC，Qt 交換緩衝 59.98 次／秒 |
| [4K120 嘗試](docs/GOTCHAS.md) | MJPEG · 有損壓縮 | 依訊號而異 | 早期遊戲實測成功，[另一次重測未能開啟](evidence/sdr_current_4kmj.json) |
| [4K HDR 補幀](results/nvidia_vfg/cached_high/live_high120.json) | P010 · 10-bit 4:2:0，手動指定 PQ | 30.00 | 每秒生成 90 張，提交 120 張 |

測試平台為 Windows、GC553G2、RTX 5080。SDR 各測約 8 秒，使用 960×540 邏輯像素的預覽視窗。補幀數字是模型載入後約 46 秒內 45 個取樣窗的中位數。兩組實驗獨立進行。實收幀率可能含重複畫面，提交速率也無法代表按鍵到螢幕發光的反應時間。

[如何判讀 4K120 與 Elgato 規格](docs/CAPTURE_MODES.md) · [SDR 測試方法](docs/HARDWARE_ACCEPTANCE.md) · [HDR 與補幀實測](docs/FRAME_GENERATION.md) · [操作指南](docs/PLAYER.md)

## 播放介面

選擇頂端的視訊來源，按右上角「裝置設定」調整格式、HDR、音訊與延遲。下方控制列可直接切換原畫、補幀與全螢幕。[手機觀眾頁](docs/viewer-mobile.png)可在同一區網透過瀏覽器觀看。

![FrameSeat 桌面版待機畫面與設定欄，示意選項尚未收到影格](docs/desktop.png)

## 快速開始

準備 Windows x64、64 位元 Python 3.10 以上和可從命令列執行的 [FFmpeg](https://ffmpeg.org/)。在專案目錄開啟 PowerShell。建議先關閉其他佔用擷取卡的程式。

```powershell
.\install.bat
.\run.bat
```

- 如需 NVIDIA MJPEG 零拷貝模式，改用 `.\install.bat --nvidia`。該路徑讓已解碼影格留在 GPU 上，MJPEG 本身仍有壓縮。
- GC553G2 若首次開啟沒有畫面，到「裝置設定」先試 **3840×2160、60 fps、NV12**，或 **2560×1440、120 fps、NV12**。確認來源真的送出所需的 HDMI 時序。
- **F5** 原畫、**F6 / F7** 補到 60 / 120 fps、**F8** 效能資訊、**F11** 全螢幕。補幀會增加等待時間，重視操控反應時建議先用原畫。
- **F10** 啟停區網分享（實驗功能）。觀眾以瀏覽器觀看，可選 1080p60 補幀。HDR 來源在串流端轉成 SDR。只在受信任的區網開啟，能連到服務的裝置可觀看影音。
- **HDR / 補幀** 需要相容的擷取格式、顯示環境與 GPU。NVIDIA Video Effects 執行庫與模型需另備，可用 `GC553_VFG_RUNTIME` 指定路徑。DirectML High 為另建的選用後端。詳見[操作指南](docs/PLAYER.md)和[建置方法](native/README.md)。

## 驗證與回報

```powershell
python tools/summarize_measurements.py
python -m unittest discover -s tests -p "test_*.py" -v
```

第一個指令只讀取已附的量測檔，使用標準 Python 就能重算。完整測試含 Windows 圖形介面與 GPU 渲染，部分案例需要 VFG、NVENC、Playwright 與 Chromium。硬體量測步驟見[擷取模式說明](docs/CAPTURE_MODES.md)。

歡迎透過 [Issues](https://github.com/os941356/FrameSeat/issues/new/choose) 回報擷取卡型號、韌體、驅動、來源時序、要求的格式與實收結果。開啟失敗或只送出一半幀率的測試也很有用。上傳前請移除序號、個人路徑和裝置識別碼。

## 元件

專案附帶從 [native](native/) 原始碼建置的 Windows x64 renderer、合成測試圖及量測紀錄。編譯工具的[授權說明](native/LLVM-MINGW-LICENSE.txt)僅適用於相應第三方元件。FFmpeg、NVIDIA runtime、Veyra 與選用的 [VFG Turbo](https://github.com/Likely7/AMD-RTX-VFG-Turbo) 未隨附。公開版目前未指定專案授權條款。
