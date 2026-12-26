# AURORA frontend (Next.js 15). Build context = ./frontend:  docker build -t aurora/frontend:dev frontend
# Base image pinned by digest; override with --build-arg NODE_IMAGE=...
ARG NODE_IMAGE=mirror.gcr.io/library/node:20-alpine@sha256:fb4cd12c85ee03686f6af5362a0b0d56d50c58a04632e6c0fb8363f609372293

FROM ${NODE_IMAGE} AS deps
WORKDIR /app
COPY package.json package-lock.json ./
# npm skips an optional dependency whose download fails (no error), and next build then tries to fetch the SWC
# compiler itself at build time. Fail here instead if no platform SWC binary was installed.
RUN npm ci --no-audit --no-fund \
 && ls node_modules/@next | grep -q '^swc-' || { echo 'no @next/swc-* platform package installed (download failed?)' >&2; exit 1; }

FROM ${NODE_IMAGE} AS builder
WORKDIR /app
ENV NEXT_TELEMETRY_DISABLED=1 NEXT_OUTPUT_STANDALONE=1
COPY --from=deps /app/node_modules ./node_modules
COPY . .
ARG NEXT_PUBLIC_API_URL=http://localhost:8000
ENV NEXT_PUBLIC_API_URL=$NEXT_PUBLIC_API_URL
# next.config.mjs evaluates the /backend-proxy rewrite at BUILD time: inside a container the default (127.0.0.1:8000) is the
# container itself, so the compose build passes --build-arg BACKEND_INTERNAL_URL=http://backend:8000 (not a secret).
ARG BACKEND_INTERNAL_URL=
ENV BACKEND_INTERNAL_URL=$BACKEND_INTERNAL_URL
RUN npm run build

FROM ${NODE_IMAGE} AS runner
WORKDIR /app
ENV NODE_ENV=production NEXT_TELEMETRY_DISABLED=1 HOSTNAME=0.0.0.0 PORT=3000
# The runtime is `node server.js` only: drop the npm/corepack bundled with the base image (39 of the HIGH/CRITICAL
# findings of the Phase 7 scan were in their vendored dependencies, e.g. cross-spawn, tar).
RUN addgroup -S app && adduser -S app -G app \
 && rm -rf /usr/local/lib/node_modules/npm /usr/local/lib/node_modules/corepack \
           /usr/local/bin/npm /usr/local/bin/npx /usr/local/bin/corepack
# Next "standalone" output: the traced server plus only the production modules it needs (no dev dependencies, no sources).
COPY --from=builder --chown=app:app /app/.next/standalone ./
COPY --from=builder --chown=app:app /app/.next/static ./.next/static
COPY --from=builder --chown=app:app /app/public ./public
USER app
EXPOSE 3000
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=5 \
  CMD node -e "fetch('http://127.0.0.1:3000').then(r=>{if(!r.ok)process.exit(1)}).catch(()=>process.exit(1))"
CMD ["node", "server.js"]
