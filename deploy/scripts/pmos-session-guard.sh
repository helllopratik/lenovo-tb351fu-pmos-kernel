#!/bin/sh
# Auto-recover the Phosh session from accidental VT escapes and the phoc
# layer-transaction assertion.
#
# ttyescape (hkdm VolumeDown+Power) can leave the machine on a text console:
# phoc pauses, hkdm starts buffyboard which grabs the touchscreen, and the
# desktop appears frozen.  This guard switches back to the Wayland VT after a
# grace period.  If phoc logged its layer assertion during the resume, restart
# only the phosh shell (apps and phoc survive).
#
# The installer now asks for a real username, so discover the active Wayland
# session and its runtime directory from logind instead of assuming the old
# user/10000 account.  The same discovery keeps the guard working after a
# logind seat deactivation, which is what makes the lockscreen look hung.
#
# Hold: touch /run/pmos-session-guard.hold to stay on the console.

HOLD="/run/pmos-session-guard.hold"
STATE="/run/pmos-session-guard.state"
COOLDOWN="/run/pmos-session-guard.phosh-restart"
GRACE=10
PHOSH_UNIT="mobi.phosh.Shell.service"

SESSION_ID=
SESSION_UID=
SESSION_USER=
SESSION_RUNTIME=
SESSION_VT=
SESSION_ACTIVE=

discover_session() {
    # Prefer an active Wayland session, but keep an inactive one as a
    # fallback: logind can deactivate the seat on a VT switch and the guard
    # must still be able to activate it again.
    best_id=
    best_uid=
    best_user=
    best_runtime=
    best_vt=
    best_active=

    for s in $(loginctl list-sessions --no-legend 2>/dev/null |
                   awk '{ print $1 }'); do
        type=$(loginctl show-session "$s" -p Type --value 2>/dev/null)
        [ "$type" = "wayland" ] || continue

        active=$(loginctl show-session "$s" -p Active --value 2>/dev/null)
        state=$(loginctl show-session "$s" -p State --value 2>/dev/null)
        uid=$(loginctl show-session "$s" -p User --value 2>/dev/null)
        user=$(loginctl show-session "$s" -p Name --value 2>/dev/null)
        runtime=$(loginctl show-session "$s" -p RuntimePath --value 2>/dev/null)
        vt=$(loginctl show-session "$s" -p VTNr --value 2>/dev/null)

        [ -n "$runtime" ] || runtime="/run/user/$uid"
        [ -n "$user" ] || user=$(getent passwd "$uid" 2>/dev/null | cut -d: -f1)

        if [ "$active" = "yes" ] || [ "$state" = "active" ]; then
            SESSION_ID=$s
            SESSION_UID=$uid
            SESSION_USER=$user
            SESSION_RUNTIME=$runtime
            SESSION_VT=$vt
            # logind can briefly report State=active with Active=no
            # during a VT transition; either one means do not re-activate.
            SESSION_ACTIVE=yes
            return 0
        fi

        if [ -z "$best_id" ]; then
            best_id=$s
            best_uid=$uid
            best_user=$user
            best_runtime=$runtime
            best_vt=$vt
            if [ "$state" = "active" ]; then
                best_active=yes
            else
                best_active=$active
            fi
        fi
    done

    [ -n "$best_id" ] || return 1

    SESSION_ID=$best_id
    SESSION_UID=$best_uid
    SESSION_USER=$best_user
    SESSION_RUNTIME=$best_runtime
    SESSION_VT=$best_vt
    SESSION_ACTIVE=$best_active
    return 0
}

user_systemctl() {
    runuser -u "$SESSION_USER" -- env XDG_RUNTIME_DIR="$SESSION_RUNTIME" \
        systemctl --user "$@" 2>/dev/null
}

restart_phosh() {
    now=$(date +%s)
    if [ -f "$COOLDOWN" ]; then
        last=$(cat "$COOLDOWN" 2>/dev/null || echo 0)
        [ $((now - last)) -lt 60 ] && return 0
    fi
    echo "$now" > "$COOLDOWN"
    echo "restarting $PHOSH_UNIT to recover layer surfaces"
    user_systemctl restart "$PHOSH_UNIT"
}

while :; do
    if ! discover_session; then
        sleep 2
        continue
    fi

    vt=$SESSION_VT
    active=$(cat /sys/class/tty/tty0/active 2>/dev/null)

    if [ -n "$vt" ] && [ "$active" != "tty$vt" ]; then
        if [ -f "$HOLD" ]; then
            rm -f "$STATE"
        else
            now=$(date +%s)
            [ -f "$STATE" ] || echo "$now" > "$STATE"
            start=$(cat "$STATE" 2>/dev/null || echo "$now")
            if [ $((now - start)) -ge $GRACE ]; then
                echo "VT escape detected ($active), restoring tty$vt" \
                     "for $SESSION_USER ($SESSION_ID)"
                loginctl activate "$SESSION_ID" 2>/dev/null || chvt "$vt" 2>/dev/null
                rm -f "$STATE"
                sleep 3
                if runuser -u "$SESSION_USER" -- env \
                       XDG_RUNTIME_DIR="$SESSION_RUNTIME" \
                       journalctl --user --since "-10s" --no-pager 2>/dev/null |
                       grep -q "phoc_layout_transaction_notify_layer_configured"; then
                    restart_phosh
                fi
            fi
        fi
    else
        rm -f "$STATE"

        # The VT is correct but logind still reports the session as inactive.
        # Activate it so phoc can reacquire DRM master and resume the seat.
        if [ "$SESSION_ACTIVE" != "yes" ]; then
            now=$(date +%s)
            [ -f "$STATE.inactive" ] || echo "$now" > "$STATE.inactive"
            start=$(cat "$STATE.inactive" 2>/dev/null || echo "$now")
            if [ $((now - start)) -ge $GRACE ]; then
                echo "session $SESSION_ID ($SESSION_USER) inactive," \
                     "activating on tty$vt"
                loginctl activate "$SESSION_ID" 2>/dev/null || true
                rm -f "$STATE.inactive"
                sleep 3
            fi
        else
            rm -f "$STATE.inactive"
        fi

        if pgrep buffyboard >/dev/null 2>&1; then
            echo "killing buffyboard on the graphical VT"
            pkill buffyboard 2>/dev/null
        fi
        # The deploy installs the shell as /usr/local/libexec/phosh-patched, so
        # comm is "phosh-patched".  A bare `pidof phosh` never matches, and
        # BusyBox `pgrep -x` compares against argv[0], not comm -- both made
        # this guard re-run `systemctl start` every 2 s forever.
        if ! pidof phosh >/dev/null 2>&1 &&
           ! pidof phosh-patched >/dev/null 2>&1; then
            echo "$PHOSH_UNIT not running, starting it"
            user_systemctl start "$PHOSH_UNIT"
        fi
    fi

    sleep 2
done
