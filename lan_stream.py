"""On-demand LAN preview. HTTP, video and audio share one TCP listener."""
import asyncio
from collections import deque
import ipaddress
from pathlib import Path
import struct
import threading
import time
from urllib.parse import urlsplit

from aiohttp import web, WSMsgType
import numpy as np

from lan_video import encode_frame


HEIGHTS = (720, 1080, 1440, 2160)
SMOOTH = 'smooth'
AVC = 'avc'
CHANNELS = (*HEIGHTS, SMOOTH, AVC)
PORT = 8765
PRIVATE = tuple(ipaddress.ip_network(n) for n in
                ('10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16', '127.0.0.0/8'))


def lan_address():
    from PySide6.QtNetwork import QNetworkInterface
    candidates = []
    for iface in QNetworkInterface.allInterfaces():
        if not iface.flags() & QNetworkInterface.IsRunning:
            continue
        for entry in iface.addressEntries():
            host = entry.ip().toString()
            if ':' in host or not any(ipaddress.ip_address(host) in n for n in PRIVATE[:3]):
                continue
            rank = {QNetworkInterface.Ethernet: 0, QNetworkInterface.Wifi: 1}.get(iface.type(), 2)
            candidates.append((rank, iface.index(), host))
    if not candidates:
        raise OSError('找不到可用的內網 IPv4 網卡')
    return min(candidates)[2]


class LanStream:
    def __init__(self, host, port=PORT):
        self.host = host
        self.port = port
        self.lock = threading.Lock()
        self.latest = None
        self.demand = dict.fromkeys(CHANNELS, 0)
        self.rendered = {k: deque(maxlen=3) for k in (SMOOTH, AVC)}
        self.avc_header = None
        self.avc_error = ''
        self.render_time = 0
        self.render_problem = ''
        self.output_rates = {}
        self.audio = deque(maxlen=16)
        self.viewers = 0
        self.listeners = 0
        self.problem = ''
        self.loop = None
        self.thread = None
        self.ready = threading.Event()
        self.stopping = threading.Event()
        self.peers = set()
        self.viewer_modes = {}
        self.client_fps = {}
        self.viewer_summary = ''
        self.source_fps = 0
        self.source_since = time.perf_counter()
        self.source_count = 0

    def _viewer_summary(self):
        self.viewer_summary = '、'.join(mode + (f' · 播放 {self.client_fps[ws]} fps' if ws in self.client_fps else '')
                                       for ws, mode in self.viewer_modes.items())

    @property
    def url(self):
        return f'http://{self.host}:{self.port}/'

    def start(self):
        self.thread = threading.Thread(target=self._run, name='FrameSeat LAN', daemon=True)
        self.thread.start()
        if not self.ready.wait(3) or self.problem:
            self.stop()
            raise OSError(self.problem or '啟動內網服務逾時')

    def stop(self):
        self.stopping.set()
        if self.loop and self.loop.is_running():
            self.loop.call_soon_threadsafe(self.done.set)
        if self.thread:
            self.thread.join(timeout=3)

    def video(self, frame, mode, stamp, full=False):
        if self.viewers:
            with self.lock:
                self.latest = (frame, mode, stamp, full)
                now = time.perf_counter()
                elapsed = now - self.source_since
                self.source_count += 1
                if elapsed >= 1:
                    self.source_fps = round(self.source_count / elapsed) if elapsed < 2 else 0
                    self.source_since, self.source_count = now, 0

    def sound(self, samples):
        if self.listeners:
            with self.lock:
                self.audio.append(samples.copy())

    def rendered_video(self, image, stamp, generated):
        with self.lock:
            self.render_time = time.perf_counter()
            for channel, queue in self.rendered.items():
                if self.demand[channel]:
                    queue.append((image, 'rendered', stamp, False, generated))

    def _run(self):
        try:
            asyncio.run(self._serve())
        except Exception as exc:
            self.problem = str(exc)
        finally:
            self.ready.set()

    async def _serve(self):
        self.loop = asyncio.get_running_loop()
        self.done = asyncio.Event()
        self.changed = {kind: asyncio.Event() for kind in (*CHANNELS, 'a')}
        self.seq = dict.fromkeys(self.changed, 0)
        self.packets = {k: deque(maxlen=15 if k==AVC else 3 if k=='a' else 2 if k==SMOOTH else 1)
                        for k in self.changed}
        app = web.Application()
        app.router.add_get('/', self._index)
        app.router.add_get('/live', self._watch)
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        tasks = []
        try:
            await web.TCPSite(runner, self.host, self.port).start()
            self.port = runner.addresses[0][1]
            tasks = [asyncio.create_task(self._encode(h)) for h in CHANNELS]
            tasks.append(asyncio.create_task(self._audio()))
            self.ready.set()
            if not self.stopping.is_set():
                await self.done.wait()
        finally:
            self.done.set()
            await asyncio.gather(*tasks, return_exceptions=True)
            await asyncio.gather(*(ws.close(code=1001) for ws in list(self.peers)))
            await runner.cleanup()
            self.viewers = self.listeners = 0
            with self.lock:
                self.latest = None
                self.audio.clear()

    def _publish(self, kind, data):
        self.seq[kind] += 1
        self.packets[kind].append((self.seq[kind], data))
        self.changed[kind].set()
        self.changed[kind] = asyncio.Event()

    async def _encode(self, channel):
        smooth = channel in (SMOOTH, AVC)
        encoder = None
        height = 1080 if smooth else channel
        report_at = time.perf_counter()
        frames = generated = 0
        previous = None
        target_mbps = {720: 23, 1080: 45}.get(height)
        quality = 62 if target_mbps else 78
        avg_bytes = 0
        adjusted = 0
        while not self.done.is_set():
            with self.lock:
                item = self.latest if self.demand[channel] else None
                if smooth and self.demand[channel]:
                    if self.rendered[channel]:
                        item = self.rendered[channel].popleft()
                    elif time.perf_counter() - self.render_time < .2:
                        item = None
            if channel == AVC and not self.demand[channel] and encoder:
                encoder.close()
                self.avc_header = encoder = None
            if item is None or item[2] == previous:
                await asyncio.sleep(.001 if self.demand[channel] else .04)
                continue
            frame, mode, stamp, full = item[:4]
            previous = stamp
            started = time.perf_counter()
            try:
                intermediate = mode == 'rendered' and item[4]
                if channel == AVC:
                    if encoder is None:
                        from lan_avc import AvcStream
                        encoder = await asyncio.to_thread(AvcStream)
                        self.avc_header = encoder.init
                        self.avc_error = ''
                    result = await asyncio.to_thread(encoder.encode, item)
                    if result is None:
                        continue
                    stamp, pts, key, intermediate, fragment = result
                    self._publish(channel, (b'K' if key else b'D') + struct.pack('<dd',stamp*1000,pts) + fragment)
                else:
                    jpeg = await asyncio.to_thread(encode_frame, frame, mode, full, height, quality)
                    self._publish(channel, b'V' + struct.pack('<d', stamp * 1000) + jpeg)
                if smooth:
                    frames += 1
                    generated += int(intermediate)
                    dt = started - report_at
                    if dt >= 1:
                        self.output_rates[channel] = (round(frames/dt), round(generated/dt))
                        report_at, frames, generated = started, 0, 0
                if target_mbps and channel != AVC:
                    avg_bytes = .8 * avg_bytes + .2 * len(jpeg) if avg_bytes else len(jpeg)
                    if started - adjusted >= .3:
                        hz = 60 if mode == 'rendered' else min(60, max(5, self.source_fps or 30))
                        ratio = avg_bytes * 8 * hz / (target_mbps * 1_000_000)
                        if ratio > 1.08 or ratio < .85:
                            step = max(-8, min(4, round(15 * (1 - ratio))))
                            quality = max(32, min(78, quality + step))
                        adjusted = started
                self.problem = ''
            except Exception as exc:
                self.problem = str(exc)
                if channel == AVC:
                    self.avc_error = str(exc)
                    self._publish(AVC, b'F')
                    await asyncio.sleep(.2)
            if mode != 'rendered':
                await asyncio.sleep(max(0, 1 / 60 - (time.perf_counter() - started)))
        if encoder:
            encoder.close()

    async def _audio(self):
        while not self.done.is_set():
            await asyncio.sleep(.02)
            with self.lock:
                blocks = list(self.audio)
                self.audio.clear()
            if self.listeners and blocks:
                channels = blocks[-1].shape[1]
                raw = np.concatenate([b for b in blocks if b.shape[1] == channels])
                pcm = np.rint(np.clip(raw, -1, 1) * 32767).astype('<i2')
                self._publish('a', b'A' + bytes([channels]) + pcm.tobytes())

    def _check_client(self, request):
        address = ipaddress.ip_address(request.remote)
        if not any(address in network for network in PRIVATE):
            raise web.HTTPForbidden()
        origin = request.headers.get('Origin')
        if origin and urlsplit(origin).netloc.lower() != request.host.lower():
            raise web.HTTPForbidden()

    async def _index(self, request):
        self._check_client(request)
        return web.FileResponse(Path(__file__).with_name('lan_viewer.html'),
                                headers={'Cache-Control': 'no-store'})

    async def _watch(self, request):
        self._check_client(request)
        quality = request.query.get('height', '1080')
        if quality not in {str(h) for h in HEIGHTS}:
            raise web.HTTPBadRequest(text='Unsupported video resolution')
        smooth = request.query.get('mode') == 'smooth' and quality == '1080'
        height = (AVC if request.query.get('codec') == 'avc' else SMOOTH) if smooth else int(quality)
        ws = web.WebSocketResponse(heartbeat=15, max_msg_size=256, compress=False)
        await ws.prepare(request)
        self.peers.add(ws)
        self.viewer_modes[ws] = f'{request.remote} · {quality}p' + (' 補幀' if smooth else '')
        self._viewer_summary()
        self.viewers += 1
        self.demand[height] += 1
        permit = {kind: asyncio.Event() for kind in ('v', 'a')}
        async def send(kind):
            channel = height if kind == 'v' else kind
            seen = self.seq[channel]
            need_key = True
            header_sent = False
            while True:
                await permit[kind].wait()
                permit[kind].clear()
                while self.seq[channel] <= seen:
                    await self.changed[channel].wait()
                while True:
                    history = self.packets[channel]
                    if channel == AVC and history[0][0] > seen+1:
                        need_key = True
                    seen, packet = next(pair for pair in history if pair[0] > seen)
                    if channel != AVC or packet == b'F':
                        break
                    if not need_key or packet[:1] == b'K':
                        if not header_sent:
                            await ws.send_bytes(b'I'+self.avc_header)
                            header_sent = True
                        need_key = False
                        break
                    while self.seq[channel] <= seen:
                        await self.changed[channel].wait()
                await ws.send_bytes(packet)
        senders = [asyncio.create_task(send(k)) for k in permit]
        audio_on = False
        try:
            async for msg in ws:
                if msg.type != WSMsgType.TEXT:
                    break
                if msg.data in permit:
                    if msg.data == 'a' and not audio_on:
                        self.listeners += 1
                        audio_on = True
                    permit[msg.data].set()
                elif msg.data == 'p':
                    await ws.send_str(str(time.perf_counter() * 1000))
                elif msg.data.startswith('fps:') and msg.data[4:].isascii() and msg.data[4:].isdecimal():
                    self.client_fps[ws] = min(240, int(msg.data[4:]))
                    self._viewer_summary()
                elif msg.data == 's':
                    await ws.send_str(f's:{self.source_fps}')
                    if smooth:
                        rate, generated = self.output_rates.get(height, (0,0))
                        await ws.send_str(f'r:{rate},{generated}')
                elif msg.data == 'mute' and audio_on:
                    self.listeners -= 1
                    audio_on = False
        finally:
            self.viewers -= 1
            self.demand[height] -= 1
            if not self.demand[height]:
                self.packets[height].clear()
                if smooth:
                    with self.lock:
                        self.rendered[height].clear()
                    self.output_rates.pop(height,None)
            if not self.viewers:
                with self.lock:
                    self.latest = None
            self.listeners -= int(audio_on)
            self.peers.discard(ws)
            self.viewer_modes.pop(ws, None)
            self.client_fps.pop(ws, None)
            self._viewer_summary()
            for task in senders:
                task.cancel()
            await asyncio.gather(*senders, return_exceptions=True)
        return ws
