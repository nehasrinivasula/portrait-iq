# Build the SPA, then serve it with nginx, which also proxies the API to the
# backend (same origin -- the TSDB viewer's iframe + cookie need that). Built on
# a laptop and imported to the air-gapped node like the backend image; the final
# image is self-contained (no Node at runtime).
FROM node:22-alpine AS build
WORKDIR /app
COPY package.json package-lock.json ./
RUN npm ci
COPY . .
RUN npm run build

FROM nginx:1.27.3-alpine
# Our server block (SPA routing + /api proxy) replaces the default site.
COPY nginx.conf /etc/nginx/conf.d/default.conf
COPY --from=build /app/dist /usr/share/nginx/html
EXPOSE 80
