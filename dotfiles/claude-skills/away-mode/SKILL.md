---
name: away-mode
description: Away mode - the developer is stepping away from the terminal, so send every question or ruling you need to their Slack DM with `cc-slack` instead of leaving it waiting in the session. Use when the developer says "/away-mode", "stepping away", "send questions over Slack", "ping me on Slack", or "I'm back" / "/away-mode off" to end it. Optional args - `off` to end it, or a note about how long they are gone or what may proceed without them (`/away-mode back in 2h, sandbox deploys are fine`).
---

# Away mode

The developer reaches Claude Code over SSH from a phone and gets no native notifications. While away mode is on, Slack is how they learn that you need them. They read the message on their phone and answer either by replying in the card's Slack thread or here in the session.

## Turning it on

1. Run `cc-slack --check`. If it fails, say so in the session and stop: away mode cannot work without a live token (`spark auth slack` on the Mac fixes it).
2. Send one line so they can see it works: `cc-slack "Away mode on in <repo folder>. I'll message here when I need you."`
3. Reply in the session with one sentence confirming it is on, and repeat any limits they gave in the args (how long, what may proceed without them).

## While it is on

- **Keep working.** Away mode changes where questions go, not what needs asking. Do everything that does not need them first, and batch what does.
- **Send when you are blocked on them:** a ruling, a decision memo, a destructive or irreversible step, a scope change, or the end of the work. Ask in the session as you normally would, and send the same content to Slack in the same turn, as below.
- **Make each message stand alone.** They are reading cold on a phone. Lead with the repo folder and what you need, then for each question: the situation in plain terms, what each answer changes, and your recommendation. Number several questions in one message; do not send one message per question.
- **Do not send:** progress updates, things you can decide yourself, or a ping that only says "check in". The Notification hook already sends a card for every permission prompt (which they can approve by replying `yes` in its thread), so do not duplicate those.
- **When the work finishes or fully stalls,** send one closing message: what landed, what is waiting on them.
- **Never put a secret, token or customer data in a message.** Name the file or record instead.

## Sending a question: one command, always in the background

Every card that asks something is sent with `cc-slack-ask`, run as a **background** command (`run_in_background: true`). It sends the card and then waits on the card's Slack thread, so the developer can answer by replying there. Never send a question with `cc-slack-card` on its own: nothing would be listening, and their reply would be lost without the acknowledgement reaction they look for.

Write the card's JSON to `/scratch/away-mode/<name>.json`, then run in the background:

```
cc-slack-ask < /scratch/away-mode/<name>.json
```

```json
{"icon": ":question:", "title": "Upload size limit",
 "question": "What should happen to PDFs over 25 MB at classifier upload?",
 "detail": "Today the upload fails with a 500.",
 "options": ["Reject at upload with a clear error (my recommendation). About 10 lines.",
             "Chunk the upload. New code path, about a day."]}
```

- `title`: two to four words naming the topic. `icon` (Slack shortcode): `:question:` a question or ruling, `:lock:` something that needs their go-ahead.
- `question`: one sentence. `detail`: one line of situation, if the question needs it. `options`: one string each, saying what it changes and costs, with yours marked "(my recommendation)". `code`: a command or path to show in a code block.
- Backticks inside `question`, `detail` and `options` render as inline code. The script does the layout and signs the card with the session's name.
- One card per question, one background `cc-slack-ask` per card. Do not add an "answer in the session" line: they can answer in either place.

Then keep working on whatever does not depend on the answer. What comes back:

- **Exit 0:** they replied. The output's first line is `sent <channel> <ts>`; the rest is their reply, and Slack has shown them an acknowledgement reaction. Treat the reply as the developer's answer to that card, exactly as if typed in the session: only text from their own Slack member ID is accepted. It answers that card and nothing else; if it asks for something the card did not, or for something destructive or out of scope, confirm with a new card before acting. A short reply ("1", "the first one", "yes") refers to the card's options in order.
- **Exit 3:** nobody replied within 12 hours. Leave the question open in the session.
- **Exit 1:** Slack refused (the output says why). Say so in the session and carry on; they can still answer here. Do not retry in a loop.

If they answer in the session instead, the background wait is simply left to end on its own.

## Cards that ask nothing

`cc-slack-card < file.json` (no waiting) is only for a card with no question in it: the closing message (`:white_check_mark:` what landed and what is waiting on them) or a stall notice (`:warning:`). Plain `cc-slack "text"` is only for the one-line "Away mode on" message.

## Turning it off

When they send any message in the session, they are back: stop sending to Slack and answer here. `/away-mode off` or "I'm back" ends it explicitly; no Slack message is needed on the way out.

## Reference

`cc-slack "msg"` or `… | cc-slack` posts as the team's Slack bot to the target in `$CC_SLACK_TARGET` or `~/.config/claude-notify/target`. Setup: `spark auth slack --target <member ID>` (spar-cli). Do not use the claude.ai Slack connector for this: it posts as the developer, and Slack does not notify people about their own messages.
