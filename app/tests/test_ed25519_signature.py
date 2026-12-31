import base64

from nacl.signing import SigningKey

from app.auth import generate_ed25519_keypair, verify_ed25519_signature


def test_a_signature_of_a_generated_key_is_checked():
    public_key, private_key = generate_ed25519_keypair()
    signer = SigningKey(base64.b64decode(private_key))
    signature = base64.b64encode(signer.sign(b"message").signature).decode()

    assert verify_ed25519_signature(b"message", signature, public_key)
    assert not verify_ed25519_signature(b"other", signature, public_key)
    assert not verify_ed25519_signature(b"message", "not base64", public_key)
    assert not verify_ed25519_signature(b"message", signature, "AAAA")
