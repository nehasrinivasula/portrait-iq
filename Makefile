# Portrait IQ: local development and lab deployment (SCRUM-86).
#
#   make help          list targets
#
# Lab settings (node address, CPU type, namespace...) go in deploy/lab.mk,
# which is gitignored: copy deploy/lab.mk.example and fill it in. Anything can
# also be passed on the command line, e.g. `make deploy NAMESPACE=x`.
#
# Lab targets run commands on the MiniEdge over SSH, as root via sudo, which
# is what the lab notes require before kubectl. You type the SSH password once
# per 10 minutes (the connection is reused); sudo may also ask for it.

-include deploy/lab.mk

# --- Settings -------------------------------------------------------------

PYTHON        ?= python3
VENV          ?= backend/.venv

NODE          ?= gehc@192.168.0.3
REMOTE_SUDO   ?= sudo -i
REMOTE_DIR    ?= /tmp/portrait-iq-deploy

# Unknown until `make api-check` has run on the lab; no guesses here.
PLATFORM      ?=#   linux/amd64 or linux/arm64 (the node's CPU type)
IMPORT_CMD    ?=#   e.g. k3s ctr images import -   (depends on the runtime)
TAG_CMD       ?= k3s ctr images tag --force
IMAGE_ALIAS_PREFIX ?=#  second name for imported images, when the cluster rewrites image names
LOG_EXPORT_NAMESPACE ?=#   namespace of axone-log-export-tcp
LOG_EXPORT_SERVICE ?= axone-log-export-tcp

NAMESPACE     ?= portrait-iq
NODE_PORT     ?= 30080
TSHARK_LIVE_CAPTURE ?= false
GRAFANA_BASE_URL ?=#  in-cluster Grafana for the system-health collector (SCRUM-105); empty = off
PROMETHEUS_TSDB_HOSTPATH ?=#  node path to the Prometheus data dir for the TSDB export (SCRUM-105); empty = off
K8S_DIAGNOSTICS ?= false#  true to turn on Kubernetes diagnostics; make deploy then also applies read-only access to nodes and Portrait's namespace (needs mentor approval)
CORE_DUMPS ?= false#  core dump collection (root pod reading /var/crash and /var/corefiles volumes); needs mentor approval
CMS_BASE_URL ?=#  CMS snap API, e.g. http://axone-compute-management.compute.svc.cluster.local; empty = off
CMS_GENERATE ?= false#  let the app build a snap on the CMS and delete the ones it built after export (writes to a live GE service); needs approval
TSDB_VIEWER ?= false#  true to enable viewing an exported TSDB in Grafana (SCRUM-131); needs `make tool-images`
FIREWALL_SSH_HOST_KEY ?=#  the node's SSH host key line ("ssh-ed25519 AAAA...") so the firewall tool can verify the node (SCRUM-126)
PROMETHEUS_TSDB_URL ?=#  in-cluster Prometheus for the TSDB snapshot admin API (SCRUM-105); needs --web.enable-admin-api
RTI ?= false
RTI_EXPORT ?= false#  true to let the app prepare the RTI tools image for download on demand and remove it again (SCRUM-123); needs mentor approval
RTI_IMAGE ?= docker-axone-all/axone-umf-rtitools:branch-latest
# The web pod serves downloads from this node hostPath; `make rti-tools-image`
# exports the RTI tools image here so FEs can pull it from /downloads (SCRUM-123).
RTI_TOOLS_PATH ?= /opt/portrait-iq-tools
CTR_EXPORT     ?= k3s ctr -n k8s.io images export   # node runtime's "export <file> <ref>"; the images the cluster runs live in the k8s.io namespace
# The -WithWAN QoS carries the umfwan_server_* profiles the collector drives
# over Real-Time WAN. Empty would fall back to the image's default QoS.
RTI_QOS_FILE ?= /opt/axone-tools/qos/MDH-tools-RTIAdminConsole-WithWAN.xml
RTI_PEER ?=
RTI_SECURITY_SECRET ?=
RTI_SDDS_DIR ?= /opt/axone-tools/sdds
LOG_EXPORT_URL ?= http://$(LOG_EXPORT_SERVICE).$(LOG_EXPORT_NAMESPACE).svc.cluster.local:9200
# Namespaces Kubernetes diagnostics reads: ours and Portrait's (LOG_EXPORT_NAMESPACE).
DIAGNOSTICS_NAMESPACES ?= $(NAMESPACE)$(if $(strip $(LOG_EXPORT_NAMESPACE)),$(COMMA)$(strip $(LOG_EXPORT_NAMESPACE)))
COMMA := ,
SECRETS_DIR   ?=#   folder OUTSIDE the repo, one file per secret (backend/SECRETS.md)
API_CHECK_HOUR ?=#  optional, YYYY-MM-DDTHH; default is the last full hour on the node

IMAGE_NAME    ?= portrait-iq
UBUNTU_IMAGE  ?= ubuntu:22.04
APT_MIRROR    ?=
PIP_INDEX_URL ?=
# Offline builds use an approved internal registry and package mirrors. Supply
# a distinct tag when the base image or mirror contents change.
OFFLINE_REGISTRY ?=
OFFLINE_IMAGE_TAG ?=
OFFLINE_FRONTEND_TAG ?=
OFFLINE_NETSHOOT_IMAGE ?=
OFFLINE_TSHARK_IMAGE ?=
OFFLINE_NODE_IMAGE ?=
OFFLINE_NGINX_IMAGE ?=
OFFLINE_NPM_REGISTRY ?=
OFFLINE_PROM_IMAGE ?=
OFFLINE_GRAFANA_IMAGE ?=
OFFLINE_ALLOWED_HOSTS ?=# comma-separated approved internal DNS names for apt/pip/registry
# A content hash of exactly what the backend image is built from (the Dockerfile
# and the files it COPYs: requirements.txt and app/). A changed image gets a new
# tag so `kubectl apply` rolls the pod on its own; an unchanged image keeps its
# tag (no needless churn), and a commit that doesn't touch those inputs -- a
# frontend/docs change, or an edit to backend/tests/ -- never forces a rollout.
# See deploy/scripts/image-tag.sh; tested in backend/tests/test_image_tag.py.
TAG           := $(shell deploy/scripts/image-tag.sh backend)
# The web (nginx SPA) image is tagged from the frontend's own content, so a
# frontend-only change rolls the web pod but not the backend (and vice versa).
FRONTEND_IMAGE_NAME ?= portrait-iq-web
FRONTEND_TAG        := $(shell deploy/scripts/image-tag.sh frontend)
BUILD_DIR     := dist
BUNDLE_DIR    := $(BUILD_DIR)/remote

SSH_OPTS      ?= -o ControlMaster=auto -o ControlPath=$(HOME)/.ssh/portrait-iq-%C -o ControlPersist=10m
SSH           := ssh $(SSH_OPTS)
SCP           := scp $(SSH_OPTS)
REMOTE        := $(SSH) -t $(NODE) $(REMOTE_SUDO) sh $(REMOTE_DIR)/remote.sh

require = $(if $(strip $($(1))),,$(error $(1) is not set. Add it to deploy/lab.mk (see deploy/lab.mk.example) or pass $(1)=...))

.DEFAULT_GOAL := help
.PHONY: rti-tools-image
.PHONY: help setup test dev dev-nocluster image image-save save-backend-image image-load secrets deploy pod-check \
        status logs api-check undeploy clean-images clean render bundle ship tool-images viewer-images frontend-image \
        offline-image offline-image-save offline-tool-images offline-frontend-image offline-viewer-images offline-audit

help:  ## List targets
	@grep -hE '^[a-z-]+:.*## ' $(MAKEFILE_LIST) | awk -F':.*## ' '{printf "  %-12s %s\n", $$1, $$2}'

# --- Local ----------------------------------------------------------------

setup:  ## Create the Python venv, install dependencies and git hooks
	$(PYTHON) -m venv $(VENV)
	$(VENV)/bin/pip install -q -r backend/requirements.txt
	@if [ -f .pre-commit-config.yaml ]; then \
		$(VENV)/bin/pip install -q pre-commit && $(VENV)/bin/pre-commit install; fi
	@if [ -f frontend/package.json ]; then cd frontend && npm ci; fi

test:  ## Run backend (and frontend, if present) tests
	cd backend && ../$(VENV)/bin/python -m pytest -q
	@if [ -f frontend/package.json ]; then cd frontend && npm test; fi

dev:  ## Run the backend locally with auto-reload (http://localhost:8000/docs)
	cd backend && ../$(VENV)/bin/uvicorn app.main:app --reload

dev-nocluster:  ## Run the backend with fake tool pods and a demo login, no cluster needed
	cd backend && ../$(VENV)/bin/python dev_nocluster.py

# --- Image ----------------------------------------------------------------

image:  ## Build the image for the MiniEdge's CPU type
	$(call require,PLATFORM)
	docker buildx build --platform $(PLATFORM) --build-arg "UBUNTU_IMAGE=$(UBUNTU_IMAGE)" \
		--build-arg "APT_MIRROR=$(APT_MIRROR)" --build-arg "PIP_INDEX_URL=$(PIP_INDEX_URL)" \
		-t $(IMAGE_NAME):$(TAG) --load backend
	@mkdir -p $(BUILD_DIR) && echo $(IMAGE_NAME):$(TAG) > $(BUILD_DIR)/image.ref
	@echo "Built $(IMAGE_NAME):$(TAG) for $(PLATFORM)"

image-save: image  ## Save the image to dist/images/ for copying to the lab
	@$(MAKE) --no-print-directory save-backend-image TAG="$(TAG)"

save-backend-image:
	@mkdir -p $(BUILD_DIR)/images
	@for archive in $(BUILD_DIR)/images/$(IMAGE_NAME)-*.tar.gz; do \
		[ -e "$$archive" ] || continue; \
		case "$${archive##*/}" in $(FRONTEND_IMAGE_NAME)-*) ;; *) rm -f "$$archive" ;; esac; \
	done
	docker save --platform $(PLATFORM) -o $(BUILD_DIR)/images/$(IMAGE_NAME)-$(TAG).tar $(IMAGE_NAME):$(TAG)
	gzip -f $(BUILD_DIR)/images/$(IMAGE_NAME)-$(TAG).tar
	@ls -lh $(BUILD_DIR)/images/

# The web (nginx SPA) image: built from frontend/, saved next to the backend
# image so image-load copies it too. render fills __FRONTEND_IMAGE__ from the ref.
frontend-image:  ## Build + save the web (nginx SPA) image into dist/images/
	$(call require,PLATFORM)
	docker buildx build --platform $(PLATFORM) --build-arg "NODE_IMAGE=$(NODE_IMAGE)" \
		--build-arg "NGINX_IMAGE=$(NGINX_IMAGE)" --build-arg "NPM_REGISTRY=$(NPM_REGISTRY)" \
		-t $(FRONTEND_IMAGE_NAME):$(FRONTEND_TAG) --load frontend
	@mkdir -p $(BUILD_DIR)/images && rm -f $(BUILD_DIR)/images/$(FRONTEND_IMAGE_NAME)-*.tar.gz
	docker save --platform $(PLATFORM) -o $(BUILD_DIR)/images/$(FRONTEND_IMAGE_NAME)-$(FRONTEND_TAG).tar $(FRONTEND_IMAGE_NAME):$(FRONTEND_TAG)
	gzip -f $(BUILD_DIR)/images/$(FRONTEND_IMAGE_NAME)-$(FRONTEND_TAG).tar
	@mkdir -p $(BUILD_DIR) && echo $(FRONTEND_IMAGE_NAME):$(FRONTEND_TAG) > $(BUILD_DIR)/frontend-image.ref
	@ls -lh $(BUILD_DIR)/images/

# docker save writes to a file, not a pipe, so a failed save stops make
# instead of leaving an empty .tar.gz; --platform because a pulled image is
# only present for one CPU type (saving all of them fails).

# Tool pods for the plugins (SCRUM-39). Saved next to the backend image, so
# the next image-load or ship copies them too. Only needed again when a tag
# changes; delete dist/images/tool-*.tar.gz afterwards to stop re-copying them.
NETSHOOT_IMAGE ?= nicolaka/netshoot:v0.13
TSHARK_IMAGE   ?= portrait-iq-tshark:0.1
# TSDB viewer images (SCRUM-131): version-matched to the lab so the blocks replay.
TSDB_VIEWER_PROM_IMAGE    ?= prom/prometheus:v3.5.0
TSDB_VIEWER_GRAFANA_IMAGE ?= grafana/grafana:12.3.0
NODE_IMAGE ?= node:22-alpine
NGINX_IMAGE ?= nginx:1.27.3-alpine
NPM_REGISTRY ?=

tool-images:  ## Pull/build the Netshoot and tshark tool images into dist/images/
	$(call require,PLATFORM)
	@test -d deploy/images/tshark || { echo "deploy/images/tshark not found: run this on a branch with SCRUM-39"; exit 1; }
	@mkdir -p $(BUILD_DIR)/images
	docker pull --platform $(PLATFORM) $(NETSHOOT_IMAGE)
	docker save --platform $(PLATFORM) -o $(BUILD_DIR)/images/tool-netshoot.tar $(NETSHOOT_IMAGE)
	gzip -f $(BUILD_DIR)/images/tool-netshoot.tar
	docker buildx build --platform $(PLATFORM) --build-arg "UBUNTU_IMAGE=$(UBUNTU_IMAGE)" \
		--build-arg "APT_MIRROR=$(APT_MIRROR)" -t $(TSHARK_IMAGE) --load deploy/images/tshark
	docker save --platform $(PLATFORM) -o $(BUILD_DIR)/images/tool-tshark.tar $(TSHARK_IMAGE)
	gzip -f $(BUILD_DIR)/images/tool-tshark.tar
	@ls -lh $(BUILD_DIR)/images/

# Fail before Docker starts if any required offline source is unspecified or
# points outside the approved registry. Internal apt/pip URLs have no secrets.
offline-image:  ## Build the backend using only approved internal image/package sources
	$(call require,PLATFORM)
	$(call require,OFFLINE_REGISTRY)
	$(call require,OFFLINE_IMAGE_TAG)
	$(call require,UBUNTU_IMAGE)
	$(call require,APT_MIRROR)
	$(call require,PIP_INDEX_URL)
	@$(PYTHON) deploy/scripts/offline-audit.py sources --registry "$(OFFLINE_REGISTRY)" \
		--base-image "$(UBUNTU_IMAGE)" --apt-url "$(APT_MIRROR)" --pip-url "$(PIP_INDEX_URL)" \
		--allow-hosts "$(OFFLINE_ALLOWED_HOSTS)"
	@$(MAKE) --no-print-directory image TAG="$(OFFLINE_IMAGE_TAG)"

offline-image-save: offline-image  ## Validate, build and save the backend image for offline use
	@$(MAKE) --no-print-directory save-backend-image TAG="$(OFFLINE_IMAGE_TAG)"

offline-tool-images:  ## Prepare Netshoot/tshark from approved internal sources
	$(call require,PLATFORM)
	$(call require,OFFLINE_REGISTRY)
	$(call require,UBUNTU_IMAGE)
	$(call require,APT_MIRROR)
	$(call require,OFFLINE_NETSHOOT_IMAGE)
	$(call require,OFFLINE_TSHARK_IMAGE)
	@$(PYTHON) deploy/scripts/offline-audit.py sources --registry "$(OFFLINE_REGISTRY)" \
		--base-image "$(UBUNTU_IMAGE)" --apt-url "$(APT_MIRROR)" --netshoot-image "$(OFFLINE_NETSHOOT_IMAGE)" \
		--allow-hosts "$(OFFLINE_ALLOWED_HOSTS)"
	@$(MAKE) --no-print-directory tool-images NETSHOOT_IMAGE="$(OFFLINE_NETSHOOT_IMAGE)" TSHARK_IMAGE="$(OFFLINE_TSHARK_IMAGE)"

offline-audit:  ## Build the frontend and check its assets for public URLs
	cd frontend && npm ci $(if $(strip $(OFFLINE_NPM_REGISTRY)),--registry "$(OFFLINE_NPM_REGISTRY)" --replace-registry-host=always,)
	cd frontend && npm run build
	$(PYTHON) deploy/scripts/offline-audit.py assets frontend/dist

offline-frontend-image:  ## Build + save the SPA image from an internal npm registry and images
	$(call require,PLATFORM)
	$(call require,OFFLINE_REGISTRY)
	$(call require,OFFLINE_FRONTEND_TAG)
	$(call require,OFFLINE_NODE_IMAGE)
	$(call require,OFFLINE_NGINX_IMAGE)
	$(call require,OFFLINE_NPM_REGISTRY)
	@$(PYTHON) deploy/scripts/offline-audit.py image-sources --registry "$(OFFLINE_REGISTRY)" \
		--image "$(OFFLINE_NODE_IMAGE)" --image "$(OFFLINE_NGINX_IMAGE)" \
		--npm-url "$(OFFLINE_NPM_REGISTRY)" --allow-hosts "$(OFFLINE_ALLOWED_HOSTS)"
	@$(MAKE) --no-print-directory offline-audit
	@$(MAKE) --no-print-directory frontend-image NODE_IMAGE="$(OFFLINE_NODE_IMAGE)" \
		NGINX_IMAGE="$(OFFLINE_NGINX_IMAGE)" NPM_REGISTRY="$(OFFLINE_NPM_REGISTRY)" \
		FRONTEND_TAG="$(OFFLINE_FRONTEND_TAG)"

offline-viewer-images:  ## Save Prometheus, Grafana and Netshoot from approved internal images
	$(call require,PLATFORM)
	$(call require,OFFLINE_REGISTRY)
	$(call require,OFFLINE_PROM_IMAGE)
	$(call require,OFFLINE_GRAFANA_IMAGE)
	$(call require,OFFLINE_NETSHOOT_IMAGE)
	@$(PYTHON) deploy/scripts/offline-audit.py image-sources --registry "$(OFFLINE_REGISTRY)" \
		--image "$(OFFLINE_PROM_IMAGE)" --image "$(OFFLINE_GRAFANA_IMAGE)" \
		--image "$(OFFLINE_NETSHOOT_IMAGE)" --allow-hosts "$(OFFLINE_ALLOWED_HOSTS)"
	@$(MAKE) --no-print-directory viewer-images \
		TSDB_VIEWER_PROM_IMAGE="$(OFFLINE_PROM_IMAGE)" \
		TSDB_VIEWER_GRAFANA_IMAGE="$(OFFLINE_GRAFANA_IMAGE)" NETSHOOT_IMAGE="$(OFFLINE_NETSHOOT_IMAGE)"

# TSDB viewer images (SCRUM-131): Prometheus + Grafana, version-matched to the
# lab. Standalone (no tshark-branch guard) and includes netshoot (the viewer's
# extract init container) so it is self-sufficient. image-load copies them too.
viewer-images:  ## Pull the TSDB-viewer images (Prometheus, Grafana, netshoot) into dist/images/
	$(call require,PLATFORM)
	@mkdir -p $(BUILD_DIR)/images
	docker pull --platform $(PLATFORM) $(TSDB_VIEWER_PROM_IMAGE)
	docker save --platform $(PLATFORM) -o $(BUILD_DIR)/images/tool-prometheus.tar $(TSDB_VIEWER_PROM_IMAGE)
	gzip -f $(BUILD_DIR)/images/tool-prometheus.tar
	docker pull --platform $(PLATFORM) $(TSDB_VIEWER_GRAFANA_IMAGE)
	docker save --platform $(PLATFORM) -o $(BUILD_DIR)/images/tool-grafana.tar $(TSDB_VIEWER_GRAFANA_IMAGE)
	gzip -f $(BUILD_DIR)/images/tool-grafana.tar
	docker pull --platform $(PLATFORM) $(NETSHOOT_IMAGE)
	docker save --platform $(PLATFORM) -o $(BUILD_DIR)/images/tool-netshoot.tar $(NETSHOOT_IMAGE)
	gzip -f $(BUILD_DIR)/images/tool-netshoot.tar
	@ls -lh $(BUILD_DIR)/images/

# Loads EVERY .tar.gz in dist/images/, so plugin images (SCRUM-39) only need
# to be saved there; this target does not change.
image-load:  ## Copy dist/images/*.tar.gz to the node and import them
	$(call require,IMPORT_CMD)
	@$(MAKE) --no-print-directory bundle
	@ls $(BUILD_DIR)/images/*.tar.gz >/dev/null 2>&1 || { echo "No images in $(BUILD_DIR)/images; run make image-save"; exit 1; }
	$(SSH) $(NODE) mkdir -p -m 700 $(REMOTE_DIR)/images
	$(SCP) $(BUILD_DIR)/images/*.tar.gz $(NODE):$(REMOTE_DIR)/images/
	$(REMOTE) load-images

# Sub-makes rather than prerequisites, so the order holds even under make -j.
ship:  ## Build and save the backend + web images, then copy and import them on the node
	@$(MAKE) --no-print-directory image-save
	@$(MAKE) --no-print-directory frontend-image
	@$(MAKE) --no-print-directory image-load
	@echo "Images $$(cat $(BUILD_DIR)/image.ref) + $$(cat $(BUILD_DIR)/frontend-image.ref) are on the node. Run make deploy to use them."

# MANUAL FALLBACK. With RTI_EXPORT = true the app does this itself, on demand, and removes the file again
# (backend/app/rti_image.py); use this target only to leave the image on the node for good.
# Export GE's RTI tools image (~10 GB) onto the node's downloads dir, so the web
# pod serves it at /downloads/rti-tools.tar (behind a login ticket) for field
# engineers (SCRUM-123). The image must already be in the node's container runtime
# under RTI_IMAGE's exact ref (check with `k3s ctr -n k8s.io images ls`); re-run
# when it changes.
#
# The export goes to a private temp file and is only renamed onto rti-tools.tar
# once it is complete and the tar reads end to end, so a download never sees a
# half-written file and a failed run leaves the previous good image in place.
# nginx serves only the exact name rti-tools.tar, never the temp file.
#
# The remote command is wrapped in single quotes so it survives SSH re-parsing as
# one `sh -c` argument -- otherwise `sudo -i sh -c "a && b"` splits and only `a` runs.
# To check the result afterwards: `ls -l $(RTI_TOOLS_PATH)/rti-tools.tar` on the node
# (size ~10 GB) and `tar -tf` it; the web pod's /downloads link needs a signed-in ticket.
rti-tools-image:
	$(call require,RTI_IMAGE)
	$(SSH) -t $(NODE) $(REMOTE_SUDO) sh -c "'set -e; D=$(RTI_TOOLS_PATH); T=\$$D/.rti-tools.tar.part; mkdir -p \$$D; rm -f \$$T; trap \"rm -f \$$T\" EXIT; echo exporting $(RTI_IMAGE), large, please wait...; $(CTR_EXPORT) \$$T $(RTI_IMAGE); test -s \$$T; echo verifying the archive...; tar -tf \$$T >/dev/null; mv -f \$$T \$$D/rti-tools.tar; trap - EXIT; ls -lh \$$D/rti-tools.tar'"

# --- Lab ------------------------------------------------------------------

# render: fill in the manifests and write config.env locally (no SSH).
# bundle: render, then copy everything to REMOTE_DIR on the node.
render:
	@rm -rf $(BUNDLE_DIR) && mkdir -p $(BUNDLE_DIR)/k8s $(BUNDLE_DIR)/k8s-portrait $(BUNDLE_DIR)/k8s-diagnostics
	@cp deploy/scripts/remote.sh $(BUNDLE_DIR)/
	@printf "NAMESPACE='%s'\nIMPORT_CMD='%s'\nTAG_CMD='%s'\nIMAGE_ALIAS_PREFIX='%s'\nLOG_EXPORT_URL='%s'\nLOG_EXPORT_SERVICE='%s'\nAPI_CHECK_HOUR='%s'\nPORTRAIT_NAMESPACE='%s'\nK8S_DIAGNOSTICS='%s'\n" \
		"$(NAMESPACE)" "$(IMPORT_CMD)" "$(TAG_CMD)" "$(IMAGE_ALIAS_PREFIX)" "$(LOG_EXPORT_URL)" "$(LOG_EXPORT_SERVICE)" "$(API_CHECK_HOUR)" "$(LOG_EXPORT_NAMESPACE)" "$(K8S_DIAGNOSTICS)" > $(BUNDLE_DIR)/config.env
	@image=$$(cat $(BUILD_DIR)/image.ref 2>/dev/null || echo "$(IMAGE_NAME):unbuilt"); \
	fimage=$$(cat $(BUILD_DIR)/frontend-image.ref 2>/dev/null || echo "$(FRONTEND_IMAGE_NAME):unbuilt"); \
	for f in deploy/k8s/*.yaml; do \
		sed -e "s|__IMAGE__|$$image|" -e "s|__FRONTEND_IMAGE__|$$fimage|" -e "s|__RTI_TOOLS_PATH__|$(RTI_TOOLS_PATH)|" -e "s|__LOG_EXPORT_URL__|$(LOG_EXPORT_URL)|" \
		    -e "s|__NODE_PORT__|$(NODE_PORT)|" -e "s|__NAMESPACE__|$(NAMESPACE)|" \
		    -e "s|__TSHARK_LIVE_CAPTURE__|$(TSHARK_LIVE_CAPTURE)|" \
		    -e "s|__TSDB_VIEWER__|$(TSDB_VIEWER)|" \
		    -e "s|__NETSHOOT_IMAGE__|$(NETSHOOT_IMAGE)|" -e "s|__TSHARK_IMAGE__|$(TSHARK_IMAGE)|" \
		    -e "s|__TSDB_VIEWER_PROM_IMAGE__|$(TSDB_VIEWER_PROM_IMAGE)|" \
		    -e "s|__TSDB_VIEWER_GRAFANA_IMAGE__|$(TSDB_VIEWER_GRAFANA_IMAGE)|" \
		    -e "s|__GRAFANA_BASE_URL__|$(GRAFANA_BASE_URL)|" \
		    -e "s|__PROMETHEUS_TSDB_HOSTPATH__|$(PROMETHEUS_TSDB_HOSTPATH)|" \
		    -e "s|__CORE_DUMPS__|$(CORE_DUMPS)|" -e "s|__K8S_DIAGNOSTICS__|$(K8S_DIAGNOSTICS)|" \
		    -e "s|__CMS_BASE_URL__|$(CMS_BASE_URL)|" -e "s|__CMS_GENERATE__|$(CMS_GENERATE)|" \
		    -e "s|__PROMETHEUS_TSDB_URL__|$(PROMETHEUS_TSDB_URL)|" -e "s|__FIREWALL_SSH_HOST_KEY__|$(FIREWALL_SSH_HOST_KEY)|" \
		    -e "s|__DIAGNOSTICS_NAMESPACES__|$(DIAGNOSTICS_NAMESPACES)|" \
		    -e "s|__RTI_EXPORT__|$(RTI_EXPORT)|" -e "s|__RTI__|$(RTI)|" -e "s|__RTI_IMAGE__|$(RTI_IMAGE)|" -e "s|__RTI_QOS_FILE__|$(RTI_QOS_FILE)|" -e "s|__RTI_PEER__|$(RTI_PEER)|" -e "s|__RTI_SECURITY_SECRET__|$(RTI_SECURITY_SECRET)|" -e "s|__RTI_SDDS_DIR__|$(RTI_SDDS_DIR)|" "$$f" > $(BUNDLE_DIR)/k8s/$$(basename $$f); \
	done
	@# Access outside our namespace is only bundled when Kubernetes diagnostics is switched on.
	@if [ "$(K8S_DIAGNOSTICS)" = true ]; then \
		for d in k8s-portrait k8s-diagnostics; do for f in deploy/$$d/*.yaml; do \
			sed -e "s|__NAMESPACE__|$(NAMESPACE)|" "$$f" > $(BUNDLE_DIR)/$$d/$$(basename $$f); \
		done; done; \
	fi

bundle: render
	$(SSH) $(NODE) mkdir -p -m 700 $(REMOTE_DIR)
	$(SCP) -r $(BUNDLE_DIR)/. $(NODE):$(REMOTE_DIR)/

api-check: bundle  ## Read-only: find the Log Export API, pull one hour of CSV into dist/api-check/
	$(REMOTE) api-check
	@mkdir -p $(BUILD_DIR)/api-check
	$(SCP) $(NODE):$(REMOTE_DIR)/api-check.csv $(BUILD_DIR)/api-check/
	@echo "Saved $(BUILD_DIR)/api-check/api-check.csv. Real lab data: never commit it."

secrets:  ## Create/update the Kubernetes Secret from SECRETS_DIR (outside the repo)
	$(call require,SECRETS_DIR)
	@dir=$$(cd "$(SECRETS_DIR)" 2>/dev/null && pwd) || { echo "SECRETS_DIR $(SECRETS_DIR) not found"; exit 1; }; \
	case "$$dir/" in "$(CURDIR)/"*) echo "SECRETS_DIR must be outside the repo"; exit 1;; esac; \
	loose=$$(find "$$dir" -type f -perm -004); \
	[ -z "$$loose" ] || { echo "Readable by everyone, run chmod 600: $$loose"; exit 1; }
	@$(MAKE) --no-print-directory bundle
	$(SCP) -rp "$(SECRETS_DIR)" $(NODE):$(REMOTE_DIR)/secrets
	$(REMOTE) secrets

deploy:  ## Create the namespace if needed, apply manifests, wait for the pod
	$(call require,LOG_EXPORT_NAMESPACE)
	@test -f $(BUILD_DIR)/image.ref || { echo "No image built yet; run make image-save image-load"; exit 1; }
	@$(MAKE) --no-print-directory bundle
	$(REMOTE) deploy
	@echo "Open http://$(lastword $(subst @, ,$(NODE))):$(NODE_PORT)/docs from a laptop on the lab switch."

pod-check:  ## From inside the pod, check the Log Export API answers
	$(call require,LOG_EXPORT_NAMESPACE)
	@$(MAKE) --no-print-directory bundle
	$(REMOTE) pod-check

status: bundle  ## Show our pod, service, volume and recent events
	$(REMOTE) status

logs: bundle  ## Follow the pod's logs (Ctrl-C to stop)
	$(REMOTE) logs

undeploy: bundle  ## Remove everything make deploy created (deletes the database volume)
	$(REMOTE) undeploy
	$(SSH) $(NODE) rm -rf $(REMOTE_DIR)

clean-images: bundle  ## Remove old portrait-iq images from the node, keeping the deployed one
	$(REMOTE) clean-images

clean:  ## Remove local build output (dist/)
	rm -rf $(BUILD_DIR)
