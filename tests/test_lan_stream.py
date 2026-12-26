"""Exercise the actual browser decoder, audio, multiple viewers and port release."""
from pathlib import Path
import socket
import sys
import threading
import time
import unittest

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from lan_stream import LanStream


class BrowserStreamTest(unittest.TestCase):
    def test_smooth_avc_browser(self):
        try:
            from playwright.sync_api import sync_playwright
            from lan_avc import AvcStream
            probe = AvcStream()
            probe.close()
        except (ImportError, RuntimeError, OSError, ValueError) as exc:
            self.skipTest(f'Browser / NVENC unavailable: {exc}')
        stream = LanStream('127.0.0.1', 0)
        stop = threading.Event()
        originals = np.full((1080, 1920, 4), 80, np.uint8)
        midpoint = np.full_like(originals, 155)
        def feed():
            start = time.perf_counter()
            n = 0
            while not stop.is_set():
                stamp = start + n/60
                generated = bool(n % 2)
                if not generated:
                    stream.video(originals, 'bgr', stamp)
                stream.rendered_video(midpoint if generated else originals, stamp, generated)
                n += 1
                stop.wait(max(0, start + n/60 - time.perf_counter()))
        stream.start()
        producer = threading.Thread(target=feed)
        producer.start()
        try:
            with sync_playwright() as pw:
                if not Path(pw.chromium.executable_path).is_file():
                    self.skipTest('Install Playwright Chromium to validate playback')
                browser = pw.chromium.launch()
                for _ in range(2):  # Includes a viewer joining between keyframes.
                    page = browser.new_page()
                    page.goto(stream.url + '?quality=smooth')
                    page.wait_for_function('video.videoWidth === 1920 && video.videoHeight === 1080 && painted >= 30')
                    self.assertFalse(page.evaluate('avcFailed'))
                self.assertGreater(stream.output_rates['avc'][1], 0)
                browser.close()
        finally:
            stop.set()
            producer.join()
            stream.stop()

    def test_live_audio_video(self):
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            self.skipTest('Playwright is needed for browser playback validation')
        stream = LanStream('127.0.0.1', 0)
        stop = threading.Event()
        green = np.full((2160, 3840, 3), (0, 196, 0), np.uint8)
        pcm = np.full((960, 2), .1, np.float32)
        def feed():
            while not stop.wait(.02):
                stream.video(green, 'bgr', time.perf_counter())
                stream.sound(pcm)
        stream.start()
        producer = threading.Thread(target=feed)
        producer.start()
        try:
            with sync_playwright() as pw:
                if not Path(pw.chromium.executable_path).is_file():
                    self.skipTest('Install Playwright Chromium to validate playback')
                browser = pw.chromium.launch()
                pages = [browser.new_page(viewport={'width': 1280, 'height': 720},
                                          screen={'width': 1920, 'height': 1080}) for _ in range(2)]
                for page in pages:
                    page.add_init_script("Object.defineProperty(window,'MediaSource',{value:undefined})")
                    page.goto(stream.url)
                    page.wait_for_function('painted >= 5')
                    self.assertGreater(page.evaluate('ctx.getImageData(150,90,1,1).data[1]'), 175)
                self.assertEqual(stream.viewers, 2)
                self.assertEqual(pages[0].evaluate('[canvas.width,canvas.height]'), [1920, 1080])
                pages[1].select_option('#quality', '2160')
                pages[1].wait_for_function('canvas.height === 2160')
                self.assertEqual(pages[1].evaluate('[canvas.width,canvas.height]'), [3840, 2160])
                # A constrained decoder should fall back while the other viewer stays at 4K.
                pages[0].evaluate("""() => {
                    const decode = window.createImageBitmap.bind(window);
                    window.createImageBitmap = async (...args) => {
                        await new Promise(resolve => setTimeout(resolve, 60));
                        return decode(...args);
                    };
                }""")
                pages[0].wait_for_function("quality.value === 'auto' && canvas.height === 720", timeout=14000)
                for h in (720, 1080, 1440):
                    pages[0].select_option('#quality', str(h))
                    pages[0].wait_for_function('h => canvas.height === h', arg=h)
                self.assertEqual(pages[1].evaluate('canvas.height'), 2160)
                for width, height in [(320,640), (390,760), (844,390), (1280,720)]:
                    pages[0].set_viewport_size(dict(width=width,height=height))
                    self.assertLessEqual(pages[0].evaluate('document.documentElement.scrollWidth'), width)
                    self.assertTrue(pages[0].locator('#waiting').is_hidden())
                pages[0].click('#full')
                pages[0].wait_for_function("getComputedStyle(document.querySelector('footer')).display === 'none'")
                pages[0].click('canvas')
                pages[0].wait_for_function("getComputedStyle(document.querySelector('footer')).display !== 'none'")
                pages[0].click('#sound')
                pages[0].wait_for_function('audioBlocks >= 5')
                self.assertEqual(pages[0].locator('#sound').get_attribute('aria-pressed'), 'true')
                pages[0].close()
                pages[1].wait_for_function('painted >= 15')
                self.assertEqual(stream.viewers, 1)
                stream.stop()
                pages[1].wait_for_function('socket.readyState === WebSocket.CLOSED')
                browser.close()
        finally:
            stop.set()
            producer.join()
            stream.stop()
        with socket.socket() as probe:
            probe.bind(('127.0.0.1', stream.port))


if __name__ == '__main__':
    unittest.main()
