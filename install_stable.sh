#!/usr/bin/env bash
set -euo pipefail

# Bash version guard (declare -A and modern syntax require Bash 4+)
if (( BASH_VERSINFO[0] < 4 )); then
    echo "This installer requires Bash 4.0 or newer (detected version: $BASH_VERSION)." >&2
    exit 1
fi

# ==============================================================================
#                      ASSella Installer
# ==============================================================================

# Terminal Colors & Styling (respect NO_COLOR and non-interactive TTYs)
if [ -t 1 ] && [ -z "${NO_COLOR:-}" ]; then
    RED='\033[0;31m'
    GREEN='\033[0;32m'
    YELLOW='\033[1;33m'
    BLUE='\033[0;34m'
    CYAN='\033[0;36m'
    BOLD='\033[1m'
    NC='\033[0m'
else
    RED=''
    GREEN=''
    YELLOW=''
    BLUE=''
    CYAN=''
    BOLD=''
    NC=''
fi

INSTALL_DESTINATION="$HOME/.local/share/ACCELA"
DESKTOP_DIR="$HOME/.local/share/applications"
PRIMARY_DESKTOP_ENTRY="$DESKTOP_DIR/assella.desktop"
LEGACY_DESKTOP_ENTRY="$DESKTOP_DIR/accela.desktop"
DESKTOP_ENTRY="$PRIMARY_DESKTOP_ENTRY"
ICON_DIR="$HOME/.local/share/icons/hicolor/256x256/apps"
PRIMARY_ICON_PATH="$ICON_DIR/assella.png"
LEGACY_ICON_PATH="$ICON_DIR/accela.png"
ICON_PATH="$PRIMARY_ICON_PATH"
VERSION_FILE="$INSTALL_DESTINATION/version"
NIXOS_LAUNCHER="$INSTALL_DESTINATION/launch_nixos.sh"

TARGET_CHANNEL="stable"
UPDATE_SERVER="auto"
R2_RELEASES_PUBLIC_URL="https://pub-16d0a0f940ee42f89e73b896a22be434.r2.dev"
LOCAL_VER="Unknown"
LATEST_VER=""
LATEST_URL=""
LATEST_SHA256=""
LATEST_SHA256_URL=""
ALLOW_DOWNGRADE=false
FUSE_INSTALLED=false
STEAM_TYPE="none"
STEAM_DIR=""
SLS_CONFIG_DIR=""
SLS_CONFIG_FILE=""
HEADCRAB_INSTALLED=false
DISTRO_ID="unknown"
DISTRO_NAME="Generic Linux"
DISTRO_LIKE=""
IS_STEAM_DECK=false
IS_NIXOS=false
IS_CACHYOS=false
INTERACTIVE=false
TMP_DIR=""
SKIP_CHECKSUM=false
DESKTOP_TMP=""
ICON_TMP=""

cleanup() {
    if [ -n "${TMP_DIR:-}" ] && [ -d "$TMP_DIR" ]; then
        rm -rf "$TMP_DIR" 2>/dev/null || true
    fi

    rm -f "${DESKTOP_TMP:-}" "${ICON_TMP:-}" 2>/dev/null || true
    # Sweep hidden mktemp leftovers from a run killed before its trap fired
    # (SIGKILL cannot be trapped). Guard the directories: an empty value would
    # turn the pattern into a glob at the filesystem root.
    if [ -n "${DESKTOP_DIR:-}" ]; then
        rm -f "$DESKTOP_DIR/.assella.desktop.tmp."* 2>/dev/null || true
    fi
    if [ -n "${ICON_DIR:-}" ]; then
        rm -f "$ICON_DIR/.assella.png.tmp."* 2>/dev/null || true
    fi
}
trap cleanup EXIT INT TERM

declare -A PKG_FUSE_CMD=(
    [arch]="sudo pacman -S --needed fuse2"
    [debian]="sudo apt install -y libfuse2"
    [fedora]="sudo dnf install -y fuse-libs"
    [opensuse]="sudo zypper install -y libfuse2"
    [alpine]="sudo apk add fuse2"
    [void]="sudo xbps-install -S fuse"
    [solus]="sudo eopkg install -y fuse"
    [gentoo]="sudo emerge --ask sys-fs/fuse"
)

write_desktop_entry() {
    local desktop_tmp
    local exec_cmd="${EXEC_COMMAND:-$INSTALL_DESTINATION/ACCELA.AppImage %u}"

    # Ensure executable path is quoted if unquoted and containing whitespace
    if [[ "$exec_cmd" != \"* ]] && [[ "$exec_cmd" == *" "* ]]; then
        local bin_part="${exec_cmd%% %*}"
        local arg_part="${exec_cmd#$bin_part}"
        if [[ "$bin_part" != \"*\" ]]; then
            exec_cmd="\"$bin_part\"$arg_part"
        fi
    fi

    mkdir -p "$DESKTOP_DIR"
    # Create the file beside the destination, then rename it.  This replaces a
    # destination symlink itself instead of following it (which previously
    # allowed assella.desktop and accela.desktop to become a symlink loop).
    desktop_tmp=$(mktemp "$DESKTOP_DIR/.assella.desktop.tmp.XXXXXX")
    DESKTOP_TMP="$desktop_tmp"
    cat >"$desktop_tmp" <<EOL
[Desktop Entry]
Version=2.0
Name=ASSella
Comment=Steam Game & Depot Management Suite
Exec=$exec_cmd
Icon=assella
Terminal=false
Type=Application
Categories=Utility;Game;
StartupWMClass=ASSella
EOL
    chmod 0644 "$desktop_tmp"
    # Unlink any existing entry/symlink so older coreutils mv (e.g. <= 8.32 on Ubuntu 22.04)
    # does not fail with ELOOP ("Too many levels of symbolic links") when stat'ing DEST.
    rm -f "$PRIMARY_DESKTOP_ENTRY"
    mv -f "$desktop_tmp" "$PRIMARY_DESKTOP_ENTRY"
    DESKTOP_TMP=""
    test -f "$PRIMARY_DESKTOP_ENTRY"
    test ! -L "$PRIMARY_DESKTOP_ENTRY"
    grep -q '^Exec=' "$PRIMARY_DESKTOP_ENTRY"

    # Clean up any legacy accela.desktop entry or symlink so application launchers
    # do not display duplicate ASSella entries (issue #31).
    rm -f "$LEGACY_DESKTOP_ENTRY"
}

install_application_icon() {
    local icon_tmp

    mkdir -p "$ICON_DIR"
    icon_tmp=$(mktemp "$ICON_DIR/.assella.png.tmp.XXXXXX")
    ICON_TMP="$icon_tmp"
    if curl -fsSL --retry 3 --retry-delay 2 -o "$icon_tmp" \
        "https://raw.githubusercontent.com/niwia/ASSella/main/src/res/logo/icon.png"; then
        chmod 0644 "$icon_tmp"
        rm -f "$PRIMARY_ICON_PATH"
        mv -f "$icon_tmp" "$PRIMARY_ICON_PATH"
        ICON_TMP=""
    else
        rm -f "$icon_tmp"
        ICON_TMP=""
        echo -e "${YELLOW}[WARN] Could not download application icon; keeping any existing regular icon.${NC}"
    fi

    # Maintain legacy alias if the primary icon exists as a regular file
    if [ -f "$PRIMARY_ICON_PATH" ] && [ ! -L "$PRIMARY_ICON_PATH" ]; then
        rm -f "$LEGACY_ICON_PATH"
        ln -s "assella.png" "$LEGACY_ICON_PATH"
    fi
}

# ------------------------------------------------------------------------------
#  1. System & Distro Detection
# ------------------------------------------------------------------------------
detect_distro() {
    DISTRO_ID="unknown"
    DISTRO_NAME="Generic Linux"
    DISTRO_LIKE=""
    IS_STEAM_DECK=false
    IS_NIXOS=false
    IS_CACHYOS=false

    if [ -f /etc/os-release ]; then
        set +e
        . /etc/os-release
        set -e
        DISTRO_ID="${ID:-unknown}"
        DISTRO_NAME="${PRETTY_NAME:-${NAME:-Generic Linux}}"
        DISTRO_LIKE="${ID_LIKE:-}"
    fi

    if [[ "$DISTRO_ID" == "steamos" ]] || [[ -f /etc/steamos-release ]] || [[ "$HOME" == *deck* ]]; then
        IS_STEAM_DECK=true
    fi

    if [[ "$DISTRO_ID" == "nixos" ]]; then
        IS_NIXOS=true
    fi

    if [[ "$DISTRO_ID" == "cachyos" ]] || [[ "$DISTRO_NAME" == *"CachyOS"* ]]; then
        IS_CACHYOS=true
    fi
}

detect_distro_family() {
    local family="unknown"
    local distro_id="${DISTRO_ID:-unknown}"
    local distro_like="${DISTRO_LIKE:-}"
    if [ "${IS_STEAM_DECK:-false}" = true ]; then
        family="arch"
    elif [ "$distro_id" = "bazzite" ] || [ "$distro_id" = "chimeraos" ] || [ "$distro_id" = "holoiso" ]; then
        family="arch"
    elif [[ "$distro_id" == "fedora" || "$distro_id" == "rhel" || "$distro_id" == "centos" || "$distro_id" == "nobara" || "$distro_like" =~ "fedora" || "$distro_like" =~ "rhel" ]]; then
        family="fedora"
    elif [[ "$distro_id" == "debian" || "$distro_id" == "ubuntu" || "$distro_id" == "linuxmint" || "$distro_id" == "pop" || "$distro_like" =~ "debian" || "$distro_like" =~ "ubuntu" ]]; then
        family="debian"
    elif [[ "$distro_id" == "arch" || "$distro_id" == "cachyos" || "$distro_id" == "manjaro" || "$distro_id" == "endeavouros" || "$distro_like" =~ "arch" ]]; then
        family="arch"
    elif [[ "$distro_id" =~ opensuse || "$distro_id" =~ suse || "$distro_like" =~ opensuse || "$distro_like" =~ suse ]]; then
        family="opensuse"
    elif [[ "$distro_id" == "alpine" ]]; then
        family="alpine"
    elif [[ "$distro_id" == "void" ]]; then
        family="void"
    elif [[ "$distro_id" == "solus" ]]; then
        family="solus"
    elif [[ "$distro_id" == "gentoo" ]]; then
        family="gentoo"
    fi
    echo "$family"
}

check_fuse_status() {
    FUSE_INSTALLED=false
    if command -v ldconfig &>/dev/null; then
        if ldconfig -p 2>/dev/null | grep -q "libfuse.so.2"; then
            FUSE_INSTALLED=true
        fi
    fi

    if [ "$FUSE_INSTALLED" = false ]; then
        if [ -f /usr/lib/libfuse.so.2 ] || [ -f /lib/libfuse.so.2 ] || [ -f /usr/lib64/libfuse.so.2 ] || [ -f /lib64/libfuse.so.2 ] || [ -f /lib/x86_64-linux-gnu/libfuse.so.2 ]; then
            FUSE_INSTALLED=true
        fi
    fi
}

detect_steam_paths() {
    STEAM_TYPE="none"
    STEAM_DIR=""
    SLS_CONFIG_DIR=""
    SLS_CONFIG_FILE=""

    # 1. Check where SLSsteam configuration exists
    if [ -f "$HOME/.var/app/com.valvesoftware.Steam/.config/SLSsteam/config.yaml" ]; then
        STEAM_TYPE="flatpak"
        SLS_CONFIG_DIR="$HOME/.var/app/com.valvesoftware.Steam/.config/SLSsteam"
    elif [ -f "$HOME/.config/SLSsteam/config.yaml" ]; then
        STEAM_TYPE="native"
        SLS_CONFIG_DIR="$HOME/.config/SLSsteam"
    elif [ -d "$HOME/.var/app/com.valvesoftware.Steam/.config/SLSsteam" ]; then
        STEAM_TYPE="flatpak"
        SLS_CONFIG_DIR="$HOME/.var/app/com.valvesoftware.Steam/.config/SLSsteam"
    elif [ -d "$HOME/.config/SLSsteam" ]; then
        STEAM_TYPE="native"
        SLS_CONFIG_DIR="$HOME/.config/SLSsteam"
    fi

    # 2. Check Steam client installation directories if SLS not located yet
    if [ "$STEAM_TYPE" = "none" ]; then
        if [ -d "$HOME/.var/app/com.valvesoftware.Steam/.steam/steam" ] || [ -d "$HOME/.var/app/com.valvesoftware.Steam/.local/share/Steam" ]; then
            STEAM_TYPE="flatpak"
            SLS_CONFIG_DIR="$HOME/.var/app/com.valvesoftware.Steam/.config/SLSsteam"
        elif [ -d "$HOME/.local/share/Steam" ] || [ -d "$HOME/.steam/steam" ] || [ -d "$HOME/.steam/root" ]; then
            STEAM_TYPE="native"
            SLS_CONFIG_DIR="$HOME/.config/SLSsteam"
        elif [ -d "$HOME/snap/steam/common/.steam/steam" ]; then
            STEAM_TYPE="snap"
            SLS_CONFIG_DIR="$HOME/snap/steam/common/.config/SLSsteam"
        else
            STEAM_TYPE="native"
            SLS_CONFIG_DIR="$HOME/.config/SLSsteam"
        fi
    fi

    # 3. Resolve Steam directory
    if [ "$STEAM_TYPE" = "flatpak" ]; then
        STEAM_DIR="$HOME/.var/app/com.valvesoftware.Steam/.local/share/Steam"
        [ -d "$STEAM_DIR" ] || STEAM_DIR="$HOME/.var/app/com.valvesoftware.Steam/.steam/steam"
    elif [ "$STEAM_TYPE" = "snap" ]; then
        STEAM_DIR="$HOME/snap/steam/common/.local/share/Steam"
        [ -d "$STEAM_DIR" ] || STEAM_DIR="$HOME/snap/steam/common/.steam/steam"
    else
        STEAM_DIR="$HOME/.local/share/Steam"
        [ -d "$STEAM_DIR" ] || STEAM_DIR="$HOME/.steam/steam"
    fi

    SLS_CONFIG_FILE="$SLS_CONFIG_DIR/config.yaml"
}

check_headcrab_status() {
    HEADCRAB_INSTALLED=false
    detect_steam_paths
    if [ -f "$SLS_CONFIG_FILE" ] || [ -d "$SLS_CONFIG_DIR" ] || [ -d "/tmp/SLSsteam" ]; then
        HEADCRAB_INSTALLED=true
    elif command -v systemctl &>/dev/null && systemctl --user is-active slssteam &>/dev/null; then
        HEADCRAB_INSTALLED=true
    fi
}

get_local_version() {
    LOCAL_VER="Not Installed"
    if [ -f "$VERSION_FILE" ]; then
        read -r LOCAL_VER < "$VERSION_FILE" || LOCAL_VER="Unknown"
        LOCAL_VER=$(printf '%s' "$LOCAL_VER" | tr -d '\r\n')
    elif [ -f "$INSTALL_DESTINATION/squashfs-root/bin/src/res/version" ]; then
        read -r LOCAL_VER < "$INSTALL_DESTINATION/squashfs-root/bin/src/res/version" || LOCAL_VER="Unknown"
        LOCAL_VER=$(printf '%s' "$LOCAL_VER" | tr -d '\r\n')
    fi
}

_is_installed_version() {
    local ver="${1:-}"
    local lower
    lower=$(printf '%s' "$ver" | tr '[:upper:]' '[:lower:]' | sed 's/^[[:space:]]*//; s/[[:space:]]*$//')
    [ -n "$lower" ] && [ "$lower" != "unknown" ] && [ "$lower" != "not installed" ]
}

_detect_branch_of_tag() {
    local lower_ver
    lower_ver=$(printf '%s' "${1:-}" | tr '[:upper:]' '[:lower:]')
    lower_ver=$(printf '%s' "$lower_ver" | sed -E 's/^[0-9]{8}\+[a-z0-9._-]+-//; s/^[0-9]{8}[_-]//')
    if [ -z "$lower_ver" ] || [ "$lower_ver" = "unknown" ] || [ "$lower_ver" = "not installed" ]; then
        echo ""
    elif printf '%s' "$lower_ver" | grep -qE '(^|[^a-z])(canary|testing|devtest|release[_-]?candidate)([^a-z]|$)'; then
        echo "canary"
    elif printf '%s' "$lower_ver" | grep -qE '(^|[^a-z])(beta|dev|rc|candidate)([^a-z]|$)'; then
        echo "beta"
    elif printf '%s' "$lower_ver" | grep -qE '^v?[0-9]+\.[0-9]+(\.[0-9]+)?([-._]?hotfix[0-9]*)?$'; then
        echo "stable"
    else
        echo "beta"
    fi
}

detect_channel() {
    # Strict stable-only installer always targets main/stable releases.
    TARGET_CHANNEL="stable"
}

prompt_user() {
    local prompt_msg="$1"
    local default_val="${2:-}"
    local response=""
    if [ -t 0 ]; then
        read -r -p "$prompt_msg" response || true
    elif [ -r /dev/tty ]; then
        read -r -p "$prompt_msg" response </dev/tty || true
    else
        read -r response || true
    fi
    echo "${response:-$default_val}"
}

check_and_warn_fuse() {
    check_fuse_status
    if [ "$FUSE_INSTALLED" = true ] || [ "$IS_NIXOS" = true ]; then
        return 0
    fi

    local family
    family=$(detect_distro_family)
    local cmd="${PKG_FUSE_CMD[$family]:-}"

    echo -e "\n${YELLOW}${BOLD}[WARN] FUSE 2 (libfuse.so.2) is not detected!${NC}"
    echo -e "ASSella AppImage requires fuse2 to run on your system."

    if [ -n "$cmd" ]; then
        echo -e "If the AppImage does not launch, install fuse2 on ${BOLD}${DISTRO_NAME:-Generic Linux}${NC}:"
        echo -e "  ${GREEN}$cmd${NC}\n"
    else
        echo -e "If the AppImage does not launch, please install fuse2 / libfuse2 using your package manager.\n"
    fi
}

check_disk_space() {
    local target_dir="${1:-$INSTALL_DESTINATION}"
    local need_bytes=$(( 200 * 1024 * 1024 )) # 200 MB
    mkdir -p "$target_dir" 2>/dev/null || true
    if command -v df &>/dev/null; then
        local avail
        avail=$(df --output=avail -B1 "$target_dir" 2>/dev/null | tail -n 1 | tr -d '[:space:]')
        if [[ "$avail" =~ ^[0-9]+$ ]] && (( avail < need_bytes )); then
            echo -e "${RED}[ERROR] Insufficient disk space in $target_dir (less than 200MB free).${NC}" >&2
            return 1
        fi
    fi
    return 0
}

fetch_github_json() {
    local url="$1"
    local tries=3
    local delay=2
    local auth_header=()

    if [ -n "${ASSELLA_GH_TOKEN:-}" ]; then
        auth_header=(-H "Authorization: Bearer $ASSELLA_GH_TOKEN")
    elif [ -n "${GITHUB_TOKEN:-}" ]; then
        auth_header=(-H "Authorization: Bearer $GITHUB_TOKEN")
    fi

    while (( tries-- > 0 )); do
        local body
        if body=$(curl -fsSL -H "Accept: application/vnd.github+json" \
                -H "User-Agent: ASSella-Installer" \
                "${auth_header[@]}" \
                --max-time 15 \
                "$url" 2>/dev/null); then
            printf '%s' "$body"
            return 0
        fi
        sleep "$delay"
        delay=$(( delay * 2 ))
    done
    return 1
}

run_headcrab_installer() {
    echo -e "\n${CYAN}${BOLD}=== Running Headcrab (SLSsteam) Installer ===${NC}"
    detect_steam_paths
    local config_file="$SLS_CONFIG_FILE"
    local backup_config=""
    if [ -n "$config_file" ] && [ -f "$config_file" ]; then
        backup_config=$(mktemp "${config_file}.pre_headcrab.XXXXXX")
        cp -a "$config_file" "$backup_config"
        echo -e "${YELLOW}[INFO] Backed up SLSsteam config before running Headcrab.${NC}"
    fi

    local tmp_headcrab
    tmp_headcrab="$(mktemp -t headcrab.XXXXXX.sh)"
    echo -e "${YELLOW}[INFO] Downloading Headcrab installer...${NC}"
    # Pinned SHA-256 for headcrab.sh (upstream main @ audit time).
    # Bump this constant in the same commit as any deliberate upstream change.
    local headcrab_sha256="08b3a200443fa0a120bfef0414666250ae89f2b2aa56959febc908d9a8f0fe87"
    if curl -fsSL --retry 3 --retry-delay 2 "https://raw.githubusercontent.com/Deadboy666/h3adcr-b/main/headcrab.sh" -o "$tmp_headcrab"; then
        local actual_sha256
        actual_sha256="$(sha256sum "$tmp_headcrab" | awk '{print $1}')"
        if [ "$actual_sha256" != "$headcrab_sha256" ] && [ "${ASSELLA_ALLOW_HEADCRAB_DRIFT:-0}" != "1" ]; then
            echo -e "${YELLOW}[WARN] Headcrab installer checksum mismatch (expected ${headcrab_sha256:0:16}..., got ${actual_sha256:0:16}...). Skipping Headcrab step, continuing install.${NC}"
            echo -e "${YELLOW}[WARN] If upstream changed intentionally, set ASSELLA_ALLOW_HEADCRAB_DRIFT=1 to run it.${NC}"
            rm -f "$tmp_headcrab"
            if [ -n "$backup_config" ]; then
                rm -f "$backup_config"
            fi
            return 0
        fi
        chmod +x "$tmp_headcrab"
        if [ -t 0 ]; then
            bash "$tmp_headcrab" || true
        elif [ -r /dev/tty ]; then
            bash "$tmp_headcrab" </dev/tty || true
        else
            bash "$tmp_headcrab" || true
        fi
    else
        echo -e "${RED}[ERROR] Failed to download Headcrab installer.${NC}"
    fi
    rm -f "$tmp_headcrab"

    # Restore and merge any custom sections (AdditionalDepots, DecryptionKeys) that Headcrab stripped
    if [ -n "$backup_config" ] && [ -f "$backup_config" ]; then
        detect_steam_paths
        config_file="$SLS_CONFIG_FILE"
        if [ -n "$config_file" ] && [ -f "$config_file" ]; then
            python3 -c '
import sys

backup_path = sys.argv[1]
current_path = sys.argv[2]

try:
    with open(backup_path, "r", encoding="utf-8") as f:
        bak_lines = f.readlines()
    with open(current_path, "r", encoding="utf-8") as f:
        curr_lines = f.readlines()

    bak_sections = {}
    curr_key = None
    curr_content = []

    for line in bak_lines:
        if line.strip() and not line.startswith(" ") and not line.startswith("\t") and not line.startswith("#") and ":" in line:
            if curr_key:
                bak_sections[curr_key] = "".join(curr_content)
            curr_key = line.split(":", 1)[0].strip()
            curr_content = [line]
        elif curr_key:
            curr_content.append(line)
    if curr_key:
        bak_sections[curr_key] = "".join(curr_content)

    curr_text = "".join(curr_lines)
    missing_sections = []
    protected_keys = ["AdditionalDepots", "DecryptionKeys", "ExtraDepots", "DlcData", "FakeAppIds", "AppList"]
    for k in protected_keys:
        if k in bak_sections and f"{k}:" not in curr_text:
            missing_sections.append(bak_sections[k])

    if missing_sections:
        # Append in-place to preserve system inode
        with open(current_path, "a", encoding="utf-8") as f:
            f.write("\n# Restored by ASSella (protected from Headcrab wipe):\n")
            for sec in missing_sections:
                f.write(sec)
                if not sec.endswith("\n"):
                    f.write("\n")
        print("[INFO] Re-injected protected sections (AdditionalDepots/DecryptionKeys) into SLSsteam config.")
except Exception as e:
    print(f"[WARN] Error restoring protected config sections: {e}")
' "$backup_config" "$config_file" 2>/dev/null || true
        fi
        rm -f "$backup_config"
    fi

    check_headcrab_status
    if [ "$HEADCRAB_INSTALLED" = true ]; then
        echo -e "${GREEN}[OK] Headcrab (SLSsteam) installation completed.${NC}"
    else
        echo -e "${YELLOW}[WARN] Headcrab finished, but ~/.config/SLSsteam was not detected.${NC}"
    fi
}

_parse_release_manifest_json() {
    local rel_json="$1"
    [ -z "$rel_json" ] && return 1

    if command -v python3 &>/dev/null; then
        local parsed
        parsed=$(echo "$rel_json" | python3 -c '
import sys, json, re
from datetime import datetime, timezone

canary_tokens = ("canary", "testing", "devtest", "release_candidate", "releasecandidate")
beta_tokens = ("beta", "dev", "rc", "candidate")
canary_re = re.compile(
    r"(?<![a-z])(canary|testing|devtest|release[_-]?candidate)(?![a-z])",
    re.IGNORECASE,
)
beta_re = re.compile(
    r"(?<![a-z])(beta|dev|rc|candidate)(?![a-z])",
    re.IGNORECASE,
)


def norm_branch(val):
    raw = str(val or "").strip().lower()
    if raw.startswith("refs/heads/"):
        raw = raw[len("refs/heads/"):]
    if raw in ("main", "master"):
        return "main"
    if len(raw) >= 7 and re.fullmatch(r"[0-9a-f]{7,40}", raw):
        return ""
    return raw


def ts_key(rel):
    raw = str(rel.get("published_at") or rel.get("created_at") or "").strip()
    if not raw:
        return 0.0
    try:
        iso = raw[:-1] + "+00:00" if raw.endswith(("Z", "z")) else raw
        dt = datetime.fromisoformat(iso)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).timestamp()
    except Exception:
        return 0.0


def is_strict_stable_release(rel):
    if not isinstance(rel, dict) or rel.get("draft") or rel.get("prerelease"):
        return False
    tag = str(rel.get("tag_name", "")).strip()
    if not tag:
        return False
    tag_lower = tag.lower()
    if canary_re.search(tag_lower) or beta_re.search(tag_lower):
        return False
    manifest_channel = str(rel.get("channel") or "").strip().lower()
    if manifest_channel and manifest_channel not in ("stable", "main"):
        return False
    branch = norm_branch(rel.get("target_commitish"))
    if branch and branch != "main":
        return False
    clean = tag.lstrip("vV")
    return bool(re.match(r"^\d+\.\d+(\.\d+)?$", clean) or re.search(r"\bhotfix\b|[-._]hotfix\d*", tag_lower))


def semver_key(tag):
    clean = tag.strip().lstrip("vV")
    m = re.match(r"^(\d+)\.(\d+)(?:\.(\d+))?(.*)$", clean)
    if not m:
        return (-1, -1, -1, 0, 0, clean)
    major, minor, patch = int(m.group(1)), int(m.group(2)), int(m.group(3) or 0)
    suffix = (m.group(4) or "").lower()
    if not suffix:
        return (major, minor, patch, 3, 0, clean)
    if "hotfix" in suffix:
        hm = re.search(r"hotfix\D*(\d+)", suffix)
        return (major, minor, patch, 3, int(hm.group(1)) if hm else 1, clean)
    return (major, minor, patch, 1, 0, clean)


try:
    data = json.load(sys.stdin)
    releases = [data] if isinstance(data, dict) else (data if isinstance(data, list) else [])
    best = None
    for r in releases:
        if not is_strict_stable_release(r):
            continue
        tag = str(r.get("tag_name", "")).strip()
        assets = [a for a in r.get("assets", []) if isinstance(a, dict)]
        app_asset = None
        for a in assets:
            name = str(a.get("name", ""))
            dl_url = str(a.get("browser_download_url", ""))
            if (
                dl_url
                and name.lower().endswith(".appimage")
                and not name.lower().endswith(".zsync")
                and not name.lower().endswith(".sha256")
            ):
                app_asset = a
                break
        if app_asset is None:
            continue

        app_name = str(app_asset.get("name", ""))
        dl_url = str(app_asset.get("browser_download_url", ""))
        sha256_val = str(app_asset.get("sha256") or "").strip().lower()
        if not re.fullmatch(r"[0-9a-f]{64}", sha256_val):
            digest_val = str(app_asset.get("digest") or "").strip().lower()
            if digest_val.startswith("sha256:"):
                sha256_val = digest_val[len("sha256:"):].strip()
        if not re.fullmatch(r"[0-9a-f]{64}", sha256_val):
            sha256_val = ""

        sha_url = ""
        exact_sha_name = (app_name + ".sha256").lower()
        for a in assets:
            aname = str(a.get("name", "")).lower()
            aurl = str(a.get("browser_download_url", ""))
            if aurl and aname == exact_sha_name:
                sha_url = aurl
                break
        if not sha_url:
            for a in assets:
                aname = str(a.get("name", "")).lower()
                aurl = str(a.get("browser_download_url", ""))
                if aurl and aname.endswith(".appimage.sha256"):
                    sha_url = aurl
                    break
        if not sha_url:
            for a in assets:
                aname = str(a.get("name", "")).lower()
                aurl = str(a.get("browser_download_url", ""))
                if aurl and aname.endswith(".sha256"):
                    sha_url = aurl
                    break

        sv = semver_key(tag)
        rank = (sv[:5], ts_key(r), sv[5])
        cand = (rank, tag, dl_url, sha256_val, sha_url)
        if best is None or cand[0] > best[0]:
            best = cand

    if best is not None:
        print(best[1])
        print(best[2])
        print(best[3])
        print(best[4])
        sys.exit(0)
except Exception:
    sys.exit(1)
' 2>/dev/null || true)
        if [ -n "$parsed" ]; then
            local tag_name dl_url sha_val sha_url
            tag_name=$(printf '%s\n' "$parsed" | sed -n '1p')
            dl_url=$(printf '%s\n' "$parsed" | sed -n '2p')
            sha_val=$(printf '%s\n' "$parsed" | sed -n '3p')
            sha_url=$(printf '%s\n' "$parsed" | sed -n '4p')
            if [ -n "$tag_name" ]; then LATEST_VER="$tag_name"; fi
            if [ -n "$dl_url" ]; then LATEST_URL="$dl_url"; fi
            LATEST_SHA256="$sha_val"
            LATEST_SHA256_URL="$sha_url"
            [ -n "$LATEST_URL" ] && return 0
        fi
    elif command -v jq &>/dev/null; then
        local parsed
        parsed=$(printf '%s' "$rel_json" | jq -r '
            def norm_branch:
                (. // "" | ascii_downcase | gsub("^refs/heads/"; "")) as $b
                | if ($b == "main" or $b == "master") then "main"
                  elif ($b | test("^[0-9a-f]{7,40}$")) then ""
                  else $b end;
            def is_stable:
                ((.draft | not) and (.prerelease | not))
                and ((.tag_name // "" | gsub("^[[:space:]]+|[[:space:]]+$"; "")) as $tag
                     | ($tag | ascii_downcase) as $tl
                     | (.target_commitish | norm_branch) as $br
                     | (.channel // "" | ascii_downcase) as $mc
                     | ($tag != "")
                     and ($tl | test("(^|[^a-z])(canary|testing|devtest|release[_-]?candidate|beta|dev|rc|candidate)([^a-z]|$)") | not)
                     and ($mc == "" or $mc == "stable" or $mc == "main")
                     and ($br == "" or $br == "main")
                     and (($tag | sub("^[vV]"; "") | test("^[0-9]+\\.[0-9]+(\\.[0-9]+)?$")) or ($tl | test("(^|[-._[:space:]])hotfix([0-9]*|$)"))));
            def semver_tuple:
                (. // "" | gsub("^[[:space:]]+|[[:space:]]+$"; "") | sub("^[0-9]{8}\\+[a-zA-Z0-9._-]+-"; "") | sub("^[vV]"; "")) as $c
                | ([$c | match("^([0-9]+)\\.([0-9]+)(?:\\.([0-9]+))?(.*)$") | .captures] | .[0]) as $caps
                | if $caps == null then [-1, -1, -1, 0, 0, $c]
                  else
                    ($caps[3].string // "" | ascii_downcase) as $suf
                    | [
                        ($caps[0].string | tonumber),
                        ($caps[1].string | tonumber),
                        (($caps[2].string // "0") | tonumber),
                        (if $suf == "" or ($suf | test("hotfix")) then 3 else 1 end),
                        (if ($suf | test("hotfix")) then
                           (([$suf | match("hotfix[^0-9]*([0-9]+)") | .captures[0].string | tonumber] | .[0]) // 1)
                         else 0 end),
                        $c
                      ]
                  end;
            (if type == "array" then . else [.] end)
            | map(
                select(type == "object" and is_stable)
                | . as $r
                | (.assets // []) as $all_assets
                | ([ $all_assets[]
                     | select(type == "object")
                     | (.name // "") as $n
                     | (.browser_download_url // "") as $u
                     | select(($u != "") and ($n | ascii_downcase | (endswith(".appimage") and (endswith(".zsync") | not) and (endswith(".sha256") | not))))
                     | (((.sha256 // "") | ascii_downcase) as $s1
                        | ((.digest // "") | ascii_downcase | sub("^sha256:"; "")) as $s2
                        | (if ($s1 | test("^[0-9a-f]{64}$")) then $s1
                           elif ($s2 | test("^[0-9a-f]{64}$")) then $s2
                           else "" end)) as $sha
                     | { name: $n, url: $u, sha: $sha }
                   ] | .[0]) as $asset
                | select($asset != null)
                | (($asset.name | ascii_downcase) as $an
                   | (([ $all_assets[] | select(type == "object") | select(((.name // "" | ascii_downcase) == ($an + ".sha256")) and ((.browser_download_url // "") != "")) | .browser_download_url ][0])
                      // ([ $all_assets[] | select(type == "object") | select(((.name // "" | ascii_downcase) | endswith(".appimage.sha256")) and ((.browser_download_url // "") != "")) | .browser_download_url ][0])
                      // ([ $all_assets[] | select(type == "object") | select(((.name // "" | ascii_downcase) | endswith(".sha256")) and ((.browser_download_url // "") != "")) | .browser_download_url ][0])
                      // "")) as $sha_url
                | ($r.tag_name | semver_tuple) as $sv
                | { ts: ($r.published_at // $r.created_at // ""), sv_num: $sv[0:5], clean: $sv[5], tag: $r.tag_name, url: $asset.url, sha: $asset.sha, sha_url: $sha_url }
            )
            | sort_by([.sv_num, .ts, .clean])
            | last
            | select(. != null)
            | "\(.tag)\n\(.url)\n\(.sha)\n\(.sha_url)"
        ' 2>/dev/null || true)
        if [ -n "$parsed" ]; then
            local tag_name dl_url sha_val sha_url
            tag_name=$(printf '%s\n' "$parsed" | sed -n '1p')
            dl_url=$(printf '%s\n' "$parsed" | sed -n '2p')
            sha_val=$(printf '%s\n' "$parsed" | sed -n '3p')
            sha_url=$(printf '%s\n' "$parsed" | sed -n '4p')
            if [ -n "$tag_name" ]; then LATEST_VER="$tag_name"; fi
            if [ -n "$dl_url" ]; then LATEST_URL="$dl_url"; fi
            LATEST_SHA256="$sha_val"
            LATEST_SHA256_URL="$sha_url"
            [ -n "$LATEST_URL" ] && return 0
        fi
    fi
    return 1
}

get_latest_github_version() {
    LATEST_VER="Unknown"
    LATEST_URL=""
    LATEST_SHA256=""
    LATEST_SHA256_URL=""
    detect_channel

    if [ "$UPDATE_SERVER" = "auto" ] || [ "$UPDATE_SERVER" = "github" ]; then
        REL_JSON=$(fetch_github_json "https://api.github.com/repos/niwia/ASSella/releases?per_page=100" || true)
        if [ -n "$REL_JSON" ]; then
            _parse_release_manifest_json "$REL_JSON" || true
        fi
    fi

    # Cloudflare R2 fallback (or primary when UPDATE_SERVER=r2)
    if [ -z "$LATEST_URL" ] && { [ "$UPDATE_SERVER" = "auto" ] || [ "$UPDATE_SERVER" = "r2" ]; }; then
        local r2_manifest_url="${R2_RELEASES_PUBLIC_URL%/}/releases/channels/stable.json"
        local r2_json=""
        r2_json=$(curl -fsSL --retry 2 --connect-timeout 5 --max-time 15 "$r2_manifest_url" 2>/dev/null || true)
        if [ -n "$r2_json" ]; then
            _parse_release_manifest_json "$r2_json" || true
        fi
    fi
}

# ------------------------------------------------------------------------------
#  2. Header & Status Display
# ------------------------------------------------------------------------------
show_header() {
    clear 2>/dev/null || true
    echo -e "${CYAN}${BOLD}===================================================================${NC}"
    echo -e "${GREEN}${BOLD}                         ASSella Installer                         ${NC}"
    echo -e "${CYAN}${BOLD}===================================================================${NC}"
    echo -e "  ${BOLD}OS Detected:${NC}      ${DISTRO_NAME:-Generic Linux} ($(uname -m))"
    if [ "${IS_STEAM_DECK:-false}" = true ]; then
        echo -e "  ${BOLD}Device:${NC}           Steam Deck (SteamOS)"
    fi

    # Steam Client Status
    if [ "$STEAM_TYPE" = "flatpak" ]; then
        echo -e "  ${BOLD}Steam Client:${NC}     ${CYAN}Flatpak (com.valvesoftware.Steam)${NC}"
    elif [ "$STEAM_TYPE" = "snap" ]; then
        echo -e "  ${BOLD}Steam Client:${NC}     ${CYAN}Snap (snap.steam)${NC}"
    elif [ "$STEAM_TYPE" = "native" ] && [ -d "$STEAM_DIR" ]; then
        echo -e "  ${BOLD}Steam Client:${NC}     ${GREEN}Native ($STEAM_DIR)${NC}"
    else
        echo -e "  ${BOLD}Steam Client:${NC}     ${YELLOW}Not Detected${NC}"
    fi

    # Headcrab Status
    if [ "${HEADCRAB_INSTALLED:-false}" = true ]; then
        echo -e "  ${BOLD}Headcrab (SLS):${NC}   ${GREEN}Installed ($SLS_CONFIG_DIR)${NC}"
    else
        echo -e "  ${BOLD}Headcrab (SLS):${NC}   ${YELLOW}Not Detected${NC}"
    fi

    # FUSE Status
    if [ "${IS_NIXOS:-false}" = true ]; then
        echo -e "  ${BOLD}AppImage FUSE:${NC}    ${CYAN}NixOS Mode (Uses steam-run / appimage-run wrapper)${NC}"
    elif [ "${FUSE_INSTALLED:-false}" = true ]; then
        echo -e "  ${BOLD}AppImage FUSE:${NC}    ${GREEN}OK (libfuse.so.2 found)${NC}"
    else
        echo -e "  ${BOLD}AppImage FUSE:${NC}    ${RED}WARNING: fuse2 missing (Required for AppImages)${NC}"
    fi

    # Version Status
    echo -e "  ${BOLD}Local Version:${NC}    ${LOCAL_VER:-Not Installed}"
    if [ -n "${LATEST_VER:-}" ] && [ "${LATEST_VER}" != "Unknown" ]; then
        echo -e "  ${BOLD}Latest Online:${NC}    ${LATEST_VER}"
    fi
    echo -e "${CYAN}${BOLD}===================================================================${NC}"
}

# ------------------------------------------------------------------------------
#  4. Distro-Specific Requirements Guide
# ------------------------------------------------------------------------------
pause_if_interactive() {
    if [ "${INTERACTIVE:-false}" = true ]; then
        read -p "Press Enter to continue..." dummy
    fi
}

show_distro_guide() {
    show_header
    echo -e "\n${YELLOW}${BOLD}=== Distro-Specific Setup & Requirements ===${NC}\n"

    if [ "$IS_NIXOS" = true ]; then
        echo -e "${CYAN}${BOLD}NixOS Installation Guide:${NC}"
        echo -e "NixOS does not use standard /lib64 glibc linkers out of the box."
        echo -e "ASSella automatically generates a launcher using ${GREEN}steam-run${NC} or ${GREEN}appimage-run${NC}.\n"
        echo -e "  ${BOLD}Command to launch directly:${NC}"
        echo -e "    ${GREEN}nix-shell -p steam-run --run 'steam-run ~/.local/share/ACCELA/ASSella.AppImage'${NC}\n"
        echo -e "  ${BOLD}Global fix (Optional):${NC} Add ${GREEN}programs.nix-ld.enable = true;${NC} in /etc/nixos/configuration.nix"
    else
        local family
        family=$(detect_distro_family)
        local cmd="${PKG_FUSE_CMD[$family]:-}"
        echo -e "${CYAN}${BOLD}AppImage FUSE Requirements for ${DISTRO_NAME:-Generic Linux}:${NC}"
        echo -e "Modern Linux systems require ${GREEN}fuse2${NC} (libfuse.so.2) to execute AppImages.\n"
        if [ -n "$cmd" ]; then
            echo -e "  ${BOLD}Install command:${NC}"
            echo -e "    ${GREEN}$cmd${NC}"
        else
            echo -e "  ${BOLD}Install command:${NC}"
            echo -e "    Install ${GREEN}fuse2${NC} or ${GREEN}libfuse2${NC} via your system package manager."
        fi
    fi

    echo -e "\n${CYAN}${BOLD}-------------------------------------------------------------------${NC}\n"
    pause_if_interactive
}

# ------------------------------------------------------------------------------
#  5. Main Installation & Update Engine
# ------------------------------------------------------------------------------
_release_tag_ge() {
    local cand_tag="$1"
    local req_tag="$2"
    if [ -z "$req_tag" ] || [ "$req_tag" = "Unknown" ]; then
        return 0
    fi
    if [ -z "$cand_tag" ] || [ "$cand_tag" = "Unknown" ]; then
        return 1
    fi
    if command -v python3 &>/dev/null; then
        python3 -c '
import re, sys

def key(tag):
    clean = re.sub(r"^[0-9]{8}\+[a-zA-Z0-9._-]+-", "", tag.strip()).lstrip("vV")
    m = re.match(r"^(\d+)(?:\.(\d+))?(?:\.(\d+))?(.*)$", clean)
    if not m:
        return (0, 0, 0, 0, 0)
    maj, min_, pat = int(m.group(1) or 0), int(m.group(2) or 0), int(m.group(3) or 0)
    suf = (m.group(4) or "").lower()
    if not suf:
        return (maj, min_, pat, 0, 0)
    if "hotfix" in suf:
        hm = re.search(r"hotfix\D*(\d+)", suf)
        return (maj, min_, pat, 1, int(hm.group(1)) if hm else 1)
    nums = re.findall(r"\d+", suf)
    sub = int(nums[-1]) if nums else 1
    return (maj, min_, pat, -1, sub)

sys.exit(0 if key(sys.argv[1]) >= key(sys.argv[2]) else 1)
' "$cand_tag" "$req_tag" 2>/dev/null
        return $?
    fi
    if command -v awk &>/dev/null; then
        awk -v a="$cand_tag" -v b="$req_tag" '
        function parse_tag(raw, out,    s, tl, n, parts, suf, w, sub_n) {
            s = raw
            gsub(/^[[:space:]]+|[[:space:]]+$/, "", s)
            sub(/^[0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9]\+[^-]+-/, "", s)
            sub(/^[vV]/, "", s)
            out[1] = 0; out[2] = 0; out[3] = 0; out[4] = 0; out[5] = 0
            if (match(s, /^[0-9]+(\.[0-9]+)?(\.[0-9]+)?/)) {
                n = split(substr(s, RSTART, RLENGTH), parts, ".")
                if (n >= 1) out[1] = parts[1] + 0
                if (n >= 2) out[2] = parts[2] + 0
                if (n >= 3) out[3] = parts[3] + 0
                suf = tolower(substr(s, RLENGTH + 1))
            } else {
                suf = ""
            }
            if (suf == "") {
                out[4] = 0; out[5] = 0; return
            }
            if (index(suf, "hotfix") > 0) {
                w = 1; sub_n = 1
                if (match(suf, /hotfix[^0-9]*[0-9]+/)) {
                    tl = substr(suf, RSTART, RLENGTH)
                    sub(/hotfix[^0-9]*/, "", tl)
                    sub_n = tl + 0
                }
                out[4] = w; out[5] = sub_n; return
            }
            sub_n = 1
            while (match(suf, /[0-9]+/)) {
                sub_n = substr(suf, RSTART, RLENGTH) + 0
                suf = substr(suf, RSTART + RLENGTH)
            }
            out[4] = -1; out[5] = sub_n
        }
        BEGIN {
            parse_tag(a, ka); parse_tag(b, kb)
            for (i = 1; i <= 5; i++) {
                if (ka[i] > kb[i]) exit 0
                if (ka[i] < kb[i]) exit 1
            }
            exit 0
        }'
        return $?
    fi
    [ "$(printf '%s' "${cand_tag#v}" | tr '[:upper:]' '[:lower:]')" = "$(printf '%s' "${req_tag#v}" | tr '[:upper:]' '[:lower:]')" ]
}

_fallback_to_r2_release() {
    local req_tag="$1"
    local prev_ver="$LATEST_VER"
    local prev_url="$LATEST_URL"
    local prev_sha="$LATEST_SHA256"
    local prev_sha_url="$LATEST_SHA256_URL"
    local r2_manifest_url="${R2_RELEASES_PUBLIC_URL%/}/releases/channels/stable.json"
    local r2_json=""
    r2_json=$(curl -fsSL --retry 2 --connect-timeout 5 --max-time 15 "$r2_manifest_url" 2>/dev/null || true)
    if [ -z "$r2_json" ]; then
        return 1
    fi
    LATEST_VER=""; LATEST_URL=""; LATEST_SHA256=""; LATEST_SHA256_URL=""
    if ! _parse_release_manifest_json "$r2_json"; then
        LATEST_VER="$prev_ver"; LATEST_URL="$prev_url"; LATEST_SHA256="$prev_sha"; LATEST_SHA256_URL="$prev_sha_url"
        return 1
    fi
    if [ -z "$LATEST_URL" ] || ! _release_tag_ge "$LATEST_VER" "$req_tag"; then
        echo -e "${YELLOW}[WARN] R2 mirror holds ${LATEST_VER:-unknown}, older than requested ${req_tag:-unknown}.${NC}"
        LATEST_VER="$prev_ver"; LATEST_URL="$prev_url"; LATEST_SHA256="$prev_sha"; LATEST_SHA256_URL="$prev_sha_url"
        return 1
    fi
    return 0
}

_attempt_download_and_verify() {
    local DL_TMP="$1"
    local allow_interactive="${2:-true}"

    # --- Delta (zsync2 / zsync) fast path ------------------------------------
    local used_zsync=false
    local zsync_bin=""
    if command -v zsync2 &>/dev/null; then
        zsync_bin="zsync2"
    elif command -v zsync &>/dev/null; then
        zsync_bin="zsync"
    fi
    if [ "${ASSELLA_NO_ZSYNC:-0}" != "1" ] && [ -n "$zsync_bin" ] && [ -f "$INSTALL_DESTINATION/ASSella.AppImage" ]; then
        echo -e "${CYAN}[INFO] $zsync_bin delta update available — syncing changed blocks only.${NC}"
        local zsync_url="${LATEST_URL}.zsync"
        if curl -fsL --retry 3 --retry-delay 2 --max-time 30 -o "${DL_TMP}.zsync" "$zsync_url" 2>/dev/null; then
            local zsync_log="${DL_TMP}.zsync.log"
            local -a zsync_cmd=("$zsync_bin")
            if [ "$zsync_bin" = "zsync2" ]; then
                zsync_cmd+=(-u "$LATEST_URL")
            fi
            zsync_cmd+=(-i "$INSTALL_DESTINATION/ASSella.AppImage" -o "$DL_TMP" "$zsync_url")
            if "${zsync_cmd[@]}" >"$zsync_log" 2>&1; then
                [ -s "$zsync_log" ] && sed 's/^/    /' "$zsync_log"
                used_zsync=true
                echo -e "${GREEN}[INFO] $zsync_bin delta sync complete.${NC}"
            else
                [ -s "$zsync_log" ] && sed 's/^/    /' "$zsync_log"
                echo -e "${YELLOW}[WARN] $zsync_bin delta sync failed; falling back to full download.${NC}"
                rm -f "$DL_TMP"
            fi
            rm -f "$zsync_log"
        else
            echo -e "${YELLOW}[INFO] No .zsync published for this release; using full download.${NC}"
        fi
        rm -f "${DL_TMP}.zsync"
    elif [ "${ASSELLA_NO_ZSYNC:-0}" != "1" ] && [ -z "$zsync_bin" ]; then
        echo -e "${YELLOW}[INFO] zsync / zsync2 not installed — using full download.${NC}"
    fi

    if [ "$used_zsync" = false ]; then
        if ! curl -fL --retry 3 --retry-delay 2 --progress-bar -o "$DL_TMP" "$LATEST_URL"; then
            echo -e "${RED}[ERROR] Download failed from $LATEST_URL.${NC}"
            rm -f "$DL_TMP"
            return 2
        fi
    fi

    # --- Integrity check -----------------------------------------------------
    local sha_state="missing"
    local expected_sha="" actual_sha=""
    local sha_advertised=false
    if [ -n "${LATEST_SHA256_URL:-}" ] || [ -n "${LATEST_SHA256:-}" ]; then
        sha_advertised=true
    fi
    local sha_url="${LATEST_SHA256_URL:-${LATEST_URL}.sha256}"

    if [ -n "${LATEST_SHA256:-}" ]; then
        expected_sha=$(printf '%s' "${LATEST_SHA256}" | grep -oiE '^[a-f0-9]{64}$' | head -n1 || true)
        [ -z "$expected_sha" ] && sha_state="malformed"
    fi
    if [ -z "$expected_sha" ] && [ "$sha_state" != "malformed" ]; then
        local sha_http="000"
        local sha_curl_rc=0
        sha_http=$(curl -sL --retry 3 --retry-delay 2 --max-time 20 -o "$DL_TMP.sha256" -w '%{http_code}' "$sha_url" 2>/dev/null) || sha_curl_rc=$?
        if [ "$sha_curl_rc" -eq 0 ] && { [ "$sha_http" = "200" ] || { [ -z "$sha_http" ] && [ -f "$DL_TMP.sha256" ]; }; }; then
            if [ "$(wc -c < "$DL_TMP.sha256" 2>/dev/null || echo 0)" -gt 65536 ]; then
                sha_state="malformed"
            else
                expected_sha=$(grep -oiE '(^|[^a-f0-9])[a-f0-9]{64}([^a-f0-9]|$)' "$DL_TMP.sha256" | grep -oiE '[a-f0-9]{64}' | head -n1 || true)
                [ -z "$expected_sha" ] && sha_state="malformed"
            fi
        elif [ "$sha_curl_rc" -eq 0 ] && [ "$sha_http" = "404" ]; then
            if [ "$sha_advertised" = true ]; then
                sha_state="fetch_error"
            fi
        else
            sha_state="fetch_error"
        fi
    fi
    if [ -n "$expected_sha" ]; then
        if command -v sha256sum &>/dev/null; then
            actual_sha=$(sha256sum "$DL_TMP" | awk '{print $1}')
        elif command -v shasum &>/dev/null; then
            actual_sha=$(shasum -a 256 "$DL_TMP" | awk '{print $1}')
        fi
        if [ -z "$actual_sha" ]; then
            sha_state="notool"
        elif [ "$(printf '%s' "$expected_sha" | tr 'A-F' 'a-f')" = "$(printf '%s' "$actual_sha" | tr 'A-F' 'a-f')" ]; then
            sha_state="ok"
        else
            sha_state="mismatch"
        fi
    fi
    rm -f "$DL_TMP.sha256"

    case "$sha_state" in
        ok)
            echo -e "${GREEN}[OK] SHA-256 verified: $actual_sha${NC}"
            return 0
            ;;
        mismatch)
            echo -e "${RED}${BOLD}[ERROR] CHECKSUM MISMATCH — download corrupted or tampered.${NC}"
            echo -e "${RED}  expected: $expected_sha${NC}"
            echo -e "${RED}  actual:   $actual_sha${NC}"
            local proceed="n"
            # Verification is required by default. Explicit opt-out only.
            if [ "${ASSELLA_ALLOW_UNVERIFIED:-0}" = "1" ] || [ "${SKIP_CHECKSUM:-false}" = true ] || [ "${ASSELLA_SKIP_CHECKSUM:-0}" = "1" ]; then
                echo -e "${YELLOW}[WARN] Checksum mismatch bypassed via explicit opt-out (insecure).${NC}"
                proceed="y"
            elif [ "${ASSELLA_REQUIRE_SHA256:-0}" != "1" ] && [ "$allow_interactive" = true ] && { [ -t 0 ] || [ -r /dev/tty ]; }; then
                proceed=$(prompt_user "Do you want to ignore the checksum mismatch and proceed anyway? [y/N]: " "n")
            fi

            if [[ "$proceed" =~ ^[yY] ]]; then
                echo -e "${YELLOW}[WARN] Proceeding with installation despite checksum mismatch...${NC}"
                return 0
            fi
            rm -f "$DL_TMP"
            return 3
            ;;
        malformed|notool|fetch_error)
            echo -e "${RED}[ERROR] Cannot verify checksum ($sha_state).${NC}"
            if [ "${ASSELLA_ALLOW_UNVERIFIED:-0}" = "1" ] || [ "${SKIP_CHECKSUM:-false}" = true ] || [ "${ASSELLA_SKIP_CHECKSUM:-0}" = "1" ]; then
                echo -e "${YELLOW}[WARN] Checksum verification bypassed via explicit opt-out (insecure) ($sha_state).${NC}"
                return 0
            fi
            echo -e "${RED}[ERROR] Refusing unverified download. Set ASSELLA_ALLOW_UNVERIFIED=1 to opt out explicitly.${NC}"
            rm -f "$DL_TMP"
            return 3
            ;;
        missing)
            echo -e "${YELLOW}[WARN] No published .sha256 for this release; integrity NOT verified.${NC}"
            if [ "${ASSELLA_ALLOW_UNVERIFIED:-0}" != "1" ]; then
                echo -e "${RED}[ERROR] Refusing unverified download (no .sha256 published). Set ASSELLA_ALLOW_UNVERIFIED=1 to opt out explicitly.${NC}"
                rm -f "$DL_TMP"
                return 3
            fi
            return 0
            ;;
    esac
}

do_install() {
    echo -e "\n${YELLOW}[INFO] Installing / Updating ASSella...${NC}"
    mkdir -p "$INSTALL_DESTINATION"

    check_disk_space "$INSTALL_DESTINATION" || {
        pause_if_interactive
        return 1
    }

    if [ -f "$INSTALL_DESTINATION/ACCELA.AppImage" ] && [ ! -L "$INSTALL_DESTINATION/ACCELA.AppImage" ]; then
        echo -e "${YELLOW}[INFO] Existing ACCELA.AppImage found (will back up after verification).${NC}"
    fi

    get_latest_github_version
    if [ -z "$LATEST_URL" ] || [ "$LATEST_VER" = "Unknown" ]; then
        echo -e "${RED}[ERROR] Could not resolve a stable release download URL from update server '$UPDATE_SERVER'.${NC}"
        echo -e "${YELLOW}[INFO] Please download manually from: https://github.com/niwia/ASSella/releases${NC}"
        pause_if_interactive
        return 1
    fi
    if _is_installed_version "${LOCAL_VER:-}" && ! _release_tag_ge "$LATEST_VER" "$LOCAL_VER"; then
        local local_ch target_ch
        local_ch=$(_detect_branch_of_tag "$LOCAL_VER")
        target_ch="stable"
        if [ "$local_ch" = "$target_ch" ] && [ "${ALLOW_DOWNGRADE:-false}" != true ]; then
            echo -e "${RED}[ERROR] Refusing same-channel downgrade from $LOCAL_VER to $LATEST_VER ($target_ch).${NC}"
            echo -e "${YELLOW}[INFO] Pass --allow-downgrade to force installing an older release.${NC}"
            pause_if_interactive
            return 1
        elif [ "$local_ch" != "$target_ch" ]; then
            echo -e "${YELLOW}[WARN] Switching channel ($local_ch -> $target_ch): installing $LATEST_VER over $LOCAL_VER.${NC}"
        fi
    fi
    echo -e "${YELLOW}[INFO] Downloading ASSella.AppImage ($LATEST_VER)...${NC}"

    TMP_DIR="$(mktemp -d -t assella-install-XXXXXX)" || {
        echo -e "${RED}[ERROR] Could not create temporary download directory.${NC}"
        pause_if_interactive
        return 1
    }
    local DL_TMP="$TMP_DIR/ASSella.AppImage"

    local can_try_r2=false
    if [ "$UPDATE_SERVER" = "auto" ]; then
        local r2_prefix="${R2_RELEASES_PUBLIC_URL%/}/"
        if [ "$LATEST_URL" = "${LATEST_URL#"$r2_prefix"}" ] && [[ "$LATEST_URL" != *.r2.dev/* ]]; then
            can_try_r2=true
        fi
    fi

    local dl_rc=0
    local allow_prompt="true"
    [ "$can_try_r2" = true ] && allow_prompt="false"
    _attempt_download_and_verify "$DL_TMP" "$allow_prompt" || dl_rc=$?

    if [ "$dl_rc" -ne 0 ] && [ "$can_try_r2" = true ]; then
        echo -e "${YELLOW}[WARN] Primary download/verification failed; trying Cloudflare R2 mirror...${NC}"
        local requested_ver="$LATEST_VER"
        if _fallback_to_r2_release "$requested_ver"; then
            echo -e "${YELLOW}[INFO] Downloading ASSella.AppImage ($LATEST_VER) from Cloudflare R2...${NC}"
            dl_rc=0
            _attempt_download_and_verify "$DL_TMP" "true" || dl_rc=$?
        fi
    fi

    if [ "$dl_rc" -ne 0 ]; then
        rm -f "$DL_TMP"
        echo -e "${YELLOW}[INFO] Manual download available at: https://github.com/niwia/ASSella/releases${NC}"
        echo -e "${RED}Refusing to install. Existing installation left untouched.${NC}"
        pause_if_interactive
        return 1
    fi

    # Promote verified download into place safely with rollback
    local backup_target="$INSTALL_DESTINATION/ASSella.AppImage.bak"
    local had_previous=0
    if [ -f "$INSTALL_DESTINATION/ASSella.AppImage" ]; then
        had_previous=1
        mv -f "$INSTALL_DESTINATION/ASSella.AppImage" "$backup_target"
    fi

    if ! mv -f "$DL_TMP" "$INSTALL_DESTINATION/ASSella.AppImage"; then
        echo -e "${RED}[ERROR] Failed to move verified binary into place.${NC}"
        if [ "$had_previous" -eq 1 ] && [ -f "$backup_target" ]; then
            echo -e "${YELLOW}[INFO] Restoring previous ASSella.AppImage from backup...${NC}"
            mv -f "$backup_target" "$INSTALL_DESTINATION/ASSella.AppImage"
        fi
        rm -f "$DL_TMP"
        pause_if_interactive
        return 1
    fi

    rm -f "$backup_target"
    chmod +x "$INSTALL_DESTINATION/ASSella.AppImage"

    # Backup previous non-symlink ACCELA.AppImage
    if [ -f "$INSTALL_DESTINATION/ACCELA.AppImage" ] && [ ! -L "$INSTALL_DESTINATION/ACCELA.AppImage" ]; then
        echo -e "${YELLOW}[INFO] Backing up previous ACCELA.AppImage to ACCELA.AppImage.bak...${NC}"
        mv -f "$INSTALL_DESTINATION/ACCELA.AppImage" "$INSTALL_DESTINATION/ACCELA.AppImage.bak"
    fi

    # Save local version file
    echo "$LATEST_VER" > "$VERSION_FILE"

    # Compatibility symlink ACCELA.AppImage -> ASSella.AppImage
    rm -f "$INSTALL_DESTINATION/ACCELA.AppImage"
    ln -s "ASSella.AppImage" "$INSTALL_DESTINATION/ACCELA.AppImage"
    echo -e "${GREEN}[INFO] Created compatibility symlink ACCELA.AppImage -> ASSella.AppImage.${NC}"

    # Handle NixOS Launcher Script
    local EXEC_COMMAND=""
    if [ "$IS_NIXOS" = true ]; then
        echo -e "${YELLOW}[INFO] Configuring NixOS compatibility launcher...${NC}"
        cat >"$NIXOS_LAUNCHER" <<'EOL'
#!/usr/bin/env bash
if command -v steam-run &>/dev/null; then
    exec steam-run "$HOME/.local/share/ACCELA/ASSella.AppImage" "$@"
elif command -v appimage-run &>/dev/null; then
    exec appimage-run "$HOME/.local/share/ACCELA/ASSella.AppImage" "$@"
else
    echo "NixOS detected! Please install steam-run or appimage-run to launch ASSella:"
    echo "  nix-shell -p steam-run --run 'steam-run ~/.local/share/ACCELA/ASSella.AppImage'"
    read -p "Press Enter to exit..."
fi
EOL
        chmod +x "$NIXOS_LAUNCHER"
        EXEC_COMMAND="$NIXOS_LAUNCHER %u"
    else
        EXEC_COMMAND="$INSTALL_DESTINATION/ACCELA.AppImage %u"
    fi

    # Desktop Shortcut Creation
    echo -e "${YELLOW}[INFO] Configuring desktop shortcut ($PRIMARY_DESKTOP_ENTRY)...${NC}"
    write_desktop_entry

    # Application Icon Download
    echo -e "${YELLOW}[INFO] Applying application icon...${NC}"
    install_application_icon

    # Update system desktop database
    if command -v update-desktop-database &>/dev/null; then
        update-desktop-database "$DESKTOP_DIR" 2>/dev/null || true
    fi
    if [ -z "${XDG_CURRENT_DESKTOP:-}" ] || [[ "$XDG_CURRENT_DESKTOP" != *"KDE"* ]]; then
        command -v gtk-update-icon-cache &>/dev/null && gtk-update-icon-cache "$HOME/.local/share/icons/hicolor" 2>/dev/null || true
    fi

    # Check FUSE
    check_fuse_status
    if [ "$FUSE_INSTALLED" = false ] && [ "$IS_NIXOS" = false ]; then
        local family
        family=$(detect_distro_family)
        local cmd="${PKG_FUSE_CMD[$family]:-}"
        echo -e "\n${RED}${BOLD}[WARN] FUSE (libfuse.so.2) is not installed on your system!${NC}"
        if [ -n "$cmd" ]; then
            echo -e "${YELLOW}Please run: $cmd${NC}"
        fi
    fi

    echo -e "\n${GREEN}${BOLD}=========================================${NC}"
    echo -e "${GREEN}${BOLD}[OK] ASSella has been installed & patched!${NC}"
    echo -e "${GREEN}${BOLD}=========================================${NC}\n"

    get_local_version
}

# ------------------------------------------------------------------------------
#  6. Restore Original ACCELA Backup
# ------------------------------------------------------------------------------
do_restore_accela() {
    echo -e "\n${YELLOW}[INFO] Restoring original ACCELA backup...${NC}"

    if [ -f "$INSTALL_DESTINATION/ACCELA.AppImage.bak" ]; then
        rm -f "$INSTALL_DESTINATION/ACCELA.AppImage"
        mv "$INSTALL_DESTINATION/ACCELA.AppImage.bak" "$INSTALL_DESTINATION/ACCELA.AppImage"
        chmod +x "$INSTALL_DESTINATION/ACCELA.AppImage"
        echo -e "${GREEN}[INFO] Restored ACCELA.AppImage from backup.${NC}"
    else
        echo -e "${YELLOW}[WARN] No ACCELA.AppImage.bak found to restore.${NC}"
    fi

    if [ -f "$PRIMARY_DESKTOP_ENTRY" ]; then
        sed -i 's/^Name=ASSella$/Name=ACCELA/' "$PRIMARY_DESKTOP_ENTRY"
        echo -e "${GREEN}[INFO] Restored desktop entry name to ACCELA in $PRIMARY_DESKTOP_ENTRY.${NC}"
    fi

    echo -e "\n${GREEN}[OK] ACCELA restoration complete!${NC}"
    pause_if_interactive
}

# ------------------------------------------------------------------------------
#  7. Clean Uninstall ASSella
# ------------------------------------------------------------------------------
do_uninstall() {
    echo -e "\n${RED}${BOLD}=== ASSella Clean Uninstaller ===${NC}\n"
    if [ "${INTERACTIVE:-false}" = true ]; then
        read -p "Are you sure you want to uninstall ASSella? [y/N]: " confirm
        if [[ "$confirm" != "y" ]] && [[ "$confirm" != "Y" ]]; then
            echo "Uninstallation cancelled."
            return
        fi
    fi

    echo -e "${YELLOW}[INFO] Removing binaries, symlinks, and desktop entries...${NC}"
    rm -f "$INSTALL_DESTINATION/ASSella.AppImage"
    rm -f "$INSTALL_DESTINATION/ACCELA.AppImage"
    rm -f "$INSTALL_DESTINATION/version"
    rm -f "$NIXOS_LAUNCHER"
    rm -f "$PRIMARY_DESKTOP_ENTRY"
    rm -f "$LEGACY_DESKTOP_ENTRY"
    rm -f "$PRIMARY_ICON_PATH"
    rm -f "$LEGACY_ICON_PATH"

    if [ -f "$INSTALL_DESTINATION/ACCELA.AppImage.bak" ]; then
        mv "$INSTALL_DESTINATION/ACCELA.AppImage.bak" "$INSTALL_DESTINATION/ACCELA.AppImage"
        echo -e "${GREEN}[INFO] Restored original ACCELA.AppImage backup.${NC}"
    fi

    if command -v update-desktop-database &>/dev/null; then
        update-desktop-database "$DESKTOP_DIR" 2>/dev/null || true
    fi

    echo -e "\n${GREEN}[OK] ASSella has been uninstalled.${NC}"
    pause_if_interactive
}

# ------------------------------------------------------------------------------
#  8. Pre-Flight Diagnostics
# ------------------------------------------------------------------------------
run_diagnostics() {
    show_header
    echo -e "\n${YELLOW}${BOLD}=== ASSella Pre-Flight Diagnostics ===${NC}\n"

    echo -n "  1. Python 3: "
    if command -v python3 &>/dev/null; then
        echo -e "${GREEN}OK ($(python3 --version | cut -d' ' -f2))${NC}"
    else
        echo -e "${RED}MISSING${NC}"
    fi

    echo -n "  2. Curl utility: "
    if command -v curl &>/dev/null; then
        echo -e "${GREEN}OK${NC}"
    else
        echo -e "${RED}MISSING${NC}"
    fi

    echo -n "  3. FUSE (libfuse.so.2): "
    if [ "$FUSE_INSTALLED" = true ] || [ "$IS_NIXOS" = true ]; then
        echo -e "${GREEN}OK${NC}"
    else
        echo -e "${RED}MISSING (AppImage won't open without fuse2)${NC}"
    fi

    echo -n "  4. Steam Client: "
    if [ "$STEAM_TYPE" = "flatpak" ]; then
        echo -e "${GREEN}FLATPAK ($STEAM_DIR)${NC}"
    elif [ "$STEAM_TYPE" = "snap" ]; then
        echo -e "${GREEN}SNAP ($STEAM_DIR)${NC}"
    elif [ "$STEAM_TYPE" = "native" ] && [ -d "$STEAM_DIR" ]; then
        echo -e "${GREEN}NATIVE ($STEAM_DIR)${NC}"
    else
        echo -e "${YELLOW}NOT DETECTED${NC}"
    fi

    echo -n "  5. Headcrab (SLSsteam): "
    if [ "$HEADCRAB_INSTALLED" = true ]; then
        echo -e "${GREEN}INSTALLED ($SLS_CONFIG_DIR)${NC}"
    else
        echo -e "${YELLOW}NOT INSTALLED${NC}"
    fi

    echo -n "  6. Desktop Shortcut: "
    if [ -f "$PRIMARY_DESKTOP_ENTRY" ]; then
        echo -e "${GREEN}OK ($PRIMARY_DESKTOP_ENTRY)${NC}"
    elif [ -f "$LEGACY_DESKTOP_ENTRY" ]; then
        echo -e "${GREEN}OK (legacy: $LEGACY_DESKTOP_ENTRY)${NC}"
    else
        echo -e "${YELLOW}NOT CREATED YET${NC}"
    fi

    echo -e "\n${CYAN}${BOLD}-------------------------------------------------------------------${NC}\n"
    read -p "Press Enter to return to main menu..." dummy
}

# ------------------------------------------------------------------------------
#  9. Interactive Setup Wizard & Menu Loop
# ------------------------------------------------------------------------------
interactive_flow() {
    INTERACTIVE=true
    show_header
    echo -e "${BOLD}${CYAN}Welcome to the ASSella Setup Wizard${NC}\n"

    # Step 1: Headcrab (SLSsteam)
    echo -e "${BOLD}--- [Step 1/2] Headcrab (SLSsteam) Setup ---${NC}"
    check_headcrab_status
    local default_hc="n"
    local hc_prompt=""
    if [ "$HEADCRAB_INSTALLED" = true ]; then
        echo -e "  Status: ${GREEN}Installed ($SLS_CONFIG_DIR)${NC}"
        hc_prompt="Do you want to re-run / update Headcrab (SLSsteam)? [y/N]: "
        default_hc="n"
    else
        echo -e "  Status: ${YELLOW}Not Detected${NC}"
        echo -e "  ${CYAN}Headcrab is required for SLSsteam integration and game launching.${NC}"
        hc_prompt="Do you want to install Headcrab (SLSsteam) now? [Y/n]: "
        default_hc="y"
    fi

    local run_hc=""
    run_hc=$(prompt_user "$hc_prompt" "$default_hc")
    if [[ "$run_hc" =~ ^[yY] ]]; then
        run_headcrab_installer
    else
        echo -e "${YELLOW}[INFO] Skipping Headcrab installation.${NC}"
    fi

    # FUSE 2 Check
    check_and_warn_fuse

    echo ""
    # Step 2: ASSella
    echo -e "${BOLD}--- [Step 2/2] ASSella Application Setup ---${NC}"
    get_local_version
    get_latest_github_version
    echo -e "  Currently Installed: ${YELLOW}$LOCAL_VER${NC}"
    echo -e "  Latest Available:    ${GREEN}$LATEST_VER${NC} (${CYAN}Channel: $TARGET_CHANNEL${NC})"

    local install_prompt="Do you want to install / update ASSella? [Y/n]: "
    local default_inst="y"
    local is_downgrade=false
    if [ -n "${LATEST_URL:-}" ] && [ "$LATEST_VER" != "Unknown" ] && _is_installed_version "${LOCAL_VER:-}" && ! _release_tag_ge "$LATEST_VER" "$LOCAL_VER"; then
        is_downgrade=true
        echo -e "${YELLOW}[WARN] $LATEST_VER is older than currently installed $LOCAL_VER.${NC}"
        install_prompt="Do you want to downgrade from $LOCAL_VER to $LATEST_VER? [y/N]: "
        default_inst="n"
    fi
    local run_install=""
    run_install=$(prompt_user "$install_prompt" "$default_inst")
    if [[ "$run_install" =~ ^[yY] ]]; then
        local prev_allow_dg="$ALLOW_DOWNGRADE"
        [ "$is_downgrade" = true ] && ALLOW_DOWNGRADE=true
        do_install || true
        ALLOW_DOWNGRADE="$prev_allow_dg"
    else
        echo -e "${YELLOW}[INFO] Skipping ASSella installation.${NC}"
    fi

    echo -e "\n${GREEN}${BOLD}Setup completed!${NC}\n"
}

interactive_menu() {
    INTERACTIVE=true
    detect_distro
    check_fuse_status
    check_headcrab_status
    get_local_version
    get_latest_github_version

    while true; do
        show_header
        echo -e "  ${BOLD}[1]${NC} Install / Update ASSella"
        echo -e "  ${BOLD}[2]${NC} Run Headcrab (SLSsteam) Installer"
        echo -e "  ${BOLD}[3]${NC} Check for Updates & View Release Info"
        echo -e "  ${BOLD}[4]${NC} View Distro Requirements Guide"
        echo -e "  ${BOLD}[5]${NC} Restore Original ACCELA (Revert Backup)"
        echo -e "  ${BOLD}[6]${NC} Uninstall ASSella (Clean Files & Shortcuts)"
        echo -e "  ${BOLD}[7]${NC} Run Pre-Flight Diagnostics"
        echo -e "  ${BOLD}[8]${NC} Exit"
        echo -e "${CYAN}${BOLD}===================================================================${NC}"
        read -p "Select option [1-8]: " choice

        case "$choice" in
            1)
                do_install
                read -p "Press Enter to continue..." dummy
                ;;
            2)
                run_headcrab_installer
                read -p "Press Enter to continue..." dummy
                ;;
            3)
                show_header
                echo -e "\n${YELLOW}Installed:${NC} $LOCAL_VER  -->  ${GREEN}Latest Online ($TARGET_CHANNEL):${NC} $LATEST_VER"
                if [ "$LOCAL_VER" != "$LATEST_VER" ]; then
                    echo -e "${GREEN}${BOLD}An update is available! Select Option 1 to update.${NC}\n"
                else
                    echo -e "${GREEN}You are already on the latest version!${NC}\n"
                fi
                read -p "Press Enter to continue..." dummy
                ;;
            4)
                show_distro_guide
                ;;
            5)
                do_restore_accela
                ;;
            6)
                do_uninstall
                ;;
            7)
                run_diagnostics
                ;;
            8|q|Q)
                echo "Exiting..."
                exit 0
                ;;
            *)
                echo -e "${RED}Invalid option!${NC}"
                sleep 1
                ;;
        esac
    done
}

# ------------------------------------------------------------------------------
#  10. CLI Execution Entry Point
# ------------------------------------------------------------------------------
main() {
    detect_distro
    check_fuse_status
    check_headcrab_status
    get_local_version

    local non_interactive=false
    local action="interactive"
    local run_hc=false

    while [ $# -gt 0 ]; do
        case "$1" in
            --canary|--beta)
                echo -e "${RED}[ERROR] $1 is not supported by the Stable-only installer. Use the beta branch installer for pre-release builds.${NC}" >&2
                exit 1
                ;;
            --stable)
                TARGET_CHANNEL="stable"
                ;;
            --server)
                if [ $# -lt 2 ]; then
                    echo "Missing value for --server (expected: auto, github, or r2)"
                    exit 1
                fi
                shift
                case "${1,,}" in
                    auto|github|r2)
                        UPDATE_SERVER="${1,,}"
                        ;;
                    *)
                        echo "Invalid --server value: $1 (expected: auto, github, or r2)"
                        exit 1
                        ;;
                esac
                ;;
            --server=*)
                local srv_val="${1#*=}"
                case "${srv_val,,}" in
                    auto|github|r2)
                        UPDATE_SERVER="${srv_val,,}"
                        ;;
                    *)
                        echo "Invalid --server value: $srv_val (expected: auto, github, or r2)"
                        exit 1
                        ;;
                esac
                ;;
            --r2)
                UPDATE_SERVER="r2"
                ;;
            --headcrab|--sls)
                action="headcrab"
                ;;
            --with-headcrab)
                run_hc=true
                action="install"
                ;;
            --install|-i)
                action="install"
                ;;
            --yes|-y)
                non_interactive=true
                ;;
            --menu|-m)
                action="menu"
                ;;
            --update|-u)
                action="update"
                ;;
            --restore)
                action="restore"
                ;;
            --uninstall)
                action="uninstall"
                ;;
            --skip-checksum|--ignore-checksum|--no-verify)
                SKIP_CHECKSUM=true
                ;;
            --allow-downgrade)
                ALLOW_DOWNGRADE=true
                ;;
            --help|-h)
                action="help"
                ;;
            *)
                echo "Unknown option: $1"
                echo "Use ./install.sh --help for usage instructions."
                exit 1
                ;;
        esac
        shift
    done

    detect_channel

    case "$action" in
        interactive)
            if [ "$non_interactive" = true ]; then
                do_install
            elif [ -t 0 ] || [ -r /dev/tty ]; then
                interactive_flow
            else
                do_install
            fi
            ;;
        headcrab)
            run_headcrab_installer
            ;;
        install)
            if [ "$run_hc" = true ]; then
                run_headcrab_installer
            fi
            do_install
            ;;
        menu)
            interactive_menu
            ;;
        update)
            get_latest_github_version
            if [ -z "$LATEST_URL" ] || [ "$LATEST_VER" = "Unknown" ]; then
                echo -e "${RED}[ERROR] Could not check updates from '$UPDATE_SERVER' ($TARGET_CHANNEL).${NC}"
                echo -e "${YELLOW}[INFO] Download manually from: https://github.com/niwia/ASSella/releases${NC}"
                exit 1
            elif [ "$LOCAL_VER" != "$LATEST_VER" ]; then
                do_install
            else
                echo -e "${GREEN}ASSella is already up to date ($LOCAL_VER) on channel ($TARGET_CHANNEL).${NC}"
            fi
            ;;
        restore)
            do_restore_accela
            ;;
        uninstall)
            do_uninstall
            ;;
        help)
            echo "ASSella Installer & Management Suite (Stable)"
            echo "Usage: ./install.sh [OPTIONS]"
            echo ""
            echo "Channel & Server Options:"
            echo "  --stable         Target Stable channel (default; ignores all pre-releases)"
            echo "  --server MODE    Update source: auto (default), github, or r2"
            echo "  --r2             Shortcut for --server r2"
            echo ""
            echo "Execution Options:"
            echo "  (no args)        Interactive wizard (prompts for Headcrab & ASSella)"
            echo "  --install, -i    Install or update ASSella directly"
            echo "  --with-headcrab  Install Headcrab (SLSsteam) followed by ASSella"
            echo "  --headcrab       Run Headcrab (SLSsteam) installer only"
            echo "  --yes, -y        Non-interactive / assume yes"
            echo "  --menu, -m       Launch full maintenance menu"
            echo "  --update, -u     Check and update if a new release exists"
            echo "  --restore        Restore original ACCELA backup"
            echo "  --uninstall      Uninstall ASSella"
            echo "  --skip-checksum  Ignore checksum mismatch and proceed with installation"
            echo "  --allow-downgrade Allow installing an older stable release"
            echo "  --help, -h       Display this help message"
            ;;
    esac
}

if [ "${#BASH_SOURCE[@]}" -eq 0 ] || [ "${BASH_SOURCE[0]}" = "$0" ]; then
    main "$@"
fi
