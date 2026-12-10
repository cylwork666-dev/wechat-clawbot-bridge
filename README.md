# wechat-clawbot-bridge

A minimal bridge between an agent loop (OpenClaw-style) and WeChat, built
directly on Tencent's `ilink` bot API. It polls for inbound user messages,
writes them to a local inbox as JSON files for an agent worker to answer, and
sends text, image, video, and file replies back through the same API.

Built from Tencent's public `openclaw-weixin` protocol documentation and its
public source (`src/api/api.ts`, `src/auth/login-qr.ts`,
`src/messaging/send.ts`). No third-party installer is run, and the code uses
only the Python standard library.

## How it works

```
WeChat user ──ilink API──> bridge.py poll-updates ──> inbox/<seq>_<id>.json
                                                              │
                                              (agent worker reads & answers)
                                                              │
WeChat user <──ilink API── bridge.py send[-image|-video|-file] <──┘
```

### Polling loop

- `poll-updates` performs one `getUpdates` long-poll (35 s) against
  `POST /ilink/bot/getupdates` with a `Bearer` bot token.
- Each new inbound user message (`message_type == 1`) is saved as one JSON
  file in `inbox/`, with `status: "pending"`. Bot echoes (`message_type == 2`)
  are ignored. Text and voice-transcription items are extracted; anything
  without text is skipped.
- A worker (a cron/hook, a script, or an agent) reads the pending files,
  produces a reply, calls `send`, and marks the file done. The bridge itself
  never decides what to say.
- Typical end-to-end reply latency is ~1–2 minutes: one long-poll round plus
  the worker's processing time. This is polling, not push.

### Sending

- `send` posts to `POST /ilink/bot/sendmessage` with a fresh `client_id`
  per message.
- **Every send should carry the latest inbound `context_token`** from the
  user message being answered. Sends with a stale token fail with
  `ret -2` ("prepare failed"); when that happens, ask the user to send a
  WeChat message first so a fresh token arrives, instead of retrying
  blindly.
- Do not send a second reply for a message that is already being answered
  (a `pending` inbox file means a worker owns it) — the user would get two
  different replies.

### Media upload pipeline

Images, videos, and files all go through the official upload flow, mirroring
the official client's `sendMediaItems`:

1. `POST /ilink/bot/getuploadurl` — request an upload URL, passing file
   metadata (sizes, MD5, a random `filekey`, and the AES key in hex).
2. AES-128-ECB encrypt the file (PKCS7 padding, no salt) with the `openssl`
   CLI — Python's standard library has no AES.
3. POST the ciphertext to the returned CDN URL (up to 3 attempts). The
   response header `x-encrypted-param` becomes the download parameter.
4. `sendmessage` with a media item referencing it. Note the subtle detail
   the official client uses: `aes_key` is the base64 of the **32-char hex
   string** of the key, not of the raw key bytes.

Practical notes:

- **Downscale images to max 1024 px JPEG (~200 KB) before sending.**
  Large uploads stall — a ~800 KB image timed out, a downscaled one sent
  in ~7 s.
- A text caption is sent as a separate text message before the media item.

## Requirements

- Python 3.8+ (standard library only — no `pip install` needed;
  `urllib` is used deliberately instead of `requests`).
- `openssl` CLI (for AES-128-ECB media encryption; present by default on
  macOS and most Linux distributions). Check with `openssl version`.

## Setup

```bash
git clone https://github.com/cylwork666-dev/wechat-clawbot-bridge.git
cd wechat-clawbot-bridge

# Optional but recommended: keep credentials outside the repo checkout.
export WECHAT_BRIDGE_HOME="$HOME/.wechat-bridge"

# 1. Request a bind QR code (prints a base64 PNG) and scan it in WeChat.
python3 bridge.py qr

# 2. Poll QR status until it reports "confirmed" (35 s long-poll per run).
#    On confirmation the bot token is saved to state.json (mode 0600).
python3 bridge.py poll-qr
# If a verification code is required:
python3 bridge.py poll-qr --verify-code 123456

# 3. Check login state and pending inbox messages.
python3 bridge.py status
```

## Usage

```bash
# Poll once for new user messages (run repeatedly, e.g. every 15 s).
python3 bridge.py poll-updates

# Reply with text. Use "-" for context_token to send without one.
python3 bridge.py send <to_user_id> <context_token|-> "hello"

# Reply with media (optional caption is sent as a text message first).
python3 bridge.py send-image <to_user_id> <context_token|-> photo.jpg "caption"
python3 bridge.py send-video <to_user_id> <context_token|-> clip.mp4
python3 bridge.py send-file  <to_user_id> <context_token|-> doc.pdf
```

`to_user_id` and `context_token` come from the inbound message's inbox
file (`from_user_id`, `context_token`).

## Configuration

| Setting | How | Default |
| --- | --- | --- |
| `WECHAT_BRIDGE_HOME` | environment variable | directory containing `bridge.py` |

State files (all mode `0600`, never commit them):

| File | Contents |
| --- | --- |
| `state.json` | `bot_token`, `ilink_bot_id`, `baseurl`, `ilink_user_id`, update cursor |
| `login.json` | QR code value + image content, last QR status |
| `inbox/*.json` | one file per inbound message: text, `context_token`, `status` |

There are no other credentials. The bot token is obtained only by scanning
the QR code in WeChat and is never printed in full — only redacted summaries
go to stdout.

## Known limitations

- WeChat-side delivery is polling-based; there is no push or second-level
  latency.
- The bridge handles one private bot chat; group chats and multi-account
  operation are out of scope.
- If the QR login page reports unusual activity, sign in from the usual
  device/network instead of retrying from a datacenter host.

## License

MIT — see [LICENSE](LICENSE).
