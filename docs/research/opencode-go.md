# OpenCode Go / Console — adapter research

Research for the analyst + verifier calls in `docs/SPEC.md` (LLM section, lines 189–248; secrets table, line 297).
Everything below was checked on **2026-11-18** against `opencode` **v2.3.0** on Linux.

**How each claim was verified.** Three sources, marked in the text:

- **[docs]** — the official page cited by URL.
- **[live]** — an unauthenticated HTTP probe of `opencode.ai` (no key, no tokens spent), run during this research.
- **[local]** — `opencode --help`, `opencode run --help`, `opencode debug paths`, or inspection of the installed
  binary / the models.dev catalog it consumes.

Nothing here authenticated, spent tokens, or read a secret file. No file outside this report was modified.

**Doc legend** (short forms used in citations):

| Ref | URL |
| --- | --- |
| `[go]` | https://opencode.ai/docs/console/go |
| `[inference]` | https://opencode.ai/docs/console/api/inference |
| `[harnesses]` | https://opencode.ai/docs/console/harnesses |
| `[api]` | https://opencode.ai/docs/console/api |
| `[budgets]` | https://opencode.ai/docs/console/budgets |
| `[models]` | https://opencode.ai/docs/console/models |
| `[cli]` | https://opencode.ai/docs/cli |
| `[commands]` | https://opencode.ai/docs/cli/commands/ |
| `[config]` | https://opencode.ai/docs/config |
| `[providers]` | https://opencode.ai/docs/providers |
| `[modelsdoc]` | https://opencode.ai/docs/models |
| `[agents]` | https://opencode.ai/docs/agents |

---

## 1. Endpoints

### 1.1 Base URLs

Pay-as-you-go and Go are served from **different base URLs** (`[harnesses]`: "Pay-as-you-go and Go are served from
different base URLs. Use the one that matches your plan").

| Plan | Base URL | Chat Completions | Models list |
| --- | --- | --- | --- |
| Go | `https://opencode.ai/inference/go` | `POST https://opencode.ai/inference/go/openai/v1/chat/completions` | `GET https://opencode.ai/inference/go/v1/models` |
| Pay-as-you-go | `https://opencode.ai/inference` | `POST https://opencode.ai/inference/openai/v1/chat/completions` | `GET https://opencode.ai/inference/v1/models` |

Sources: base URLs per plan `[harnesses]`; path table (`/openai/v1/chat/completions`) `[harnesses]` and `[inference]`;
the Go page states "You can also access Go models through the API at `https://opencode.ai/inference/go`" and shows the
Go models endpoint as `curl https://opencode.ai/inference/go/v1/models` `[go]`. The PAYG models endpoint is
`curl https://opencode.ai/inference/v1/models` (`[api]`, `[inference]`, `[models]`).

**[live]** Both models endpoints return `200` **without authentication** and list every model with full metadata
(32 models on Go, more on PAYG). The chat-completions paths require a key. Note the path asymmetry, which is easy to get
wrong: chat completions has an extra `/openai` segment, the models list does not.

Do **not** guess `https://opencode.ai/inference/go/v1/chat/completions`; that path is wrong. **[live]** an unknown path
under `/inference/openai/v1/...` returns `404` with an empty body.

### 1.2 Which to recommend

**Recommendation: build the adapter with both, run the deployed scheduler on a Console pay-as-you-go balance key, and
use Go only as the interim/default while it is the only credential the user has.**

Reasons, in order:

1. **Terms fit.** The Console API overview describes the product as exactly this use case: "The Console API lets your
   scripts and integrations call models" (`[api]`). Go is described as access for "OpenCode and other coding agents that
   produce similar types of requests" (`[go]`) — see §6.
2. **No allowance cliffs.** Go draws from a shared monthly allowance with 5-hour and weekly sub-caps (`[go]`). A PAYG
   key draws from a balance with an optional monthly budget that fails requests with `429` at a known dollar amount
   (`[budgets]`). For an unattended scheduler, the budget is easier to reason about than a three-window allowance.
3. **No peak multiplier.** Go list prices for DeepSeek V4.1 Flash are doubled Mon–Fri 01:00–04:00 and 06:00–10:00 UTC
   (§5.2). PAYG has no multiplier published for the same model. The morning brief at 08:30 IST = 03:00 UTC lands inside
   that window.
4. **Same code path.** Both differ only in `base_url` and the model reference format (§3.1), so the switch is two config
   values.

The one reason to prefer Go right now: it is ~2× cheaper per token for this model (Go $0.15/$0.60 per 1M vs PAYG
$0.30/$1.20 — **[live]** model metadata, consistent with `[models]` pricing) and it is what the user already pays for.

---

## 2. Headers

### 2.1 `x-opencode-session` is mandatory on Go — verified, not a soft recommendation

`[go]` says the client should "Send a stable session ID in `x-opencode-session` for each conversation so we can optimize
routing and prompt caching", and `[harnesses]` says "Go requires it". The docs do not say what happens if you omit it.
**[live]** it is a hard failure:

```
POST https://opencode.ai/inference/go/openai/v1/chat/completions
(no x-opencode-session)

HTTP/1.1 400 Bad Request
{"type":"error","error":{"type":"MissingSessionID",
 "message":"Request is missing x-opencode-session and cannot be routed efficiently.
            Please see https://opencode.ai/v2/docs/console/go/#where-can-i-use-it"}}
```

**[live]** The value is **not format-validated**: `abc`, `ses_` and a full `ses_<26 chars>` all pass the check and fall
through to authentication (`401`, §4.3). Use `ses_` + a ULID/UUID anyway, matching the documented example `ses_...`
(`[harnesses]`), so logs and support requests line up.

**Semantics.** One ID per *conversation*. Reuse it across the calls that belong to one logical conversation, and use a
fresh one for the next, so the gateway can route consistently and reuse its prompt cache (`[harnesses]`).

For this product: **one `ses_` per analysis row**, shared by the analyst call, the verifier call, and the analyst retry;
a new one for each new analysis. Rationale: cache reuse only helps inside a shared prefix, and the retry re-sends most of
the analyst prompt. Analyst and verifier have different system prompts, so they share little cache — but one ID per
analysis is still the honest mapping of "conversation" and keeps traces correlated.

On PAYG the header is optional: **[live]** a PAYG chat completion without it returns `401` (auth first), not the `400`
that Go returns. Send it anyway — same code path, and `[harnesses]` asks for it on both.

### 2.2 User-Agent

`[go]`: "Identify itself with its own user agent, such as `my-coding-agent/1.0`, rather than a generic SDK or HTTP-library
name." A generic SDK UA is one of the signals the abuse-monitoring sentence refers to (`[go]`, §6). There is no
documented behaviour change for omitting it — **UNVERIFIED** whether a missing UA is rejected, downgraded, or just
counted. Send an explicit one; it costs nothing.

### 2.3 Authorisation and content type

`Authorization: Bearer <key>` (`[inference]`, `[api]`). Keys look like `oc_sk_1a2b3c4d5e6f_...` and are shown only once
(`[api]`). `Content-Type: application/json`. `Accept: application/json` is not documented but is standard and harmless.

A revoked or expired key returns `401` ("Revoked and expired keys stop working immediately and return HTTP `401`",
`[api]`). A request outside a key's permissions returns `403` (`[api]`).

### 2.4 Concrete header set for a Python scheduler doing 2 calls/cycle

```
Authorization: Bearer $OPENCODE_API_KEY
Content-Type: application/json
Accept: application/json
User-Agent: commodities-news/0.1 (+https://github.com/<owner>/commodities-news)
x-opencode-session: ses_01JCV3X8Q9K4M2T7R5W6Y8Z0AB
```

Notes for the implementer:

- Base the UA on the real deployed client, not on `python-requests/2.x` or `httpx/0.x`.
- Generate the session ID with `ulid`/`uuid4` at analysis start, store it in the `analyses` row (it is part of the audit
  trail — a rerun with the same ID is a strong signal that this is a replay, not a new conversation).
- Header names are case-insensitive per HTTP; the examples use lowercase in the docs and that is fine.
- The gateway echoes an `x-opencode-log-id` response header on every response (seen in **[live]** `401`/`400` probes and
  the `200` models list). Log it; it is what support will ask for.

---

## 3. Request body

### 3.1 Model ID: plain in the body, prefixed in OpenCode

| Place | Value |
| --- | --- |
| JSON body `model` field (both plans) | `deepseek-v4.1-flash` |
| OpenCode config / CLI `--model` (Go) | `opencode-go/deepseek-v4.1-flash` |
| OpenCode config / CLI `--model` (PAYG) | `opencode/deepseek-v4.1-flash` |

`[models]` lists the model as **DeepSeek V4.1 Flash**, **Model ID `deepseek-v4.1-flash`**, native endpoint
`https://opencode.ai/inference/openai/v1/chat/completions`. `[go]` says to set the OpenCode model "using the format
`opencode-go/<model-id>`". `[models]` says the PAYG equivalent is `opencode/<model-id>`.

**[live]** `GET /inference/go/v1/models` confirms `"id":"deepseek-v4.1-flash"`, `"owned_by":"opencode"`, and
`"api"."chat-completions"."base_url":"https://opencode.ai/inference/go/openai/v1"` — i.e. the same model ID on both
plans, and the Go base URL ends at `.../v1`.

Do not send `opencode-go/...` in the HTTP body. The prefix is an OpenCode namespace, not a provider model name.

### 3.2 Sampling parameters

**[live]** capability metadata for this model, identical on both plans:

```json
"capabilities": {
  "structured_output": true,
  "temperature": true,
  "top_p": true,
  "top_k": true,
  "reasoning": {"supported": true, "effort": ["low","high","max"]},
  "tools": {"supported": true}
},
"limit": {"context": 1000000, "output": 384000}
```

- **Temperature: supported**, including `0`. The metadata says the parameter exists; it does not promise that `0` is
  honoured without clamping. Treat "temperature 0" as "lowest the API allows", exactly as the spec already words it
  (`SPEC.md` line 245).
- **Max output: 384,000 tokens.** `max_tokens` is the right field name for DeepSeek: `[modelsdoc]` says OpenCode's
  `maxTokensField` compatibility default is `max_tokens` for "providers that need it, such as DeepSeek".
- **Peak-hours multiplier** applies to *price*, not to behaviour (§5.2).

Recommended body:

```json
{
  "model": "deepseek-v4.1-flash",
  "messages": [
    {"role": "system", "content": "<analyst or verifier system prompt from SPEC>"},
    {"role": "user", "content": "<context pack as JSON>"}
  ],
  "temperature": 0,
  "max_tokens": 2048,
  "stream": false
}
```

**`max_tokens` sizing caveat.** This is a reasoning model (`reasoning.supported: true`). If reasoning tokens count
against the completion budget — which is normal for OpenAI-compatible reasoning endpoints — a tight `max_tokens` can be
consumed before any JSON is emitted. 2048 is generous for a 6-bullet answer but leaves room for reasoning; if the first
live test truncates (`finish_reason == "length"`), raise to 4096. At $0.60/1M output, 4096 tokens is $0.0025 — not a
reason to be stingy. **UNVERIFIED** whether reasoning tokens are counted in `completion_tokens` for this model.

### 3.3 `response_format` / JSON mode

**UNVERIFIED.** `capabilities.structured_output: true` (**[live]**) is OpenCode's catalogue flag, not a statement about
the raw Chat Completions surface. `[inference]` documents no `response_format` field for the OpenAI-compatible path, and
no page states whether `{"type":"json_object"}` or `{"type":"json_schema", ...}` is accepted, rejected, or ignored.

Recommendation: **do not depend on it.**

- Keep "Return JSON only, matching the schema" in the system prompt (already in `SPEC.md`).
- Parse strictly and treat a parse failure as a failed attempt (already in `SPEC.md` line 245).
- Optional hardening: send `"response_format": {"type": "json_object"}` once during the key test. If it returns `200`
  and the JSON parses, keep it; if it returns `400`, drop it and record the finding. Do not ship code that fails when the
  parameter is rejected — feature-detect, do not assume.

Do not use `json_schema` strict mode: there is no evidence the gateway forwards it for a DeepSeek-backed model.

### 3.4 Streaming

`[inference]` documents streamed cost reporting on "the final usage chunk for Chat Completions with
`stream_options.include_usage`", so streaming exists on this API family. It is the wrong choice here: one-shot calls,
a hard 2-call budget per cycle, and a JSON document that must be parsed whole. Send `"stream": false`.

### 3.5 Timeouts

The inference docs publish no server-side timeout. The OpenCode client's own defaults are documented in `[providers]`:
"HTTP requests wait up to five minutes for response headers and up to fifteen minutes between streamed response chunks",
with `settings.headerTimeout` / `settings.chunkTimeout` / `settings.timeout`. Those are client settings, not server
guarantees.

For a scheduler on a 30-minute cycle, use **120 s connect+read total** and fail the analysis cleanly. A call that takes
more than two minutes is not going to produce a better email, and a hung socket must never hold the `flock`.

---

## 4. Response shape and errors

### 4.1 Success

Standard Chat Completions envelope. Read the text from `choices[0].message.content`.

**[live]** the catalogue also declares `compatibility.reasoning_field: "reasoning_content"` for this model, so the
assistant message may carry a sibling `message.reasoning_content` string. **Never** parse that field; it is scratch
reasoning, not the answer. If `content` is empty and `reasoning_content` is populated, treat it as a failed attempt.

`finish_reason` matters: `"length"` means truncated output → parse failure, not a retry-worthy transport error.

### 4.2 Usage and cost

`[inference]` documents the usage block:

```json
"usage": {
  "prompt_tokens": 1200,
  "completion_tokens": 300,
  "cost": 0.00412,
  "opencode": {
    "billing_source": "balance",
    "list_cost": 0.00412,
    "tokens": {"input": 1200, "output": 300, "reasoning": 120,
               "cache_read": 8000, "cache_write_5m": 0, "cache_write_1h": 0}
  }
}
```

Field meanings that matter here (`[inference]`):

| Field | Meaning |
| --- | --- |
| `cost` | USD charged to your balance. **`0` for free models and for Go usage within its limits.** |
| `opencode.billing_source` | `free`, `balance`, `go`, `go-plus`, or `byok`. |
| `opencode.list_cost` | USD at the model's price, "including peak hours and long-context pricing". |
| `opencode.allowance` | **Go only**: how much the request counted toward the usage limits, *in dollars of the plan's monthly limit*. |
| `opencode.tokens` | Billable tokens; `input` excludes cache reads/writes, `output` includes reasoning. |

Two consequences the implementer must not miss:

1. **On Go, `cost` is 0.** A spend cap keyed on `cost` will never fire. Budget on `opencode.allowance`.
2. **`billing_source` is the cheapest exhaustion signal there is.** If it flips from `go` to `balance`, Extra Usage is
   on and real money is being spent (`[go]`: "If you also have credits in your Console balance, you can turn on Extra
   Usage ... Go will fall back to your pay-as-you-go balance"). Alert on that transition.

### 4.3 Error shapes and status codes

The envelope is **not uniform**. **[live]** probes capture both forms:

| Situation | Status | Body |
| --- | --- | --- |
| Go, no `x-opencode-session` | `400` | `{"type":"error","error":{"type":"MissingSessionID","message":"..."}}` |
| Go, session present, no key | `401` | `{"error":{"type":"authentication_error","message":"OpenCode Go requires an API key"}}` |
| Go, session present, bad key | `401` | `{"error":{"type":"authentication_error","message":"Invalid credential"}}` |
| PAYG, no key | `401` | `{"type":"error","error":{"type":"AuthError","message":"Missing API key."}}` |
| Unknown path | `404` | empty body |

So: parse `body["error"]` if present, else `body`, then read `type` and `message`. Both observed forms put the useful
fields under `.error`. Do not assume `error.code`, and do not assume a non-empty body on 4xx.

Documented statuses:

- **`401`** — missing, invalid, revoked or expired key (`[api]`, **[live]**).
- **`403`** — request outside the key's permissions (`[api]`); also **free-tier chat models called from outside
  OpenCode**: "other clients receive HTTP `403`, even with an API key" (`[inference]`, `[harnesses]`). Region/privacy
  restrictions are also 403-class by analogy — **UNVERIFIED** exact code for "DeepSeek disabled because regions are not
  set to Global" (`[go]`).
- **`429`** — Console budget reached: "New requests fail with HTTP `429` until the budget resets", body text
  `Upstream request failed: Policy budget exceeded` (`[budgets]`).
- **`5xx`** — undocumented. Treat every 5xx, every timeout and every connection reset as retryable-once (§8.3) and log
  `x-opencode-log-id`.

### 4.4 Detecting Go allowance exhaustion

**UNVERIFIED**: neither `[go]` nor `[inference]` documents the status code or body for hitting a Go 5-hour / weekly /
monthly limit. `[go]` only says "If you reach a limit, you can use a free model or turn on Extra Usage". It is plausibly
`429`, but do not write detection that depends on a guess.

Detect it three ways, in this order of reliability:

1. **Local ledger (primary).** Every Go response reports `opencode.allowance` in dollars of monthly limit. Sum it into
   `analyses.allowance_usd` and keep rolling totals for 5 h, week-to-date and month-to-date. Compare against $100 / $20 /
   $50 (§5). Stop before the cliff instead of discovering it.
2. **`billing_source` transition (secondary).** `go` → `balance` means the allowance is exhausted and credits are being
   spent. Raise a health alert and stop analysis if the daily cap is set.
3. **Status + body (fallback).** On any `429` or `403` whose message mentions a limit, usage or allowance, treat it as
   allowance exhaustion: back off, send the health email, and do not retry for the rest of the cycle. Match on the
   message text loosely — the exact string is not published.

---

## 5. Limits and what 2 calls/cycle implies

### 5.1 Usage windows (Go)

`[go]`, "Usage limits":

- "The **5-hour limit** is 20% of your monthly allowance. The window starts when you first use your allowance and lasts
  five hours."
- "The **weekly limit** is 50% of your monthly allowance. It resets on Monday at 00:00 UTC."
- "Your **monthly allowance** resets when a new paid period starts."
- "The paid models you use on Go share one allowance."
- "If you reach a limit, you can use a free model or turn on Extra Usage."
- "Usage limits may change as we learn from early usage and feedback."

The **dollar value** of the allowance is published per model, not on the docs page: **[live]**
`go.monthly_usage` for DeepSeek V4.1 Flash is `{"go":100,"go-plus":200,"go-teams":105}` — i.e. **$100 of usage** on the
$10 Go plan. That makes the derived caps:

| Window | Cap (Go plan, this model) |
| --- | --- |
| 5 hours | $20 |
| Week (from Mon 00:00 UTC) | $50 |
| Month | $100 |

`[go]` explains the conversion: "$1.50 of usage on a model with a $15 limit uses 10% of your monthly allowance."

### 5.2 Prices and the peak multiplier

**[live]** metadata, per 1M tokens:

| Plan | Input | Output | Cache read | Peak multiplier |
| --- | --- | --- | --- | --- |
| Go | $0.15 | $0.60 | $0.003 | **2×** Mon–Fri 01:00–04:00 and 06:00–10:00 UTC |
| PAYG | $0.30 | $1.20 | $0.006 | none published in metadata |

The peak rule arrives as a `multipliers` array in the model metadata, with `when.utc_days: [mon..fri]` and the two UTC
hour bands, `factor: 2`. `[inference]` confirms the list price already accounts for it: `opencode.list_cost` is "US
dollars at the model's price, including peak hours and long-context pricing". `[go]` states token prices are identical
across Go, Go Plus and Go Teams.

This is a real scheduling fact for this product: the 08:30 IST morning brief is **03:00 UTC**, inside a peak band on
weekdays, so those two calls cost double. The 22:00 IST evening brief is 16:30 UTC, off-peak.

### 5.3 What the workload costs

Assumptions: a 6,000-token context pack (the spec's cap, `SPEC.md` line 248), ~1,500 output tokens including reasoning,
two calls per analysis.

| Case | Per call | Per analysis (2 calls) |
| --- | --- | --- |
| Go, off-peak | 6000×0.15/1e6 + 1500×0.60/1e6 = **$0.0018** | **$0.0036** |
| Go, peak band | **$0.0036** | **$0.0072** |
| PAYG | 6000×0.30/1e6 + 1500×1.20/1e6 = **$0.0036** | **$0.0072** |

Worst case, every 30-minute cycle fires and the content retry runs (4 calls/cycle, 48 cycles/day): **$0.35–0.69/day**,
i.e. **$10–21/month**. Against a $100 monthly Go allowance that is comfortable, and it is an upper bound that will not
happen — the spec's "nothing new means no LLM call" rule means most cycles cost nothing.

The 5-hour cap of $20 is roughly **5,500–11,000 calls**. Nothing in a 48-cycles-a-day schedule can approach it. The
binding constraint on this workload is **not** the Go allowance; it is the terms question in §6.

There is no documented per-minute or concurrency rate limit for either plan. **UNVERIFIED** — assume none exists and
make the adapter tolerate `429` anyway.

---

## 6. Terms and abuse risk

### 6.1 The actual constraint, quoted

From `[go]`, "Where can I use it?":

> "OpenCode Go is designed for [OpenCode](https://opencode.ai) and other coding agents that produce similar types of
> requests. Traffic is monitored for abuse that degrades the experience for other users.
>
> Your client should:
>
> 1. Send typical coding agent traffic
> 2. Identify itself with its own user agent, such as `my-coding-agent/1.0`, rather than a generic SDK or HTTP-library
>    name.
> 3. Send a stable session ID in `x-opencode-session` for each conversation so we can optimize routing and prompt
>    caching."

Also relevant: the plan is per-account with a shared allowance across models, and "Usage limits may change as we learn
from early usage and feedback" (`[go]`). There is no SLA or stated tolerance for non-coding workloads.

### 6.2 Assessment for a commodity-news analyst prompt

**It is outside the stated design envelope.** Two one-shot JSON calls with a fixed context pack are not "typical coding
agent traffic": no tools, no repo, no multi-turn agent loop, no file edits. The prompt is a financial-news
fact-checking task.

Mitigating facts:

- Volume is trivially small — tens of calls a day, not a bulk pipeline — so the "degrades the experience for other
  users" clause is not engaged in any material way.
- The calls are structurally agent-like (system prompt + JSON schema, no tools), not a bulk text-generation workload.
- The model's Go privacy row is favourable: **DeepSeek V4.1 Flash, 0-day retention, `zdr: true`, `training: false`**
  (`[go]`; **[live]** `go.training=false`, `go.zdr=true`). `[go]` adds: "DeepSeek: ZDR agreement is renewed monthly. The
  current agreement is valid through November 30, 2026." So the content is not used for training — good, since the
  context pack is public news anyway.

Residual risk: enforcement is discretionary and undocumented. The realistic bad outcomes are a `403`/`429` without
notice, or account review — not a surprise bill. Both are survivable if the adapter has a Console-key fallback and a
health email.

**Do not** improve the optics by pretending to be a coding agent: do not spoof OpenCode's UA, do not send fake coding
prompts, do not reuse another product's session IDs. That converts a grey-area terms question into a misrepresentation.

### 6.3 Safest compliant configuration

Ranked:

1. **Best: Console pay-as-you-go balance key** for the deployed scheduler. `[api]` frames Console as the product for
   "scripts and integrations"; costs ~$0.007/analysis; add a monthly budget in Console so it fails closed with a
   documented `429` (`[budgets]`) instead of an undocumented limit. Keep Go for interactive OpenCode use by the human.
2. **Acceptable interim (what to build now):** Go key, because it is the only credential available. Constrain it:
   honest UA, stable `x-opencode-session`, `temperature: 0`, `max_tokens: 2048`, no retry storms (§8.3), a daily spend
   cap, and a documented one-line switch to the Console key. Treat Go as an evaluation credential, not the permanent
   production path.
3. **Avoid for production: free models.** They are restricted to OpenCode itself — "Free-tier chat models are only
   available from within OpenCode; other clients receive HTTP `403`, even with an API key" (`[inference]`) — and several
   are free *because* the provider retains or trains on the data (`[models]`, "Free models" / "Privacy"). For a
   newsletter that must be reproducible and auditable, a free model that can vanish is the wrong dependency.

Also from `[go]`: DeepSeek V4.1 Flash is one of the models a workspace admin may need to enable by selecting **Global**
under **Regions** in Settings › Privacy. If the key is created in a workspace that blocks it, calls fail. **[live]**
metadata for this model reports `limited_regions: false`, which is inconsistent with that docs sentence — treat
"enable Global regions" as a setup step and verify with the test in §9 rather than trusting either statement.
**UNVERIFIED** which one governs.

---

## 7. Isolated second OpenCode instance

### 7.1 What is isolated by what

| Mechanism | Effect | Verified by |
| --- | --- | --- |
| `XDG_CONFIG_HOME`, `XDG_DATA_HOME`, `XDG_CACHE_HOME`, `XDG_STATE_HOME` | Moves config, data (incl. the SQLite DB and credentials), cache and state into a private root | **[local]** `opencode debug paths` — see 7.3 |
| `--standalone` | "Run with a private server instead of the background service" | **[local]** help text; `[cli]` |
| `OPENCODE_CONFIG=/path/opencode.json` | Points at a specific config file and overrides conflicting settings | **[local]** flag exists in the source map; documented in the maintainer comment on anomalyco/opencode#3410 — not in the current English docs page, so **UNVERIFIED** as a stable public contract |
| `OPENCODE_CONFIG_CONTENT='{"..."}'` | Inline JSON config, same override semantics | same as above (**UNVERIFIED** stability) |
| `OPENCODE_API_KEY` | Credential via env instead of `/connect`/auth store | `[modelsdoc]`: "Signed out, the `opencode` provider is absent until you connect an OpenCode Console account or set `OPENCODE_API_KEY`, which restores its paid models"; **[local]** models.dev declares `env: ["OPENCODE_API_KEY"]` for both `opencode-go` and `opencode` |

**Why the XDG variables alone are enough.** The four paths are derived, not hard-coded: **[local]**

```
$ opencode debug paths
home       /home/dnfy
data       /home/dnfy/.local/share/opencode
cache      /home/dnfy/.cache/opencode
config     /home/dnfy/.config/opencode
state      /home/dnfy/.local/state/opencode
tmp        /tmp/opencode
bin        /home/dnfy/.cache/opencode/bin
log        /home/dnfy/.local/share/opencode/log
repos      /home/dnfy/.local/share/opencode/repos
db         /home/dnfy/.local/share/opencode/opencode.db

$ XDG_CONFIG_HOME=/tmp/iso/config XDG_DATA_HOME=/tmp/iso/data \
  XDG_CACHE_HOME=/tmp/iso/cache XDG_STATE_HOME=/tmp/iso/state opencode debug paths
home       /home/dnfy
data       /tmp/iso/data/opencode
cache      /tmp/iso/cache/opencode
config     /tmp/iso/config/opencode
state      /tmp/iso/state/opencode
tmp        /tmp/opencode
bin        /tmp/iso/cache/opencode/bin
log        /tmp/iso/data/opencode/log
repos      /tmp/iso/data/opencode/repos
db         /tmp/iso/data/opencode/opencode.db
```

So the isolated instance gets its own DB, log, cache, config and repos, and `XDG_STATE_HOME` moves the state dir the
background service records itself in (**inferred** from the path list; **UNVERIFIED** that this is the only place the
service registers). `--standalone` is what actually guarantees no attachment to the user's server, so use both. The
shared tmp dir stays global; that is harmless (it holds no config or credentials).

**Auth storage.** Credentials live under the **data** dir. V2 keeps them in the data-directory database; legacy
`auth.json` at `$XDG_DATA_HOME/opencode/auth.json` is imported once by the migration `import_legacy_credentials`
(**[local]** binary inspection). On this machine `~/.local/share/opencode/auth.json` is absent while the DB is present,
consistent with that. `opencode auth export` still prints stored credentials as JSON and warns "The file contains
secrets" (`[commands]`) — never run it in this project, in logs, or in CI.

For the scheduler, skip the auth store entirely and pass `OPENCODE_API_KEY` in the environment. That keeps the
credential in the same place as every other secret in `SPEC.md` (environment variables, line 291) and makes the profile
disposable: delete the data dir and nothing is retained.

### 7.2 Verbatim help text (v2.3.0)

`opencode --help` — the global flags that matter here:

```
USAGE
  opencode <subcommand> [flags] [<directory>]

FLAGS
  --standalone            Run with a private server instead of the background service
  --server string         Connect to a server URL instead of the background service
  --auto                  Auto-approve permissions that are not explicitly denied
  --continue, -c          Continue the last session
  --session, -s string    Session ID to continue, or to create if it does not exist
  --prompt string         Prompt to use

GLOBAL FLAGS
  --help, -h                                                          Show help information
  --version, -v                                                       Show version information
  --log-level <all|trace|debug|info|warn|warning|error|fatal|none>    Sets the minimum log level
  --print-logs                                                        Print logs to stderr (server logs require --standalone)

SUBCOMMANDS
  upgrade, update    Upgrade OpenCode to the latest or a specific version
  uninstall          Uninstall OpenCode, keeping session data, configuration, and state
  acp                Start an Agent Client Protocol server
  api                Make a request to the running server
  debug              Debugging and troubleshooting tools
  auth               manage integrations and credentials
  mcp                Manage MCP (Model Context Protocol) servers
  plugin             Manage plugins
  models             List all available models
  stats              Show shareable usage statistics
  mini               Start the minimal interactive interface
  run                Run OpenCode with a message
  session            Manage sessions
  service            Manage the background server
  reload             Reload configuration
  pair               Print one-time links to connect a browser or app
  serve              Start the v2 API and web server
```

`opencode run --help`, complete:

```
DESCRIPTION
  Run OpenCode with a message

USAGE
  opencode run [flags] [<message...>]

ARGUMENTS
  message... string    Message to send (optional)

FLAGS
  --continue, -c            Continue the last session
  --session, -s string      Session ID to continue, or to create if it does not exist
  --fork                    Fork the session before continuing
  --worktree, -w [=name]    Start a new session in a new git worktree, optionally with this name
  --model, -m string        Model to use in the format provider/model#variant
  --agent string            Agent to use
  --format choice           Output format (choices: default, json)
  --file, -f string         File to attach to the message
  --title string            Session title
  --archived                Create the session archived so it stays out of session lists (useful for scripted or CI runs)
  --thinking                Show thinking blocks
  --auto                    Auto-approve permissions that are not explicitly denied

GLOBAL FLAGS
  --help, -h                                                          Show help information
  --version, -v                                                       Show version information
  --wizard                                                            Start wizard mode for a command
  --completions <bash|zsh|fish|powershell|sh|pwsh>                    Print shell completion script
  --log-level <all|trace|debug|info|warn|warning|error|fatal|none>    Sets the minimum log level
  --print-logs                                                        Print logs to stderr (server logs require --standalone)
  --standalone                                                        Run with a private server instead of the background service
  --server string                                                     Connect to a server URL instead of the background service
```

Flag notes that trip people up:

- There is **no `--dir` flag**. The working directory is the process CWD (or a positional directory on the top-level
  `opencode` command, not on `run`). `cd` into the run directory in the subprocess call.
- `--format` takes `default` or `json`; there is no `--json`.
- `--archived` keeps these sessions out of `opencode session list` and the inbox, which is what a scheduler wants
  (`[commands]`).
- `--auto` would approve tool use. **Never use it here** — the point is a call with no tools.

### 7.3 Exact setup and invocation

Bootstrap once (no secrets written to disk):

```bash
set -eu
ROOT="${XDG_DATA_HOME:-$HOME/.local/share}/commodities-news/opencode"
export XDG_CONFIG_HOME="$ROOT/config"
export XDG_DATA_HOME="$ROOT/data"
export XDG_CACHE_HOME="$ROOT/cache"
export XDG_STATE_HOME="$ROOT/state"
mkdir -p "$XDG_CONFIG_HOME/opencode/agents" "$XDG_DATA_HOME" "$XDG_CACHE_HOME" "$XDG_STATE_HOME"
```

`$XDG_CONFIG_HOME/opencode/opencode.json`:

```jsonc
{
  "$schema": "https://opencode.ai/config.json",
  "model": "opencode-go/deepseek-v4.1-flash",
  "default_agent": "commodities-analyst",
  "update": "disable",
  "compaction": { "auto": false },
  "instructions": [],
  "agents": {
    "commodities-analyst": {
      "description": "One-shot JSON analyst for the commodities briefing tool",
      "mode": "primary",
      "steps": 1,
      "system": "<the analyst system prompt from SPEC.md, verbatim>",
      "permissions": [{ "action": "*", "resource": "*", "effect": "deny" }]
    }
  },
  "providers": {
    "opencode-go": {
      "models": {
        "deepseek-v4.1-flash": {
          "body": { "temperature": 0, "max_tokens": 2048 }
        }
      }
    }
  }
}
```

Why each line:

- `model` must use the `opencode-go/` prefix (`[go]`).
- `steps: 1` caps the model at one step and "on the final step, OpenCode removes tools and asks the model to summarize
  in text" (`[agents]`).
- `permissions: [{"action":"*","resource":"*","effect":"deny"}]` denies every tool — the wildcard form is documented
  (`[agents]`, "Permissions": action/resource support wildcards; "The last matching rule wins").
- `body` on the *model* is the documented place to inject request fields (`[providers]`, `[modelsdoc]`). **This matters:**
  `[agents]` warns that V2 "preserves these values but does not yet send them with model requests" for agent-level
  `request.body` — so setting temperature on the agent silently does nothing.
- `compaction.auto: false` and `update: "disable"` remove two sources of surprise work (`[config]`).
- `instructions: []` declares no extra instruction files; note that discovered `AGENTS.md`, skills and `.claude`
  content are still merged (`[agents]`), which is why the process must run in an **empty directory** with
  `OPENCODE_DISABLE_CLAUDE_CODE=1` (`OPENCODE_DISABLE_CLAUDE_CODE` is listed in the official localized docs env table).

Invocation:

```bash
run_cli() {  # $1 = prompt file, $2 = session/title
  cd "$EMPTY_WORKDIR"
  OPENCODE_API_KEY="$OPENCODE_API_KEY" \
  OPENCODE_DISABLE_CLAUDE_CODE=1 \
  XDG_CONFIG_HOME="$ROOT/config" XDG_DATA_HOME="$ROOT/data" \
  XDG_CACHE_HOME="$ROOT/cache" XDG_STATE_HOME="$ROOT/state" \
  timeout 180 opencode run \
      --standalone --archived --format json \
      --model opencode-go/deepseek-v4.1-flash \
      --agent commodities-analyst \
      --title "$2" \
      "$(cat "$1")"
}
```

`timeout 180` is not optional: `opencode run` has no timeout of its own, and the changelog documents that it can wait
indefinitely on background jobs (`v2.2.6`: "There is no time limit ... so set a timeout on CI jobs"). `--standalone`
avoids attaching to the user's shared server (`[cli]`).

### 7.4 `--format json` is JSONL events, not one JSON document

`[commands]` is explicit: "Emit newline-delimited JSON for scripts" — one object per line. The binary confirms the
emitter writes `JSON.stringify({type, timestamp, sessionID, ...}) + EOL` per event (**[local]**), with these types:

| `type` | Payload worth reading |
| --- | --- |
| `text` | `part.text` — an **incremental delta**, not the cumulative string |
| `reasoning` | suppressed unless `--thinking` (**[local]**) |
| `step_start` / `step_finish` | `part.reason`, `part.cost`, `part.tokens` |
| `tool_use` | should never appear; if it does, a tool ran |
| `retry` | `attempt`, `nextRetryAt`, `error` |
| `background_wait` | jobs being waited on (changelog v2.2.6) |
| `error` | `error.type`, `error.message`; process exit code `1` |

So "assistant text" is the concatenation of `part.text` over events with `type == "text"`. `cost` and `tokens` from the
last `step_finish` are the CLI equivalent of `usage`. **UNVERIFIED**: the exact keys inside `part.tokens` (the DB schema
has `tokens_input`, `tokens_output`, `tokens_reasoning`, `tokens_cache_read`, `tokens_cache_write`, so the event is
probably `{input, output, reasoning, cache:{read, write}}` — confirm from one real run before writing the parser).

### 7.5 Can a subprocess-per-call design reliably return JSON-only? Partly.

**It can be made good enough, but it is not a guarantee, and it is strictly worse than the HTTP path for this spec.**
Reasons, from the mechanics above:

- The agent's `system` **replaces the provider base prompt** (`[agents]`), so the model sees the analyst prompt — but
  "Project instructions, skills, references, and other instruction sources are still added". Extra context remains.
- A model can still emit prose around the JSON ("Here is the analysis:") or fence it. You must strip fences and extract
  the first balanced JSON value, and treat failure as a failed attempt.
- Tools are denied, not absent. A model that tries one burns a step on a rejection message; `steps: 1` then forces a
  summary, which may be prose.
- There are **hidden extra model calls**: session titles and summaries are generated by low-cost models (`[models]`,
  "You may notice low-cost models ... OpenCode uses these models to generate session titles"), and transient retries
  emit `retry` events. Each is extra spend that the HTTP path cannot incur. `--title` and `compaction.auto: false`
  remove most of it; they do not remove all of it.
- Startup cost: a fresh `--standalone` server per call adds seconds of latency and CPU, versus one HTTP POST.
- The event schema is a CLI implementation detail, not a versioned API. A future `opencode upgrade` can change it. Pin
  the version (or add a smoke test to the daily heartbeat) if this path is used in production.

Failure modes to handle, in order of likelihood: prose-wrapped JSON; empty `content` with only `reasoning_content`;
`finish_reason: length`; a tool attempt hitting the deny rule; `error` event with exit 1; process killed by `timeout`;
non-JSON startup noise on stdout before the first event (a stale server or an update banner) — parse line-by-line and
ignore lines that are not JSON objects.

**Verdict:** the CLI transport is worth building as a fallback — it is the only route to free models and to a
user-managed `/connect` profile — but the primary transport for a two-call, JSON-out, auditable pipeline should be
plain HTTP. It does exactly two requests, returns exact `usage.opencode.*`, has no hidden title/summary calls, no
project context, and no CLI-version coupling.

---

## 8. Recommended abstraction

### 8.1 One signature, two transports

```python
@dataclass(frozen=True)
class LLMResult:
    role: Literal["analyst", "verifier"]
    transport: Literal["http", "cli"]
    model: str                  # model id actually requested
    text: str                   # raw assistant text
    data: dict | None           # parsed JSON, None on parse failure
    parse_error: str | None
    tokens_in: int              # billable input, excluding cache read/write
    tokens_out: int             # includes reasoning
    cache_read: int
    cost_usd: float             # 0.0 on Go within allowance
    list_cost_usd: float        # what it would have cost at list price
    allowance_usd: float | None # Go only: dollars of monthly plan limit
    billing_source: str         # free | balance | go | go-plus | byok
    request_id: str | None      # x-opencode-log-id, or CLI session id
    latency_ms: int
    finish_reason: str | None
    raw: dict | str             # full response / event tail, for the analyses row

def call_llm(
    *,
    role: Literal["analyst", "verifier"],
    system: str,
    user: str,
    model: str,                 # from config: MODEL_ANALYST / MODEL_VERIFIER
    session_id: str,            # "ses_" + ulid, one per analysis
    transport: Literal["http", "cli"] = "http",
    temperature: float = 0.0,
    max_tokens: int = 2048,
    timeout_s: float = 120.0,
) -> LLMResult:
    ...
```

Every caller — analyst, verifier, retry, replay — goes through this one function. `transport` is the only branch; the
JSON parsing, error classification and cost extraction are shared so a CLI result and an HTTP result are stored
identically.

### 8.2 Config keys

In the YAML config (spec §"Config file", line 303) under a new `llm:` block, with only the key in the environment:

| Key | Default | Notes |
| --- | --- | --- |
| `llm.transport` | `http` | `http` \| `cli` |
| `llm.plan` | `go` | `go` \| `console` — selects base URL and model prefix |
| `llm.base_url` | derived | `https://opencode.ai/inference/go` \| `https://opencode.ai/inference` |
| `llm.model_analyst` | `deepseek-v4.1-flash` | plain id; prefix added per plan |
| `llm.model_verifier` | `glm-5.3-flash` | see below |
| `llm.temperature` | `0` | recorded in `analyses` |
| `llm.max_tokens` | `2048` | raise to 4096 if truncated |
| `llm.timeout_s` | `120` | per call, hard |
| `llm.transport_retries` | `1` | retries for 5xx/timeout only |
| `llm.user_agent` | `commodities-news/0.1 (+url)` | must be honest |
| `llm.daily_spend_cap_usd` | `1.00` | on `cost_usd + allowance_usd` |
| `llm.allowance_monthly_usd` | `100` | Go plan, this model |
| `llm.allowance_window_usd` | `{5h: 20, week: 50}` | derived from §5 |

Environment (replaces `ANTHROPIC_API_KEY` in `SPEC.md` line 297):

```text
OPENCODE_API_KEY        # Console/Go bearer key, never logged
```

Keep the name `OPENCODE_API_KEY` — it is the env var the OpenCode provider catalog itself reads, so the same secret works
for both transports with no code branch.

**Verifier model.** `SPEC.md` line 117: "Run the verifier on a different model from the analyst where the account allows
it." Go covers several compatible models on one key. `glm-5.3-flash` is in `[models]` with `temperature: true` and a
`chat-completions` endpoint on the same Go base URL; **[live]** cost $0.15/$0.50, so it does not change the budget
picture. Store both ids in `analyses.model_analyst` / `model_verifier` (already in the schema, `SPEC.md` line 138).

### 8.3 Retry and timeout policy — keep the two retries separate

There are **two different retries** in this design and conflating them will double-charge:

1. **Transport retry** (new here): 5xx, connection reset, timeout, and `429` *only if* `Retry-After` is present. Max
   **1** retry, backoff 2 s + jitter, cap 10 s. Never retry `400`, `401`, `403`, or a `429` that looks like an
   allowance/budget stop. Only retry when **no response body was received** — there is no documented idempotency key, so
   a retry after a partial response can be billed twice.
2. **Content retry** (already specified): JSON parse failure or verifier `fail` → one analyst retry with the failures
   attached (`SPEC.md` line 118). This is a normal second call and **must** reuse the same `session_id` and be counted
   in `analyses.retries`.

Timeout: 120 s wall clock per call, enforced by the HTTP client and by `timeout 180` around the CLI subprocess. A
timeout is a failed attempt, not an exception that escapes the cycle — the spec's fallback ("sends a plain move alert
that says the driver is unclear") must still run.

### 8.4 Capturing tokens and cost

The schema already has `tokens_in`, `tokens_out` (`SPEC.md` line 138). Add three columns and populate them on every
attempt, pass or fail:

| New column | Source (HTTP) | Source (CLI) |
| --- | --- | --- |
| `cost_usd REAL` | `usage.cost` (0 on Go) | `step_finish.part.cost` |
| `allowance_usd REAL` | `usage.opencode.allowance` | not available — `NULL` |
| `transport TEXT` | `'http'` | `'cli'` |

Plus, if cheap: `billing_source`, `request_id` (`x-opencode-log-id`), `latency_ms`. These are what make a cost
regression diagnosable three weeks later.

Rules:

- Sum **`cost_usd + allowance_usd`** into the daily cap. On Go, `cost_usd` is always `0`, so a cap on cost alone is dead
  code.
- Store the full request and response in `context_json` / `analyst_json` / `verifier_json` as the spec requires, but
  **redact nothing** and **never store the key** — the key lives only in the environment.
- On `parse_error`, still store the raw text and the usage. A failed call that cost $0.002 should be visible in the cost
  metric.

### 8.5 Note on the spec

`SPEC.md` lines 191 and 297 assume Anthropic (`ANTHROPIC_API_KEY`, "Both calls use the Anthropic API"). This research
supersedes that for now: the same two-prompt design runs unchanged on the OpenAI-compatible surface. The model names
stay in config as `MODEL_ANALYST` / `MODEL_VERIFIER`, so the swap is contained in `call_llm`.

---

## 9. Test plan for when the user supplies a key

Never echo the key. `set +x` first, export it in the shell (or read it with `read -rs`), pass request bodies from a
file so the key never appears in `argv` or shell history, and do not use `curl -v`.

### Step 0 — no key needed, confirms the environment

```bash
curl -sS -o /tmp/opencode/go-models.json -w '%{http_code}\n' \
  https://opencode.ai/inference/go/v1/models
jq -r '.data[] | select(.id=="deepseek-v4.1-flash")
       | {id, caps: .capabilities.temperature, out: .limit.output,
          base: .api["chat-completions"].base_url, go: .go.monthly_usage}' \
  /tmp/opencode/go-models.json
```

Expected: `200`, then a block showing `"caps": true`, `"out": 384000`,
`"base": "https://opencode.ai/inference/go/openai/v1"`, `"go": {"go":100,"go-plus":200,"go-teams":105}`.
If this fails, the problem is network/DNS, not the key — record it as `unreachable` per the spec's feed rule
(`SPEC.md` line 105) and retry from the run host.

### Step 1 — negative control, still no key

```bash
curl -sS -o /tmp/opencode/e.json -w '%{http_code}\n' -X POST \
  https://opencode.ai/inference/go/openai/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{"model":"deepseek-v4.1-flash","messages":[{"role":"user","content":"hi"}]}'
cat /tmp/opencode/e.json
```

Expected: `400` and `{"type":"error","error":{"type":"MissingSessionID",...}}`. This proves the session header is the
thing that matters and gives the implementer a known-good error fixture for unit tests.

### Step 2 — the one curl that spends tokens (2 calls' worth of budget)

```bash
umask 077
cat > /tmp/opencode/req.json <<'JSON'
{
  "model": "deepseek-v4.1-flash",
  "messages": [
    {"role": "system", "content": "Return JSON only: {\"ok\": true, \"echo\": <the user text>}"},
    {"role": "user", "content": "ping"}
  ],
  "temperature": 0,
  "max_tokens": 64,
  "stream": false
}
JSON

curl -sS -D /tmp/opencode/h.txt -o /tmp/opencode/r.json \
  -X POST https://opencode.ai/inference/go/openai/v1/chat/completions \
  -H "Authorization: Bearer $OPENCODE_API_KEY" \
  -H 'Content-Type: application/json' \
  -H 'User-Agent: commodities-news/0.1' \
  -H "x-opencode-session: ses_$(uuidgen | tr -d '-' | tr 'A-Z' 'a-z')" \
  --data @/tmp/opencode/req.json

grep -i '^x-opencode-log-id' /tmp/opencode/h.txt
jq '{content: .choices[0].message.content,
     finish: .choices[0].finish_reason,
     usage: .usage}' /tmp/opencode/r.json
```

Expected:

- `x-opencode-log-id: <uuid>` in the headers.
- `content` a JSON string containing `{"ok": true, "echo": "ping"}` (content is a *string*, so it still needs a second
  parse — this is the exact thing the adapter must do).
- `usage.prompt_tokens` in the low tens, `usage.completion_tokens` small.
- `usage.cost` `0` and `usage.opencode.billing_source` `"go"` on a Go key, with `usage.opencode.allowance` a small
  positive number. On a Console key instead: `billing_source` `"balance"`, `cost` a small non-zero number, no
  `allowance`.

Record `allowance` from this call — it is the calibration point for the local allowance ledger.

Failure interpretation:

| Result | Meaning |
| --- | --- |
| `400 MissingSessionID` | header not sent — bug in the adapter |
| `401 OpenCode Go requires an API key` | env var not exported into the process |
| `401 Invalid credential` | wrong/revoked key, or a key from another workspace |
| `403` | permissions, region/privacy setting (`[go]`: enable **Global** for DeepSeek), or a free model called outside OpenCode |
| `404` | wrong path — chat completions needs `/openai/v1/` |

### Step 3 — the one CLI command, in the isolated profile

```bash
ROOT="${XDG_DATA_HOME:-$HOME/.local/share}/commodities-news/opencode"
mkdir -p /tmp/opencode/empty-run && cd /tmp/opencode/empty-run

OPENCODE_API_KEY="$OPENCODE_API_KEY" \
OPENCODE_DISABLE_CLAUDE_CODE=1 \
XDG_CONFIG_HOME="$ROOT/config" XDG_DATA_HOME="$ROOT/data" \
XDG_CACHE_HOME="$ROOT/cache" XDG_STATE_HOME="$ROOT/state" \
timeout 180 opencode run --standalone --archived --format json \
  --model opencode-go/deepseek-v4.1-flash \
  --agent commodities-analyst \
  --title "selftest $(date -u +%FT%TZ)" \
  'Reply with exactly this JSON and nothing else: {"ok": true}' \
  | tee /tmp/opencode/cli.jsonl \
  | jq -c 'select(.type=="text") | .part.text'
```

Expected: one or more `text` lines whose concatenation is `{"ok": true}`; then
`jq -c 'select(.type=="step_finish")' /tmp/opencode/cli.jsonl` shows a `part` with `cost` and a `tokens` object.
No `tool_use`, no `error`, exit status `0`.

Verification that isolation actually held, before trusting the result:

```bash
test -d "$ROOT/data/opencode" && echo "isolated data dir exists"
test -d "$ROOT/config/opencode/agents" && echo "isolated config exists"
ls "$HOME/.local/share/opencode/opencode.db"   # main DB untouched, same mtime as before the run
```

The main instance's DB mtime must not change. If it does, `--standalone` or the XDG variables were lost (for example
because a wrapper script re-exported them).

### Step 4 — record, then delete

Write the observed `allowance`, `cost`, `billing_source` and the `step_finish.tokens` keys into
`docs/research/opencode-go-observed.md` (a separate file, no secrets), then:

```bash
rm -rf /tmp/opencode/req.json /tmp/opencode/r.json /tmp/opencode/h.txt /tmp/opencode/cli.jsonl
```

---

## 10. UNVERIFIED — what an implementer must not assume

1. **Go allowance-exhaustion status/body.** Not documented. Detection must lean on the local `allowance` ledger and
   `billing_source`, not on an error string.
2. **`response_format` on the raw Chat Completions path.** `structured_output: true` is a catalogue flag; no doc says
   `json_object` or `json_schema` is accepted. Feature-detect, never depend.
3. **Reasoning tokens inside `max_tokens` / `completion_tokens`.** Assume yes until the first live call says otherwise.
4. **Exact `step_finish.part.tokens` keys** in `--format json` (likely `{input, output, reasoning, cache:{read,write}}`,
   inferred from the DB columns).
5. **Per-minute/concurrency rate limits.** None documented for Go or Console. Only Go's three allowance windows and
   Console budgets (429) are documented.
6. **What happens if `User-Agent` is omitted.** Documented only as a "should".
7. **Whether "enable Global regions for DeepSeek" is currently enforced.** `[go]` says yes; **[live]** metadata says
   `limited_regions: false`. Run Step 2 and see.
8. **Stability of `OPENCODE_CONFIG` / `OPENCODE_CONFIG_CONTENT`.** In the source map and a maintainer comment, not in the
   current English docs. XDG isolation is verified and sufficient; use these only as a belt-and-braces addition.
9. **`--format json` event schema stability across versions.** Verified for v2.3.0 by binary inspection; not a public
   contract. Pin the version if the CLI transport is used.

---

## IMPLEMENTER SUMMARY

1. Use `POST https://opencode.ai/inference/go/openai/v1/chat/completions` for Go, `.../inference/openai/v1/chat/completions` for PAYG; models list is `/go/v1/models` and `/v1/models` (no `/openai`).
2. Always send `x-opencode-session: ses_<ulid>`, one per analysis, reused for the verifier and the retry — Go returns `400 MissingSessionID` without it.
3. Send an honest `User-Agent: commodities-news/0.1`, `Authorization: Bearer $OPENCODE_API_KEY`, `Content-Type: application/json`; log the `x-opencode-log-id` response header.
4. Body: `model: "deepseek-v4.1-flash"` (no prefix), `temperature: 0`, `max_tokens: 2048`, `stream: false`; the `opencode-go/` prefix belongs only in OpenCode CLI/config.
5. Do not depend on `response_format`; enforce JSON in the prompt and parse strictly, treating prose/fences as a failed attempt.
6. Budget on `usage.opencode.allowance`, not `cost` — `cost` is `0` on Go; alert the moment `billing_source` flips `go`→`balance`.
7. Go allowance is $100/month for this model, capped at $20 per 5 h and $50 per week; worst-case workload is $10–21/month, so capacity is never the constraint — the terms are.
8. Go is for coding-agent traffic; the compliant production target is a Console pay-as-you-go key (~$0.007/analysis), so build both and switch with two config values.
9. Primary transport is plain HTTP (exactly two requests, exact usage, no hidden calls); the isolated CLI (`--standalone`, private XDG dirs, `OPENCODE_API_KEY` env, `--format json` JSONL) is the fallback, not the default.
10. One `call_llm()` returning `LLMResult`; 1 transport retry for 5xx/timeout only, the spec's content retry kept separate; store `cost_usd`, `allowance_usd`, `transport`, `billing_source` on every attempt.
