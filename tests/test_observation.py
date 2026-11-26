from urllib.error import HTTPError
from urllib.request import Request, urlopen
import unittest

from eu4_test.observation import Frame, WatchServer


class ReadOnlyWatchTest(unittest.TestCase):
    def test_latest_image_and_read_only_loopback(self):
        watch = WatchServer()
        self.addCleanup(watch.close)
        self.assertFalse(watch.wants_frame())
        frame_url = watch.url + "frame.png"
        with self.assertRaises(HTTPError) as caught:
            urlopen(frame_url, timeout=2)
        self.assertEqual(caught.exception.code, 503)
        self.assertTrue(watch.wants_frame())
        first = bytes.fromhex("89504e470d0a1a0a") + b"first"
        last = bytes.fromhex("89504e470d0a1a0a") + b"last"
        watch.publish(Frame(first, "1445.2.1"))
        watch.publish(Frame(last, "1445.2.2"))
        with urlopen(frame_url, timeout=2) as response:
            self.assertEqual(response.read(), last)
            self.assertEqual(response.headers["X-Frame-Sequence"], "2")
            self.assertEqual(response.headers["X-Game-Date"], "1445.2.2")
        requests = ((Request(frame_url, method="POST"), 405),
                    (Request(frame_url, headers={"Host": "elsewhere.invalid"}), 403))
        for request, status in requests:
            with self.assertRaises(HTTPError) as caught:
                urlopen(request, timeout=2)
            self.assertEqual(caught.exception.code, status)
