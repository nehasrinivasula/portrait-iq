# Portrait IQ backend image (SCRUM-86).
#
# Ubuntu 22.04 base, per the requirements doc's standard-image rule.
# Build it with `make image` from the repo root, which sets --platform to the
# MiniEdge's CPU type. A plain `docker build` on an Apple-silicon Mac produces
# an arm64 image that will not start on an x86 node.
#
# No secrets are baked in: they are mounted at runtime from a Kubernetes
# Secret (see deploy/k8s/deployment.yaml and backend/SECRETS.md).
ARG UBUNTU_IMAGE=ubuntu:22.04
FROM ${UBUNTU_IMAGE}

# Set both mirrors for an offline build on a network with internal package
# services. The default build retains the normal public package sources.
ARG APT_MIRROR=
ARG PIP_INDEX_URL=

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

# tshark/editcap read and trim captures for the tshark plugin (SCRUM-39).
# openssh-client runs the firewall tool's read-only `firewall-cmd` over SSH (SCRUM-126).
# No setuid dumpcap: the backend never captures itself.
RUN echo "wireshark-common wireshark-common/install-setuid boolean false" | debconf-set-selections \
    && if [ -n "$APT_MIRROR" ]; then \
         . /etc/os-release && suite="${VERSION_CODENAME:-}" && test -n "$suite" && \
         rm -f /etc/apt/sources.list.d/*.list /etc/apt/sources.list.d/*.sources && \
         printf 'deb %s %s main restricted universe multiverse\ndeb %s %s-updates main restricted universe multiverse\ndeb %s %s-security main restricted universe multiverse\n' \
           "$APT_MIRROR" "$suite" "$APT_MIRROR" "$suite" "$APT_MIRROR" "$suite" > /etc/apt/sources.list; \
       fi \
    && apt-get update \
    && apt-get install -y --no-install-recommends python3 python3-venv ca-certificates \
       tshark openssh-client \
    && rm -rf /var/lib/apt/lists/*

RUN python3 -m venv /opt/venv
ENV PATH=/opt/venv/bin:$PATH

WORKDIR /app
COPY requirements.txt .
RUN if [ -n "$PIP_INDEX_URL" ]; then \
      if [ "${PIP_INDEX_URL#http://}" != "$PIP_INDEX_URL" ]; then \
        PIP_HOST=$(python3 -c 'import sys; from urllib.parse import urlparse; print(urlparse(sys.argv[1]).hostname or "")' "$PIP_INDEX_URL"); \
        pip --isolated install --no-cache-dir --trusted-host "$PIP_HOST" --index-url "$PIP_INDEX_URL" -r requirements.txt; \
      else \
        pip --isolated install --no-cache-dir --index-url "$PIP_INDEX_URL" -r requirements.txt; \
      fi; \
    else pip install --no-cache-dir -r requirements.txt; fi

COPY app ./app

# Non-root user; /data is the mount point for the database volume.
RUN groupadd --system --gid 10001 app \
    && useradd --system --uid 10001 --gid app --no-create-home app \
    && mkdir /data && chown app:app /data
USER 10001

ENV DATABASE_URL=sqlite:////data/portrait_iq.db
EXPOSE 8000
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
