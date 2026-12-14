import asyncio

from app.security_headers import SecurityHeadersMiddleware


def run_asgi(app):
    messages = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        messages.append(message)

    asyncio.run(app({"type": "http", "method": "GET", "path": "/"}, receive, send))
    return messages


def endpoint_with_headers(headers=None):
    async def endpoint(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": headers or []})
        await send({"type": "http.response.body", "body": b"ok"})
    return endpoint


def test_security_headers_added():
    messages = run_asgi(SecurityHeadersMiddleware(endpoint_with_headers()))
    headers = dict(messages[0]["headers"])
    assert headers[b"x-content-type-options"] == b"nosniff"
    assert headers[b"x-frame-options"] == b"DENY"
    assert headers[b"content-security-policy"].startswith(b"default-src 'self'")


def test_hsts_only_in_production():
    messages = run_asgi(SecurityHeadersMiddleware(endpoint_with_headers(), production=True))
    assert b"strict-transport-security" in dict(messages[0]["headers"])


def test_existing_header_is_not_overwritten():
    messages = run_asgi(SecurityHeadersMiddleware(
        endpoint_with_headers([(b"x-frame-options", b"SAMEORIGIN")])
    ))
    assert dict(messages[0]["headers"])[b"x-frame-options"] == b"SAMEORIGIN"
