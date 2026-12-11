#!/bin/bash
# Record a local mic before the show and copy the finished FLAC to the mini.
set -euo pipefail
umask 077

script_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
ffmpeg=${RECORD_LOCAL_MIC_FFMPEG:-/opt/homebrew/bin/ffmpeg}
caffeinate=${RECORD_LOCAL_MIC_CAFFEINATE:-/usr/bin/caffeinate}
python_bin=${RECORD_LOCAL_MIC_PYTHON:-}
root="$HOME/peak-mind-local"
destination=matts-mac-mini:/Users/mtmccarthy/peak-mind-local
device=default
test_source=
retry=

while [[ $# -gt 0 ]]; do
    case "$1" in
        --list)
            # AVFoundation exits after listing because there is no output.
            listing=$("$ffmpeg" -hide_banner -f avfoundation -list_devices true -i "" 2>&1) || true
            printf '%s\n' "$listing"
            [[ "$listing" == *"AVFoundation audio devices:"* ]]
            exit
            ;;
        --device|--destination|--out-root|--retry|--test-source)
            [[ $# -ge 2 ]] || { printf '%s needs a value\n' "$1" >&2; exit 2; }
            case "$1" in
                --device) device=$2 ;;
                --destination) destination=$2 ;;
                --out-root) root=$2 ;;
                --retry) retry=$2 ;;
                --test-source) test_source=$2 ;;
            esac
            shift 2
            ;;
        --help)
            printf 'Usage: %s [--device NAME_OR_INDEX | --list] [--out-root DIR] [--destination HOST:/ABS/PATH | /ABS/LOCAL/PATH]\n' "$0"
            exit
            ;;
        *) printf 'Unknown option: %s\n' "$1" >&2; exit 2 ;;
    esac
done

digest() {
    local result
    result=$(/usr/bin/shasum -a 256 "$1") || return
    printf '%s\n' "${result%% *}"
}

transfer() {
    local file=$1 date=$2 name hash target stage verified remote host
    name=${file##*/}
    hash=$(digest "$file") || return 1
    if [[ "$destination" == /* ]]; then
        target="$destination/$date"
        mkdir -p "$target" || return 1
        stage=$(mktemp "$target/.incoming.XXXXXXXX") || return 1
        if cp "$file" "$stage" && verified=$(digest "$stage") && [[ "$verified" == "$hash" ]]; then
            ln "$stage" "$target/$name" 2>/dev/null || true
        fi
        rm -f "$stage"
        [[ -f "$target/$name" ]] && verified=$(digest "$target/$name") && [[ "$verified" == "$hash" ]]
    else
        # Remote commands run through the login shell. Only these safe path
        # components, the generated filename, and the hex digest enter them.
        [[ "$destination" =~ ^([a-zA-Z0-9][a-zA-Z0-9._@-]*):(/[a-zA-Z0-9_./-]+)$ ]] || return 1
        host=${BASH_REMATCH[1]}
        remote="${BASH_REMATCH[2]}/$date"
        target="$remote/$name"
        stage=$(ssh -o BatchMode=yes "$host" "umask 077 && mkdir -p '$remote' && mktemp '$remote/.incoming.XXXXXXXX'") || return 1
        [[ "$stage" == "$remote/.incoming."* && "$stage" =~ ^/[a-zA-Z0-9_./-]+$ ]] || return 1
        if scp -q -o BatchMode=yes "$file" "$host:$stage" &&
            ssh -o BatchMode=yes "$host" "
                digest=\$(/usr/bin/shasum -a 256 '$stage') &&
                [ \"\${digest%% *}\" = '$hash' ] &&
                { ln '$stage' '$target' 2>/dev/null || [ -f '$target' ]; } &&
                digest=\$(/usr/bin/shasum -a 256 '$target') &&
                [ \"\${digest%% *}\" = '$hash' ]"; then
            ssh -o BatchMode=yes "$host" "rm -f '$stage'" || true
        else
            ssh -o BatchMode=yes "$host" "rm -f '$stage'" || true
            return 1
        fi
    fi
}

copy_recording() {
    if transfer "$1" "$2"; then
        printf 'SHA-256 verified at %s/%s/%s\n' "$destination" "$2" "${1##*/}"
    else
        printf 'Transfer failed. Saved locally at %s\nRetry: %q --retry %q --destination %q\n' \
            "$1" "$0" "$1" "$destination" >&2
        return 1
    fi
}

if [[ -n "$retry" ]]; then
    [[ "$retry" == /* ]] || retry="$PWD/$retry"
    case "$retry" in
        */????-??-??/matt-????.flac) ;;
        *) printf 'Retry needs the saved dated FLAC path\n' >&2; exit 2 ;;
    esac
    [[ -s "$retry" && "$retry" =~ /([0-9]{4}-[0-9]{2}-[0-9]{2})/matt-[0-9]{4}\.flac$ ]] || exit 2
    copy_recording "$retry" "${BASH_REMATCH[1]}"
    exit
fi

[[ "$root" == /* ]] || root="$PWD/$root"
stamp=$(TZ=America/New_York date +%F/%H%M)
date=${stamp%/*}
mkdir -p "$root/$date"
file="$root/$date/matt-${stamp#*/}.flac"
[[ ! -e "$file" ]] || { printf 'Recording already exists: %s\n' "$file" >&2; exit 1; }
scratch=$(mktemp -d "$root/$date/.recording.XXXXXXXX")
partial="$scratch/recording.flac"

printf '%s\n' 'Wear headphones so Space audio stays out of the mic.' \
    'Keep this running for the whole show. Press Ctrl-C when it ends.' \
    'Keep the MacBook open (and plugged in if you can). It will not idle-sleep while this records.' \
    'The first run asks for microphone permission for your terminal.'
if [[ -n "$test_source" ]]; then
    input=(-re -f lavfi -i "$test_source")
else
    input=(-f avfoundation -i ":$device")
fi

if [[ -z "$python_bin" ]]; then
    if command -v python3 >/dev/null 2>&1; then
        python_bin=$(command -v python3)
    elif [[ -x /usr/bin/python3 ]]; then
        python_bin=/usr/bin/python3
    else
        printf 'python3 is required to supervise recorder helpers\n' >&2
        exit 1
    fi
fi
supervisor="$script_dir/record_local_mic_supervisor.py"
ctl_fifo="$scratch/ctl"
supervisor_args=(--parent-pid "$$" --caffeinate "$caffeinate" --control-fifo "$ctl_fifo")
if [[ -n "${RECORD_LOCAL_MIC_ABORT_GRACE:-}" ]]; then
    supervisor_args+=(--abort-grace "$RECORD_LOCAL_MIC_ABORT_GRACE")
fi

stopped=false
signal_sent=false
signal_count=0
ctl_open=false
supervisor_pid=
stop_recording() {
    stopped=true
    signal_count=$((signal_count + 1))
    if $ctl_open && ! $signal_sent; then
        signal_sent=true
        printf 'STOP\n' >&3 2>/dev/null || true
    fi
}
cleanup_on_exit() {
    # Ignore termination signals while waiting so a follow-up signal cannot
    # interrupt wait and let this shell return before the supervisor stops its helpers.
    trap '' INT TERM HUP
    if $ctl_open; then
        ctl_open=false
        printf 'ABORT\n' >&3 2>/dev/null || true
        exec 3>&-
    fi
    if [[ -n "$supervisor_pid" ]]; then
        wait "$supervisor_pid" 2>/dev/null || true
    fi
    rm -f "$ctl_fifo" 2>/dev/null || true
}
trap stop_recording INT TERM HUP
trap cleanup_on_exit EXIT
# Open the control FIFO read-write in this shell so sending STOP/ABORT never
# blocks and never signals by PID (preventing PID-reuse races). Close fd 3 in
# the supervisor so only this shell holds the descriptor.
mkfifo "$ctl_fifo"
exec 3<>"$ctl_fifo"
ctl_open=true
# Run the helper supervisor in its own process group (job control on just for
# the launch). Terminal Ctrl-C and SIGHUP then reach only this script, which
# sends a single STOP so ffmpeg writes the FLAC trailer cleanly. If this shell
# exits unexpectedly or is killed from outside, the supervisor detects parent
# exit via kqueue (or ABORT on the FIFO) and stops both ffmpeg and caffeinate.
set -m
"$python_bin" "$supervisor" "${supervisor_args[@]}" -- \
    "$ffmpeg" -nostdin -hide_banner -loglevel warning "${input[@]}" \
    -map 0:a:0 -ac 1 -ar 48000 -c:a flac -n "$partial" 3>&- &
supervisor_pid=$!
set +m
if $stopped; then stop_recording; fi
rc=0
while true; do
    prev_signals=$signal_count
    if wait "$supervisor_pid" 2>/dev/null; then
        rc=0
        break
    else
        rc=$?
    fi
    # A trapped signal interrupts wait while the supervisor is still finishing.
    if [[ "$signal_count" -gt "$prev_signals" ]]; then
        continue
    fi
    break
done
if $ctl_open; then
    ctl_open=false
    exec 3>&-
fi
rm -f "$ctl_fifo"
supervisor_pid=
trap - INT TERM HUP EXIT
if { [[ "$rc" -eq 0 ]] || $stopped; } && [[ -s "$partial" ]] &&
    "$ffmpeg" -nostdin -v error -xerror -i "$partial" -map 0:a:0 -f null /dev/null &&
    ln "$partial" "$file"; then
    rm "$partial"
    rmdir "$scratch"
    printf 'Saved %s\n' "$file"
    copy_recording "$file" "$date"
else
    printf 'Recording did not finalize. Scratch: %s\n' "$scratch" >&2
    exit 1
fi
