#!/usr/bin/env bash
# cc-slack-ask [timeout seconds]: send one question card and wait for the developer's thread reply, in
# one command, so a question can never be sent without something listening for its answer.
#
#   cc-slack-ask < card.json        # run it in the BACKGROUND: its exit wakes the session
#
# stdin is the same JSON cc-slack-card takes. The first line printed is "sent <channel id> <message ts>";
# everything after it is the reply text. Exit codes are cc-slack-wait's: 0 a reply was printed (and got
# the acknowledgement reaction), 3 no reply before the timeout (default 12 hours), 1 Slack refused.
set -euo pipefail

ref=$("$HOME/.local/bin/cc-slack-card" --ref)
read -r channel ts <<<"$ref"
if [ -z "${channel:-}" ] || [ -z "${ts:-}" ]; then
  echo "cc-slack-ask: the card was sent but no thread reference came back: '$ref'" >&2
  exit 1
fi
echo "sent $channel $ts"
exec "$HOME/.local/bin/cc-slack-wait" "$channel" "$ts" "${1:-43200}"
