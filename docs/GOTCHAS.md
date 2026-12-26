# GC553G2 無損預覽器 —— 踩雷筆記 / 痛點全紀錄

## 2026-12 P010、HDR 與補幀

- 本機 FFmpeg DirectShow 開啟 P010 失敗。P010 使用 Media Foundation 的原生 media type 與 sample 時戳。NV12、MJPEG 沿用各自的既有路徑。
- P010 每個 16-bit 字的高 10 位有效，Y 和 UV 要各自使用 stride。實體卡採 MF chroma-siting 6。Renderer 依輸入的取樣位置還原 UV。不能從 P010 或 Windows HDR 開關反推 PS5 此刻的色彩。
- MF sample 必須在所屬 session 關閉前釋放。播放器複製到有容量上限的 host buffer，再於 GPU 上傳一次。先前保留 sample 到 MF 關閉後可能導致退出時當機。實機 8 次重啟均已驗證回收與最後一張影格的有效性。
- 全螢幕移至另一螢幕後，以實際 DXGI output 的色彩空間判斷 HDR。螢幕截圖受 Windows 色彩轉換影響；請用數值圖樣判斷程式碼、用儀器判斷面板亮度。
- 原生模式直接上傳和提交。啟用雙向補幀會等待下一張相異來源，30 fps 約 33 ms；新增中間影格無法提高 PS5 接收控制器輸入的頻率。靜態畫面可能幾乎沒有新影格。F8 的生成與重送分開計數。
- 4K120 **MJPEG 擷取**與 4K30 P010 **補到 120** 使用兩條不同路徑。前者在本次主機選單時序兩版都開啟失敗；後者另有 [PS5 實測](FRAME_GENERATION.md)。[重現資料](HDR_FG_ACCEPTANCE.md)

## 先前 SDR 調校紀錄

> 這份文件記錄把「OpenCV 卡在 2K60」一路救到「PyAV NV12 2K120、聲音正常」過程中，
> 所有實測驗證過的硬事實。之後改 code 或換機器前先讀這份，省得重踩。

硬體：**AVerMedia Live Gamer ULTRA 2.1 (GC553G2)**（不是舊的 GC553！）
DirectShow / PyAV 裝置名稱：`Live Gamer Ultra 2.1-Video` / `HDMI/Line In (Live Gamer Ultra 2.1-Audio)`

---

## 1. 像素格式決定 fps 上限（這是 2K120 的核心）

用 `ffmpeg -f dshow -list_options true -i video="Live Gamer Ultra 2.1-Video"` 實測，
**同一張卡、不同格式，2K 的 fps 上限完全不同**：

| 格式 | 2560×1440 上限 | 1920×1080 上限 | 4K 上限 |
|---|---|---|---|
| **YUY2 (yuyv422)** 4:2:2 無損 | **60** | 120 | 50 |
| **NV12** 4:2:0 無損 | **120** ✅ | 240 | 60 |
| RGB / P010(10-bit) | 60 | 120 | 30/60 |

結論：**要 2K120 一定要用 NV12**。YUY2 在 2K 根本沒有 120 這個模式。
NV12 一樣是未壓縮（不是 MJPEG 那種方塊壓縮），只是色度 4:2:0，遊戲畫面肉眼幾乎無差。

## 2. OpenCV 在這張卡上拿不到 NV12（為什麼一定要換引擎）

- `cv2.CAP_DSHOW`：內建 videoInput **強制把畫面轉成 RGB**，無視 `CAP_PROP_FOURCC` /
  `CAP_PROP_CONVERT_RGB`。RGB 在 2K 只有 60 → 實測卡在 **~51fps**。
- `cv2.CAP_MSMF`：**根本開不了這張卡**（VideoCapture 直接 isOpened()=False）。

→ 兩條路都死。OpenCV 永遠上不了 2K120。官方圓剛 App 走自家 SDK 才拿得到 NV12。

## 3. ffmpeg → stdout pipe 也不行（Windows pipe 太慢）

試過 `ffmpeg ... -f rawvideo -pix_fmt nv12 pipe:1` 餵給 Python：
- bgr24 在 2K = 11MB/影格 × 120 = **1.3 GB/s**，灌爆 Windows pipe。
- 即使改 NV12（資料減半）也只撐到 **~75fps**，ffmpeg 輸入緩衝塞滿就狂丟影格
  （`real-time buffer too full ... frame dropped`）。
- 額外雷：`stderr=PIPE` 卻不讀 → ffmpeg 噴 warning 塞爆 stderr buffer → **整個死鎖**
  （看起來像 0.8fps，其實是卡死）。要嘛 `stderr=DEVNULL`，要嘛開 thread 一直讀。

## 4. 解法 → PyAV（行程內 libav，免 pipe）

```python
import av
opts = {'pixel_format':'nv12', 'video_size':'2560x1440',
        'framerate':'120', 'rtbufsize':'256M'}
container = av.open(f'video={name}', format='dshow', options=opts)
for frame in container.decode(container.streams.video[0]):
    bgr = frame.to_ndarray(format='bgr24')   # NV12→BGR ≈ 5ms/影格
```
- 實測純解碼 **118fps** @ 2K120；走完整 Qt→GL 流程 **~85fps**（單執行緒測試 harness 的開銷，
  實際 App 有獨立 GL 執行緒 + vsync，PS5 穩定送 120 時會貼近 120）。
- `to_ndarray('bgr24')` 沿用原本的 `GL_BGR` 上傳，下游不用改。
- 需要 `pip install av`。

## 5. 裝置列舉：三個雷

要餵給 PyAV 的是**真實裝置名稱**（`video=Live Gamer Ultra 2.1-Video`），不是 index。

1. **COM 列舉的 64-bit 指標 bug**：`oleaut32.SysFreeString(v.ptr)` 會
   `OverflowError: int too long to convert`（ctypes 預設把指標當 32-bit int）。
   修法：`SysFreeString(ctypes.c_void_p(v.ptr))`。
2. **ffmpeg 列舉的中文 Windows 編碼雷**：`subprocess.run(..., text=True)` 在 cp950 下
   解 ffmpeg 輸出會 `UnicodeDecodeError`。修法：`encoding='utf-8', errors='replace'`。
3. **index 掃描的假名稱**：`cv2.VideoCapture(i)` 掃出的 `裝置 0` PyAV 無法使用
   （`video=裝置 0` → I/O error）。只能當最後手段。

→ 正解：列舉優先用 **ffmpeg `-list_devices`**（名稱與 PyAV 一致），COM 當備援，index 墊底。

## 6. 音訊：同一裝置被列舉在多個 host API

`HDMI/Line In (Live Gamer Ultra 2.1-Audio)` 在 sounddevice/PortAudio 出現 **4 次**：

| index | host API | 狀態 |
|---|---|---|
| 1 | **MME** | ✅ 可出聲 |
| 28 | DirectSound | |
| 77 | WASAPI | （延遲更低，但需測） |
| 108 | **WDM-KS** | ❌ PortAudio 預設參數會 `-9996 Invalid device` |

原本 bug：自動挑「最後一個」符合的 → 挑到 WDM-KS。
修法：依 host API 偏好排序挑（`MME > WASAPI > DirectSound > WDM-KS`），避開 WDM-KS。

安裝 Streaming Center 後又多兩個陷阱：
- 新增的 `Virtual Microphone (AVerMedia Streaming Center)` 也含 `AVerMedia`，模糊字串比對會
  把它誤認成擷取卡音訊；另外還有一個必須排除的 `Not To Use (...)` 端點。
- PortAudio 的 MME 裝置名會截成 `HDMI/Line In (Live Gamer Ultra `，不能要求它與完整產品名
  完全相等，否則會反過來選到 WASAPI。正解是以視訊裝置的產品族配對、硬排除 Virtual／
  Not To Use，再用上述 host API 排名。持久化也要存「名稱 + host API」，不可存會位移的 index。

## 7. 訊號源這層也會卡 fps（與軟體無關）

- 卡片只能擷取「它收到的畫面」。PS5 **主機板/選單畫面只輸出 60Hz**，
  要在跑 120fps 的遊戲內容時才送得出 120Hz。
- 排查時不要把「PS5 在選單 → ffmpeg 量到 60」誤判成卡片/軟體問題。
- 工具：`python check_signal.py` 直接用 ffmpeg 量「卡片現在實際收到幾 fps」。

---

# 第二章：4K120 之戰（2026-06-09 ～ 06-10）

> 從「4K MJPEG 只有 70~100fps、操作黏手」一路打到「4K120 鎖滿、延遲釘在 ~1 格」。
> 每一條都是在當時的主機（RTX 5080 / 9800X3D / Win11）上觀察到的結果。

## 8. MJPEG 軟解是單執行緒，CPU 再強都沒用

- `mjpeg` 軟解 decoder 能力旗標只有 `dr1` —— **沒有 frame_threads / slice_threads**。
  設 `thread_count=8` 讀回永遠是 1。單一 MJPEG 串流軟解只能用一顆核心。
- 實測天花板：4K 複雜畫面 ~98fps。9800X3D 的 16 緒與此完全無關。
- → 4K120 軟解物理不可能，**GPU 解碼（NVDEC）是唯一路**。

## 9. PyAV 硬解「必定自動下載」→ NVDEC 優勢被整碗抵銷

- PyAV `hwaccel=cuda` 真的會用 NVDEC（輸出 nv12），但**每幀 12.4MB 自動搬回 CPU**，
  關不掉：就算 `cc.format = av.VideoFormat('cuda')` 設成功，吐出來的還是 nv12（已下載）。
- 量測證據：live 4K120 訊號下 GPU 解碼 101.6fps ≈ 軟解 98.1fps（白用 GPU）；
  檔案測 GPU+下載 162fps vs 純 GPU 常駐（不下載）**269fps**。
- **解碼(101) < 來源(120) 的必然結果：rtbuffer 永遠是滿的 → 延遲 ≈ 整個緩衝深度，
  而且還掉幀**。此時把 rtbufsize 縮小（8M→2M）只會更糟（餓死解碼、抖動暴增）——
  吞吐不足時，降延遲的唯一解是**先把吞吐修到 ≥ 來源**，緩衝自然排空。

## 10. 正解：PyNvVideoCodec GPU 常駐解碼 + CUDA→GL 零拷貝

管線：PyAV 只 demux（dshow）→ 壓縮 bytes 餵 NVDEC（影格留顯存）→ `cuMemcpy2D`
device→device 直寫 GL 貼圖 → 既有 NV12 shader。全程不經 CPU。實測 270fps。

- **Blackwell(5080) 安裝雷**：`pip install PyNvVideoCodec` 後 import 直接炸
  「DLL load failed」。原因：套件依驅動挑 `_130` build（要 CUDA 13 runtime），但
  cuda13 runtime 在 pip **沒有 Windows wheel**；且套件只在 `CUDA_PATH` 存在時才加
  DLL 搜尋路徑。解法：`pip install nvidia-cuda-runtime-cu12` +
  `os.add_dll_directory(<nvidia/cuda_runtime/bin>)` + 套件目錄，然後**直接載 `_121` 的
  pyd**（驅動向下相容 CUDA12）。見 `nvc_decode.py::_load()`。
- **解碼器**：`CreateDecoder(codec=JPEG, usedevicememory=True, cudacontext=primary,
  latency=ZERO)`。`latency=ZERO` 比預設 NATIVE **更快**（246 vs 226fps）且輸出逐位元
  組一致——JPEG 無重排序，display queue 純粹是多餘延遲。
- **interop**：共用 **primary context**（`cuDevicePrimaryCtxRetain`，解碼緒與 GUI 緒
  各自 `cuCtxSetCurrent`，UVA 指標跨緒直接用）。貼圖
  `cuGraphicsGLRegisterImage(WRITE_DISCARD)` → Map → `SubResourceGetMappedArray` →
  `cuMemcpy2D(DEVICE→ARRAY)` → Unmap（Unmap 即完成 CUDA→GL 同步）。讀回比對逐位元組
  正確。注意：本版 cuda-bindings 的 `cuGraphicsMapResources` 不收 list，批次 map 不可用。
- **零拷貝餵料**：`av.Packet` 支援 buffer protocol → `np.frombuffer(packet, uint8)`
  直接拿 view（view 會保活 packet），省掉每幀 0.6~2.6MB 的 `bytes()` 拷貝。
- **每幀開銷雷**：`frame.cuda()` 每幀呼叫太貴。pitch 同解析度固定 → 解析度變更時取一
  次，之後每幀只用 `GetPtrToPlane()`。

## 11. NVJPG 解碼時間 ∝ 影格大小 → 雙 session 乒乓解碼

- 實測 **~8.7ms/MB**：Apex ~0.6MB≈5ms、高彩遊戲 ~1.6MB≈14-18ms、雜訊壓測 2.6MB≈22.7ms。
  120fps 預算 8.3ms/張 → 大影格單 session 必爆（這就是「跳 541」的根因）。
- **雙 NVDEC session、兩條 Python 執行緒 = 1.9× 擴展**（80 vs 42fps @2.6MB）——
  證明 `Decode()` 有放 GIL、硬體吃得下並行。單張上限 ~1.9MB 內可穩 120。
- **skip-stale**：佇列 >1 張時只解「最新」（MJPEG 每幀獨立、跳格合法）→ 延遲釘死
  ~1 格，把「黏手好幾秒」變成「偶爾跳 1 格」。雙 worker 完成順序可能顛倒 → 用封包
  序號擋「舊格蓋新格」。
- 成果：Apex 4K120 鎖滿，5 分鐘跳 2、丟 1。

## 12. Windows 即時性三件套

`timeBeginPeriod(1)`（Event.wait/QTimer 喚醒誤差 15.6ms→1ms）+
`HIGH_PRIORITY_CLASS` + demux/decode 緒 `THREAD_PRIORITY_TIME_CRITICAL` +
`sys.setswitchinterval(0.001)`（GIL 切換 5ms→1ms，三條緒互等的尖峰變小）。

## 13. CUDA-GL 註冊的雷（黑屏事故報告）

- **已註冊的貼圖不可 `glTexImage2D` respec** → `GL_INVALID_OPERATION (1282)`；
  且 unregister 在某些切換時序下會默默失敗。→ 重配時**整顆換新貼圖 id**，永不 respec。
- 切換格式/解析度時先 `cleanup_nvc()`（解除註冊），否則殘留註冊讓下一輪爆 1282。
- paintGL 的上傳必須 try/except + 失敗時歸零尺寸強制下幀重建（自癒）——否則一次
  例外 = 永久黑屏（paintGL 每幀都炸在同一行）。

## 14. 驅動檔位驗證：未列舉模式探測結論（probe_nv12.py）

「`-list_options` 不可信、頻寬內全試」的方法論（4K120 MJPEG 當年就是沒列舉但能開）
這次徹底執行完，結論：

| 請求 | 結果 |
|---|---|
| MJPEG 任意檔位 | **不驗證**，4K120/144 未列舉照開 |
| NV12 4K >60（90=8.96G 頻寬明明夠） | **全拒**（caps 範圍硬切 60） |
| YUY2 4K / 2K120 / 2K144 | **全拒**（YUY2 鎖 2K60） |
| NV12 2K@144 | 能開，但只交付輸入的 120（範圍驗證 ≥144，無實益） |

- → **無損上限：2K120 / 4K60，鎖在驅動 caps，不在 USB 頻寬**。4K120 只有 MJPEG。
- RGB24/P010 在有用的檔位全部超過 USB 10G，物理出局。
- **探測必附 MJPEG@120 對照組驗輸入**：PS5 選單/60fps 遊戲只輸出 60Hz，第一次探測
  就因此差點誤判（高檔全拒其實是輸入只有 60）。

## 15. MJPEG 畫質：暗部是本質缺陷，後處理救不了細節

- 暗部色帶/方塊 = 卡端 JPEG **線性域量化 vs 人眼 gamma 對數敏感**，暗部只分到極少
  量化階。源頭（卡韌體寫死的 Q 表）無法調整。
- mpv 風格 deband+時變抖動 shader 已內建（「去色帶」勾選框）：能救色帶**觀感**，但
  暗部真細節振幅與色帶同級，門檻式濾鏡必然一起抹掉——鷹眼驗收不過。**預設關閉**。
- 拼畫質 → NV12 4K60 / 2K120 無損；拼流暢 → 4K120 零拷貝。魚與熊掌，USB 10G 的物理。

## 16. Qt / Windows GUI 雷

- **視口絕不手算**：`width() × devicePixelRatio()` 在 DPI 縮放/全螢幕切換時會與真實
  FBO 尺寸脫鉤（且可能持續脫鉤）→ 畫面偏右、黑邊。正解：paintGL 進場
  `glGetIntegerv(GL_VIEWPORT)`（Qt 保證已設為真實 FBO 尺寸）當權威值。
- **F11 全螢幕**：「最大化 → showFullScreen → showNormal」是 Windows 經典陷阱
  （無標題列假視窗化 → 下次全螢幕偏移 → 視窗縮小，循環）。正解：進場
  `saveGeometry()`、退場 `showNormal()` + `restoreGeometry()`（含框架/最大化整包），
  並在 50ms 後**再補一次** restore（WM 退場是非同步的，會蓋掉第一次）。
  - **已知未解**：補刀後視窗大小偶爾仍會跑掉（WM 競賽仍有殘餘）。後續候選：監聽
    WindowStateChange 在轉換完成點還原。
- **cp950 console**：print `✓`/emoji → `UnicodeEncodeError` 直接炸（曾炸掉一支驗證
  腳本的結論輸出）。診斷輸出一律 ASCII + 中文。

---

## 速查：常用診斷指令

```powershell
# 列出卡片支援的所有 格式×解析度×fps（注意：不可信，見第 14 節）
ffmpeg -f dshow -list_options true -i video="Live Gamer Ultra 2.1-Video"

# 列出裝置名稱（給 PyAV 用）
ffmpeg -f dshow -list_devices true -i dummy

# 量目前 HDMI 輸入實際幾 fps
python check_signal.py

# MJPEG 管線分段量測（USB上游 / NVDEC / 下載 各自的 fps 與抖動）
python bench_pipeline.py

# 未列舉模式探測（NV12/YUY2 各檔位真機驗證，內建輸入時序對照組）
python probe_nv12.py          # 全矩陣
python probe_nv12.py --nv12   # 原始 4K NV12 掃描

# GPU 解碼/interop 可行性驗證（離線、用合成檔，不需 PS5）
python spike_nvc.py           # 純 NVDEC GPU 常駐解碼吞吐
python spike_interop.py       # CUDA→GL 零拷貝逐位元組驗證

# 最低顯示延遲模式（關 vsync；建議搭配螢幕 G-Sync/VRR）
python preview.py --novsync
```

### App 資訊列讀法（GPU 零拷貝模式）

`解碼 X ｜ 顯示 Y ｜ 收 Z 跳N 丟M ｜ 峰P MB/Qms`

- **收**：demux 緒實收封包率（≈120 = 上游健康）
- **跳**：解碼落後時跳過的舊封包（skip-stale 自癒；緩慢累積=單張解碼偶爾超 16.6ms）
- **丟**：佇列滿被擠掉的封包（應 ≈0）
- **峰**：量測窗內最大封包大小 / 最大單張解碼時間（>1.9MB 或 >16.6ms = 接近雙 session 極限）
