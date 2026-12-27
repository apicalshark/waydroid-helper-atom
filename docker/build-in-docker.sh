#!/bin/sh
# One-command Docker/Podman wrapper that builds the Arch Linux builder image
# (with cached /opt/waydroid-aio-base-appdir) and runs packaging/make-aio-appimage.sh
# against the mounted workspace.
set -eu

SCRIPT_DIR=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
REPO_ROOT=$(CDPATH='' cd -- "$SCRIPT_DIR/.." && pwd)

IMAGE_TAG=${WAYDROID_AIO_BUILDER_IMAGE:-waydroid-aio-arch-builder:latest}
REBUILD_IMAGE=${REBUILD_IMAGE:-0}
SKIP_APPIMAGE_TEST=${SKIP_APPIMAGE_TEST:-0}
DEBLOAT_PKGS=${DEBLOAT_PKGS:-1}
FAST_COMPRESS=${FAST_COMPRESS:-0}
FULL_REBUILD=${FULL_REBUILD:-0}
BASE_APPDIR=${BASE_APPDIR:-/opt/waydroid-aio-base-appdir}
OUTPATH_REL=${OUTPATH_REL:-dist}
WORKSPACE_RO=${WORKSPACE_RO:-0}

# Auto-detect container engine (docker or podman)
if [ -n "${CONTAINER_ENGINE:-}" ]; then
	ENGINE=$CONTAINER_ENGINE
elif command -v docker >/dev/null 2>&1; then
	ENGINE=docker
elif command -v podman >/dev/null 2>&1; then
	ENGINE=podman
else
	printf '%s\n' "ERROR: docker or podman is required to build Waydroid AIO AppImage." >&2
	exit 1
fi

if [ "$REBUILD_IMAGE" = 1 ] || ! "$ENGINE" image inspect "$IMAGE_TAG" >/dev/null 2>&1; then
	printf '%s\n' "==> Building Arch builder image ($IMAGE_TAG)..."
	"$ENGINE" build \
		-f "$SCRIPT_DIR/Dockerfile.arch-builder" \
		-t "$IMAGE_TAG" \
		"$REPO_ROOT"
else
	printf '%s\n' "==> Reusing pre-built Arch builder image ($IMAGE_TAG)..."
fi

# Pass SELinux relabel flag (:Z) automatically on Podman when SELinux is active
SELINUX_SUFFIX=""
if [ "$(basename -- "$ENGINE")" = "podman" ] && [ -r /sys/fs/selinux/enforce ]; then
	SELINUX_SUFFIX=",Z"
fi

mkdir -p "$REPO_ROOT/$OUTPATH_REL"

printf '%s\n' "==> Running packaging/make-aio-appimage.sh inside $IMAGE_TAG..."
if [ "$WORKSPACE_RO" = 1 ]; then
	exec "$ENGINE" run --rm \
		-v "$REPO_ROOT:/workspace:ro${SELINUX_SUFFIX}" \
		-v "$REPO_ROOT/$OUTPATH_REL:/out:rw${SELINUX_SUFFIX}" \
		-w /workspace \
		-e "CI=1" \
		-e "DEBLOAT_PKGS=$DEBLOAT_PKGS" \
		-e "FAST_COMPRESS=$FAST_COMPRESS" \
		-e "FULL_REBUILD=$FULL_REBUILD" \
		-e "BASE_APPDIR=$BASE_APPDIR" \
		-e "SKIP_APPIMAGE_TEST=$SKIP_APPIMAGE_TEST" \
		-e "OUTPATH=/out" \
		-e "HOST_UID=$(id -u)" \
		-e "HOST_GID=$(id -g)" \
		"$IMAGE_TAG" \
		/workspace/packaging/make-aio-appimage.sh "$@"
else
	exec "$ENGINE" run --rm \
		-v "$REPO_ROOT:/workspace:rw${SELINUX_SUFFIX}" \
		-w /workspace \
		-e "CI=1" \
		-e "DEBLOAT_PKGS=$DEBLOAT_PKGS" \
		-e "FAST_COMPRESS=$FAST_COMPRESS" \
		-e "FULL_REBUILD=$FULL_REBUILD" \
		-e "BASE_APPDIR=$BASE_APPDIR" \
		-e "SKIP_APPIMAGE_TEST=$SKIP_APPIMAGE_TEST" \
		-e "OUTPATH=/workspace/$OUTPATH_REL" \
		-e "HOST_UID=$(id -u)" \
		-e "HOST_GID=$(id -g)" \
		"$IMAGE_TAG" \
		/workspace/packaging/make-aio-appimage.sh "$@"
fi
