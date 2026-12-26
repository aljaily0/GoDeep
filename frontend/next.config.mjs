/**
 * The Enterprise Command Center calls the backend through a same-origin path (/backend-proxy) so that the
 * Idempotency-Key request header and X-Correlation-ID response header are not blocked by CORS (the backend CORS
 * config currently allows only Authorization and Content-Type). Set BACKEND_INTERNAL_URL (server-side, not secret)
 * to the backend origin; defaults to local dev. Set NEXT_PUBLIC_ENTERPRISE_API_BASE to bypass the proxy.
 */
const backend = (process.env.BACKEND_INTERNAL_URL || process.env.NEXT_PUBLIC_API_URL || "http://127.0.0.1:8000").replace(/\/$/, "");
const nextConfig = {
  // Container build only (frontend/Dockerfile sets NEXT_OUTPUT_STANDALONE=1); `next dev` / `next start` are unchanged.
  ...(process.env.NEXT_OUTPUT_STANDALONE === "1" ? { output: "standalone" } : {}),
  async rewrites() {
    return [{ source: "/backend-proxy/:path*", destination: `${backend}/:path*` }];
  },
};
export default nextConfig;
