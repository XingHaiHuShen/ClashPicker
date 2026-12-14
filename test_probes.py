"""Exercise the HTTP parser and policy without reaching a live proxy."""

import hashlib
import http.client
import io
import ssl
import unittest
from unittest.mock import Mock, patch

import probes as p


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
            result = self.check(response(), raw, response(data=image), url=url)
            self.assertTrue(result.ok)
            self.assertGreater(result.size, len(image))
            self.assertEqual(self.check(response(), response(data=b"bad"), url=url).reason, "integrity")
        unsafe = response(302, headers="Location: https://unexpected.example/test\r\n")
        self.assertEqual(self.check(response(), unsafe, url=url).reason, "redirect")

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
        route = Mock(side_effect=[True, True, False])
        got = self.check(response(), redirect, url="https://github.com/robots.txt", route=route)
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
        self.assertGreater(p.estimate("https://github.com/"), 90815)
