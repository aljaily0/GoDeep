import jwt
from app.config import settings
from app.security import make_token


def test_access_tokens_have_distinct_jti():
    first = jwt.decode(make_token(123), settings.jwt_secret, algorithms=[settings.jwt_algorithm])
    second = jwt.decode(make_token(123), settings.jwt_secret, algorithms=[settings.jwt_algorithm])
    assert first["sub"] == "123"
    assert first["jti"]
    assert first["jti"] != second["jti"]
    assert first["exp"] > first["iat"]
