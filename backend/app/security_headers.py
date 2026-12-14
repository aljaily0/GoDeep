"""Baseline browser security headers for API responses."""


class SecurityHeadersMiddleware:
    def __init__(self, app, *, production: bool = False):
        self.app = app
        self.production = production

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_headers(message):
            if message.get("type") == "http.response.start":
                headers = list(message.get("headers", []))
                existing = {key.lower() for key, _ in headers}
                defaults = [
                    (b"x-content-type-options", b"nosniff"),
                    (b"x-frame-options", b"DENY"),
                    (b"referrer-policy", b"strict-origin-when-cross-origin"),
                    (b"permissions-policy", b"camera=(), microphone=(), geolocation=()"),
                    (b"content-security-policy", b"default-src 'self'; object-src 'none'; base-uri 'self'; frame-ancestors 'none'"),
                    (b"cross-origin-resource-policy", b"same-site"),
                ]
                if self.production:
                    defaults.append((b"strict-transport-security", b"max-age=31536000; includeSubDomains"))
                for key, value in defaults:
                    if key not in existing:
                        headers.append((key, value))
                message["headers"] = headers
            await send(message)

        await self.app(scope, receive, send_with_headers)
