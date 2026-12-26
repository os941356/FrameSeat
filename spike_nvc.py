"""
Spike: 用 NVIDIA PyNvVideoCodec 做「GPU 常駐」4K MJPEG 解碼，量純 NVDEC 解碼吞吐（不下載）。
目的：
  (1) 確認純 NVDEC 解 4K MJPEG 能否遠破 120fps —— 這是 interop 改造能不能成的關鍵數字。
  (2) 確認 DecodedFrame 真的留在 GPU、且拿得到 device 指標（CUDA→GL interop 的前提）。
不碰 preview.py。用合成檔，不需 PS5。
"""
import os
import sys
import time
import subprocess
import importlib.util
import nvidia


def load_nvc():
    """把 pip 的 cudart 與套件目錄加進 DLL 搜尋路徑，強制載入 _121(CUDA 12.1) build。
    （驅動 581/CUDA13 向下相容 CUDA12；Blackwell 上 NVDEC 照常跑。）"""
    cudart_bin = next(os.path.join(b, 'cuda_runtime', 'bin') for b in nvidia.__path__
                      if os.path.exists(os.path.join(b, 'cuda_runtime', 'bin')))
    pkg = os.path.dirname(importlib.util.find_spec('PyNvVideoCodec').origin)
    os.add_dll_directory(cudart_bin)
    os.add_dll_directory(pkg)
    py = f'{sys.version_info.major}{sys.version_info.minor}'
    p = os.path.join(pkg, f'PyNvVideoCodec_121.cp{py}-win_amd64.pyd')
    spec = importlib.util.spec_from_file_location('_PyNvVideoCodec', p)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


FILE = 'spike_4k.mjpg'


def gen_file():
    if os.path.exists(FILE):
        return
    print('產生 4K120 MJPEG 測試檔（5 秒、q3 高品質模擬重場景）...', flush=True)
    subprocess.run(
        ['ffmpeg', '-y', '-hide_banner', '-loglevel', 'error',
         '-f', 'lavfi', '-i', 'testsrc2=size=3840x2160:rate=120', '-t', '5',
         '-c:v', 'mjpeg', '-q:v', '3', '-pix_fmt', 'yuvj420p', FILE],
        check=True)


def pkt_len(pkt):
    """容錯抓 PacketData 的位元組長度（欄位名各版本可能不同）。"""
    for attr in ('bsl', 'bsl_data', 'size', 'length'):
        v = getattr(pkt, attr, None)
        if isinstance(v, int):
            return v
    return -1


def main():
    nvc = load_nvc()
    gen_file()

    dem = nvc.CreateDemuxer(FILE)
    codec = dem.GetNvCodecId()
    print(f'demuxer: codec={codec}  {dem.Width}x{dem.Height}  chroma={dem.ChromaFormat}', flush=True)

    # usedevicememory=True → 解出的影格留在 GPU（不自動下載到 CPU）
    dec = nvc.CreateDecoder(gpuid=0, codec=codec, usedevicememory=True,
                            outputColorType=nvc.OutputColorType.NATIVE)

    WARMUP = 40
    n = 0
    t0 = None
    empties = 0
    dumped = False
    print('\n開始解碼（GPU 常駐，不下載）...', flush=True)
    while True:
        try:
            pkt = dem.Demux()
        except Exception as e:
            print('demux 結束/例外:', e)
            break
        plen = pkt_len(pkt) if pkt is not None else 0
        frames = dec.Decode(pkt) if pkt is not None else []

        for fr in frames:
            if not dumped:
                dumped = True
                try:
                    cai = fr.cuda()
                    print(f'  首幀: format={fr.format} shape={fr.shape} planes={len(cai)}')
                    info = cai[0].__cuda_array_interface__
                    print(f'    plane0 CAI: shape={info["shape"]} ptr={hex(info["data"][0])} '
                          f'(device 指標 → 確認在 GPU)')
                    print(f'    GetPtrToPlane(0)={hex(fr.GetPtrToPlane(0))}')
                except Exception as e:
                    print('    interop 內省失敗:', e)
            n += 1
            if n == WARMUP:
                t0 = time.perf_counter()

        if plen <= 0:                 # demux 到檔尾
            empties += 1
            if empties >= 3:
                break
        else:
            empties = 0

    dt = (time.perf_counter() - t0) if t0 else 0
    measured = max(0, n - WARMUP)
    print('\n=== 結果 ===', flush=True)
    if dt > 0 and measured > 0:
        print(f'純 NVDEC 解碼（GPU 常駐、不下載）: {measured/dt:6.1f} fps   '
              f'（{measured} 幀 / {dt:.2f}s）')
        print('對照：PyAV 路徑（解碼+下載）檔案 ~162fps、live Apex ~101fps。')
        print('若這裡遠破 120 → interop 改造可行，砍掉下載就能吃滿 120 並排空緩衝降延遲。')
    else:
        print(f'量到的幀數不足（n={n}）。可能 codec/解碼初始化有問題。')


if __name__ == '__main__':
    main()
