"""图片输入离线回归；素材合成，HTTP/DNS 全部 Mock。"""
import base64
import io
import json
import socket
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from PIL import Image
from seedance_tester import image_inputs as inputs


def encoded(fmt="PNG"):
    out = io.BytesIO()
    Image.new("RGB", (32, 24), (10, 80, 150)).save(out, format=fmt)
    return out.getvalue()


def response(data=b"", status=200, headers=None, chunks=None):
    result = MagicMock()
    result.__enter__.return_value = result
    result.status_code = status
    result.headers = headers or {}
    result.iter_content.return_value = chunks if chunks is not None else [data]
    return result


class ImageInputTests(unittest.TestCase):
    def test_original_bytes_mime_digest_and_private_repr(self):
        for fmt, mime in (("PNG", "image/png"), ("JPEG", "image/jpeg")):
            with self.subTest(fmt=fmt):
                data = encoded(fmt)
                image = inputs.image_from_bytes(data, "https://example.test/?secret=canary")
                self.assertEqual(image.mime, mime)
                self.assertEqual(base64.b64decode(image.data_url().split(",", 1)[1]), data)
                self.assertEqual(image.safe_metadata()["size_bytes"], len(data))
                self.assertNotIn("canary", repr(image))
                self.assertNotIn("canary", json.dumps(image.safe_metadata()))
                self.assertNotIn(base64.b64encode(data).decode(), repr(image.data_url()))

    def test_invalid_formats_and_limits(self):
        for data in (b"", b"<html>secret</html>", encoded("GIF"), encoded()[:20]):
            with self.subTest(data_length=len(data)):
                with self.assertRaises(inputs.ImageInputError):
                    inputs.image_from_bytes(data)
        with patch.object(inputs, "MAX_IMAGE_BYTES", 10):
            with self.assertRaises(inputs.ImageInputError) as error:
                inputs.image_from_bytes(encoded())
            self.assertEqual(error.exception.reason_code, "image_too_large")
        with patch.object(inputs, "MAX_IMAGE_PIXELS", 4):
            with self.assertRaises(inputs.ImageInputError) as error:
                inputs.image_from_bytes(encoded())
            self.assertEqual(error.exception.reason_code, "image_too_many_pixels")

    def test_chinese_relative_path_and_safe_missing_file(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "测试图片.png").write_bytes(encoded())
            self.assertEqual(inputs.load_local_image("测试图片.png", root).data, encoded())
            with self.assertRaises(inputs.ImageInputError) as error:
                inputs.load_local_image("SECRET-MISSING.png", root)
            self.assertNotIn("SECRET", str(error.exception))
            self.assertNotIn(directory, str(error.exception))

    def test_url_validation_and_private_networks(self):
        for url in ("file:///private", "https://u:p@example.com/x", "https://example.com\\x",
                    "https://example.com:0/x", "https://example.com/\nsecret"):
            with self.subTest(url=url), self.assertRaises(inputs.ImageInputError):
                inputs._checked_url(url, False)
        for ip in ("127.0.0.1", "10.1.2.3", "169.254.169.254", "::1", "fc00::1"):
            addresses = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 443))]
            with self.subTest(ip=ip), patch.object(inputs.socket, "getaddrinfo", return_value=addresses):
                with self.assertRaises(inputs.ImageInputError):
                    inputs._checked_url("https://example.test/photo", False)
                self.assertEqual(inputs._checked_url("https://example.test/photo", True),
                                 "https://example.test/photo")

    def download(self, replies):
        session = MagicMock()
        session.__enter__.return_value = session
        session.get.side_effect = replies
        addresses = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]
        with patch.object(inputs.requests, "Session", return_value=session), \
                patch.object(inputs.socket, "getaddrinfo", return_value=addresses):
            image = inputs.load_url_image("https://example.test/image?secret=canary")
        return image, session

    def test_anonymous_session_and_preserved_bytes(self):
        image, session = self.download([response(encoded())])
        self.assertEqual(image.data, encoded())
        self.assertFalse(session.trust_env)
        self.assertIsNone(session.auth)
        session.headers.clear.assert_called_once()
        session.cookies.clear.assert_called_once()
        self.assertFalse(session.get.call_args.kwargs["allow_redirects"])
        self.assertNotIn("secret", json.dumps(image.safe_metadata()))

    def test_redirects_validate_every_target(self):
        session = MagicMock()
        session.__enter__.return_value = session
        session.get.return_value = response(status=302, headers={"Location": "http://127.0.0.1/x"})
        with patch.object(inputs.requests, "Session", return_value=session), \
                patch.object(inputs.socket, "getaddrinfo", side_effect=[
                    [(2, 1, 6, "", ("93.184.216.34", 443))],
                    [(2, 1, 6, "", ("127.0.0.1", 80))]]):
            with self.assertRaises(inputs.ImageInputError) as error:
                inputs.load_url_image("https://example.test/img")
        self.assertEqual(error.exception.reason_code, "image_url_blocked")
        self.assertEqual(session.get.call_count, 1)

    def test_redirect_limit_http_html_and_stream_limit(self):
        redirect = response(status=302, headers={"Location": "/next"})
        for replies in ([redirect] * 4, [response(status=403)], [response(b"<html>secret</html>")]):
            with self.subTest(), self.assertRaises(inputs.ImageInputError):
                self.download(replies)
        with patch.object(inputs, "MAX_IMAGE_BYTES", 10):
            with self.assertRaises(inputs.ImageInputError):
                self.download([response(chunks=[b"x" * 6, b"y" * 6])])

    def test_demo_is_deterministic_and_local(self):
        with patch.object(inputs.requests, "Session", side_effect=AssertionError("network")):
            self.assertEqual(inputs.demo_image(), inputs.demo_image())


if __name__ == "__main__":
    unittest.main()
