"""Security helpers unit tests."""
import jwt as pyjwt
import pytest
from fastapi import HTTPException

from app.security import create_access_token, decode_access_token, hash_password, verify_password


def test_password_hash_roundtrip():
    hashed = hash_password("correct horse battery staple")
    assert hashed != "correct horse battery staple"
    assert hashed.startswith("$argon2")
    assert verify_password("correct horse battery staple", hashed) is True
    assert verify_password("wrong", hashed) is False
    assert verify_password("anything", "not-a-hash") is False


def test_jwt_roundtrip_and_invalid_tokens():
    token, expires_in = create_access_token("user-123")
    assert expires_in > 0
    assert decode_access_token(token) == "user-123"

    with pytest.raises(HTTPException) as exc:
        decode_access_token("garbage")
    assert exc.value.status_code == 401

    expired = pyjwt.encode({"sub": "user-123", "exp": 1}, "test-secret-key-that-is-long-enough-for-tests", algorithm="HS256")
    with pytest.raises(HTTPException) as exc:
        decode_access_token(expired)
    assert exc.value.status_code == 401

    wrong_secret = pyjwt.encode({"sub": "user-123"}, "another-secret", algorithm="HS256")
    with pytest.raises(HTTPException) as exc:
        decode_access_token(wrong_secret)
    assert exc.value.status_code == 401
