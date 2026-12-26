"""Low-delay H.264 in single-frame fMP4 fragments for HTTP LAN browsers."""
from fractions import Fraction
import av

from lan_video import stream_image


class FragmentSink:
    def __init__(self):
        self.data = bytearray()

    def write(self, value):
        self.data.extend(value)
        return len(value)

    def take(self):
        result = bytes(self.data)
        self.data.clear()
        return result


class AvcStream:
    def __init__(self):
        self.sink = FragmentSink()
        self.mux = av.open(self.sink, 'w', format='mp4', options={
            'movflags': 'empty_moov+default_base_moof+frag_every_frame', 'flush_packets': '1'})
        try:
            self.video = self.mux.add_stream('h264_nvenc', rate=60)
            self.video.width, self.video.height = 1920, 1080
            self.video.pix_fmt = 'yuv420p'
            self.video.bit_rate = 12_000_000
            codec = self.video.codec_context
            codec.time_base = Fraction(1, 90000)
            codec.gop_size, codec.max_b_frames = 15, 0
            self.video.options = {'preset':'p1', 'tune':'ull', 'profile':'baseline', 'level':'4.2',
                                  'zerolatency':'1', 'delay':'0', 'rc':'cbr', 'rc-lookahead':'0'}
            self.mux.start_encoding()
        except Exception:
            self.mux.close()
            raise
        self.init = self.sink.take()
        self.previous = None
        self.last_stamp = None
        self.pts = 0

    def encode(self, item):
        frame, mode, stamp, full = item[:4]
        image = stream_image(frame, mode, full, 1080)
        frame = av.VideoFrame.from_ndarray(image, format='bgra' if image.shape[2] == 4 else 'bgr24')
        if frame.width != 1920 or frame.height != 1080:
            frame = frame.reformat(width=1920, height=1080, format='yuv420p')
        if self.last_stamp is not None:
            self.pts += max(1, min(9000, round(90000 * (stamp-self.last_stamp))))
        self.last_stamp = stamp
        frame.time_base = Fraction(1, 90000)
        frame.pts = self.pts
        result = None
        for packet in self.video.encode(frame):
            self.mux.mux(packet)
            fragment = self.sink.take()
            if fragment and self.previous:
                result = (*self.previous, fragment)
            self.previous = (stamp, self.pts/90000, packet.is_keyframe, mode == 'rendered' and item[4])
        return result

    def close(self):
        self.mux.close()
