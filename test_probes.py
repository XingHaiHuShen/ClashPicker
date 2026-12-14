"""Exercise the HTTP parser and policy without reaching a live proxy."""

import hashlib
import http.client
import io
import ssl
import struct
import unittest
import zlib
from unittest.mock import Mock, patch

import probes as p


def png():
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">2I5B", 1, 1, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(b"\0\x23\x45\x67")) + chunk(b"IEND", b""))


def avatar(data=None):
    return response(data=png() if data is None else data, headers="Content-Type: image/png\r\n")


def badge(label="3"):
    data = f'<svg xmlns="http://www.w3.org/2000/svg"><text>{label}</text></svg>'
    return response(data=data.encode(), headers="Content-Type: image/svg+xml; charset=UTF-8\r\n")


def response(code=200, data=b"", headers="", length=None):
    wire = (f"HTTP/1.1 {code} test\r\n{headers}"
            f"Content-Length: {len(data) if length is None else length}\r\n\r\n")
    stream = Mock()
    stream.makefile.return_value = io.BytesIO(wire.encode() + data)
    reply = http.client.HTTPResponse(stream)
    reply.begin()
    return reply


class ProbeTests(unittest.TestCase):
    def setUp(self):
        self.connect = self.enterContext(patch.object(http.client, "HTTPConnection"))
        self.context = self.enterContext(patch.object(p, "_tls_context")).return_value
        self.conn = self.connect.return_value
        self.tls = self.context.wrap_socket.return_value
        self.tls.getsockname.return_value = ("127.0.0.1", 40001)

    def check(self, *replies, url="https://example.org/check", expected="200", **kwargs):
        iterator = iter(replies)

        def receive():
            reply = next(iterator)
            if reply.will_close:
                self.conn.sock = None
            return reply

        self.conn.getresponse.side_effect = receive
        return p.probe(9876, url, expected, 6, **kwargs)

    def test_status_syntax(self):
        for expected in ("", "*", "200/204", "403,200-205", 204, [200, 204]):
            self.assertTrue(p.matches(204, expected))
        self.assertFalse(p.matches(404, "200/302/500-503"))

    def test_204_is_head_only_and_uses_local_proxy(self):
        got = self.check(response(204), expected="204", deep=True)
        self.assertTrue(got.ok)
        self.assertIsNone(got.reused)
        self.assertIsNotNone(got.primary_ms)
        self.assertEqual(self.connect.call_args.args, ("127.0.0.1", 9876))
        self.conn.set_tunnel.assert_called_once_with("example.org", 443)
        self.assertEqual(self.context.wrap_socket.call_args.kwargs["server_hostname"], "example.org")
        self.assertEqual(self.conn.request.call_args.args[0], "HEAD")

    def test_login_redirect_is_not_followed(self):
        reply = response(302, headers="Location: https://example.com/login\r\n")
        self.assertTrue(self.check(reply, expected="200/302").ok)
        self.assertEqual(self.connect.call_count, 1)
        self.assertEqual(self.check(response(403)).reason, "status")

    def test_only_session_endpoint_needs_json(self):
        url = "https://chatgpt.com/api/auth/session"
        valid = response(data=b"{}", headers="Content-Type: application/json; charset=utf-8\r\n")
        self.assertTrue(self.check(valid, url=url).ok)
        self.assertEqual(self.conn.request.call_args.args[0], "GET")
        self.assertFalse(self.check(response(data=b"<html>"), url=url).ok)
        invalid = response(data=b"{", headers="Content-Type: application/json\r\n")
        self.assertEqual(self.check(invalid, url=url).reason, "session")
        self.assertTrue(self.check(response(), url="https://example.org/api/login").ok)

    def test_github_hash_and_redirect_safety(self):
        url = "https://github.com/robots.txt"
        raw = response(302, headers=f"Location: {p._RAW}\r\n")
        image = b"small-image"
        with patch.dict(p._IMAGE, sha256=hashlib.sha256(image).hexdigest()):
            result = self.check(response(), avatar(), avatar(), badge(), raw, response(data=image), url=url)
            self.assertTrue(result.ok)
            self.assertEqual(list(result.resource_ms), ["avatar", "badge", "raw"])
            self.assertGreater(result.size, len(image))
            self.assertEqual([call.args[0] for call in self.conn.set_tunnel.call_args_list],
                             ["github.com", "avatars.githubusercontent.com", "camo.githubusercontent.com",
                              "github.com", "raw.githubusercontent.com"])
            self.assertIn("s=32", self.conn.request.call_args_list[1].args[1])
            self.assertIn("s=64", self.conn.request.call_args_list[2].args[1])
            self.assertEqual(self.check(response(), avatar(), avatar(), badge(), response(data=b"bad"),
                                        url=url).detail, "raw-integrity-200")
        unsafe = response(302, headers="Location: https://unexpected.example/test\r\n")
        got = self.check(response(), avatar(), avatar(), badge(), unsafe, url=url)
        self.assertEqual(got.reason, "redirect")

    def test_icon_round_checks_mutable_images_without_fetching_raw(self):
        url = "https://github.com/robots.txt"
        for label in ("5", "6"):
            got = self.check(response(), avatar(), badge(label), url=url, quick=True)
            self.assertTrue(got.ok)
            self.assertEqual(list(got.resource_ms), ["avatar", "badge"])
        self.assertEqual(self.connect.call_count, 6)
        self.assertIn("s=32", self.conn.request.call_args_list[1].args[1])
        self.assertLess(p.estimate(url, quick=True), p.estimate(url))
        self.assertGreater(p.estimate(url, quick=True), got.size)

    def test_raw_sample_uses_the_same_small_limit_for_reading_and_budgeting(self):
        url = "https://github.com/robots.txt"
        self.assertEqual(p._IMAGE["size"], 5911)
        self.assertEqual(p.estimate(url) - p.estimate(url, quick=True),
                         16384 + p._ICON_LIMIT + 32768 + p._IMAGE["size"])
        redirect = response(302, headers=f"Location: {p._RAW}\r\n")
        oversized = response(length=p._IMAGE["size"] + 1)
        got = self.check(response(), avatar(), avatar(), badge(), redirect, oversized, url=url)
        self.assertEqual(got.detail, "raw-limit-200")
        self.assertTrue(p._RAW.endswith("/tmpl.png"))

    def test_avatar_needs_complete_png_and_correct_mime(self):
        url = "https://github.com/robots.txt"
        image = png()
        for bad in (avatar(b"<html>"), avatar(image[:-1]), avatar(image + b"x"),
                    avatar(image[:40] + b"!" + image[41:]),
                    response(data=image, headers="Content-Type: text/plain\r\n")):
            result = self.check(response(), bad, url=url)
            self.assertFalse(result.ok)
            self.assertEqual(result.detail, "avatar-integrity-200")
        oversized = response(length=p._ICON_LIMIT + 1)
        self.assertEqual(self.check(response(), oversized, url=url).detail, "avatar-limit-200")

    def test_avatar_sizes_share_the_first_url_and_reopen_on_server_close(self):
        url = "https://github.com/"
        self.check(response(), response(503), url=url, quick=True)
        small = self.conn.request.call_args.args[1]
        closed = response(data=png(), headers="Content-Type: image/png\r\nConnection: close\r\n")
        r = self.check(response(), closed, response(503), url=url)
        self.assertEqual(self.conn.request.call_args_list[-2].args[1], small)
        self.assertIn("s=64", self.conn.request.call_args.args[1])
        self.assertEqual(self.connect.call_count, 5)
        self.assertEqual(r.detail, "avatar-status-503")

    def test_badge_rejects_wrong_content_and_rate_limit(self):
        url = "https://github.com/"
        for body in (b"<svg", b"<html>oops</html>", b'<!DOCTYPE svg><svg/>', b"<svg/>"):
            bad = response(data=body, headers="Content-Type: image/svg+xml\r\n")
            result = self.check(response(), avatar(), avatar(), bad, url=url)
            self.assertEqual(result.detail, "badge-integrity-200")
        limited = self.check(response(), avatar(), avatar(), response(429), url=url)
        self.assertEqual(limited.status, 200)
        self.assertEqual(limited.detail, "badge-status-429")

    def test_primary_status_does_not_bypass_github_images(self):
        got = self.check(response(302), response(403), url="https://github.com/", expected="200/302")
        self.assertEqual(got.detail, "avatar-status-403")

    def test_avatar_and_badge_require_the_selected_route(self):
        for extra, stage in (([], "avatar"), ([avatar(), avatar()], "badge")):
            route = Mock(side_effect=[True] * (2 if extra else 1) + [False])
            got = self.check(response(), *extra, url="https://github.com/", route=route)
            self.assertFalse(got.ok)
            self.assertEqual(got.detail, stage + "-route")
            self.assertFalse(got.route_ok)

    def test_incomplete_and_large_downloads(self):
        extra = {"example.org": {"url": "https://cdn.example.org/x", "sha256": "a" * 64}}
        for length, reason in ((100, "incomplete"), (2000000, "limit")):
            got = self.check(response(), response(data=b"short", length=length), extras=extra)
            self.assertEqual(got.reason, reason)

    def test_untrusted_tls_and_wrong_route(self):
        self.tls.do_handshake.side_effect = ssl.SSLCertVerificationError("private detail")
        self.assertEqual(self.check().reason, "tls")
        self.tls.do_handshake.side_effect = None
        route = Mock(return_value=False)
        self.assertEqual(self.check(route=route).reason, "route")
        route.assert_called_once_with(40001, "example.org")
        self.conn.request.assert_not_called()

    def test_github_requires_raw_route_too(self):
        redirect = response(302, headers=f"Location: {p._RAW}\r\n")
        route = Mock(side_effect=[True, True, True, True, False])
        got = self.check(response(), avatar(), avatar(), badge(), redirect,
                         url="https://github.com/robots.txt", route=route)
        self.assertEqual(got.reason, "route")
        self.assertEqual(route.call_args.args[1], "raw.githubusercontent.com")

    @patch("probes.time.sleep")
    def test_reuse_without_reconnect(self, sleep):
        result = self.check(*(response() for _ in range(1+p._PULSES)), deep=True)
        self.assertTrue(result.ok and result.reused)
        self.assertEqual(sleep.call_count, p._PULSES)
        self.assertEqual(self.connect.call_count, 1)
        self.assertEqual(self.conn.request.call_count, 1+p._PULSES)
        self.assertIsNone(self.check(response(headers="Connection: close\r\n"), deep=True).reused)

    @patch("probes.time.sleep")
    def test_reuse_failure(self, sleep):
        self.conn.getresponse.side_effect = [response(), http.client.RemoteDisconnected()]
        result = p.probe(9876, "https://example.org/check", "200", 6, deep=True)
        self.assertFalse(result.ok)
        self.assertIs(result.reused, False)
        self.assertEqual(self.connect.call_count, 1)

    def test_timeout_and_privacy(self):
        self.conn.connect.side_effect = TimeoutError("REDACT_ME")
        result = self.check(url="https://example.org/test?sample=REDACT_ME")
        self.assertEqual(result.reason, "timeout")
        self.assertNotIn("REDACT_ME", repr(result))
        self.assertGreater(p.estimate("https://github.com/"), p._IMAGE["size"])
