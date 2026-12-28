#!/bin/sh
# Build the single merged Waydroid AIO Desktop AppImage (AIO.AppImage).
# Combines patched upstream waydroid + pure Libadwaita waydroid_aio (app/) +
# runtime/ (AppRun, waydroid-aio-bridge, waydroid-aio-xapk, D-Bus policy)
# into one AppDir via quick-sharun + uruntime (APPIMAGE_EXTRACT_AND_RUN=1).
#
# Modes:
#   --prepare-base   Build the cached base AppDir (Meson C subprojects, debloated
#                    pkgs, quick-sharun, fakeroot-tools) into BASE_APPDIR and exit.
#                    Invoked once by docker/Dockerfile.arch-builder.
#   (default)        Fast incremental build from BASE_APPDIR if present (overlays
#                    app/ Python/data, waydroid patches, runtime/, then packs);
#                    falls back to full build if BASE_APPDIR is absent.
#   --fast           Require BASE_APPDIR (fail if missing) and enable FAST_COMPRESS=1.
#   --full           Force a full rebuild from scratch (same as FULL_REBUILD=1).
set -eu

SCRIPT_DIR=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
REPO_ROOT=$(CDPATH='' cd -- "$SCRIPT_DIR/.." && pwd)

APP_ID="io.github.waydroid_aio.Desktop"
APP_SRC_DIR="$REPO_ROOT/app"
RUNTIME_DIR="$REPO_ROOT/runtime"
WAYDROID_SRC_SYS=${WAYDROID_SRC_SYS:-/usr/lib/waydroid}
WAYDROID_PATCH_DIR="$REPO_ROOT/patches/waydroid"

BASE_APPDIR=${BASE_APPDIR:-/opt/waydroid-aio-base-appdir}
PREPARE_BASE=0
FORCE_FAST=0
FULL_REBUILD=${FULL_REBUILD:-0}
FAST_COMPRESS=${FAST_COMPRESS:-0}

# Parse CLI flags; extra Meson args can follow `--`.
while [ $# -gt 0 ]; do
	case "$1" in
		--prepare-base)
			PREPARE_BASE=1
			shift
			;;
		--fast)
			FORCE_FAST=1
			FAST_COMPRESS=1
			shift
			;;
		--full)
			FULL_REBUILD=1
			shift
			;;
		--base-appdir)
			if [ $# -lt 2 ]; then
				printf '%s\n' "ERROR: --base-appdir requires a path argument" >&2
				exit 1
			fi
			BASE_APPDIR=$2
			shift 2
			;;
		--)
			shift
			break
			;;
		-h|--help)
			cat <<-'USAGE'
			Usage: make-aio-appimage.sh [--prepare-base | --fast | --full] [--base-appdir DIR] [-- <meson-args...>]

			Environment variables:
			  BASE_APPDIR=/opt/waydroid-aio-base-appdir   Cached base AppDir baked into Docker image
			  FULL_REBUILD=0|1                            Force full Meson + quick-sharun rebuild
			  FAST_COMPRESS=0|1                           Use fast dwarfs compression level (-l1)
			  DEBLOAT_PKGS=0|1                            Run get-debloated-pkgs during base build
			  OUTPATH=<dir>                               Output directory (default: ./dist)
			  SKIP_APPIMAGE_TEST=0|1                      Skip quick-sharun --simple-test
			USAGE
			exit 0
			;;
		*)
			printf '%s\n' "ERROR: unknown option: $1 (pass extra Meson args after --)" >&2
			exit 1
			;;
	esac
done

case "$BASE_APPDIR" in */) [ "$BASE_APPDIR" != "/" ] && BASE_APPDIR=${BASE_APPDIR%/} ;; esac

# Determine whether we will use the cached base AppDir for incremental packaging.
USE_INCREMENTAL=0
if [ "$PREPARE_BASE" = 0 ] && [ "$FULL_REBUILD" != 1 ]; then
	if [ -d "$BASE_APPDIR/bin" ]; then
		USE_INCREMENTAL=1
	elif [ "$FORCE_FAST" = 1 ]; then
		printf '%s\n' "ERROR: --fast requested, but cached base AppDir was not found at: $BASE_APPDIR" >&2
		printf '%s\n' "Rebuild the Arch builder image first: REBUILD_IMAGE=1 ./docker/build-in-docker.sh" >&2
		exit 1
	else
		printf '%s\n' "==> Base AppDir not found at $BASE_APPDIR; falling back to full rebuild."
	fi
fi

# Keep WORK_DIR on the same filesystem as BASE_APPDIR in incremental mode when possible
# so `cp -al` (hard-link clone) succeeds in milliseconds instead of cross-device copying.
if [ -z "${WORK_DIR:-}" ]; then
	if [ "$USE_INCREMENTAL" = 1 ] && [ -w "${BASE_APPDIR%/*}" ]; then
		WORK_DIR="${BASE_APPDIR%/*}/.waydroid-aio-work"
	else
		WORK_DIR="/tmp/waydroid-aio-work"
	fi
fi

WAYDROID_STAGE="$WORK_DIR/waydroid-src"
MESON_BUILD_DIR="$WORK_DIR/app-meson"
TOOLS_DIR="$WORK_DIR/tools"
if [ "$PREPARE_BASE" = 1 ]; then
	APPDIR="$BASE_APPDIR"
else
	APPDIR=${APPDIR:-"$WORK_DIR/AppDir"}
fi

ARCH=${ARCH:-$(uname -m)}
APP_VERSION=$(awk -F"'" '/version:/ {print $2; exit}' "$APP_SRC_DIR/meson.build" 2>/dev/null || echo "0.1.0")
VERSION=${VERSION:-"$APP_VERSION"}
OUTPATH=${OUTPATH:-"$REPO_ROOT/dist"}
OUTNAME=${OUTNAME:-"Waydroid-AIO-${VERSION}-${ARCH}.AppImage"}
export ARCH VERSION OUTPATH OUTNAME APPDIR

# Only replace system packages with archlinux-pkgs-debloated inside CI/containers.
if [ -z "${DEBLOAT_PKGS:-}" ]; then
	if [ -n "${CI:-}" ] || [ -f /.dockerenv ] || [ -f /run/.containerenv ]; then
		DEBLOAT_PKGS=1
	else
		DEBLOAT_PKGS=0
	fi
fi

ANYLINUX_APPIMAGES_COMMIT=${ANYLINUX_APPIMAGES_COMMIT:-7fcc4d2154229c73990284c35fd7d3dedb49739a}
QUICK_SHARUN_URL=${QUICK_SHARUN_URL:-"https://raw.githubusercontent.com/pkgforge-dev/Anylinux-AppImages/${ANYLINUX_APPIMAGES_COMMIT}/useful-tools/quick-sharun.sh"}
QUICK_SHARUN_SHA256=${QUICK_SHARUN_SHA256:-42a8f55991c144a30b627ffe7036c177f45268c04b2d143923d2751b05bc2ecd}
GET_DEBLOATED_URL=${GET_DEBLOATED_URL:-"https://raw.githubusercontent.com/pkgforge-dev/Anylinux-AppImages/${ANYLINUX_APPIMAGES_COMMIT}/useful-tools/get-debloated-pkgs.sh"}
GET_DEBLOATED_SHA256=${GET_DEBLOATED_SHA256:-5c7959999b4240db8c1870372f07888e9518d85b86992f6d2d4cb77d54af2103}

DOWNLOAD_TIMEOUT=${DOWNLOAD_TIMEOUT:-120}
BUILD_TIMEOUT=${BUILD_TIMEOUT:-900}
PACK_TIMEOUT=${PACK_TIMEOUT:-600}
TEST_TIMEOUT=${TEST_TIMEOUT:-180}

run_with_timeout() {
	secs=$1
	shift
	if [ "$secs" -gt 0 ] 2>/dev/null && command -v timeout >/dev/null 2>&1; then
		timeout --signal=TERM --kill-after=30 "$secs" "$@"
	else
		"$@"
	fi
}

download_tool() {
	dst=$1
	url=$2
	expected_sha256=$3
	if [ -x "$dst" ]; then
		return 0
	fi
	mkdir -p "${dst%/*}"
	if command -v curl >/dev/null 2>&1; then
		run_with_timeout "$DOWNLOAD_TIMEOUT" curl --retry-connrefused --retry 10 --connect-timeout 15 --max-time "$DOWNLOAD_TIMEOUT" -fsSL "$url" -o "$dst"
	elif command -v wget >/dev/null 2>&1; then
		run_with_timeout "$DOWNLOAD_TIMEOUT" wget --retry-connrefused --tries=10 --timeout=30 "$url" -O "$dst"
	else
		printf '%s\n' "ERROR: curl or wget is required to download $url" >&2
		exit 1
	fi
	if ! printf '%s  %s\n' "$expected_sha256" "$dst" | sha256sum -c - >/dev/null 2>&1; then
		printf '%s\n' "ERROR: SHA-256 verification failed for $url (expected $expected_sha256)" >&2
		rm -f "$dst"
		exit 1
	fi
	chmod +x "$dst"
}

if command -v quick-sharun >/dev/null 2>&1; then
	QUICK_SHARUN=$(command -v quick-sharun)
else
	QUICK_SHARUN="$TOOLS_DIR/quick-sharun"
	download_tool "$QUICK_SHARUN" "$QUICK_SHARUN_URL" "$QUICK_SHARUN_SHA256"
fi

if [ "$DEBLOAT_PKGS" = 1 ] && [ "$USE_INCREMENTAL" = 0 ]; then
	if command -v get-debloated-pkgs >/dev/null 2>&1; then
		GET_DEBLOATED_PKGS=$(command -v get-debloated-pkgs)
	else
		GET_DEBLOATED_PKGS="$TOOLS_DIR/get-debloated-pkgs"
		download_tool "$GET_DEBLOATED_PKGS" "$GET_DEBLOATED_URL" "$GET_DEBLOATED_SHA256"
	fi
fi

# CLI utilities deployed for the isolated fakeroot extension-building sandbox.
fakeroot_tools="
	bash tar gzip bzip2 lzip xz zstd unzip xxd
	sed grep find xargs gawk
	mkdir cp mv rm ln chmod chown chgrp install cat touch ls
	head tail cut tr sort uniq basename dirname readlink realpath
	stat mktemp dd wc env id mknod uname sha256sum md5sum truncate
	expr sleep test true false echo printf
"

# ---------------------------------------------------------------------------
# Helper: Build base AppDir (Meson C subprojects + debloated pkgs + quick-sharun + fakeroot-tools)
# ---------------------------------------------------------------------------
prepare_base_appdir() {
	target_appdir=$1
	shift

	for req in \
		"$APP_SRC_DIR/meson.build" \
		"$SCRIPT_DIR/fakeroot-wrap.c" \
		"$SCRIPT_DIR/waydroid-aio.desktop"
	do
		if [ ! -e "$req" ]; then
			printf '%s\n' "ERROR: required base build input missing: $req" >&2
			exit 1
		fi
	done

	printf '%s\n' "==> Preparing base AppDir at $target_appdir..."
	rm -rf "$MESON_BUILD_DIR" "$target_appdir"
	mkdir -p "$WORK_DIR" "$target_appdir/bin"

	printf '%s\n' "==> Compiling and installing waydroid-aio (Casilda + libmanette)..."
	meson setup "$MESON_BUILD_DIR" "$APP_SRC_DIR" \
		--prefix=/usr \
		--libdir=lib \
		-Dbuild_appimage=true \
		-Dembedded_window=enabled \
		-Dgamepad=enabled \
		"$@"
	run_with_timeout "$BUILD_TIMEOUT" meson compile -C "$MESON_BUILD_DIR"
	meson install -C "$MESON_BUILD_DIR" --no-rebuild
	glib-compile-schemas /usr/share/glib-2.0/schemas

	if [ "$DEBLOAT_PKGS" = 1 ]; then
		printf '%s\n' "==> Installing debloated runtime packages..."
		"$GET_DEBLOATED_PKGS" --add-common --prefer-nano ! gtk4-mini ! gtk3-mini ! qt6-base-mini
	fi

	export APPDIR="$target_appdir"
	export DESKTOP="$SCRIPT_DIR/waydroid-aio.desktop"
	export MAIN_BIN=waydroid-aio
	icon_png="$WORK_DIR/${APP_ID}.png"
	if [ -f "/usr/share/icons/hicolor/scalable/apps/${APP_ID}.svg" ]; then
		rsvg-convert -w 256 -h 256 \
			"/usr/share/icons/hicolor/scalable/apps/${APP_ID}.svg" \
			-o "$icon_png"
		export ICON="$icon_png"
	fi

	export DEPLOY_PYTHON=1
	export DEPLOY_GTK=1
	export DEPLOY_OPENGL=1
	export DEPLOY_VULKAN=1
	export DEPLOY_GLIB_NETWORKING=1
	export DEPLOY_GSTREAMER=0
	export DEPLOY_LOCALE=1
	export STRACE_BINARY=waydroid-aio

	set -- \
		/usr/bin/waydroid-aio \
		/usr/bin/adb \
		/usr/bin/faked \
		/usr/bin/nft \
		/usr/bin/dnsmasq \
		/usr/bin/pgrep \
		/usr/bin/init.lxc \
		/usr/bin/zenity \
		/usr/lib/lxc \
		/etc/lxc \
		/usr/share/waydroid-aio \
		/usr/share/icons/Adwaita

	if [ -x /usr/bin/12to11 ]; then
		set -- "$@" /usr/bin/12to11
	fi
	if [ -x /usr/bin/bwrap ]; then
		set -- "$@" /usr/bin/bwrap
	fi

	for tool in $fakeroot_tools; do
		if [ -x "/usr/bin/$tool" ]; then
			set -- "$@" "/usr/bin/$tool"
		fi
	done

	for pattern in \
		'/usr/bin/lxc-*' \
		'/usr/lib/libnftables.so*' \
		'/usr/lib/libgbinder.so*' \
		'/usr/lib/libglibutil.so*' \
		'/usr/lib/libgtk-4.so*' \
		'/usr/lib/libgtk-3.so*' \
		'/usr/lib/libadwaita-1.so*' \
		'/usr/lib/libcasilda-1.0.so*' \
		'/usr/lib/libmanette-0.2.so*' \
		'/usr/lib/libhidapi-hidraw.so*' \
		'/usr/lib/libshumate-1.0.so*' \
		'/usr/lib/librsvg-2.so*' \
		'/usr/lib/libgudev-1.0.so*' \
		'/usr/lib/libfakeroot/libfakeroot-0.so' \
		'/usr/lib/girepository-1.0/Casilda-*.typelib' \
		'/usr/lib/girepository-1.0/Manette-*.typelib' \
		'/usr/lib/*/gamepad/lib*-manette-*.so*' \
		'/usr/lib/*/gamepad/Manette-*.typelib' \
		'/usr/lib/python*/lib-dynload/_ssl*.so' \
		'/usr/lib/python*/lib-dynload/_hashlib*.so' \
		'/usr/lib/python*/site-packages/gbinder*.so' \
		'/usr/lib/python*/site-packages/gi/*.so' \
		'/usr/lib/python*/site-packages/cairo/*.so' \
		'/usr/lib/python*/site-packages/pywayland/*.so' \
		'/usr/lib/python*/site-packages/_cffi_backend*.so' \
		'/usr/lib/python*/site-packages/_dbus*.so' \
		'/usr/lib/python*/site-packages/yaml/*.so'
	do
		# shellcheck disable=SC2086
		for item in $pattern; do
			if [ -e "$item" ]; then
				set -- "$@" "$item"
			fi
		done
	done

	printf '%s\n' "==> Running quick-sharun to bundle shared libraries and Python runtime..."
	run_with_timeout "$BUILD_TIMEOUT" "$QUICK_SHARUN" "$@"

	# Configure isolated fakeroot-tools sandbox inside AppDir.
	printf '%s\n' "==> Configuring isolated fakeroot-tools sandbox..."
	ftools_dir="$target_appdir/bin/fakeroot-tools"
	ftools_bin_dir="$ftools_dir/.launchers"
	mkdir -p "$ftools_bin_dir"
	for entry in lib shared sharun AppRun share etc .env; do
		ln -snf "../../$entry" "$ftools_dir/$entry"
	done
	ln -snf libfakeroot/libfakeroot-0.so "$target_appdir/lib/libfakeroot-0.so"
	printf '%s\n' libfakeroot-0.so > "$ftools_dir/.preload"

	cc -Os -s -static "$SCRIPT_DIR/fakeroot-wrap.c" -o "$ftools_dir/.wrap"
	chmod +x "$ftools_dir/.wrap"

	for tool in $fakeroot_tools; do
		if [ -e "$target_appdir/bin/$tool" ]; then
			mv "$target_appdir/bin/$tool" "$ftools_bin_dir/$tool"
			ln -snf .wrap "$ftools_dir/$tool"
		fi
	done

	for alias_name in \
		python3 sh awk egrep fgrep \
		gunzip zcat bunzip2 bzcat unxz xzcat unzstd zstdcat
	do
		ln -snf .wrap "$ftools_dir/$alias_name"
	done

	cat <<-'EOF' > "$target_appdir/bin/fakeroot"
	#!/bin/sh
	set -eu

	case "$0" in
		*/*)
			_bin_dir=${0%/*}
			app_bin=$(CDPATH= cd -- "${_bin_dir:-/}" && pwd)
			;;
		*)
			app_bin=$PWD
			;;
	esac
	tools_bin="$app_bin/fakeroot-tools"

	while [ $# -gt 0 ]; do
		case "$1" in
			--) shift; break ;;
			-u|--unknown-is-real) shift ;;
			*) break ;;
		esac
	done

	if [ $# -eq 0 ]; then
		printf '%s\n' 'usage: fakeroot [--] command [args...]' >&2
		exit 1
	fi

	export FAKED_MODE="${FAKED_MODE:-unknown-is-root}"
	export FAKEROOTDONTTRYCHOWN=1
	faked_out=$("$app_bin/faked")
	faked_key=${faked_out%%:*}
	faked_pid=${faked_out##*:}

	cleanup() {
		kill -TERM "$faked_pid" 2>/dev/null || :
	}
	trap cleanup EXIT INT TERM

	export FAKEROOTKEY="$faked_key"
	export PATH="$tools_bin:$app_bin:${PATH:-/usr/bin:/bin}"

	status=0
	"$@" || status=$?
	exit "$status"
	EOF
	chmod +x "$target_appdir/bin/fakeroot"
}

# ---------------------------------------------------------------------------
# Mode 1: --prepare-base (bake BASE_APPDIR into Docker image and exit)
# ---------------------------------------------------------------------------
if [ "$PREPARE_BASE" = 1 ]; then
	prepare_base_appdir "$BASE_APPDIR" "$@"
	printf '%s\n' "==> Cached base AppDir ready at $BASE_APPDIR"
	exit 0
fi

# ---------------------------------------------------------------------------
# Verify packaging inputs for full or incremental AppImage build
# ---------------------------------------------------------------------------
for req in \
	"$WAYDROID_SRC_SYS" \
	"$APP_SRC_DIR/meson.build" \
	"$RUNTIME_DIR/AppRun" \
	"$RUNTIME_DIR/waydroid-aio-bridge" \
	"$RUNTIME_DIR/waydroid-aio-xapk" \
	"$RUNTIME_DIR/dbus/id.waydro.Container.conf" \
	"$SCRIPT_DIR/waydroid-aio.desktop"
do
	if [ ! -e "$req" ]; then
		printf '%s\n' "ERROR: required build input missing: $req" >&2
		exit 1
	fi
done

mkdir -p "$OUTPATH" "$WORK_DIR"

# ---------------------------------------------------------------------------
# 1. Obtain AppDir: fast incremental clone from BASE_APPDIR or full rebuild
# ---------------------------------------------------------------------------
if [ "$USE_INCREMENTAL" = 1 ]; then
	printf '%s\n' "==> Fast incremental mode: cloning cached base AppDir ($BASE_APPDIR) -> $APPDIR..."
	rm -rf "$APPDIR"
	if ! cp -al "$BASE_APPDIR" "$APPDIR" 2>/dev/null; then
		printf '%s\n' "    (cross-device copy fallback from $BASE_APPDIR)"
		rm -rf "$APPDIR"
		cp -a "$BASE_APPDIR" "$APPDIR"
	fi

	# Overlay Python application package without mutating hard-linked BASE_APPDIR files.
	printf '%s\n' "==> Overlaying app/waydroid_aio/ and app/data/ into AppDir..."
	pkg_dst="$APPDIR/share/waydroid-aio/waydroid_aio"
	saved_bf="$WORK_DIR/build_features.py.saved"
	rm -f "$saved_bf"
	if [ -f "$pkg_dst/build_features.py" ]; then
		cp "$pkg_dst/build_features.py" "$saved_bf"
	fi
	rm -rf "$pkg_dst"
	mkdir -p "$pkg_dst"
	tar -C "$APP_SRC_DIR/waydroid_aio" \
		--exclude='__pycache__' \
		--exclude='build_features.py' \
		--exclude='build_features.py.in' \
		--exclude='waydroid-aio.in' \
		-cf - . | tar -C "$pkg_dst" -xf -
	if [ -f "$saved_bf" ]; then
		install -Dm644 "$saved_bf" "$pkg_dst/build_features.py"
		rm -f "$saved_bf"
	fi

	# Overlay GSettings schema and recompile schemas.
	if [ -f "$APP_SRC_DIR/data/${APP_ID}.gschema.xml" ]; then
		install -Dm644 "$APP_SRC_DIR/data/${APP_ID}.gschema.xml" \
			"$APPDIR/share/glib-2.0/schemas/${APP_ID}.gschema.xml"
		glib-compile-schemas "$APPDIR/share/glib-2.0/schemas"
	fi

	# Recompile GResource bundle if gresource.xml is present.
	if [ -f "$APP_SRC_DIR/data/${APP_ID}.gresource.xml" ]; then
		rm -f "$APPDIR/share/waydroid-aio/${APP_ID}.gresource" \
			"$APPDIR/share/waydroid-aio/waydroid-aio.gresource"
		glib-compile-resources \
			--sourcedir="$APP_SRC_DIR/data" \
			--target="$APPDIR/share/waydroid-aio/${APP_ID}.gresource" \
			"$APP_SRC_DIR/data/${APP_ID}.gresource.xml"
		cp "$APPDIR/share/waydroid-aio/${APP_ID}.gresource" \
			"$APPDIR/share/waydroid-aio/waydroid-aio.gresource"
	fi

	# Overlay devices.json, icons, and desktop file.
	if [ -f "$APP_SRC_DIR/data/devices.json" ]; then
		install -Dm644 "$APP_SRC_DIR/data/devices.json" \
			"$APPDIR/share/waydroid-aio/data/devices.json"
	fi
	if [ -f "$APP_SRC_DIR/data/icons/hicolor/scalable/apps/${APP_ID}.svg" ]; then
		install -Dm644 "$APP_SRC_DIR/data/icons/hicolor/scalable/apps/${APP_ID}.svg" \
			"$APPDIR/share/icons/hicolor/scalable/apps/${APP_ID}.svg"
	fi
	if [ -f "$APP_SRC_DIR/data/icons/hicolor/symbolic/apps/${APP_ID}-symbolic.svg" ]; then
		install -Dm644 "$APP_SRC_DIR/data/icons/hicolor/symbolic/apps/${APP_ID}-symbolic.svg" \
			"$APPDIR/share/icons/hicolor/symbolic/apps/${APP_ID}-symbolic.svg"
	fi
	install -Dm644 "$SCRIPT_DIR/waydroid-aio.desktop" "$APPDIR/waydroid-aio.desktop"

	# Ensure bundled Manette typelib + shared libs are present even when reusing an older base AppDir.
	if [ ! -f "$APPDIR/lib/girepository-1.0/Manette-0.2.typelib" ]; then
		for manette_dir in /usr/lib/waydroid-aio/gamepad /usr/lib/*/gamepad; do
			if [ -f "$manette_dir/Manette-0.2.typelib" ]; then
				mkdir -p "$APPDIR/lib/girepository-1.0" "$APPDIR/lib/waydroid-aio/gamepad"
				cp -a "$manette_dir/Manette-0.2.typelib" "$APPDIR/lib/girepository-1.0/"
				cp -a "$manette_dir"/* "$APPDIR/lib/waydroid-aio/gamepad/"
				cp -a "$manette_dir"/lib*manette*.so* "$APPDIR/lib/" 2>/dev/null || :
				break
			fi
		done
		for hid_lib in /usr/lib/libhidapi-hidraw.so*; do
			if [ -e "$hid_lib" ] && [ ! -e "$APPDIR/lib/$(basename -- "$hid_lib")" ]; then
				cp -a "$hid_lib" "$APPDIR/lib/"
			fi
		done
	fi
else
	prepare_base_appdir "$APPDIR" "$@"
	# Ensure Manette typelib is also reachable in standard girepository-1.0 and waydroid-aio/gamepad.
	for manette_dir in /usr/lib/waydroid-aio/gamepad /usr/lib/*/gamepad; do
		if [ -f "$manette_dir/Manette-0.2.typelib" ]; then
			mkdir -p "$APPDIR/lib/girepository-1.0" "$APPDIR/lib/waydroid-aio/gamepad"
			cp -a "$manette_dir/Manette-0.2.typelib" "$APPDIR/lib/girepository-1.0/"
			cp -a "$manette_dir"/* "$APPDIR/lib/waydroid-aio/gamepad/"
			cp -a "$manette_dir"/lib*manette*.so* "$APPDIR/lib/" 2>/dev/null || :
			break
		fi
	done
	# Ensure APP_ID.gresource is also present alongside Meson's waydroid-aio.gresource.
	if [ -f "$APPDIR/share/waydroid-aio/waydroid-aio.gresource" ] \
		&& [ ! -f "$APPDIR/share/waydroid-aio/${APP_ID}.gresource" ]; then
		cp "$APPDIR/share/waydroid-aio/waydroid-aio.gresource" \
			"$APPDIR/share/waydroid-aio/${APP_ID}.gresource"
	fi
fi

# ---------------------------------------------------------------------------
# 2. Stage and patch upstream waydroid (patches/waydroid/01..07)
# ---------------------------------------------------------------------------
printf '%s\n' "==> Staging upstream waydroid from $WAYDROID_SRC_SYS..."
rm -rf "$WAYDROID_STAGE"
mkdir -p "$WAYDROID_STAGE"
cp -a "$WAYDROID_SRC_SYS/." "$WAYDROID_STAGE/"

if [ -d "$WAYDROID_PATCH_DIR" ]; then
	for p in "$WAYDROID_PATCH_DIR"/*.patch; do
		[ -f "$p" ] || continue
		printf '%s\n' "    Applying waydroid patch: $(basename -- "$p")"
		patch -p1 -d "$WAYDROID_STAGE" < "$p"
	done
fi

# Strip precompiled Python bytecode from staged upstream waydroid so stale
# unpatched .pyc files are never shipped or hashed into runtime-manifest.sha256.
find "$WAYDROID_STAGE" -type d -name '__pycache__' -prune -exec rm -rf {} +
find "$WAYDROID_STAGE" \( -type f -o -type l \) \( -name '*.pyc' -o -name '*.pyo' \) -delete

# ---------------------------------------------------------------------------
# 3. Install patched waydroid, AIO runtime scripts, D-Bus policy, and AppRun.sh
# ---------------------------------------------------------------------------
printf '%s\n' "==> Installing patched waydroid and runtime/ scripts into AppDir..."
cp -a --remove-destination "$WAYDROID_STAGE/." "$APPDIR/bin/"
# Use env python3 so direct execution ($APPDIR/bin/waydroid) resolves bundled
# $APPDIR/bin/python3 via PATH while explicit "$APPDIR/bin/python3 $APPDIR/bin/waydroid"
# invocations from AppRun / waydroid-aio-bridge also execute valid Python.
sed -i '1s|^#!.*python.*|#!/usr/bin/env python3|' "$APPDIR/bin/waydroid.py"
chmod +x "$APPDIR/bin/waydroid.py"
rm -f "$APPDIR/bin/waydroid"
install -Dm755 "$APPDIR/bin/waydroid.py" "$APPDIR/bin/waydroid"

install -Dm755 "$RUNTIME_DIR/waydroid-aio-bridge" "$APPDIR/bin/waydroid-aio-bridge"
install -Dm755 "$RUNTIME_DIR/waydroid-aio-xapk"   "$APPDIR/bin/waydroid-aio-xapk"
install -Dm644 "$RUNTIME_DIR/dbus/id.waydro.Container.conf" \
	"$APPDIR/share/dbus-1/system.d/id.waydro.Container.conf"
if [ -f "$SCRIPT_DIR/io.github.waydroid_aio.Desktop.bridge.policy" ]; then
	install -Dm644 "$SCRIPT_DIR/io.github.waydroid_aio.Desktop.bridge.policy" \
		"$APPDIR/share/polkit-1/actions/io.github.waydroid_aio.Desktop.bridge.policy"
fi

# Keep only our namespaced system bus policy (and optional Mount policy) in dbus-1
if [ -d "$APPDIR/share/dbus-1" ]; then
	find "$APPDIR/share/dbus-1" -type f \
		! -name 'id.waydro.Container.conf' \
		! -name 'id.waydro.Mount.conf' \
		-delete
fi

# Install unified AppRun as AppRun.sh so sharun (AppDir/AppRun) initializes the
# bundled runtime environment (.env, GI_TYPELIB_PATH, Python) before execing it.
install -Dm755 "$RUNTIME_DIR/AppRun" "$APPDIR/AppRun.sh"

# Prevent child processes from inheriting APPIMAGE_EXTRACT_AND_RUN.
# Copy-and-replace so hard-linked BASE_APPDIR/.env is never mutated in place.
env_tmp="$WORK_DIR/appdir.env.tmp"
if [ -f "$APPDIR/.env" ]; then
	cp "$APPDIR/.env" "$env_tmp"
else
	: > "$env_tmp"
fi
if ! grep -Fxq 'PYTHONDONTWRITEBYTECODE=1' "$env_tmp"; then
	printf '%s\n' 'PYTHONDONTWRITEBYTECODE=1' >> "$env_tmp"
fi
if ! grep -Fxq 'unset APPIMAGE_EXTRACT_AND_RUN' "$env_tmp"; then
	printf '%s\n' 'unset APPIMAGE_EXTRACT_AND_RUN' >> "$env_tmp"
fi
# Match quick-sharun's _sort_env_file() deduplication and appimagetool's canonical
# .env ordering BEFORE generating runtime-manifest.sha256 so `quick-sharun --make-appimage`
# does not alter $APPDIR/.env after its SHA-256 is recorded.
sorted_env=$(LC_ALL=C awk '!seen[$0]++' "$env_tmp" | LC_ALL=C sort)
printf '%s\n' "$sorted_env" > "$env_tmp"
install -Dm644 "$env_tmp" "$APPDIR/.env"
rm -f "$env_tmp"

# Generate and self-verify deterministic SHA-256 manifest for root-staged Host Bridge execution.
# Restricts coverage to headless Host Bridge binaries, waydroid Python runtime, and core libs
# while preserving intra-AppDir symlinks (e.g. SONAME links).
printf '%s\n' "==> Generating deterministic runtime manifest (share/waydroid-aio/runtime-manifest.sha256)..."
manifest_rel="share/waydroid-aio/runtime-manifest.sha256"
manifest_path="$APPDIR/$manifest_rel"
mkdir -p "${manifest_path%/*}"
rm -f "$manifest_path"
manifest_list="$WORK_DIR/runtime-manifest.files"
: > "$manifest_list"
appdir_real=$(realpath -- "$APPDIR")
_emit_manifest_cand() {
	_cand=$1
	[ -n "$_cand" ] || return 0
	case "$_cand" in
		__pycache__|__pycache__/*|*/__pycache__|*/__pycache__/*|*.pyc|*.pyo)
			return 0
			;;
	esac
	if [ -L "$_cand" ]; then
		[ "$_cand" != "bin/waydroid-aio-bridge" ] || return 0
		_target_real=$(realpath -- "$_cand" 2>/dev/null || :)
		case "$_target_real" in
			"${appdir_real}/"*)
				if [ -f "$_target_real" ] && [ ! -L "$_target_real" ]; then
					printf '%s\n' "$_cand"
				fi
				;;
		esac
	elif [ -f "$_cand" ]; then
		printf '%s\n' "$_cand"
	fi
}
(
	cd "$appdir_real"
	if [ -d "bin" ] && [ ! -L "bin" ]; then
		for _bin_item in \
			bin/waydroid-aio-bridge \
			bin/waydroid \
			bin/waydroid.py \
			bin/python3 \
			bin/python3.* \
			bin/nft \
			bin/dnsmasq \
			bin/pgrep \
			bin/init.lxc \
			bin/lxc-*
		do
			[ -e "$_bin_item" ] || [ -L "$_bin_item" ] || continue
			_emit_manifest_cand "$_bin_item"
		done
		if [ -d "bin/tools" ] && [ ! -L "bin/tools" ]; then
			find bin/tools -name '__pycache__' -prune -o \( -type f -o -type l \) ! -name '*.pyc' ! -name '*.pyo' -print | while IFS= read -r cand; do
				_emit_manifest_cand "$cand"
			done
		fi
		if [ -d "bin/data" ] && [ ! -L "bin/data" ]; then
			find bin/data -name '__pycache__' -prune -o \( -type f -o -type l \) ! -name '*.pyc' ! -name '*.pyo' -print | while IFS= read -r cand; do
				_emit_manifest_cand "$cand"
			done
		fi
	fi
	if [ -d "etc/lxc" ] && [ ! -L "etc/lxc" ]; then
		find etc/lxc \( -type f -o -type l \) -print | while IFS= read -r cand; do
			_emit_manifest_cand "$cand"
		done
	fi
	for tree in lib lib64 shared; do
		if [ -d "$tree" ] && [ ! -L "$tree" ]; then
			find "$tree" \
				\( \
					-name '__pycache__' -o \
					-path '*/girepository-1.0' -o \
					-path '*/gtk-3.0' -o \
					-path '*/gtk-4.0' -o \
					-path '*/gdk-pixbuf*' -o \
					-path '*/dri' -o \
					-path '*/vulkan' -o \
					-path '*/share/icons' -o \
					-path '*/share/themes' -o \
					-path '*/share/locale' -o \
					-path '*/site-packages/cairo' -o \
					-path '*/site-packages/pywayland' -o \
					-path '*/gamepad' \
				\) -prune -o \
				\( -type f -o -type l \) \
				! -name '*.pyc' \
				! -name '*.pyo' \
				! -name 'libgtk*' \
				! -name 'libadwaita*' \
				! -name 'libcasilda*' \
				! -name 'libmanette*' \
				! -name 'libshumate*' \
				! -name 'librsvg*' \
				! -name 'libwebkit*' \
				! -name 'libvulkan*' \
				! -name 'libGL*' \
				! -name 'libEGL*' \
				! -name 'libLLVM*' \
				! -name 'libmesa*' \
				-print | while IFS= read -r cand; do
				_emit_manifest_cand "$cand"
			done
			# Include headless GObject Introspection typelibs required by waydroid container runtime
			find "$tree" -path '*/girepository-1.0/*' \( -type f -o -type l \) \
				\( \
					-name 'GLib-*.typelib' -o \
					-name 'GObject-*.typelib' -o \
					-name 'Gio-*.typelib' -o \
					-name 'GModule-*.typelib' \
				\) -print | while IFS= read -r cand; do
				_emit_manifest_cand "$cand"
			done
		fi
	done
	for single in \
		AppRun \
		sharun \
		.env \
		share/dbus-1/system.d/id.waydro.Container.conf \
		share/polkit-1/actions/io.github.waydroid_aio.Desktop.bridge.policy
	do
		if [ -f "$single" ] && [ ! -L "$single" ]; then
			printf '%s\n' "$single"
		fi
	done
) | LC_ALL=C sort -u > "$manifest_list"

if [ ! -s "$manifest_list" ]; then
	printf '%s\n' "ERROR: runtime manifest file list is empty" >&2
	rm -f "$manifest_list"
	exit 1
fi
if find "$APPDIR" -path '*/site-packages/gi/__init__.py' -print -quit 2>/dev/null | grep -q .; then
	if ! grep -q 'site-packages/gi/' "$manifest_list"; then
		printf '%s\n' "ERROR: runtime manifest missing site-packages/gi entries" >&2
		rm -f "$manifest_list"
		exit 1
	fi
fi
if find "$APPDIR" -path '*/girepository-1.0/GLib-*.typelib' -print -quit 2>/dev/null | grep -q .; then
	if ! grep -q 'girepository-1.0/GLib-.*\.typelib$' "$manifest_list"; then
		printf '%s\n' "ERROR: runtime manifest missing headless GLib typelib" >&2
		rm -f "$manifest_list"
		exit 1
	fi
fi
(
	cd "$APPDIR"
	while IFS= read -r rel_file; do
		[ -n "$rel_file" ] || continue
		LC_ALL=C sha256sum -- "$rel_file"
	done < "$manifest_list"
) > "$manifest_path"
rm -f "$manifest_list"
chmod 0644 "$manifest_path"

if [ ! -s "$manifest_path" ] || ! grep -Fq '  bin/waydroid-aio-bridge' "$manifest_path"; then
	printf '%s\n' "ERROR: runtime manifest is missing or incomplete: $manifest_path" >&2
	exit 1
fi
if grep -Eq '  ((.+/)?__pycache__/|.*\.py[co]$)' "$manifest_path"; then
	printf '%s\n' "ERROR: runtime manifest must not contain Python bytecode (__pycache__/*.pyc/*.pyo): $manifest_path" >&2
	exit 1
fi
if [ -d "$APPDIR/bin/data" ] && [ ! -L "$APPDIR/bin/data" ] \
	&& ! grep -Fq '  bin/data/' "$manifest_path"; then
	printf '%s\n' "ERROR: runtime manifest is missing bin/data/ entries: $manifest_path" >&2
	exit 1
fi
if [ -f "$APPDIR/AppRun" ] && [ ! -L "$APPDIR/AppRun" ] \
	&& ! grep -Fq '  AppRun' "$manifest_path"; then
	printf '%s\n' "ERROR: runtime manifest is missing AppRun entry: $manifest_path" >&2
	exit 1
fi
if [ -d "$APPDIR/etc/lxc" ] && [ ! -L "$APPDIR/etc/lxc" ] \
	&& ! grep -Fq '  etc/lxc/' "$manifest_path"; then
	printf '%s\n' "ERROR: runtime manifest is missing etc/lxc/ entries: $manifest_path" >&2
	exit 1
fi
if ! (cd "$APPDIR" && LC_ALL=C sha256sum -c --quiet "$manifest_rel"); then
	printf '%s\n' "ERROR: runtime manifest self-verification failed: $manifest_path" >&2
	exit 1
fi

# ---------------------------------------------------------------------------
# 4. Build uruntime AppImage with APPIMAGE_EXTRACT_AND_RUN=1
# ---------------------------------------------------------------------------
if [ "$FAST_COMPRESS" = 1 ]; then
	printf '%s\n' "==> Building $OUTPATH/$OUTNAME (FAST_COMPRESS=1)..."
	export DWARFS_COPT="${DWARFS_COPT:--l1}"
	export URUNTIME_PRELOAD="${URUNTIME_PRELOAD:-1}"
else
	printf '%s\n' "==> Building $OUTPATH/$OUTNAME..."
fi

rm -f "$OUTPATH/$OUTNAME" "$OUTPATH/$OUTNAME.zsync"
ADD_PERMA_ENV_VARS="${ADD_PERMA_ENV_VARS:+$ADD_PERMA_ENV_VARS
}APPIMAGE_EXTRACT_AND_RUN=1" run_with_timeout "$PACK_TIMEOUT" "$QUICK_SHARUN" --make-appimage

# Guard against any post-manifest mutation of $APPDIR (e.g. .env rewriting) during --make-appimage.
if ! (cd "$APPDIR" && LC_ALL=C sha256sum -c --quiet "$manifest_rel"); then
	printf '%s\n' "ERROR: runtime manifest verification failed after --make-appimage: $manifest_path" >&2
	exit 1
fi

if ! "$OUTPATH/$OUTNAME" --appimage-envs | grep -Fxq 'APPIMAGE_EXTRACT_AND_RUN=1'; then
	printf '%s\n' 'ERROR: AppImage is missing its APPIMAGE_EXTRACT_AND_RUN=1 permanent env' >&2
	exit 1
fi

(
	cd "$OUTPATH"
	sha256sum "$OUTNAME" > "${OUTNAME}.sha256"
	cp "${OUTNAME}.sha256" SHA256SUMS
)

if [ -n "${HOST_UID:-}" ] && [ -n "${HOST_GID:-}" ]; then
	chown -R "$HOST_UID:$HOST_GID" "$OUTPATH" 2>/dev/null || :
fi

if [ "${SKIP_APPIMAGE_TEST:-0}" != 1 ]; then
	if [ -z "${DISPLAY:-}" ] && command -v xvfb-run >/dev/null 2>&1; then
		run_with_timeout "$TEST_TIMEOUT" xvfb-run -a "$QUICK_SHARUN" --simple-test "$OUTPATH/$OUTNAME"
	else
		run_with_timeout "$TEST_TIMEOUT" "$QUICK_SHARUN" --simple-test "$OUTPATH/$OUTNAME"
	fi
fi

printf '%s\n' "==> Done: $OUTPATH/$OUTNAME (checksum: $OUTPATH/${OUTNAME}.sha256)"
