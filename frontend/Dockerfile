# Build the SPA, then serve it with nginx, which also proxies the API to the
# backend (same origin -- the TSDB viewer's iframe + cookie need that). Built on
# a laptop and imported to the air-gapped node like the backend image; the final
# image is self-contained (no Node at runtime).
ARG NODE_IMAGE=node:22-alpine
ARG NGINX_IMAGE=nginx:1.27.3-alpine
FROM ${NODE_IMAGE} AS build
ARG NPM_REGISTRY=
WORKDIR /app
COPY package.json package-lock.json ./
RUN if [ -n "$NPM_REGISTRY" ]; then npm ci --registry "$NPM_REGISTRY" --replace-registry-host=always; else npm ci; fi
COPY . .
RUN npm run build

FROM ${NGINX_IMAGE}
# Our server block (SPA routing + /api proxy) replaces the default site.
COPY nginx.conf /etc/nginx/conf.d/default.conf
COPY --from=build /app/dist /usr/share/nginx/html
EXPOSE 80
