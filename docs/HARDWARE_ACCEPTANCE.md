# GC553 G2 / RTX 5080 實機驗證

測試日期為 2026-12-06。來源畫面為 PS5 使用者選擇畫面，擷取裝置為 Live Gamer Ultra 2.1-Video，螢幕為 AORUS FO32U2P。已檢查啟動黑畫面過後的主機選單，排除擷取卡自行產生的無訊號提示。測試證據只保存數值。

## 擷取、顯示與來源色彩

| 項目 | 實機結果 |
|---|---|
| USB | GC553 G2 USB composite（VID 07CA / PID 2553）連在 root hub 第 2 埠。Windows hub IOCTL EX_V2 回傳 flags 0xF，實際運作速率等級為 SuperSpeedPlus 以上。API 無法讀取精確的 PHY 碼率。 |
| 擷取格式 | Media Foundation 回報 138 個原生 media types。原始報告也附 DirectShow 格式與範圍。FFmpeg 8.1.1 將 0x30313050 列為未知壓縮格式，PyAV 17.0.1 的 DirectShow 以 p010le 開啟時回傳 errno 5。播放器使用 Windows Media Foundation 非同步 source reader，禁用自動色彩轉換。 |
| 2560×1440 60 P010 | 預熱後 10 秒實測 59.981 格/秒，Y 與 UV stride 皆為 5120 bytes，UV 相對 Y 位移 7,372,800 bytes。回呼間隔 p50/p95/p99 為 16.671/16.738/16.862 ms。 |
| 3840×2160 30 P010 | 30.000 格/秒，stride 皆為 7680 bytes，UV 位移 16,588,800 bytes。回呼間隔為 33.332/33.519/33.653 ms。 |
| 來源色彩 | 兩種格式的 MF media type 都回報 primaries=2（BT.709）、matrix=1（BT.709）、transfer=0（未知）、range=2（limited）、chroma-siting=6（水平方向與垂直方向 cosited）。目前無法用 metadata 確認 HDMI 正傳送 HDR10。 |
| 時戳 | Media Foundation 的來源時戳以 100 ns 為單位；回呼抵達時間使用 Windows QPC。兩個時鐘的起點不同，個別量測各自的間隔。 |
| 螢幕 | AORUS FO32U2P 連接 RTX 5080，實際桌面為 3840×2160 240 Hz。首次 dxdiag 快照為 WCG/G22 P709，稍後存檔的快照中，AORUS 與 MAG 272Q X50 均為 HDR/G2084 P2020。測試程式只讀取 Windows 顯示設定。 |
| GPU/API | NVIDIA 驅動 621.24，VRAM 共 16,303 MiB，DX feature level 12_2。可載入 CUDA、D3D11、HLSL compiler 及 NVIDIA Optical Flow D3D11 的 API 符號。SDK 的實際效能見 [補幀測試](FRAME_GENERATION.md)。能力枚舉當下未安裝 TensorRT Python 套件。 |

### 真實 PS5 輸入下的 Auto 判定

實際 MainWindow 能選取 GC553，1440p60、4K30 都顯示「無法確認 HDMI 為 PQ/BT.2020」。F7、F5 切換 120 / Off 後沿用同一個擷取執行緒，F11 在兩個模式都成功進出全螢幕。測試使用暫存設定檔，結束後關閉預覽。五種目標組合的實機整合測試都停在相同來源檢查，未提交任何 HDR 影格。須由使用者到 PS5 的目前影像輸出資訊確認 HDR 與色階，才能判斷是否適合指定 PQ。面板顯示、真實遊戲補幀品質與端到端 HDR 尚待此外部確認。[GUI 證據](../evidence/live_auto/gui.json) · [五種模式](../evidence/live_auto/matrix.json) · [所有原生格式、時間戳與顯卡資訊](../evidence/hardware_probe.json)

圓剛針對 GC553G2 的說明也要求在 HDR 傳輸時獨立指定 P010 和 Rec.2100 PQ，並對應 Windows HDR 設定。[圓剛技術支援](https://www.avermedia.com/tw/support/faq/AY5VY7vg)

## 現有 SDR 模式比較

比較基準為早期本機提交 549a8cb，公開版只保留其實測資料。兩個版本使用原有 PyAV、CaptureThread 與 Qt OpenGL widget、預設 vsync、AORUS 上 960×540 logical pixels 的視窗及相對應的雙聲道 HDMI 音訊。預熱 1.8 秒，再記錄約 8 秒。下列分位數依序為 p50/p95/p99。Qt frameSwapped 表示完成交換緩衝呼叫，實際面板掃描時間需另行量測。

| 擷取模式 | 原版 → 此版 Qt swap/s | 原版間隔 (ms) | 此版間隔 (ms) | 原版回呼→GL 提交 (ms) | 此版回呼→GL 提交 (ms) |
|---|---:|---|---|---|---|
| 1440p120 NV12 | 119.50 → 119.97 | 8.04 / 12.09 / 12.52 | 8.06 / 12.07 / 12.58 | 12.25 / 15.13 / 17.07 | 12.20 / 14.83 / 15.78 |
| 4K60 NV12 | 59.95 → 60.00 | 16.11 / 20.54 / 21.88 | 16.11 / 20.35 / 20.70 | 17.12 / 20.31 / 22.25 | 16.55 / 19.64 / 20.60 |
| 4K60 MJPEG（PyAV CUDA 解碼） | 59.97 → 59.85 | 16.09 / 20.14 / 20.37 | 16.05 / 20.10 / 20.47 | 4.70 / 6.55 / 6.88 | 4.46 / 6.29 / 6.59 |
| 4K60 MJPEG（雙 NVDEC / CUDA-GL） | 59.85 → 59.98 | 16.68 / 17.02 / 17.25 | 16.67 / 16.96 / 17.43 | 3.37 / 3.74 / 4.05 | 3.34 / 3.67 / 4.19 |
| 4K120 MJPEG（雙 NVDEC / CUDA-GL） | 兩版均開啟失敗 | — | — | — | — |

NV12 與 PyAV MJPEG 從解碼完成交付影格後計時；雙 NVDEC 從壓縮封包交付、解碼開始前計時。適合在同一條路徑比較兩版。每一份 JSON 均附 capture/decode/Qt swap fps、逐格回呼與交換緩衝的時間戳、延遲、跳格與丟格計數、CPU 單核利用率、nvidia-smi 量到的全卡 GPU/VRAM（包含同時執行的程式）、音訊端點狀態及峰值。已確認 HDMI 雙聲道有非靜音訊號。PS5 選單缺乏可用的原生遊戲 FPS 參照，影音同步、面板實際掃描、輸入到發光延遲皆待外部設備量測。[測試原始資料](../evidence/)

目前驅動在 3840×2160 的 MJPEG 格式中只列出 60 Hz。另以 FFmpeg 向 DirectShow 強制要求未列舉的 120 Hz，回報「Could not set video options」，在開啟輸入時即失敗。GOTCHAS 另有先前成功紀錄，目前只能確認這次 PS5 選單、驅動與 HDMI 時序組合無法開啟該模式。4K60 可測到雙 NVDEC 正常運作。

## P010 擷取生命週期長測

初次測試在最後一張 MF sample 跨過相機關閉後引發 native access violation。修正後，讀取緒在離開相機前解鎖並釋放所有 MF sample，僅將有獨立擁有權的 P010 host buffer 交給 UI。每個擷取 session 可回收最多兩塊閒置記憶體；每張影格多一次 host-to-host 拷貝，後續 GPU 上傳保留原有 10-bit 內容。另用 Windows 真實 IMFMediaBuffer 單元測試覆蓋 MFShutdown、CoUninitialize 之後仍可讀取已交付的影格與重複 close。

修正後實機連續運作 180.07 秒，交替 1440p60 和 4K30 共 8 次開關，收到 8,085 張影格，程序正常結束。每次關閉後介面回呼物件剩餘 0、仍可讀取最後一張已交付影格，抽驗 P010 最低六位出現非零的次數為 0。每次開啟有 4 至 5 次 150 ms 的讀取逾時；各次工作集使用同一觀測點的 private commit，1440p 在 522.89–523.07 MiB，4K 在 549.17–549.64 MiB。三分鐘的觀測可查出切換時重現的資源問題，更長時間的遊戲仍待驗證。

| 回呼抵達至取得獨立 P010 host buffer | 各次 p50 (ms) | 各次 p95 (ms) | 各次 p99 (ms) |
|---|---:|---:|---:|
| 1440p60 | 2.04–2.10 | 2.24–2.56 | 2.49–3.95 |
| 4K30 | 4.53–4.76 | 4.94–5.42 | 5.85–6.15 |

以上時段涵蓋擷取緒喚醒、MF buffer 取得及拷貝；GPU 上傳、補幀及 Present 應另外量測。[完整長測結果](../evidence/soak_capture.json)

## 重現

先關閉佔用此卡的程式，在專案根目錄的 PowerShell 執行。實機 Auto 測試碰到未知 EOTF 會輸出拒絕原因並回傳非零結束碼。

~~~powershell
python probe_hdr.py --seconds 10
New-Item -ItemType Directory -Force measurements | Out-Null
python bench_sdr_present.py --mode 1440nv --revision working --seconds 8 --output measurements/after.json
python tests/bench_player.py --live --seconds 3 --source auto --dir evidence/live_auto
python tests/live_gui.py
python soak_capture.py --seconds 180 --output evidence/soak_capture.json
python -m unittest discover -s tests -p test_capture_lifetime.py -v
~~~

其餘 SDR 參數為 4knv、4kmj60、4kmjgpu60 與 4kmj。P010 使用 Windows 內建 DLL；相機來源使用原生 MF API，USB 查詢使用 hub IOCTL。真實拔插重連、遊戲 HUD / 場景切換畫質，以及外部閃光／音調同步測試需另行操作硬體。
