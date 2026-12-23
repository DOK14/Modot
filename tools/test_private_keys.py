import tempfile
import unittest
from pathlib import Path

from loop import private_keys as keys
from loop.provider import Msg


class PrivateKeys(unittest.TestCase):
    def test_same_bytes_for_fragmented_and_buffered_outputs(self):
        for label in ("OPENSSH PRIVATE KEY", "RSA PRIVATE KEY", "ENCRYPTED PRIVATE KEY", "PGP PRIVATE KEY BLOCK"):
            secret = "-----BEGIN " + label + "-----\nfake-secret\n-----END " + label + "-----"
            value = "中文\n" + secret + " after\n" + secret + "\nssh-ed25519 public"
            expected = "中文\n" + keys.MASK + " after\n" + keys.MASK + "\nssh-ed25519 public"
            f = keys.PrivateKeyFilter()
            self.assertEqual("".join(f.feed(c) for c in value) + f.finish(), expected)
            self.assertEqual(keys.text(value), expected)

    def test_unclosed_secret_stays_hidden_on_interrupt(self):
        f = keys.PrivateKeyFilter()
        self.assertEqual(f.feed("prefix-----BEGIN PRIVATE KEY-----\nfake body"), "prefix" + keys.MASK)
        self.assertEqual(f.feed("\n-----END PRI"), "")
        self.assertEqual(f.finish(), "")
        self.assertEqual(keys.text("b3BlbnNzaC1rZXktdjEAAABBB!done"), keys.MASK + "!done")

    def test_old_message_and_large_live_page(self):
        value = "-----BEGIN OPENSSH PRIVATE KEY-----\n" + ("secret-line\n" * 14000) + "-----END OPENSSH PRIVATE KEY-----\n尾"
        self.assertEqual(Msg.load({"role":"assistant", "content":value}).content, keys.MASK + "\n尾")
        with tempfile.TemporaryDirectory() as base:
            path = Path(base) / "stream.txt"
            path.write_bytes(value.encode("utf8"))
            self.assertEqual(keys.live_tail(path), (keys.MASK + "\n尾", True))
            self.assertIn("secret-line", path.read_text(encoding="utf8"))
            path.write_bytes(value.replace("\n", "\r\n").encode("utf8"))
            self.assertEqual(keys.live_tail(path), (keys.MASK + "\r\n尾", True))
