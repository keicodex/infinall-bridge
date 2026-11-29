# Infinall Chat — Reverse Engineering Notes

How `app.infinall.ai` (Infinall AI, by OriMind) actually works under the hood,
as observed live on 2026-11-29. Sanitized: no account identifiers, no
credential values.

## Product shape

Infinall is a marketing-campaign platform. One feature inside it,
**Infinall Chat**, is a multi-model chat over frontier models. The chat API is
**not** OpenAI-shaped, which is why this bridge exists.

## Signup / auth

- Signup is **email + OTP only** — no password, no phone, no captcha, no card.
  The OTP arrives as the **subject line** of the verification email.
- Disposable-mail domains worked during the RE (a fresh address per account is
  required; the flow is fully HTTP-driven except reading the mailbox).
- Session model: a short-lived **access token (~15 min)** plus a
  **`refresh_token` cookie** that is the durable credential.
- `POST /api/v1/auth/refresh` exchanges the cookie for a new access token.
  **The refresh token rotates on use** (the previous one has a short grace
  window). Whoever holds the session must persist rotations, or the account is
  lost — the bridge does this automatically.
- Signup can be completed by raw HTTP; no browser state is required
  afterwards. The session is fully portable.

## Chat flow (upstream)

```
POST /api/v1/chat/api/chat            (multipart form)
  -> { run_id }
GET  /api/v1/chat/api/runs/<id>/events   (SSE)
  -> {"type":"model","model":"<actually-routed model id>"}   ← platform self-reports routing
  -> token events ...
  -> done
```

- Catalog: `GET /api/v1/chat/api/models` (chat),
  `GET /api/v1/chat/api/create/models` (image). Video uses a separate
  providers catalog. A "Model Council" mode (3 models + chairman) exists and
  is not bridged.
- Credits: `GET api.infinall.ai/api/v1/credits/balance`.

## Platform quirks that matter

1. **Silent fallback is a designed feature.** Every catalog entry carries a
   published fallback chain, including cross-provider ones (an Opus request
   can end up served by a GPT model if the primary route errors). The SSE
   stream announces the actually-routed model — the bridge forwards that as
   the response `model`, so fallbacks are visible in downstream logs instead
   of hidden.
2. **Unknown model ids do not error.** They silently degrade to the default
   (Opus). Model ids are not validated upstream.
3. **Identity self-report is useless as evidence.** The platform injects a
   ~3.1K-token system prompt that makes every model claim to be
   "Infinall Chat by OriMind" and refuse to state a training cutoff.
4. Transient platform outages happen per model (one model returned 503s for
   ~15 minutes during the RE, then recovered fully).

## Masking check (is the named model the served model?)

Verdict for all 7 chat models: **GENUINE-looking** (2026-11-29).

Method: per-model probe battery (letter counting, multi-step reasoning, hard
combinatorics with known ground truth, 25K-token needle retrieval), metadata
forensics (routed-model events, usage shape, streaming granularity, error
bodies), and family style fingerprints.

- Probe battery: **35/35 correct**; routed model always equaled the request.
- A ~163K-token input was accepted and answered correctly
  (`context.used` = 163,154) — small cheap models cannot do this; the classic
  "cheap model behind a premium label" failure mode is absent.
- Style fingerprints match the claimed families (GPT labels answer in LaTeX
  `\boxed{}`, Claude labels in markdown).
- Not cryptographic proof: these are 2026-era model versions that cannot be
  sourced independently for a byte-level diff. Verdicts rest on behavior +
  metadata, stated as "genuine-looking", not "proven genuine".

## Economics (as of 2026-11-29)

- Black Friday promo (until 2026-11-30): **every model unlimited at
  0 credits**. Verified live: balance stayed at 1,000 after ~25 chats.
- Post-promo Free plan: **1,000 credits/month per account**, no card.
  Per-chat credit prices only become observable after the promo ends.
- Farm potential: **high** — email-OTP-only signup, HTTP-able flow, one
  durable cookie per account.
