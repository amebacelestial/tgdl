#!/bin/sh
# tgdl hook example: a desktop notification on Linux (notify-send) or macOS (osascript)
# when a sync round brought new files or a channel failed, or a channel's download ended.
#
# Use it for the "sync" or the "channel" event. Make it executable once (chmod +x), then in
# config.json:
#
#   "hooks": {"sync": ["examples/hooks/notify.sh"]}
#
# It reads the event from the TGDL_* environment variables, so it needs no JSON parser (the
# full event is on standard input, as JSON, for scripts that want more).
#
# How it is safe by construction:
# - every variable is expanded inside double quotes ("$TGDL_CHAT_TITLE"), so a value is one
#   argument whatever it holds: no word splitting, no wildcard expansion, and never eval;
# - tgdl has already put each value on one line, without control characters;
# - notify-send reads its text as simple markup, so "&", "<" and ">" are escaped first, and a
#   title cannot add a link or change the layout;
# - osascript gets the text as arguments of the script ("on run argv"), never pasted into
#   AppleScript source, so quotes in a title cannot change the script.

set -u

plural() { # plural COUNT WORD
    if [ "$1" = "1" ]; then printf '1 %s' "$2"; else printf '%s %ss' "$1" "$2"; fi
}

case "${TGDL_EVENT:-}" in
    sync)
        files=$(plural "${TGDL_DOWNLOADED:-0}" "new file")
        channels=$(plural "${TGDL_CHANNELS:-0}" "channel")
        title="tgdl: $files"
        message="from $channels"
        if [ "${TGDL_FAILED_CHANNELS:-0}" != "0" ]; then
            failed=$(plural "${TGDL_FAILED_CHANNELS:-0}" "channel")
            message="$message; $failed failed"
        fi
        ;;
    channel)
        [ "${TGDL_DOWNLOADED:-0}" = "0" ] && exit 0
        files=$(plural "${TGDL_DOWNLOADED:-0}" "file")
        title="tgdl: $files downloaded"
        message="${TGDL_CHAT_TITLE:-a channel}"
        ;;
    *)
        exit 0
        ;;
esac

if command -v notify-send >/dev/null 2>&1; then
    escaped=$(printf '%s' "$message" | sed -e 's/&/\&amp;/g' -e 's/</\&lt;/g' -e 's/>/\&gt;/g')
    notify-send -- "$title" "$escaped"
elif command -v osascript >/dev/null 2>&1; then
    osascript -e 'on run argv' \
        -e 'display notification (item 2 of argv) with title (item 1 of argv)' \
        -e 'end run' "$title" "$message"
else
    printf '%s: %s\n' "$title" "$message"
fi
