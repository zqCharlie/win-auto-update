import os
import sys
import unittest
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT / "updater") not in sys.path:
    sys.path.insert(0, str(_ROOT / "updater"))

import app_updater as au


class Ed25519Tests(unittest.TestCase):
    def test_rfc8032_vector_1(self):
        seed = bytes.fromhex("9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60")
        pub = bytes.fromhex("d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a")
        sig = bytes.fromhex(
            "e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e06522490155"
            "5fb8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b"
        )
        self.assertEqual(au.ed25519_publickey(seed), pub)
        self.assertEqual(au.ed25519_sign(seed, b""), sig)
        self.assertTrue(au.ed25519_verify(pub, b"", sig))
        self.assertFalse(au.ed25519_verify(pub, b"x", sig))
        bad = bytearray(sig)
        bad[0] ^= 1
        self.assertFalse(au.ed25519_verify(pub, b"", bytes(bad)))

    def test_rfc8032_vector_2(self):
        seed = bytes.fromhex("4ccd089b28ff96da9db6c346ec114e0f5b8a319f35aba624da8cf6ed4fb8a6fb")
        pub = bytes.fromhex("3d4017c3e843895a92b70aa74d1b7ebc9c982ccf2ec4968cc0cd55f12af4660c")
        msg = bytes.fromhex("72")
        sig = bytes.fromhex(
            "92a009a9f0d4cab8720e820b5f642540a2b27b5416503f8fb3762223ebdb69da"
            "085ac1e43e15996e458f3613d0f11d8c387b2eaeb4302aeeb00d291612bb0c00"
        )
        self.assertEqual(au.ed25519_publickey(seed), pub)
        self.assertEqual(au.ed25519_sign(seed, msg), sig)
        self.assertTrue(au.ed25519_verify(pub, msg, sig))

    def test_random_roundtrip_and_keyid(self):
        seed = os.urandom(32)
        pub = au.ed25519_publickey(seed)
        msg = os.urandom(100)
        sig = au.ed25519_sign(seed, msg)
        self.assertTrue(au.ed25519_verify(pub, msg, sig))
        self.assertFalse(au.ed25519_verify(pub, msg + b"x", sig))
        other = au.ed25519_publickey(os.urandom(32))
        self.assertFalse(au.ed25519_verify(other, msg, sig))
        self.assertEqual(len(au.public_key_id(pub)), 16)

    def test_low_order_public_keys_rejected(self):
        identity = b"\x01" + b"\x00" * 31
        self.assertTrue(au._ed_public_key_is_small_order(identity))
        self.assertFalse(au.ed25519_verify(identity, b"x", identity + b"\x00" * 32))

    def test_cross_check_with_cryptography_if_available(self):
        try:
            from cryptography.hazmat.primitives import serialization
            from cryptography.hazmat.primitives.asymmetric.ed25519 import (
                Ed25519PrivateKey,
            )
        except Exception:
            self.skipTest("cryptography 未安装")
        seed = os.urandom(32)
        msg = b"hello cross check"
        ref_priv = Ed25519PrivateKey.from_private_bytes(seed)
        ref_pub = ref_priv.public_key().public_bytes(
            serialization.Encoding.Raw, serialization.PublicFormat.Raw
        )
        self.assertEqual(au.ed25519_publickey(seed), ref_pub)
        ref_sig = ref_priv.sign(msg)
        self.assertTrue(au.ed25519_verify(ref_pub, msg, ref_sig))
        our_sig = au.ed25519_sign(seed, msg)
        ref_priv.public_key().verify(our_sig, msg)


if __name__ == "__main__":
    unittest.main()