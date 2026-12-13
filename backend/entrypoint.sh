#!/bin/sh
set -e

# Default ports
ECM_PORT=${ECM_PORT:-6100}
ECM_HTTPS_PORT=${ECM_HTTPS_PORT:-6143}

# Durable-data location. Mirrors backend/config.py's CONFIG_DIR resolution
# (same env var, same /config default) so the persistence warning below talks
# about the directory the application actually writes to.
CONFIG_DIR=${CONFIG_DIR:-/config}

# PUID/PGID defaults (match typical first non-root user)
PUID=${PUID:-1000}
PGID=${PGID:-1000}

# Colors for output
GREEN='\033[0;32m'
RED='\033[0;31m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
NC='\033[0m' # No Color

# Unicode symbols
CHECK_MARK="✓"
CROSS_MARK="✗"
ARROW="→"

# Print functions
print_header() {
    echo ""
    echo "${BLUE}════════════════════════════════════════════════════════════${NC}"
    echo "${BLUE}  Enhanced Channel Manager - Startup Preflight Checks${NC}"
    echo "${BLUE}════════════════════════════════════════════════════════════${NC}"
    echo ""
}

print_success() {
    echo "${GREEN}${CHECK_MARK}${NC} $1"
}

print_error() {
    echo "${RED}${CROSS_MARK}${NC} $1"
}

print_warning() {
    echo "${YELLOW}!${NC} $1"
}

print_info() {
    echo "${BLUE}${ARROW}${NC} $1"
}

# A continuation line of the message printed just before it: indented, with
# no glyph and no colour, so a multi-line warning or error carries exactly one
# severity marker (bead enhancedchannelmanager-4ysp0). Stacked glyphs on every
# line survive colour-stripping in piped logs and read as noise.
print_detail() {
    echo "  $1"
}

# --- Interpreter resolution (bead enhancedchannelmanager-0oi96) ------------
# ECM's dependencies live in the image virtualenv at /opt/venv, which the
# Dockerfile puts on PATH. Resolving `python3`/`uvicorn` through PATH made
# every check below silently follow an operator-side PATH override (or a
# bind mount shadowing /opt/venv) down to the Debian system interpreter —
# which reports a reassuring "Python 3.12.13" while having none of ECM's
# packages. Field symptom on 0.18.0: "✗ Required Python packages missing"
# followed by ModuleNotFoundError: No module named 'fastapi'.
#
# So resolve both binaries ONCE, here, pinned to absolute venv paths, and
# use those everywhere. Both stay overridable (custom images may put the
# venv elsewhere) and both fall back to a PATH lookup if the pinned path is
# not executable, so an image without /opt/venv behaves as it did before.
#
# The [ ! -x ] fallbacks below cannot tell "the default pin is absent, fall
# back" from "the operator set this explicitly and typo'd it, fall back
# wrongly" (bead enhancedchannelmanager-wpzo6). Capture the override BEFORE
# the default expansion erases the distinction, so check_python can say which
# one happened — a discarded override that resolves something else silently
# hands the operator back the same diagnostics that sent them here.
VENV_BIN=/opt/venv/bin

# Repair PATH before anything resolves through it (bead
# enhancedchannelmanager-v7n0d). The Dockerfile's ENV PATH=/opt/venv/bin:...
# is exactly what a Portainer/Unraid/Watchtower recreate overwrites with the
# old container's value. The pins below rescue the interpreter and launcher,
# but su-exec, the uvicorn process and the app's own ffprobe/ffmpeg lookups all
# inherit PATH, so put the virtualenv back in front for every later caller.
# The container's own value is kept for the diagnostics and the stale-PATH
# warning: that is the value the operator has to edit. Deliberately not done
# with an ENV ECM_PYTHON in the Dockerfile, which a recreate would copy
# forward stale in just the same way.
_ecm_container_path=$PATH
PATH="${VENV_BIN}:${PATH}"
export PATH

ECM_PYTHON_DISCARDED=""
ECM_UVICORN_DISCARDED=""

_ecm_python_override=${ECM_PYTHON:-}
ECM_PYTHON="${ECM_PYTHON:-${VENV_BIN}/python}"
if [ ! -x "$ECM_PYTHON" ]; then
    ECM_PYTHON_DISCARDED=$_ecm_python_override
    ECM_PYTHON=$(command -v python3 2>/dev/null || echo "$ECM_PYTHON")
fi

_ecm_uvicorn_override=${ECM_UVICORN:-}
ECM_UVICORN="${ECM_UVICORN:-${VENV_BIN}/uvicorn}"
if [ ! -x "$ECM_UVICORN" ]; then
    ECM_UVICORN_DISCARDED=$_ecm_uvicorn_override
    ECM_UVICORN=$(command -v uvicorn 2>/dev/null || echo "$ECM_UVICORN")
fi

# Emitted on any interpreter-related preflight failure. The whole point is
# that the first log paste an operator sends is enough to diagnose the
# case — which interpreter we actually ran, what environment it came from,
# and whether the image virtualenv is still where we expect it.
#
# Operator voice (bead enhancedchannelmanager-4ysp0): the dump is indented
# detail under the red error that precedes it, each value says what a good one
# looks like, and the fix is one yellow warning that names WHERE the override
# lives. The field case was a stray PATH in the container's environment
# variables, carried over by an update flow.
print_python_diagnostics() {
    print_detail "ECM started the wrong Python, or could not start one. What it found:"
    print_detail "  resolved python : ${ECM_PYTHON}"
    if [ -x "$ECM_UVICORN" ]; then
        print_detail "  resolved uvicorn: ${ECM_UVICORN}"
    else
        print_detail "  resolved uvicorn: ${ECM_UVICORN} (NOT EXECUTABLE: the app launch would fail here too)"
    fi
    print_detail "  sys.prefix      : $("$ECM_PYTHON" -I -c 'import sys; print(sys.prefix)' 2>/dev/null || echo '<interpreter did not run>') (ECM's own Python reports ${VENV_BIN%/bin}; anything else is the wrong one)"
    print_detail "  PATH            : ${_ecm_container_path}"
    # A stale inherited PYTHONHOME breaks the venv interpreter whatever the
    # pin says (bead v7n0d), so a clean-looking paste must show these too.
    print_detail "  PYTHONHOME      : ${PYTHONHOME:-(not set)}"
    print_detail "  PYTHONPATH      : ${PYTHONPATH:-(not set)}"
    print_detail "  VIRTUAL_ENV     : ${VIRTUAL_ENV:-(not set)}"
    if [ -x "${VENV_BIN}/python" ]; then
        print_detail "  ${VENV_BIN}/python: present"
    else
        print_detail "  ${VENV_BIN}/python: MISSING (the image virtualenv is not where ECM expects it)"
    fi
    print_warning "Fix: ECM's packages live in the image virtualenv at ${VENV_BIN%/bin}, and this container's settings hide it."
    print_detail "Usually an old PATH value was copied in by a Portainer, Unraid or Watchtower update. Remove PATH"
    print_detail "from the container's environment variables (or from 'environment:' in compose), and remove any"
    print_detail "volume mounted over ${VENV_BIN%/bin}, then recreate the container. Custom image with the virtualenv"
    print_detail "somewhere else? Set ECM_PYTHON and ECM_UVICORN to its python and uvicorn instead."
}

# --- Stale inherited environment (bead enhancedchannelmanager-v7n0d) -------
# Portainer, Unraid and Watchtower "update/recreate" copy the old container's
# environment onto the new image, image-baked values included. ECM_VERSION is
# read live by /api/health, /api/version and the build-info metric, so such a
# container reports a version that is not the code it runs, and that string
# lands in the next bug report. The code's own version is APP_VERSION in
# routers/backup.py, a version touchpoint kept equal to frontend/package.json
# (test_version_touchpoint_consistency.py), which CI passes as the ECM_VERSION
# build arg. GIT_COMMIT and RELEASE_CHANNEL have no in-code copy to compare
# against, but they are copied by the same mechanism, so the fix names them.
#
# Usage: ecm_code_version [app dir]   (prints nothing if it cannot tell)
ecm_code_version() {
    sed -n 's/^APP_VERSION = "\([^"]*\)"$/\1/p' "${1:-/app}/routers/backup.py" 2>/dev/null | head -n 1
}

# Advisory, never fatal: a stale value is wrong, not dangerous.
#
# Usage: check_inherited_environment [app dir]   (tests pass the source tree)
check_inherited_environment() {
    _code_version=$(ecm_code_version "${1:-/app}")
    if [ -n "${ECM_VERSION:-}" ] && [ "$ECM_VERSION" != "unknown" ] \
        && [ -n "$_code_version" ] && [ "$ECM_VERSION" != "$_code_version" ]; then
        print_warning "This container's environment was carried over from an older ECM container."
        print_detail "ECM_VERSION is ${ECM_VERSION}, but the ECM code in this image is ${_code_version}, so ECM reports the"
        print_detail "wrong version (in /api/health, the logs and bug reports). Updates in Portainer, Unraid or Watchtower"
        print_detail "can copy the old container's environment variables onto the new image. Fix: remove ECM_VERSION,"
        print_detail "GIT_COMMIT and RELEASE_CHANNEL from the container's environment variables (or from 'environment:'"
        print_detail "in compose), then recreate the container. The image supplies the right values."
    fi

    # Only meaningful when the virtualenv exists: an image without it is a
    # supported configuration, not a stale one.
    case ":${_ecm_container_path}:" in
        *":${VENV_BIN}:"*) ;;
        *)
            if [ -d "$VENV_BIN" ]; then
                print_warning "PATH in this container's environment does not include ${VENV_BIN}. ECM added it for this run."
                print_detail "An old PATH value was probably copied in by a Portainer, Unraid or Watchtower update. Remove PATH"
                print_detail "from the container's environment variables (or from 'environment:' in compose), then recreate"
                print_detail "the container."
            fi
            ;;
    esac
    return 0
}

setup_user() {
    print_info "Setting up user/group identity..."
    print_info "PUID=${PUID} PGID=${PGID}"

    # Create/modify the appuser group to match PGID
    CURRENT_GID=$(id -g appuser 2>/dev/null || echo "")
    if [ "$CURRENT_GID" != "$PGID" ]; then
        # Check if a group with this GID already exists
        EXISTING_GROUP=$(getent group "$PGID" 2>/dev/null | cut -d: -f1 || true)
        if [ -n "$EXISTING_GROUP" ] && [ "$EXISTING_GROUP" != "appuser" ]; then
            groupmod -g "99${PGID}" "$EXISTING_GROUP" 2>/dev/null || true
        fi
        groupmod -o -g "$PGID" appuser 2>/dev/null || true
    fi

    # Modify appuser UID to match PUID
    CURRENT_UID=$(id -u appuser 2>/dev/null || echo "")
    if [ "$CURRENT_UID" != "$PUID" ]; then
        # Check if a user with this UID already exists
        EXISTING_USER=$(getent passwd "$PUID" 2>/dev/null | cut -d: -f1 || true)
        if [ -n "$EXISTING_USER" ] && [ "$EXISTING_USER" != "appuser" ]; then
            usermod -o -u "99${PUID}" "$EXISTING_USER" 2>/dev/null || true
        fi
        usermod -o -u "$PUID" appuser 2>/dev/null || true
    fi

    print_success "Running as uid=$(id -u appuser) gid=$(id -g appuser)"
}

# Preflight check functions
check_python() {
    print_info "Checking Python environment..."

    # An explicit override we could not use (bead enhancedchannelmanager-wpzo6).
    # Advisory, not fatal: whatever we fell back to still has to pass the
    # checks below, and those report the path they actually used.
    if [ -n "$ECM_PYTHON_DISCARDED" ]; then
        print_warning "ECM_PYTHON=${ECM_PYTHON_DISCARDED} is not executable — falling back to a PATH lookup"
    fi
    if [ -n "$ECM_UVICORN_DISCARDED" ]; then
        print_warning "ECM_UVICORN=${ECM_UVICORN_DISCARDED} is not executable — falling back to a PATH lookup"
    fi

    # No pipe in the condition: piping to `cut` would mask the interpreter's
    # own exit status (the pipeline reports cut's), so a missing interpreter
    # would read as success.
    # Every interpreter call that runs as root passes -I (bead
    # enhancedchannelmanager-f88y3.3): preflight runs with cwd /app, which
    # appuser can write, and plain `python -c` puts the cwd first on sys.path
    # and honors PYTHONPATH. -I drops both and the user site directory, so a
    # planted fastapi.py or json.py cannot run as root. The venv's own
    # site-packages are unaffected.
    if PYTHON_VERSION_RAW=$("$ECM_PYTHON" -I --version 2>&1); then
        PYTHON_VERSION=$(echo "$PYTHON_VERSION_RAW" | cut -d' ' -f2)
        print_success "Python ${PYTHON_VERSION} found at ${ECM_PYTHON}"
    else
        print_error "Python 3 not found (tried: ${ECM_PYTHON})"
        print_python_diagnostics
        return 1
    fi

    # Check if we can import main modules
    if "$ECM_PYTHON" -I -c "import fastapi, uvicorn" 2>/dev/null; then
        print_success "FastAPI and Uvicorn available"
    else
        print_error "Required Python packages missing from ${ECM_PYTHON}"
        print_python_diagnostics
        return 1
    fi

    # `import uvicorn` above proves the MODULE is importable, which says
    # nothing about the launcher script this entrypoint execs — uvicorn ships
    # only in the virtualenv, so an all-green preflight was still followed by
    # a bare not-found from the exec line (bead enhancedchannelmanager-wpzo6).
    if [ ! -x "$ECM_UVICORN" ]; then
        print_error "Uvicorn launcher not executable: ${ECM_UVICORN}"
        print_python_diagnostics
        return 1
    fi
    print_success "Uvicorn launcher at ${ECM_UVICORN}"

    return 0
}

# --- Config persistence (bead enhancedchannelmanager-ebl4n) ----------------
# Is CONFIG_DIR backed by a bind mount or a named volume, rather than by the
# container's own writable layer? /proc/self/mountinfo is the one place both
# kinds show up from inside the container (field 5 is the mount point), and
# it is readable without privileges. A mount on an ANCESTOR of CONFIG_DIR
# counts too — the data is durable either way, and a false "your data is
# ephemeral" would be worse than saying nothing.
#
# The field-5 comparison below is exact rather than a substring match: a
# sibling mount (/config-backup) must not satisfy the check for /config. The
# kernel octal-escapes space, tab, newline and backslash in that field (\040,
# \011, \012, \134), so it is unescaped first and then compared with the raw
# CONFIG_DIR (bead enhancedchannelmanager-bvic4). The directory reaches awk
# through ENVIRON, not `-v`, because `-v` would process backslash escapes in
# the path itself.
#
# A mount is not automatically durable (also bead bvic4). tmpfs and ramfs are
# mounts that live in memory and vanish on every restart, so the filesystem
# type (the field after the " - " separator) decides. The mount NEAREST to
# CONFIG_DIR is the one that holds the data, and of two mounts on the same
# point the later line is the one on top.
#
# The mountinfo path is the second ARGUMENT, defaulting to the kernel's, and
# never an environment variable (bead enhancedchannelmanager-nz8q4 item 2). It
# used to be ECM_MOUNTINFO, a test seam shipped as public surface: one stray or
# inherited value silently disabled the check, because unreadable fails open.
#
# Prints one of:
#   volume          a disk-backed mount (bind mount or named volume)
#   memory <type>   a tmpfs or ramfs mount
#   layer           no mount: the container's own writable layer
#   unknown         the mount table could not be read
#
# Usage: config_dir_storage <dir> [mountinfo]
config_dir_storage() {
    _dir=$1
    _mountinfo=${2:-/proc/self/mountinfo}

    if [ ! -r "$_mountinfo" ]; then
        echo unknown
        return 0
    fi

    _ecm_storage_dir="$_dir" awk '
        function unescape(s,   out, i, c, code) {
            out = ""
            for (i = 1; i <= length(s); i++) {
                c = substr(s, i, 1)
                code = substr(s, i + 1, 3)
                if (c == "\\" && code ~ /^[0-7][0-7][0-7]$/) {
                    if (code == "040") c = " "
                    else if (code == "011") c = "\t"
                    else if (code == "012") c = "\n"
                    else if (code == "134") c = "\\"
                    else c = c code
                    i += 3
                }
                out = out c
            }
            return out
        }
        BEGIN { dir = ENVIRON["_ecm_storage_dir"]; best = -1 }
        {
            mp = unescape($5)
            if (mp == "/") next
            if (mp != dir && substr(dir, 1, length(mp) + 1) != mp "/") next
            fstype = ""
            for (i = 7; i <= NF; i++) {
                if ($i == "-") { fstype = $(i + 1); break }
            }
            if (length(mp) >= best) { best = length(mp); type = fstype }
        }
        END {
            if (best < 0) print "layer"
            else if (type == "tmpfs" || type == "ramfs") print "memory " type
            else print "volume"
        }
    ' "$_mountinfo" || echo unknown
}

# Advisory, never fatal: a first-run or throwaway container legitimately has
# no mount. But the operator has to be told, because every recreate — including
# the Portainer/Unraid/Watchtower "update" flow — silently destroys the lot.
#
# Usage: check_config_persistence [mountinfo]   (tests pass a recording)
check_config_persistence() {
    # Compare the canonical path with mountinfo, which lists real mount
    # points: "/config/" and a symlinked parent must not miss the mount.
    _storage_dir=$(canonical_dir "$CONFIG_DIR" 2>/dev/null) || _storage_dir=$CONFIG_DIR
    _storage=$(config_dir_storage "$_storage_dir" "${1:-}")
    case "$_storage" in
        volume)
            print_success "Config directory ${CONFIG_DIR} is on a mounted volume (data persists across recreates)"
            return 0
            ;;
        unknown)
            # Cannot tell: say so, in neither direction (bead bvic4). A false
            # "your data is ephemeral" and a false "data persists" both cost.
            print_info "Could not tell whether ${CONFIG_DIR} is on a mounted volume (the mount table is unreadable)"
            return 0
            ;;
        # One headline glyph, then detail lines (bead 4ysp0): this prints on
        # every startup of an unmounted container, so cadence matters. The
        # order is danger, stakes, fix, then the copy-out caveat, whose
        # meaning bead 0ichz set: copy the directory out while running, never
        # stop a --rm container first, and a Settings backup is not enough.
        memory\ *)
            print_warning "DATA IS NOT PERSISTENT: ${CONFIG_DIR} is an in-memory ${_storage#memory } mount."
            print_detail "Everything ECM stores (settings.json, journal.db, logos, TLS certificates) lives in memory and"
            print_detail "is deleted whenever the container stops, restarts or is recreated."
            ;;
        *)
            print_warning "DATA IS NOT PERSISTENT: ${CONFIG_DIR} is not a mounted volume."
            print_detail "Everything ECM stores (settings.json, journal.db, logos, TLS certificates) is deleted when this"
            print_detail "container is removed or recreated, including an update in Portainer, Unraid or Watchtower."
            ;;
    esac
    print_detail "Fix: mount a volume at ${CONFIG_DIR} ('-v ecm-config:${CONFIG_DIR}', or 'volumes: [\"ecm-config:${CONFIG_DIR}\"]' in compose), then recreate."
    print_detail "Already have data here? Copy the whole ${CONFIG_DIR} directory out while the container is still running:"
    print_detail "'docker cp <container>:${CONFIG_DIR} ./ecm-config-copy'. Do NOT stop the container first: a container"
    print_detail "started with --rm is deleted when it stops, and its data goes with it. A Settings -> Backup & Restore"
    print_detail "backup is not enough on its own: it does not restore ECM accounts, rules or schedules."
    print_detail "Step-by-step recovery: https://motwakorb.github.io/enhancedchannelmanager/user_guide/troubleshooting/container-wont-start/#no-mounted-config-rescue-your-data"
    return 0
}

# Canonical form of an absolute directory that may not exist yet: trailing
# slashes stripped and every symlink resolved. readlink -f (BusyBox and
# coreutils) needs an existing path, so it resolves the deepest existing
# ancestor and the missing tail is appended, which is what `mkdir -p` would
# then create. A dangling symlink counts as existing, so it is resolved (or
# refused), never walked past. Fails if resolution fails.
#
# Usage: canonical_dir <absolute dir>
canonical_dir() {
    _cd_path=$1
    while [ "$_cd_path" != "/" ] && [ "${_cd_path%/}" != "$_cd_path" ]; do
        _cd_path=${_cd_path%/}
    done
    _cd_head=$_cd_path
    _cd_tail=""
    while [ "$_cd_head" != "/" ] && [ ! -e "$_cd_head" ] && [ ! -L "$_cd_head" ]; do
        _cd_tail="/${_cd_head##*/}${_cd_tail}"
        _cd_head=${_cd_head%/*}
        [ -n "$_cd_head" ] || _cd_head=/
    done
    _cd_real=$(readlink -f "$_cd_head" 2>/dev/null) || return 1
    [ -n "$_cd_real" ] || return 1
    # printf, not echo: dash's echo would interpret a backslash in the path.
    if [ "$_cd_real" = "/" ]; then
        printf '%s\n' "${_cd_tail:-/}"
    else
        printf '%s\n' "${_cd_real}${_cd_tail}"
    fi
}

# Is <path> (canonical, no trailing slash) a location root must never hand to
# appuser? Policies:
#   mcp     one chown plus chmod 700 on a single directory (MCP_SECRETS_DIR)
#   config  a recursive chown -R (CONFIG_DIR), so /run/... is refused as well
# Both refuse the code and system TREES, not only their names: owning
# /opt/venv, say, would give appuser the python root runs on every start and
# in every healthcheck. /run/..., /var/lib/..., /srv/..., /data and
# /config/... stay usable.
#
# Usage: is_refused_root_target <policy> <path>
is_refused_root_target() {
    case "$2" in
        /|/bin|/bin/*|/sbin|/sbin/*|/lib*|/usr|/usr/*|/etc|/etc/*|/opt|/opt/*) return 0 ;;
        /proc|/proc/*|/sys|/sys/*|/dev|/dev/*|/boot|/boot/*|/root|/root/*|/app|/app/*) return 0 ;;
        /home|/mnt|/media|/run|/srv|/tmp|/var) return 0 ;;
    esac
    if [ "$1" = "config" ]; then
        case "$2" in
            /run/*) return 0 ;;
        esac
    fi
    return 1
}

# Refuse the path shapes where a root-run "prepare this directory" becomes
# "re-own something else". Shared by every operator-supplied directory the
# preflight chowns as root: MCP_SECRETS_DIR (bead enhancedchannelmanager-04c0u.8)
# and CONFIG_DIR, whose `chown -R` is recursive (bead
# enhancedchannelmanager-nz8q4).
#
# The security review of nz8q4 bypassed an exact-name list with //etc,
# /./etc, /config/../etc, /etc/., /opt/venv, /dev/shm and an intermediate
# symlink (/data -> / with CONFIG_DIR=/data/etc). So: no ".", ".." or "//"
# components at all, and both the path as written and its resolved form must
# pass the policy. On success the resolved form is left in
# ROOT_TARGET_REAL for the caller to operate on.
#
# Usage: refuse_unsafe_root_target <VARIABLE NAME> <dir> <example dir> <policy>
refuse_unsafe_root_target() {
    target_name="$1"
    target_dir="$2"
    target_example="$3"
    target_policy="${4:-mcp}"
    ROOT_TARGET_REAL=""

    # An absolute path is the only shape a mount target can legitimately have.
    case "$target_dir" in
        /*) ;;
        *)
            print_error "${target_name} must be an absolute path, got ${target_dir}"
            return 1
            ;;
    esac

    case "$target_dir" in
        *//*|*/./*|*/../*|*/.|*/..)
            print_error "${target_name} must not contain '.', '..' or '//' path components, got ${target_dir}"
            return 1
            ;;
    esac

    normalized_target_dir="$target_dir"
    while [ "$normalized_target_dir" != "/" ] \
        && [ "${normalized_target_dir%/}" != "$normalized_target_dir" ]; do
        normalized_target_dir="${normalized_target_dir%/}"
    done
    if is_refused_root_target "$target_policy" "$normalized_target_dir"; then
        print_error "${target_name} refuses the system directory ${target_dir}"
        print_error "  Point it at a dedicated directory, e.g. ${target_example}."
        return 1
    fi

    if ! resolved_target_dir=$(canonical_dir "$normalized_target_dir"); then
        print_error "${target_name} refuses ${target_dir}: its path could not be resolved (a broken symbolic link?)"
        return 1
    fi
    if is_refused_root_target "$target_policy" "$resolved_target_dir"; then
        print_error "${target_name} refuses ${target_dir}: it resolves to the system directory ${resolved_target_dir}"
        print_error "  Point it at a dedicated directory, e.g. ${target_example}."
        return 1
    fi
    ROOT_TARGET_REAL=$resolved_target_dir
    return 0
}

# Prepare the MCP sidecar credential projection while we are still root
# (bead enhancedchannelmanager-04c0u.8).
#
# Under the MCP overlay MCP_SECRETS_DIR is a SEPARATE mount from CONFIG_DIR,
# and nothing else in the container prepares it:
#
#   * a brand-new Docker named volume is created root:root 0755, and
#   * a bind mount arrives owned by whatever host uid created the directory,
#
# so after the exec-time drop to `su-exec appuser` the backend cannot create
# ``api-key`` or ``mcp-service.json`` there. That is not a degraded sidecar:
# backend/main.py materializes the private projection inside the FastAPI
# startup handler, and an exception out of a startup handler aborts the ASGI
# lifespan ("Application startup failed. Exiting."), so the whole of ECM fails
# to start. Chowning here is what makes a first-run deployment work with no
# manual privilege step, for ANY PUID/PGID — setup_user() has already moved
# appuser onto the requested uid/gid by the time this runs.
#
# Parameterised rather than hardcoded so backend/tests/unit/
# test_entrypoint_mcp_projection.py can exercise the real function without
# root or su-exec, and so no new operator-settable environment seam is created
# (the mistake the former ECM_MOUNTINFO made, bead
# enhancedchannelmanager-nz8q4 item 2).
#
# Usage: prepare_mcp_projection_dir <dir> <user> <group> <probe-runner...>
prepare_mcp_projection_dir() {
    projection_dir="$1"
    projection_user="$2"
    projection_group="$3"
    shift 3

    if [ -z "$projection_dir" ]; then
        return 0
    fi
    if [ "$projection_dir" = "$CONFIG_DIR" ]; then
        # No overlay: the projection lands in CONFIG_DIR, which the config
        # checks above already create, chown and probe. Nothing extra to do.
        return 0
    fi

    # Everything below this point runs as ROOT, before the exec-time drop to
    # `su-exec appuser`, on a path taken verbatim from MCP_SECRETS_DIR. That makes
    # this a privileged sink, so refuse the shapes where "prepare this
    # directory" becomes "re-own something else".
    refuse_unsafe_root_target MCP_SECRETS_DIR "$projection_dir" \
        /run/secrets/ecm-mcp mcp || return 1

    # A symlinked final component is the one real boundary crossing here.
    # `mkdir -p` returns 0 on a symlink that resolves to a directory, so the
    # writability probe below never fires, and both `chown` and `chmod`
    # dereference the link: a host account with write access to a bind-mounted
    # parent plants `mcp-secrets -> ../../etc` and collects a root-in-container
    # `chown appuser /etc` plus `chmod 700 /etc`. Note this would be NEW
    # surface — the pre-existing `chown -R appuser:appuser /config` does not
    # follow symlinks encountered during traversal. The other link shapes
    # (symlink to a file, broken link, plain file) already fail closed at the
    # mkdir; this refuses them by name too rather than by accident.
    if [ -L "$projection_dir" ]; then
        print_error "MCP credential projection ${projection_dir} is a symbolic link"
        print_error "  Refusing to chown/chmod through it — that would re-own the link target."
        print_error "  Replace it with a real directory, or point MCP_SECRETS_DIR at one."
        return 1
    fi

    if ! mkdir -p "$projection_dir" 2>/dev/null; then
        print_error "Failed to create MCP credential projection directory ${projection_dir}"
        return 1
    fi

    # Ownership is the mechanism, not the mode: the projected files are 0600
    # and the sidecar can read them only because it shares PUID/PGID with ECM.
    chown "${projection_user}:${projection_group}" "$projection_dir" 2>/dev/null || true
    chmod 700 "$projection_dir" 2>/dev/null || true

    # The probe is the check. chown/chmod above are best-effort because the
    # directory may already be correct without us being root; what must hold
    # is that the account ECM runs as can actually create a file here.
    if "$@" touch "${projection_dir}/.mcp_write_test" 2>/dev/null; then
        rm -f "${projection_dir}/.mcp_write_test"
        print_success "MCP credential projection ${projection_dir} is writable"
        return 0
    fi

    print_error "MCP credential projection ${projection_dir} is not writable by ${projection_user}"
    print_error "  ECM writes ${projection_dir}/api-key and ${projection_dir}/mcp-service.json there."
    print_error "  Fix: chown it to PUID=${PUID} PGID=${PGID} on the host (bind mount), or"
    print_error "  remove the volume and recreate the container so ECM can initialize it."
    return 1
}

check_filesystem() {
    print_info "Checking filesystem..."

    # CONFIG_DIR, not a literal /config, everywhere below (bead
    # enhancedchannelmanager-nz8q4): the application writes wherever
    # CONFIG_DIR points, so that is the directory that has to be created,
    # owned by appuser and probed. The recursive chown below runs as root on
    # an operator string, so refuse the unsafe shapes first.
    refuse_unsafe_root_target CONFIG_DIR "$CONFIG_DIR" /config config || return 1
    # Every privileged operation below acts on the resolved path the check
    # above approved, not on the operator's text, so the path that is
    # checked is the path that is chowned.
    _config_real=$ROOT_TARGET_REAL
    # A symlinked CONFIG_DIR would hand the root chown/chmod below to the
    # link target, for example a link planted in a bind-mounted parent.
    if [ -L "${CONFIG_DIR%/}" ]; then
        print_error "Config directory ${CONFIG_DIR} is a symbolic link"
        print_error "  Refusing to chown/chmod through it, because that would re-own the link target."
        print_error "  Replace it with a real directory, or point CONFIG_DIR at one."
        return 1
    fi

    # Check config directory
    if [ -d "$_config_real" ]; then
        print_success "Config directory ${CONFIG_DIR} exists"
    else
        print_warning "Config directory ${CONFIG_DIR} missing, creating..."
        mkdir -p "$_config_real" || {
            print_error "Failed to create config directory ${CONFIG_DIR}"
            return 1
        }
        print_success "Config directory created"
    fi

    # Ensure subdirectories exist (volume mounts lose Dockerfile-created dirs)
    mkdir -p "${_config_real}/tls" "${_config_real}/uploads/logos"

    # Shared runtime lock directory follows the final PUID/PGID selected above.
    mkdir -p /run/ecm
    chown appuser:appuser /run/ecm
    chmod 700 /run/ecm

    # Fix permissions
    chown -R appuser:appuser "$_config_real" 2>/dev/null || true
    chmod 700 "${_config_real}/tls"

    # Check if writable
    if su-exec appuser touch "${_config_real}/.write_test" 2>/dev/null; then
        rm -f "${_config_real}/.write_test"
        print_success "Config directory is writable"
    else
        print_error "Config directory ${CONFIG_DIR} is not writable"
        return 1
    fi

    # MCP sidecar credential projection (…-04c0u.8) — see the function above.
    prepare_mcp_projection_dir \
        "${MCP_SECRETS_DIR:-}" appuser appuser su-exec appuser || return 1

    # Check frontend build
    if [ -d "/app/static" ]; then
        print_success "Frontend build found"
    else
        print_warning "Frontend build directory not found"
    fi

    return 0
}

check_network() {
    print_info "Checking network configuration..."

    # Check if HTTP port is available
    if ! netstat -tuln 2>/dev/null | grep -q ":${ECM_PORT} "; then
        print_success "Port ${ECM_PORT} (HTTP) is available"
    else
        print_warning "Port ${ECM_PORT} (HTTP) is already in use"
    fi

    # Check if HTTPS port is available
    if ! netstat -tuln 2>/dev/null | grep -q ":${ECM_HTTPS_PORT} "; then
        print_success "Port ${ECM_HTTPS_PORT} (HTTPS) is available"
    else
        print_warning "Port ${ECM_HTTPS_PORT} (HTTPS) is already in use"
    fi

    return 0
}

check_application() {
    print_info "Checking application modules..."

    # Check if main.py exists
    if [ -f "/app/main.py" ]; then
        print_success "Application entry point found"
    else
        print_error "Application entry point (main.py) not found"
        return 1
    fi

    # Try to import the app module
    # This probe must import /app/main.py, so it needs /app on sys.path and
    # cannot use -I. /app is appuser-writable, so it runs as appuser, the
    # account the app itself runs as, never as root (bead
    # enhancedchannelmanager-f88y3.3).
    cd /app
    if su-exec appuser "$ECM_PYTHON" -c "import main" 2>/dev/null; then
        print_success "Application module loads successfully"
    else
        print_error "Application module failed to load"
        echo ""
        echo "${RED}Full traceback:${NC}"
        su-exec appuser "$ECM_PYTHON" -c "import main" 2>&1
        echo ""
        print_python_diagnostics
        return 1
    fi

    return 0
}

check_tls_config() {
    # Check if TLS is configured (informational only - app manages HTTPS).
    # Same CONFIG_DIR as the application's tls/settings.py (bead
    # enhancedchannelmanager-nz8q4). The path and the default port reach
    # Python as argv, never spliced into the source: both are operator
    # strings, and a quote in either used to be Python syntax.
    TLS_CONFIG="${CONFIG_DIR}/tls_settings.json"
    TLS_CERT="${CONFIG_DIR}/tls/cert.pem"
    TLS_KEY="${CONFIG_DIR}/tls/key.pem"

    if [ -f "$TLS_CONFIG" ]; then
        TLS_ENABLED=$("$ECM_PYTHON" -I -c "import json, sys; print(json.load(open(sys.argv[1])).get('enabled', False))" "$TLS_CONFIG" 2>/dev/null || echo "False")
        HTTPS_PORT=$("$ECM_PYTHON" -I -c "import json, sys; print(json.load(open(sys.argv[1])).get('https_port', sys.argv[2]))" "$TLS_CONFIG" "$ECM_HTTPS_PORT" 2>/dev/null || echo "$ECM_HTTPS_PORT")

        if [ "$TLS_ENABLED" = "True" ] && [ -f "$TLS_CERT" ] && [ -f "$TLS_KEY" ]; then
            print_success "TLS enabled with valid certificates"
            print_info "HTTPS will start on port $HTTPS_PORT (managed by application)"
        elif [ "$TLS_ENABLED" = "True" ]; then
            print_warning "TLS enabled but certificates not found"
        else
            print_info "TLS not enabled"
        fi
    else
        print_info "TLS not configured"
    fi
}

print_startup_info() {
    echo ""
    echo "${GREEN}════════════════════════════════════════════════════════════${NC}"
    echo "${GREEN}  All preflight checks passed!${NC}"
    echo "${GREEN}════════════════════════════════════════════════════════════${NC}"
    echo ""
    print_info "Starting Enhanced Channel Manager..."
    print_info "HTTP Server: http://0.0.0.0:${ECM_PORT}"
    print_info "HTTPS Server: Managed by application (if TLS enabled)"
    print_info "Health Check: http://0.0.0.0:${ECM_PORT}/api/health"
    echo ""
}

# Run all preflight checks
run_preflight_checks() {
    print_header

    FAILED=0

    setup_user || FAILED=1
    # Advisory only (bead enhancedchannelmanager-v7n0d), like the persistence
    # check below: a stale inherited value must warn, not block.
    check_inherited_environment
    check_python || FAILED=1
    check_filesystem || FAILED=1
    # Advisory only (bead enhancedchannelmanager-ebl4n) — deliberately not
    # chained into FAILED: an unmounted CONFIG_DIR must warn, not block.
    check_config_persistence
    check_network || FAILED=1
    check_application || FAILED=1

    if [ $FAILED -eq 1 ]; then
        echo ""
        print_error "Preflight checks failed! See errors above."
        echo ""
        exit 1
    fi

    print_startup_info
}

# Main execution
run_preflight_checks

# Display TLS configuration status (informational only)
check_tls_config

# Switch to non-root user and run the application
# HTTP server runs as main process on port ECM_PORT (default 6100)
# HTTPS server is managed by the application as a subprocess (if TLS enabled)
#
# Concurrency limits (bd-w3z4h):
# --limit-concurrency caps the number of in-flight requests per worker so a
#   burst of slow requests can't exhaust memory; once reached, uvicorn returns
#   503 instead of queueing indefinitely.
# --timeout-keep-alive closes idle keep-alive connections faster, freeing
#   sockets under sustained load.
# Values chosen to keep healthcheck comfortably inside the 10s HEALTHCHECK
# budget and can be overridden via env vars without rebuilding.
#
# Event loop (bead wadu3, follow-up to GH #546):
# --loop pins the stdlib asyncio event loop. Without it, uvicorn's "auto"
#   policy selects uvloop 0.22.1, which has open upstream issues on exactly
#   this stack: MagicStack/uvloop#645 (responses leaking to the WRONG
#   request under load — data exposure; fix merged upstream but unreleased)
#   and MagicStack/uvloop#706 (segfault in FastAPI-in-container, still
#   open). Set ECM_UVICORN_LOOP=uvloop to opt back in without rebuilding.
cd /app
ECM_LIMIT_CONCURRENCY=${ECM_LIMIT_CONCURRENCY:-100}
ECM_TIMEOUT_KEEP_ALIVE=${ECM_TIMEOUT_KEEP_ALIVE:-30}
# GH #1206: uvicorn runs the app's shutdown hook only after open connections
# finish. Unbounded, one long request held it past docker stop's 10 s SIGKILL,
# so an in-flight Channel Pipeline run was never recorded and the next start
# tripped the run-on-refresh circuit breaker. 3 s matches
# UVICORN_GRACEFUL_SHUTDOWN_SECONDS in clean_shutdown.py, which documents the
# whole budget. Raise it only together with the container's stop timeout.
ECM_TIMEOUT_GRACEFUL_SHUTDOWN=${ECM_TIMEOUT_GRACEFUL_SHUTDOWN:-3}
# Numeric guard (bead enhancedchannelmanager-1xoiq; docs/style_guide.md
# "Shell Scripting"): these values land on the exec argv below, so
# arbitrary env content must never pass through — digits only. Like the
# ECM_UVICORN_LOOP whitelist, an invalid value fails CLOSED to the default
# with a warning instead of exiting: set -e + exec would turn uvicorn's
# argv rejection into a container restart loop with the same bad env var
# still set on every attempt.
case "${ECM_PORT}" in
    *[!0-9]*|'')
        print_warning "Invalid ECM_PORT='${ECM_PORT}' (must be numeric) — falling back to 6100"
        ECM_PORT=6100
        ;;
esac
case "${ECM_LIMIT_CONCURRENCY}" in
    *[!0-9]*|'')
        print_warning "Invalid ECM_LIMIT_CONCURRENCY='${ECM_LIMIT_CONCURRENCY}' (must be numeric) — falling back to 100"
        ECM_LIMIT_CONCURRENCY=100
        ;;
esac
case "${ECM_TIMEOUT_KEEP_ALIVE}" in
    *[!0-9]*|'')
        print_warning "Invalid ECM_TIMEOUT_KEEP_ALIVE='${ECM_TIMEOUT_KEEP_ALIVE}' (must be numeric) — falling back to 30"
        ECM_TIMEOUT_KEEP_ALIVE=30
        ;;
esac
case "${ECM_TIMEOUT_GRACEFUL_SHUTDOWN}" in
    *[!0-9]*|'')
        print_warning "Invalid ECM_TIMEOUT_GRACEFUL_SHUTDOWN='${ECM_TIMEOUT_GRACEFUL_SHUTDOWN}' (must be numeric) — falling back to 3"
        ECM_TIMEOUT_GRACEFUL_SHUTDOWN=3
        ;;
esac
# Whitelist mirror of tls/https_server.py resolve_loop_choice(): the value
# lands in the uvicorn argv, so arbitrary env content must never pass
# through (quoted expansion below prevents field-splitting a crafted value
# into extra uvicorn flags), and an invalid value must fail CLOSED — fall
# back to asyncio with a warning — instead of crash-looping the container
# (set -e + exec would turn uvicorn's rejection into a restart loop).
case "${ECM_UVICORN_LOOP:-}" in
    auto|asyncio|uvloop)
        ;;
    *)
        if [ -n "${ECM_UVICORN_LOOP:-}" ]; then
            print_warning "Invalid ECM_UVICORN_LOOP='${ECM_UVICORN_LOOP}' (allowed: auto, asyncio, uvloop) — falling back to asyncio"
        fi
        ECM_UVICORN_LOOP=asyncio
        ;;
esac
# Launch via the interpreter resolved at the top of this script, not via a
# PATH lookup (bead enhancedchannelmanager-0oi96): uvicorn exists ONLY in
# /opt/venv/bin, so a PATH override that hides the venv would fail here even
# with every preflight check passing.
# --workers 1 is pinned (bead enhancedchannelmanager-hjtln.20): ECM keeps
# per-process state that is only correct in one process (the rollback claim,
# the planned-run lock, the engine and scheduler singletons), and uvicorn
# would otherwise take a worker count from $WEB_CONCURRENCY.
# su-exec is Alpine's signed package (bead enhancedchannelmanager-zazmk.2).
# It execs in place, so uvicorn becomes PID 1 and receives docker stop's
# SIGTERM directly; it sets HOME and the groups /etc/group lists for appuser.
exec su-exec appuser "$ECM_UVICORN" main:app \
    --workers 1 \
    --host 0.0.0.0 \
    --port "${ECM_PORT}" \
    --loop "${ECM_UVICORN_LOOP}" \
    --limit-concurrency "${ECM_LIMIT_CONCURRENCY}" \
    --timeout-keep-alive "${ECM_TIMEOUT_KEEP_ALIVE}" \
    --timeout-graceful-shutdown "${ECM_TIMEOUT_GRACEFUL_SHUTDOWN}"
