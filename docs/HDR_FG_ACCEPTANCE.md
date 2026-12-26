# FrameSeat 原生 HDR 與即時補幀驗收（早期測試）

測試於 2026-12-06 在 Windows、GC553 G2、RTX 5080、FO32U2P 的工作副本執行。播放器可由根目錄的 [run.bat](../run.bat) 啟動。[操作方式](../README.md)

## A. 實作

- 擷取卡以 Media Foundation 原生 P010 擷取 1440p60 或 4K30。MF 回呼保存來源時戳與抵達 QPC，讀取緒複製到獨立的 host buffer，GUI 只取最新影格。每張相異影格一次上傳 R16/RG16；運動估計、扭曲與最終 HDR 取樣均留在同一個 D3D11 裝置。來源幀相異檢測在現有 CPU 緩衝上稀疏取樣亮度與色度。
- 原生模式保留 10-bit PQ／BT.2020，提交 RGB10A2 flip-discard swap chain。輸入與輸出色彩可各自控制。設定或重建 DXGI 輸出、熱切補幀，不需重開擷取卡。切換擷取格式與尺寸才會重開擷取。
- 補幀使用雙向 GPU 區塊運動估計、遮擋判定，以及原尺寸影像取樣。4× 的三個中間時刻共用一份運動場。原生模式避免前看與運動估計。補幀死線逾時會丟棄過期幀；持續過載時有效模式由 120 降至 60、再到原生，保留恢復遲滯。無模型權重需要下載，也沒有只改標籤的畫質等級。
- F5／F6／F7 即時切換原生、60、120；F8 顯示監測資料。原有 HDMI 音訊、輸出裝置、音量與手動延遲可使用。自動補償採目前一個相異來源幀的前看長度，與手動延遲相加，使用固定大小的音訊環形緩衝。
- GPU 使用率與 VRAM 取自 NVML 背景採樣，含整張顯示卡的其他工作。GPU 區段時間來自非阻塞 timestamp query。Present 提交、DXGI 可提供的顯示計數、來源前看與軟體延遲分別顯示；顯示統計缺失時標示暫無。

## B. 效能比較

在真實 PS5 選單、同一台卡與同一音訊端點，以原版 `549a8cb` 與本版比較。1440p120 NV12 從 119.50 到 119.97 次 Qt swap/s，4K60 NV12 從 59.95 到 60.00，4K60 雙 NVDEC/CUDA-GL 從 59.85 到 59.98。不同擷取後端起算點不同。[各模式 p50/p95/p99、CPU/GPU/VRAM、丟幀與原始時間戳](HARDWARE_ACCEPTANCE.md)

下表為已知 PQ 合成序列在 RTX 5080 上使用正式 scheduler 與 renderer 的結果。每個模式取樣 12 秒，輸出為實際 DXGI HDR10。分位數依序是 p50／p95／p99，單位 ms。軟體延遲從測試源交付到成功提交；中間幀的來源時刻採 A、B 內插。GPU draw 不含 host 搬移、Windows 合成器與面板延遲。延遲及間隔分位數使用最多最近 600 次提交。

| 來源／目標 | 成功提交 fps | 真正生成 fps | 軟體延遲 | 提交間隔 | GPU draw | 最大待畫時刻 |
|---|---:|---:|---|---|---|---:|
| 1440p60 原生 | 59.93 | 0.00 | 1.48／2.47／2.63 | 16.55／18.49／19.05 | 0.04／0.04／0.09 | 0 |
| 1440p60 → 120 | 119.54 | 59.85 | 17.58／18.65／18.97 | 8.43／9.72／10.15 | 0.12／0.17／0.31 | 2 |
| 4K30 原生 | 29.97 | 0.00 | 1.99／2.85／3.31 | 33.38／34.98／35.42 | 0.12／0.21／0.33 | 0 |
| 4K30 → 60 | 59.76 | 29.88 | 34.34／35.63／36.13 | 16.61／18.45／19.12 | 0.30／0.36／0.54 | 2 |
| 4K30 → 120 | 118.95 | 89.06 | 34.24／35.60／35.84 | 8.49／10.02／10.58 | 0.24／0.33／0.45 | 4 |
| 1440p60 含重複的 30 fps 來源 → 120 | 119.12 | 89.23 | 34.17／35.21／35.58 | 8.43／9.61／10.01 | 0.09／0.16／0.31 | 4 |

4K30 → 120 在這個測試中遇到 7 次 Present 忙碌，沒有持續累積佇列；第 99 百分位間隔 10.58 ms，高於 120 Hz 的 8.33 ms 預算。重複來源案例的 720 次交付正確辨認出 360 張重複。實體卡從回呼到取得可用 P010 buffer 的中位數另有 1440p 約 2.1 ms、4K 約 4.7 ms；兩組量測無法用分位數相加推算完整延遲。[六組原始 JSON 與逐次 Present CSV](../results/player/)

### FO32U2P 全螢幕與實體卡時序

透過正式 Qt MainWindow 在 FO32U2P 建立 3840×2160 的可見全螢幕視窗。下表的每一張來源都由 GC553 G2 回呼交付，經過實際 MF 讀取、記憶體複製、最新影格佇列與 Qt 喚醒。測試在上傳前把像素換成已知的 PQ 運動畫面，保留同一張實體擷取的時間戳與色度位置，因此可以量測時序而不猜測 PS5 選單的色彩。每個模式預熱後量測 15 秒，音訊端點另測。DXGI 在此視窗未提供掃描統計，表中的 fps 指成功提交。 測試圖樣重複使用預先配置的像素緩衝，與遊戲紋理複雜度及快取行為可能有差異。

| 實體擷取／輸出 | 提交 fps | 生成 fps | 回呼→提交 p50／p95／p99 (ms) | 提交間隔 p50／p95／p99 (ms) | 丟棄／錯過時限 |
|---|---:|---:|---|---|---|
| 1440p60 原生 | 59.93 | 0.00 | 2.67／3.38／4.00 | 16.68／17.01／17.55 | 0／0 |
| 1440p60 → 120 | 119.86 | 59.93 | 17.28／18.03／18.29 | 8.39／9.18／9.54 | 0／0 |
| 4K30 原生 | 30.00 | 0.00 | 7.19／8.27／8.77 | 33.33／34.15／34.69 | 0／0 |
| 4K30 → 60 | 60.00 | 30.00 | 33.87／34.42／34.58 | 16.71／17.51／17.63 | 0／0 |
| 4K30 → 120 | 119.99 | 89.99 | 33.88／34.36／34.42 | 8.21／9.03／9.12 | 0／0 |

獨立的純合成全螢幕試驗，每個模式十秒，4K30 → 120 成功提交 1,200 張，其中 900 張為生成幀，提交間隔 p99 為 9.85 ms。這兩次可見視窗試驗和獨立 renderer 的隱藏視窗試驗，輸入與 Present 條件均不同。[實體卡時序](../results/player/card_clock.json) · [純合成全螢幕](../results/player/fullscreen.json)

## C. 支援與驗證範圍

| 模式 | 實體擷取 | 已知訊號／實際 GPU | PS5 遊戲畫面 |
|---|---|---|---|
| 1440p60 HDR 原生 | Hardware Verified，59.98 fps P010 | Synthetic Verified，HDR10 | Blocked，來源未確認 PQ |
| 1440p60 HDR → 120 | 同上 | Synthetic Verified，可生成中間幀 | 同上 |
| 4K30 HDR 原生 | Hardware Verified，30.00 fps P010 | Synthetic Verified，HDR10 | 同上 |
| 4K30 HDR → 60 | 同上 | Synthetic Verified，可生成中間幀 | 同上 |
| 4K30 HDR → 120 | 同上 | Synthetic Verified，可生成三個中間時刻；提交間隔有抖動 | 同上 |
| 1440p120／4K60 NV12、4K60 MJPEG | Hardware Verified | 既有 OpenGL、MJPEG 含 GPU 路徑 | PS5 選單與 HDMI 音訊可用 |
| 4K120 MJPEG 擷取 | Failed，當前驅動與來源時序不能開啟 | 原版與獨立 FFmpeg 同樣失敗 | Requires Manual Validation，需能送出不同時序的 PS5 內容 |

Windows 實際於 FO32U2P（4K240）與第二台螢幕回報 PQ/2020。P010 實機 180 秒，共 8,085 張、8 次模式開關，關閉後仍可讀最後一張。GPU 運動模組另跑 180 秒、7,785 對合成影格與六次裝置重建。Renderer 壓力測試 120 秒。這些觀察期間沒有看到持續記憶體增長。跨螢幕、HDR／SDR、F8 全螢幕疊圖、設定保存由正式 MainWindow 配合合成來源回歸。實體 USB 拔插恢復、遊戲主觀畫質、音畫同步與控制器到發光延遲需要人工量測。[實體卡](HARDWARE_ACCEPTANCE.md) · [GPU 長測](../results/motion/soak_180s.json) · [介面測試](../tests/test_player_ui.py)

4K30 → 120 的整合長測將實體卡回呼、正式 Qt 視窗、全解析度合成 PQ 運動圖樣與 DXGI 輸出連續運作 180.17 秒，成功提交 21,594 張，其中 16,193 張由運動估計生成（平均提交 119.85、生成 89.88 fps）。最大待畫時刻 4 個，累計 mailbox 丟棄 5 次、排程錯過 2 次、Present 忙碌 3 次。長測啟動記憶體監測時佔用約 0.17 秒。30 至 180 秒的固定間隔觀測，行程 private memory 介於 1,121 至 1,145 MiB，結束時為 1,121 MiB，整張卡 VRAM 約 3.9–4.0 GiB。此份長測在修正延遲計時點前執行；回呼到提交的時間以 B 節重測為準。[三分鐘全螢幕整合長測](../results/player/card_clock_soak.json)

13 項整合及單元回歸通過，涵蓋逾時重開、MF sample 生命週期、補幀故障降級、遲滯、音訊脈衝、Qt 選項保存與跨螢幕。實際拔插 USB 和 PS5 遊戲畫面另列人工驗證。

## D. 畫質證據

[原始 PQ P010 圖樣](../native/reference-1024x128-pq-limited.p010)涵蓋灰階、近黑、已知亮度與 BT.2020 色塊。實際 GPU 對照獨立參考值共 862 組 RGB，含 550 組色度取樣位置邊界，最大誤差一個 10-bit 色碼。兩個 Windows 螢幕都協商到 HDR10。[逐點結果](../native/renderer_displays.json)

[運動 A/B 圖](../results/motion/motion_examples.png)依序顯示前幀、真實中間幀、GPU 生成、CPU DIS。駕駛合成案例的中點平均絕對誤差為 53.78 個 10-bit 亮度碼；遮擋和 HUD 案例分別為 16.18 與 12.42。明顯硬切會跳過補幀。極快速平移、遮擋、新出現物體和配色相似的切鏡仍可能產生錯估。圖檔適合比較形狀、重影與邊緣；面板 HDR 亮度需要光學量測。[九類場景與候選演算法比較](FRAME_GENERATION.md)

音訊回歸以已知的立體聲脈衝餵進正式 callback，核對原生、16.67／33.33 ms 補償、正負手動調整與切回原生的取樣位置，並檢查緩衝容量固定。外部聲畫同步仍需以閃光／音調實測。[脈衝測試](../tests/test_audio_offset.py)

## E. 協作與依賴

主工作負責介面契約、排程、Qt 整合、音訊與測試矩陣。三個平行工作分別負責實體 MF 擷取／SDR 回歸、GPU 補幀／候選技術比較、DXGI renderer／色彩與 UI 回歸。工作繼承主對話的模型設定；執行介面未提供可獨立查核的各工作 effective model、reasoning effort、service tier、token 或總 wall time。未進行模型升級。

兩項實驗直接改變實作。DirectShow 開 P010 失敗，因此改走 MF；實機模式切換揭露 MF sample 關閉後的生命週期問題，因此將資料複製到有界的 host 緩衝。CPU DIS 的 4K 4× p95 約 220 ms，D3D11 運動估計加三次亮度扭曲在同一測試約 0.356 ms，正式後端採 D3D11。這個單元計時不包含完整播放器成本。

Windows 系統提供 MF、DXGI、D3D11、D3DCompiler 47；內附 DLL 的編譯器版本、SHA-256 驗證與授權見 [native 建置說明](../native/README.md)。補幀使用本專案 HLSL；RIFE、vs-rife、Interpolate-it、Optical Flow SDK 的版本／授權和未採用原因見[方案比較](FRAME_GENERATION.md)。此機使用 Python 3.10.6（PSF），FFmpeg 8.1.1（適用授權依該 binary 的 configure flags）；PyAV 載入的 libav 版本可由 `python -m av --version` 查詢。

本機獨立 FFmpeg 執行檔的 `ffmpeg -L` 回報 GPL v3 或更新版本，PyAV 的 `python -m av --version` 回報它所載入的函式庫為 LGPL v3 或更新版本。

| 既有 Python 直接依賴 | 本機版本 | 發行來源與授權 |
|---|---|---|
| PySide6 | 6.11.1 | [Qt for Python](https://pyside.org)，wheel 列 LGPL-3.0-only／GPL-2.0-only／GPL-3.0-only |
| OpenCV | opencv-python 4.12.0.88；另有 headless 4.13.0.92，實際匯入 cv2 4.13.0 | [OpenCV wheels](https://github.com/opencv/opencv-python)，OpenCV Apache-2.0，wrapper MIT，隨附元件各有聲明 |
| NumPy | 2.1.2 | [NumPy](https://numpy.org)，BSD-3-Clause 與附帶元件授權 |
| PyOpenGL | 3.1.10 | [PyOpenGL](https://mcfletch.github.io/pyopengl/)，BSD |
| sounddevice | 0.5.5 | [python-sounddevice](https://python-sounddevice.readthedocs.io/)，MIT，PortAudio 有獨立聲明 |
| av | 17.0.1 | [PyAV](https://github.com/PyAV-Org/PyAV)，BSD-3-Clause；FFmpeg 函式庫另計 |
| PyNvVideoCodec | 2.1.0 | [NVIDIA PyNvVideoCodec](https://docs.nvidia.com/video-technologies/pynvvideocodec/index.html)，wheel metadata 列 MIT，驅動／SDK 另依 NVIDIA 條款 |
| nvidia-cuda-runtime-cu12 | 12.9.79 | [NVIDIA CUDA Runtime](https://pypi.org/project/nvidia-cuda-runtime-cu12/)，NVIDIA proprietary |
| cuda-python | 13.3.1 | [CUDA Python](https://nvidia.github.io/cuda-python/)，NVIDIA Software License |

## F. 待實機確認

PS5 要由玩家登入並開啟確定支援 HDR 的遊戲。在主機影像輸出資訊確認 HDR10 與範圍後，先用 Native、再以 F6／F7 比較同一路段的轉向、字幕、路燈與遮擋。若卡仍不標記 PQ，可按已確認的主機設定指定輸入範圍。實機遊戲端到端資料應另外記錄；目前沒有 GTA 6 遊戲的幀率、手感、HDR 面板亮度或端到端音畫同步結論。提高 4K120 的下一個可量測目標是減少 busy Present 和 p99 間隔；畫質則優先處理遮擋與 HUD 邊緣。

### 重現主要結果

在專案根目錄的 PowerShell 執行。全螢幕測試會短暫占用螢幕，使用隔離的設定檔。實機腳本需先關閉其他占用此卡的程式。

~~~powershell
.\install.bat
python -m unittest discover -s tests -v
python tests/bench_player.py --seconds 12 --output native
python tests/bench_fullscreen.py --seconds 10
python tests/bench_fullscreen.py --card-clock --seconds 15
python tests/bench_fullscreen.py --card-clock --only-4k120 --seconds 180 --report results/player/card_clock_soak.json
python native/validate_renderer.py --displays --json native/renderer_displays.json
python tests/bench_motion.py --report results/motion --iterations 30
python tests/soak_motion.py --seconds 180 --report results/motion/soak_180s.json
python soak_capture.py --seconds 180 --output evidence/soak_capture.json
~~~

[實機 Auto 與 SDR baseline 的命令](HARDWARE_ACCEPTANCE.md) · [DXGI 圖樣和壓力測試](../native/README.md)
