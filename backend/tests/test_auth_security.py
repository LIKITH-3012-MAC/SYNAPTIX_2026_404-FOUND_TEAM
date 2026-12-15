import pytest
from fastapi import HTTPException

from auth import (
    create_access_token,
    create_signup_token,
    decode_token,
    hash_password,
    verify_password,
    verify_auth0_id_token,
)


def test_access_tokens_are_explicitly_typed_and_versioned():
    token = create_access_token("user-1", "citizen", "citizen@example.test", token_version=4)
    claims = decode_token(token)
    assert claims["type"] == "access"
    assert claims["ver"] == 4


def test_signup_token_cannot_be_used_as_access_token():
    claims = decode_token(create_signup_token("citizen@example.test"))
    assert claims["type"] == "signup_verification"
    assert claims["type"] != "access"


def test_bcrypt_hash_round_trip():
    hashed = hash_password("StrongPassword123")
    assert verify_password("StrongPassword123", hashed)
    assert not verify_password("WrongPassword123", hashed)


def test_malformed_password_hash_fails_closed():
    assert verify_password("StrongPassword123", "not-a-bcrypt-hash") is False


def test_passwords_over_bcrypt_byte_limit_fail_closed():
    hashed = hash_password("StrongPassword123")
    assert verify_password("x" * 73, hashed) is False


def test_oauth_fails_closed_when_server_configuration_is_missing(monkeypatch):
    monkeypatch.setenv("AUTH0_DOMAIN", "")
    monkeypatch.setenv("AUTH0_AUDIENCE", "")
    with pytest.raises(HTTPException) as exc:
        verify_auth0_id_token("not-a-real-token")
    assert exc.value.status_code == 503
