#!/bin/bash
# The container's entry point (docker/README.md):
#   [options]        the app with no window; its servers, all of them unless
#                    some are named
#   app [options]    the app with its window, in a web browser
#   anything else    that command (nextsync5, bash, ...)
# -noautoupdate, among the options: run the image's own copy of the app,
# rather than look on GitHub for a newer one first.
set -euo pipefail

window=no
case "${1:-}" in
    app)   window=yes; shift ;;
    -*|'') ;;
    *)     exec "$@" ;;
esac

update=yes servers=no options=()
for option in "$@"; do
    case "$option" in
        -noautoupdate|--noautoupdate) update=no; continue ;;
        -nserver|-httpserver|-mcpserver|-allservers|--nserver|--httpserver|--mcpserver|--allservers)
            servers=yes ;;
    esac
    options+=("$option")
done
set -- ${options[@]+"${options[@]}"}

if [ "$update" = yes ]; then
    ZXNU_APP=$(python /usr/local/lib/zxnu-update.py) || ZXNU_APP=/opt/zx-next-unite
    # The packages that copy needs and the image lacks.
    export ZXNU_APP PYTHONUSERBASE="$ZXNU_APP/.deps"
fi

if [ "$window" = no ]; then
    [ "$servers" = yes ] || set -- -allservers "$@"
    exec zx-next-unite -headless "$@"
fi

export DISPLAY=:1
run=$(mktemp -d)
# What a stopped container left behind would keep the display from starting.
rm -f /tmp/.X1-lock /tmp/.X11-unix/X1

# The browser's password: VNC_PASSWORD, else a random one, printed below.
# VNC_PASSWORD=none switches it off.
password=${VNC_PASSWORD:-}
unset VNC_PASSWORD
link=http://localhost:6080/
if [ "$password" = none ]; then
    security=(-SecurityTypes None)
    echo "WARNING: no password - anyone who can reach port 6080 can use the app and its folders."
else
    if [ -z "$password" ]; then
        password=$(python -c 'import secrets; print(secrets.token_urlsafe(6))')
        link="$link#password=$password"
    elif [ ${#password} -gt 8 ]; then
        echo "NOTE: VNC passwords stop at 8 characters; the rest of VNC_PASSWORD is ignored."
    fi
    (umask 077; printf '%s\n' "$password" | vncpasswd -f > "$run/passwd")
    security=(-SecurityTypes VncAuth -PasswordFile "$run/passwd")
fi

Xtigervnc "$DISPLAY" -geometry "${GEOMETRY:-1440x900}" -depth 24 \
    -rfbport 5900 -localhost "${security[@]}" > "$run/x.log" 2>&1 &
for _ in $(seq 100); do
    [ -S /tmp/.X11-unix/X1 ] && break
    sleep 0.1
done
if [ ! -S /tmp/.X11-unix/X1 ]; then
    cat "$run/x.log"
    echo "The display did not start." >&2
    exit 1
fi
openbox > "$run/openbox.log" 2>&1 &
websockify --web /usr/share/novnc 6080 localhost:5900 > "$run/websockify.log" 2>&1 &

echo
echo "  ZX Next Unite is at  $link"
echo "  (another port if -p maps 6080 to another one)"
echo

# The container ends when the app's window is closed.
exec zx-next-unite "$@"
