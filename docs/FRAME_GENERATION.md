# HDR 畫格生成的技術選擇與運動估計驗證

2026-12-06。這是 RTX 5080、NVIDIA 621.24 上的**合成輸入 GPU 測試**。擷取卡、顯示器、音訊及 GTA 6 不在這個單元測試內。完整成績要看播放器的整合測試。

## 現行播放器使用 NVIDIA VFG

「目標幀率」與「VFG 品質」獨立。Low、Medium、High 均可用在 60 或 120 fps，這是 NVIDIA Video Effects SDK 1.3 的三種模型複雜度。建議檔位為 60 配 High、120 與自動配 Medium。F6／F7 只切目標，手動品質跨 SDR、HDR 及應用程式重啟保存。各組合共用相異幀偵測、切鏡處理、音訊延遲補償及 DXGI 顯示排程。擷取卡的 NV12 或 P010 在 GPU 依原色階、矩陣和色度位置轉為 RGB10A2。CUDA 直接映射三個 D3D11 緩衝區，VFG 在兩張原畫之間依指定時間推論，再由 D3D11 呈現。HDR 保留 PQ 代碼直到輸出，NV12 仍輸出 SDR。套件缺失或 VFG 無法執行時會退回原畫，F8 可看原因。

手動選 High 搭配 120 fps 時，播放器優先使用 DirectML 的 FGXEMA32 High 後端。從 30 補到 120 時，三個時間點共用一次 540p 光流特徵計算，每張都以完整來源解析度合成。獨立的 GPU 工作執行緒依序產生 1/4、1/2、3/4 的畫面；呈現執行緒每 8.33 ms 有一個時段。30 fps 時另預留約 6.3 ms 的排程時間，軟體前看合計約 39.7 ms。模型載入與擷取並行，這段時間播放原畫。F8 會標明 DirectML 或 CUDA 備援。CUDA 模式使用 Veyra NVIDIA 版隨附的原廠庫。[DirectML 引擎原始碼](https://github.com/Likely7/AMD-RTX-VFG-Turbo/tree/792213e19ef9e107e1dd50df4bdd8339b5577739) · [NVIDIA VFG 規格](https://docs.nvidia.com/maxine/vfx/latest/Filters/VideoFrameGeneration.html)

`python tests/compare_vfg_high.py` 在不同來源影格對的三個時間點抽樣比較實際 CUDA High 與 DirectML High 像素，含 P010 HDR 及 NV12 SDR。原始 GPU 測試取每一時間點 128 個位置分別比較 RGB 三通道。[測試結果](../results/nvidia_vfg/cached_high/cuda_comparison.json)

`python tests/bench_vfg_quality.py` 會用已知中間畫面比較高品質、均衡和 SDR，輸出 [10-bit 亮度誤差](../results/nvidia_vfg/quality.json) 與 [高品質輸出的中間幀](../results/nvidia_vfg/midpoints.png)。對照圖每列由左至右是起始畫格、真實中間畫格、VFG 生成結果。由上至下為橫移、駕駛模擬、遮擋、HUD、近黑。

`python tests/bench_player.py --seconds 12 --output native --dir results/nvidia_vfg` 使用播放器的排程器與 HDR 輸出記錄 [提交與生成速率](../results/nvidia_vfg/matrix.json)。包含首次載入時間。這是合成輸入，完整操作延遲、遊戲素材與面板掃描需要另行量測。

### 4K HDR 30 → 120 High 加速測試

GC553 G2 與 RTX 5080，P010 3840×2160、PQ 限幅、手動 High。模型載入後，約 46 秒的觀察期間共記錄 45 個取樣窗。擷取速率中位數為 30.0 fps、生成 90.0 fps、提交 120.0 fps。提交速率範圍為 119.9–120.1 fps，所有取樣窗的重送速率皆為零。DXGI 顯示計數中位數為 120.0 fps。這是當時 PS5 輸入的播放量測。[逐次取樣](../results/nvidia_vfg/cached_high/live_high120.json)

### GC553 G2 與 PS5 的原 CUDA 實機讀數

本機 4K P010 30 fps、PS5 指定 PQ/BT.2020 限幅，輸出 HDR10。各模式切換後等三秒，再讀取播放器狀態十二次，間隔約一秒。下表為各取樣窗中位數。[播放器逐次讀數](../results/nvidia_vfg/live_gc553.json)

| 目標 | 擷取 fps | VFG 生成 fps | 播放器提交 fps | DXGI 顯示計數 fps |
|---|---:|---:|---:|---:|
| 高品質 60 | 30.0 | 30.0 | 60.0 | 60.0 |
| 均衡 120 | 30.0 | 89.95 | 119.95 | 120.0 |

原 CUDA High 在同一張卡與 4K HDR 輸入下，目標 120 時，十二次取樣的生成速率中位數為 47.6 fps，實際提交為 53.3 fps（50.0–56.7）。目標切回 60 並保留 High 時，生成與提交中位數分別是 30.0 和 60.0 fps。[CUDA High 基準](../results/nvidia_vfg/live_gc553_high.json)

兩檔觀察期間的重送計數都是零。此取樣涵蓋當時的 PS5 訊號，GTA 6 的特定路段、長時間穩定度與控制器到面板延遲仍待實測。合成駕駛場景的 t=0.5 中間幀，舊版細化區塊搜尋的平均絕對誤差為 38.95，高品質 VFG 為 6.1，均衡 VFG 為 8.9，單位為限幅 10-bit 亮度碼值。

## 先前版本的 D3D11 區塊運動估計

以下的 D3D11 數字是舊版基線。中間一次[縮小搜尋網格的測量](../results/motion_refined/motion.json)也保留作比較。

D3D11 compute shader 從 P010 的原始 10-bit PQ luma 建立 1/4 和 1/16 尺寸的運動代理影像，粗搜尋後在 16×16 像素的網格上精修雙向位移。只要來源 A/B 沒有換，就重用同一份運動場；2× 使用 t=0.5，4× 使用 t=0.25、0.5、0.75。像素著色器使用兩個方向的向量與 round-trip consistency 判定遮擋，從原始解析度的 HDR 畫面取色。兩邊都配不到的局部區域保留舊圖。場景切換和重複幀以播放器的排程判斷為準。

這個後端是傳統運動估計，沒有深度學習模型。它不需要 TensorRT、網路下載或模型初始化。程式自己撰寫 HLSL，不使用第三方模型權重。Native 模式不需建立運動場。運動核心存於 native/motion_kernels.hlsl，建置時由 Windows 的 D3DCompiler 47 編譯成內嵌的 Shader Model 5 DXBC。修改核心後執行 python native/bake_motion.py，再重建 DLL。python native/bake_motion.py --check 可查原始碼雜湊是否吻合，所以第一次熱切換不用即場編譯四段 HLSL。雙向補幀需要先取得下一個不重複來源畫格；GPU 的計算時間不能代表這段等待。

## 同一輸入的兩種實作

1. **GPU block matching + HDR warping**，正式後端。利用 Windows 的 D3D11 / D3DCompiler 47，避開跨 API GPU 搬移。
2. **OpenCV DIS Dense Inverse Search**，測試對照。OpenCV 4.13.0 / Apache-2.0，NumPy 2.1.2 / BSD-3-Clause，使用現有專案依賴。輸入同樣是合成的 10-bit A/B；DIS 使用 1/4 解析度 8-bit 代理估計雙向光流，再對原始精度資料做全解析度 remap。此機的 OpenCV build 沒有 CUDA 後端，計時是 CPU 實測，沒有將 CPU 時間當 GPU 推論時間。

跑以下指令會重建獨立的診斷 DLL，測試資料不會開啟相機、調整螢幕或覆寫使用者的播放器設定。Windows 的原始 HLSL 編譯器、C++ 編譯器和現有 Python 套件是唯一需求。先依 native 建置說明準備 llvm-mingw。

    python tests/bench_motion.py --report results/motion --iterations 30

[原始 JSON 與 p50/p95/p99](../results/motion/motion.json)包含 30 次 GPU 時戳與每種設定 3 次 CPU 對照。GPU 數字為當次驅動 disjoint timestamp query 的首尾差。比較範圍是每對來源重新估計運動，加上一次或三次原尺寸亮度扭曲。未計 P010 上傳、呈現執行緒喚醒、HDR 色彩轉換、Present 或螢幕掃描。CPU 對照為主機牆鐘時間，含 CPU 圖像準備，不含上傳；兩者不可直接用於宣傳端對端加速比。

| 每對來源的解析度與倍率 | GPU p95（ms） | CPU DIS p95（ms） |
|---|---:|---:|
| 2560×1440 2× | 0.095 | 49.6 |
| 2560×1440 4× | 0.166 | 91.0 |
| 3840×2160 2× | 0.189 | 113.6 |
| 3840×2160 4× | 0.356 | 220.0 |

在這張 RTX 5080 上，CPU DIS 在四個測項均超出 30 Hz 來源的 33.3 ms 時限。完整播放器的 120 Hz 輸出還取決於擷取時序、排程與 Present。合成畫面未涵蓋神經網路模型的畫質。

## 影像驗證

[合成畫面對照圖](../results/motion/motion_examples.png)每列從左到右是來源 A、已知真實中間幀、D3D11 生成結果、CPU DIS 結果。圖片是 PQ 代碼映射成 8-bit 的說明圖，僅用於檢查幾何和運動假影。原始數值比較使用 10-bit PQ luma code，去除 8px 外框。針對 t=.25/.5/.75 都取數值：

- 靜止畫面在測試圖保留原始值；緩慢橫移、快速橫移的各個中間時間點都比直接持有 A 更接近正解。
- 分別檢查低於 100 的近黑代碼，以及移動亮部 900 的峰值；沒有在中間步驟落入 8-bit SDR。
- 遮擋、新出現物體、縮放、HUD 邊界仍會有局部錯估。駕駛範例在中點的平均絕對誤差為 53.78 個 10-bit luma code，第 95 百分位達 237.12。遮擋與 HUD 範例的平均絕對誤差分別為 16.18 與 12.42。亮部案例與遮擋案例共用同一移動前景，從不同面向檢查同一組輸入。
- 硬切列單獨顯示略過場景判斷時的估計誤差。另以播放器實際的場景判斷重跑 9 個案例，靜止判為重複、硬切判為切換，其餘 7 個運動案例均保留補幀。此閘門綜合像素差與亮度/色度分布；配色分布非常相似的硬切仍可能漏判。回歸指令為 `python -m unittest discover -s tests -p test_motion_gate.py`。
- SD/HD UI 疊圖和真實車速、反光、粒子、快速迴轉仍需用 PS5 內容人工驗收。演算法在大約 72 像素/來源間隔以上的位移可能失去軌跡；無遊戲引擎 motion vector、depth 或 HUD mask。

## 評估過但未導入的技術

| 路線 | 查核及依賴 | 本版結論 |
|---|---|---|
| [ECCV2022-RIFE](https://github.com/hzwer/ECCV2022-RIFE/tree/5d8adbdd40e12c2c8f91930eff838aebe561c086) | MIT 程式碼，支援任意 timestep；README 另外連結 pretrained HD checkpoint。網頁未將所有外部權重逐一釘選版本及授權。 | 未下載或使用外部 checkpoint。此機現有 PyTorch 2.5.1+cu121 回報架構最高 sm_90，並警告與 RTX 5080 sm_120 不相容。沒有將 RIFE 推論標成實測。 |
| [vs-rife](https://github.com/HolyWu/vs-rife/tree/3488617283db7c428a83ba4a19382285da698b6a) | MIT，VapourSynth R69+；其 TensorRT 模式另需適配的 TensorRT、Torch-TensorRT。此機 Python 沒有 tensorrt。 | 插件的入口是 VapourSynth 視訊幀，不能直接接既有 D3D11 P010 紋理。 |
| [Interpolate-it](https://github.com/Erik84/Interpolate-it/tree/667a643d3493535d5bc3f30d6d43b87c1fd63f0e) | MIT 工具，Windows ML / ONNX；其 [第三方授權聲明](https://github.com/Erik84/Interpolate-it/blob/667a643d3493535d5bc3f30d6d43b87c1fd63f0e/THIRD-PARTY-NOTICES.md)描述 RIFE v4.6/4.25 checkpoint 來源和 MIT 聲明。供應者、Windows ML 及模型授權需分開看。 | 視窗擷取、overlay 和現有擷取卡管線不同。本機 Python ORT 1.23.2 僅列出 Azure/CPU，不能據此宣稱 TensorRT for RTX 或 DirectML 已可用。 |
| [NVIDIA Optical Flow / FRUC](https://developer.nvidia.com/optical-flow-sdk) | NVIDIA 5.0 driver API：本機 nvofapi64.dll 匯出 D3D11/CUDA 入口，MaxSupportedApiVersion 傳回狀態 0、版本 0x50。本機 DLL 搜尋路徑沒有 NvOFFRUC.dll。公開 [API header](https://github.com/NVIDIA/NVIDIAOpticalFlowSDK)採 BSD 三款式條件；FRUC SDK/redistribution 由 NVIDIA 另行授權。 | Driver 上能查到 OF API；沒有宣稱 FRUC 已可執行。FRUC 的文件介面為 2×，本版優先提供可直接重用代理運動場、任意時間點且完整保留原始 HDR 的實作。 |

正式後端的效果與性能請對照實際場景。若之後評估 RIFE 或硬體光流，重用同一批來源 A/B、真實中間幀及 frame pacing 測試，再比較加入神經網路或 SDK 的收益。

## 持續運作

播放器統計疊圖透過背景執行緒讀取 Windows NVIDIA 驅動的 NVML。GPU 百分比是整張顯示卡在驅動取樣期間的忙碌比例，VRAM 是整張卡已使用／總容量（GiB），兩者均包含其他程式。多張 NVIDIA 卡會各自列出。每次開啟疊圖後以 1 Hz 請求最新資料，首次取樣或無法讀取時顯示「—」。這與耗時記錄中的 D3D11 GPU timestamp，以及以下 DXGI 行程 VRAM 指標各有不同範圍。[NVIDIA NVML API 文件](https://docs.nvidia.com/deploy/nvml-api/latest/api/group__nvmlDeviceQueries.html)

    python tests/soak_motion.py --seconds 180 --report results/motion/soak_180s.json

[180 秒原始紀錄](../results/motion/soak_180s.json)。以即時 30/60 Hz 交替餵合成來源，每個 epoch 重建 D3D11 裝置，4K30 產生三個中間樣本、1440p60 產生一個。六個 epoch 共 7,785 對來源畫格。每 120 對讀回抽查一次亮度範圍與有限值，未見錯誤。分別以 DXGIAdapter3 和 Windows ProcessMemoryCounters 觀察本行程本地 VRAM 與 private bytes。等尺寸的 epoch 結束未見持續增長，取樣 VRAM 峰值 78.0 MiB，private 峰值 861.5 MiB（包含 Python 程序、合成畫面、回讀及驅動）。4K 及 1440p 的 GPU 計算 p95 上限分別 0.552、0.106 ms。主機排程錯過 33 次餵給時限，全部在 60 Hz epoch，對照探針有等待 GPU 和週期性整張回讀。這不是 180 秒的 GTA 6、HDR swap chain、音畫同步或控制器到顯示驗收。
