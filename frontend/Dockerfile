# ==============================================================================
# StudyMate AI Frontend — Multi-stage Production Dockerfile (Nginx Unprivileged)
# ==============================================================================
FROM node:22.12.0-alpine AS builder

WORKDIR /app

COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci --no-audit --no-fund

COPY frontend/ .
RUN npm run build

# ------------------------------------------------------------------------------
# Runtime Stage (Non-root Nginx)
# ------------------------------------------------------------------------------
FROM nginxinc/nginx-unprivileged:1.27.3-alpine AS runtime

COPY frontend/nginx.conf /etc/nginx/conf.d/default.conf
COPY --from=builder /app/dist /usr/share/nginx/html

EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD wget -qO- http://127.0.0.1:8080/healthz >/dev/null 2>&1 || exit 1
