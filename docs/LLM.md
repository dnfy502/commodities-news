# LLM layer — analyst, verifier, transports and accounting

Phase 5 (build-order step 5). Two JSON calls per analysis, one content retry,
and a safe "no clear driver" fallback. Everything here is standard library
only: `urllib`, `json`, `dataclasses`.

## 1. What is in this package

| Module | Job |
| --- | --- |
| `commodities/llm/prompts.py` | The SPEC.md analyst and verifier system prompts, verbatim; the compact JSON-schema reminder; `build_analyst_messages`, `build_verifier_messages` |
| `commodities/llm/transports.py` | `OpenCodeClient` (Go and PAYG), `OpenAICompatClient`, `AnthropicClient`, the offline `StubLLM`, `build_llm_clients`, session ids, usage extraction |
| `commodities/llm/analyst.py` | Strict `parse_analyst`: schema + citation + "driver has cites" + obvious-prediction guards |
| `commodities/llm/verifier.py` | Strict `parse_verifier`: schema, pass-with-bullets, bullet-citation guard |
| `commodities/llm/orchestrator.py` | `run_analysis`, `check_daily_budget`, `aggregate_usage`, `AnalysisOutcome`, `AttemptRecord`, `UsageTotals` |
| `commodities/llm/__main__.py` | `--selftest` (offline, deterministic) and `--live-check` (one real call, key optional) |
| `commodities/providers/llm.py` | The shared `LLMClient`/`LLMRequest`/`LLMResponse` contract and the original `StubLLM` implementation |

The package does not read SQLite or a secret store. Prompts contain no
business timestamps beyond the context pack. `OpenCodeClient` reads only its
configured key environment variable, at call time, and never puts the key in
`repr`, logs or error strings. A monotonic clock is used only to measure
latency; `new_session_id` uses the clock for the ULID timestamp.

### Public signatures

```python
from commodities.llm import (
    build_llm_clients,
    run_analysis,
    check_daily_budget,
    aggregate_usage,
    new_session_id,
    parse_analyst,
    parse_verifier,
)

analyst, verifier = build_llm_clients(config)          # from AppConfig.llm + models
outcome = run_analysis(
    context_pack,                                      # commodities.models.ContextPack
    config=config,
    analyst_client=analyst,
    verifier_client=verifier,
    session_id=new_session_id(),                       # one per analysis row
    prior_usage=today_rows,                            # iterable of analyses rows/dicts; no DB read
)

allowed, spent_usd, reason = check_daily_budget(today_rows, cap_usd=1.00)

draft = parse_analyst(text, context_pack)              # -> AnalystDraft
result = parse_verifier(text, context_pack)            # -> VerifierResult
```

`AnalysisOutcome` carries `ok`, `verdict` (`pass`/`fail`/`blocked`),
`fallback_used`, `no_clear_driver`, `draft`, `last_draft` (audit only),
`verifier`, `bullets`, `retries`, both model ids, `session_id`, every
`AttemptRecord`, `usage`, `failure_reason`, `failure_kind`, `warnings`,
`context_json` and the budget pre-check result. `to_dict()` is JSON-serialisable.

`failure_kind` is `verifier_rejected`, `provider_error`, `parse_error`,
`budget_blocked`, `unknown_error` or empty for a pass. Only
`verifier_rejected` may become the spec's plain "driver unclear" alert; every
other failure is an outage and sends no alert.

`AttemptRecord` keeps the full system/user prompts, the model, the provider
response payload, raw text, usage, latency, finish reason, request/log id and
any error. That is enough for `analyses.analyst_json`,
`analyses.verifier_json` and replay.

## 2. Flow

```
budget pre-check (pure, cost+allowance)
  ├─ blocked → outcome.verdict = "blocked", failure_kind=budget_blocked,
  │              no LLM call, cycle sends one health notice
  └─ allowed
       analyst attempt 1
         ├─ transport error → provider_error (transport retry already used)
         ├─ JSON/guard failure → analyst retry with the reason
         └─ draft parsed
              verifier attempt 1
                ├─ transport error → provider_error
                ├─ JSON failure / verdict fail → analyst retry with the issues
                └─ verdict pass → outcome.ok = true, bullets from verifier
       retry attempt 2 (max one)
         ├─ pass → outcome.ok = true, retries = 1
         ├─ verifier fail twice → verifier_rejected: fallback_used=true,
         │                        no_clear_driver=true, no invented driver;
         │                        the cycle sends the plain unclear alert
         └─ parse failure → parse_error: no alert, health problem only
```

* The analyst/verifier/retry calls reuse **one** `x-opencode-session` id.
* A JSON parse failure is an ordinary failed attempt and consumes the same one
  content retry as a verifier `fail`.
* A transport failure is *not* charged against the content retry. The client
  already retried 5xx/timeout once; a second cycle would double-charge without
  an idempotency key.
* The fallback never carries an invented driver. `draft` is a synthetic
  no-driver draft; `last_draft` keeps the rejected audit copy.
* If the analyst and verifier model ids are equal, the analysis proceeds and
  `warnings` records that the cross-check is weaker than SPEC.md intends.

## 3. Provider matrix

| `llm.provider` | Transport | Endpoint | Key env | Session header | Cost fields |
| --- | --- | --- | --- | --- | --- |
| `opencode_go` | `OpenCodeClient` | `https://opencode.ai/inference/go/openai/v1/chat/completions` | `OPENCODE_API_KEY` | **required**, `ses_<ulid>` | `cost=0`, use `usage.opencode.allowance` |
| `opencode_payg` | `OpenCodeClient` | `https://opencode.ai/inference/openai/v1/chat/completions` | `OPENCODE_API_KEY` | sent (optional on PAYG) | `usage.cost`, `billing_source=balance` |
| `openai_compatible` | `OpenAICompatClient` | `<base_url>/chat/completions` | `OPENAI_COMPAT_API_KEY` | not sent | provider-dependent |
| `anthropic` | `AnthropicClient` | `<base_url>/v1/messages` | `ANTHROPIC_API_KEY` | not sent | none (0) |
| `stub` | `StubLLM` | no network | none | none | 0 |

Both OpenCode plans send the same body:

```json
{
  "model": "deepseek-v4.1-flash",
  "messages": [
    {"role": "system", "content": "<SPEC prompt>"},
    {"role": "user", "content": "<context pack JSON + schema reminder>"}
  ],
  "temperature": 0,
  "max_tokens": 262144,
  "stream": false
}
```

Headers: `Authorization: Bearer $OPENCODE_API_KEY`, `Content-Type:
application/json`, `Accept: application/json`, `User-Agent:
commodities-news/0.1`, `x-opencode-session: ses_<ulid>`. No `response_format`
is sent; JSON is enforced by the prompt and strict parsing.

## 4. Config diff integration must apply

### 4.1 `config/config.yaml`

Replace the current `models` and `llm` blocks. The minimum diff works with the
existing `config.py` once the provider enum is extended:

```yaml
models:
  analyst: deepseek-v4.1-flash
  verifier: deepseek-v4.1-flash

llm:
  provider: opencode_go          # or opencode_payg
  base_url: https://opencode.ai/inference/go
  model_analyst: deepseek-v4.1-flash
  model_verifier: deepseek-v4.1-flash
  verifier_enabled: true         # Agent 3 runs; set false after evaluation
  temperature: 0
  max_tokens: 262144             # model supports up to 384k; no artificial low cap
  timeout_seconds: 120
  transport_retries: 1           # capped at 1 in code; max_retries is ignored
  api_key_env: OPENCODE_API_KEY
```

PAYG is a two-line switch: `provider: opencode_payg` and
`base_url: https://opencode.ai/inference`.

Optional keys the factory reads if `LLMConfig` gains them (otherwise defaults):
`plan` (`go`/`payg`, else inferred from provider), `transport_retries` (capped
at 1), `user_agent`, `daily_spend_cap_usd` (else
`limits.daily_llm_budget_usd` is used; the legacy `llm_spend_cap_usd_per_day` alias is accepted). If those keys are added to YAML
they must also be added to `_parse_llm`'s allowed-key tuple and `LLMConfig`, or
the loader rejects them as unknown.

### 4.2 `src/commodities/config.py`

* `_DEFAULT_BASE_URLS`: add
  `"opencode_go": "https://opencode.ai/inference/go"` and
  `"opencode_payg": "https://opencode.ai/inference"`.
* `_DEFAULT_KEY_ENVS`: add both → `"OPENCODE_API_KEY"`.
* `_parse_llm`: accept the two new provider values in the validation message
  and check (`anthropic`, `openai_compatible`, `opencode_go`,
  `opencode_payg`, `stub`).
* Optional: add `plan`, `transport_retries`, `user_agent`,
  `daily_spend_cap_usd` fields as described above.
* `build_llm_client` in `providers/__init__.py` should stop being stub-only:

```python
def build_llm_clients(config):
    from ..llm import build_llm_clients as _build
    return _build(config)
```

### 4.3 `src/commodities/schema.sql` (and a migration for existing DBs)

The existing `analyses` row has `tokens_in`/`tokens_out` but not the accounting
columns. Add, for new databases and via `ALTER TABLE` for existing ones:

```sql
ALTER TABLE analyses ADD COLUMN session_id     TEXT NOT NULL DEFAULT '';
ALTER TABLE analyses ADD COLUMN cost_usd       REAL NOT NULL DEFAULT 0;
ALTER TABLE analyses ADD COLUMN allowance_usd  REAL NOT NULL DEFAULT 0;
ALTER TABLE analyses ADD COLUMN billing_source TEXT NOT NULL DEFAULT '';
ALTER TABLE analyses ADD COLUMN transport      TEXT NOT NULL DEFAULT '';
ALTER TABLE analyses ADD COLUMN request_id     TEXT;
ALTER TABLE analyses ADD COLUMN latency_ms     INTEGER NOT NULL DEFAULT 0;
ALTER TABLE analyses ADD COLUMN fallback       INTEGER NOT NULL DEFAULT 0;
```

Mapping from `AnalysisOutcome`: `context_json` → `context_json`; the last
`analyst` attempt's `response_text`/`response_payload` → `analyst_json`; the
last verifier attempt → `verifier_json`; `model_analyst`, `model_verifier`,
`verdict`, `retries`, `usage.tokens_in`, `usage.tokens_out`,
`usage.cost_usd`, `usage.allowance_usd`, `usage.billing_source`,
`usage.transport`; `session_id` from the outcome; `request_id`/`latency_ms`
from the last attempt; `fallback` from `fallback_used`. `verdict` is already
free text, so `blocked` is storable; an integration may prefer to store
`fail` + `fallback=1` for a fallback row.

### 4.4 Environment and deployment

Add to `.env.example` (value never in git):

```text
OPENCODE_API_KEY=
# optional: COMMODITIES_LLM_PLAN=go|payg, COMMODITIES_LLM_MODEL=...
```

Put `OPENCODE_API_KEY` in the systemd `EnvironmentFile` (mode 0600) or the
service unit, not in the YAML. `ANTHROPIC_API_KEY` is only needed if the
provider is switched back to `anthropic`.

### 4.5 Cycle call site (`jobs/cycle.py`, integration-owned)

```python
from commodities.llm import build_llm_clients, new_session_id, run_analysis

analyst, verifier = build_llm_clients(config)
outcome = run_analysis(
    pack,
    config=config,
    analyst_client=analyst,
    verifier_client=verifier,
    session_id=new_session_id(),
    prior_usage=today_usage_rows(conn),   # integration reads the DB
)
# persist outcome, then render the email only when outcome.ok or use the
# fallback variant when outcome.fallback_used / outcome.verdict == "blocked"
```

`--dry-run` does not change the LLM path; the existing config provider
`stub` gives a free, deterministic dry run.

## 5. Token, cost and allowance accounting

`LLMResponse`/`UsageTotals` report:

| Field | Source |
| --- | --- |
| `tokens_in` | `usage.prompt_tokens` (billable input, cache reads reported separately) |
| `tokens_out` | `usage.completion_tokens` (includes reasoning per OpenCode docs) |
| `cache_read_tokens` | `usage.opencode.tokens.cache_read` or `usage.prompt_tokens_details.cached_tokens` |
| `cost_usd` | `usage.cost`, then `usage.opencode.cost` (0 on Go within allowance) |
| `allowance_usd` | `usage.opencode.allowance` (Go only; dollars of monthly plan limit) |
| `list_cost_usd` | `usage.opencode.list_cost` (list price incl. peak multiplier) |
| `billing_source` | `usage.opencode.billing_source`: `free`, `balance`, `go`, `go-plus`, `byok` |
| `transport` | `opencode_go`, `opencode_payg`, `openai_compatible`, `anthropic` or `stub` |
| `request_id` | `x-opencode-log-id` (or Anthropic `request-id`) |
| `latency_ms` | measured with the injected clock |

**Budget on `cost_usd + allowance_usd`.** On Go, `cost_usd` is always 0, so a
cap keyed only on cost would never fire. `check_daily_budget` sums both and
returns `(allowed, spent, reason)`; at exactly the cap it returns `allowed =
False` (`spent < cap`). A `None` cap allows all spend; a 0 cap blocks even an
empty day. The function is pure: pass today's rows in.

`UsageTotals.calls` counts every attempt, including parse failures, so a broken
model still shows its cost. A failed parse keeps its usage in the outcome.

## 6. Retry semantics (two separate retries)

| Retry | Where | Triggers | Limit | Same session? | Counted in `outcome.retries`? |
| --- | --- | --- | --- | --- | --- |
| Transport | `transports.py` | 5xx, timeout, connection reset | 1 | yes | no |
| Content | `orchestrator.py` | analyst JSON/guard failure, verifier JSON failure, verifier `fail` | 1 | yes | yes |

Transport backoff is `2 s * attempt + jitter`, capped at 10 s. No transport
retry for 400, 401, 403, or 429. A 429's `Retry-After` (seconds or HTTP date)
is parsed and exposed on `LLMRateLimitError.retry_after`; the orchestrator
falls back and surfaces the error rather than sleeping inside a cycle. A
timeout is a failed attempt, never an exception that escapes the cycle.

`finish_reason == "length"` and empty `content` (even when
`reasoning_content` is populated) are parse failures, not transport errors.
`reasoning_content` is never parsed as the answer.

## 7. Failure modes and what the pipeline does

| Failure | Mapped to | Outcome |
| --- | --- | --- |
| Go request without `x-opencode-session` (`400 MissingSessionID`) | `LLMSessionError` | `provider_error`; no alert, health problem; adapter bug, not retryable |
| `401` invalid/revoked key | `LLMAuthError` | `provider_error`; no alert, health problem; no retry |
| `403` permissions/region/plan | `LLMAuthError` | `provider_error`; no alert, health problem; no retry |
| `429` budget/allowance/rate | `LLMRateLimitError` (Retry-After exposed) | `provider_error`; no alert, health problem |
| `5xx` | `LLMServerError` | one transport retry, then `provider_error`; no alert |
| Timeout / reset | `LLMTimeoutError` / `LLMConnectionError` | one transport retry, then `provider_error`; no alert |
| HTTP 200, empty body/no choices | `LLMProtocolError` | `provider_error`; no alert |
| Prose/fence-less/truncated JSON | `ContractError` | content retry, then `parse_error`; no alert |
| Unknown citation, driver with no cite, obvious prediction | `ContractError` | content retry, then `parse_error`; no alert |
| Verifier `fail` | `VerifierResult` | analyst retry with `issues`, then verifier again |
| Verifier `fail` twice | `VerifierResult` | `verifier_rejected`; plain no-clear alert |
| Daily cap hit | `check_daily_budget` | `verdict="blocked"`, `failure_kind=budget_blocked`, no call, one `[Health]` notice |
| Same analyst/verifier model | warning in outcome | proceeds |
| Stub in a dry run | `StubLLM` | deterministic pass/retry/fallback paths |

When the verifier fails twice, the caller must send the SPEC.md "no clear
driver" variant: MOVE block, one plain line, and the window's headlines. It
must not use `last_draft` as content; `last_draft` exists only for the audit
row.

## 8. Commands

Offline acceptance (no key, no network, no DB):

```bash
cd /home/dnfy/Desktop/commodities-news
python3 -m commodities.llm --selftest
# rc=0 and JSON showing pass, retry (retries=1) and fallback (fallback_used=true)
python3 -m unittest discover -s tests -v
```

One real call in the morning, key optional:

```bash
cd /home/dnfy/Desktop/commodities-news
if [ -n "${OPENCODE_API_KEY:-}" ]; then
  python3 -m commodities.llm --live-check
else
  echo "skipped: no key"
fi
```

`--live-check` prints model, plan, prompt/completion tokens, cost, allowance,
billing source, transport, `x-opencode-log-id`, finish reason and the raw text
length. It never prints the key or the assistant text. With no key it exits 0
with exactly `skipped: no key`, so a scheduled morning script does not fail.

To force a plan/model during the check without editing config:

```bash
COMMODITIES_LLM_PLAN=payg COMMODITIES_LLM_MODEL=deepseek-v4.1-flash \
  python3 -m commodities.llm --live-check
```

Use `set +x` in any shell that exports the key; do not put it on a command
line or in a checked-in script.

## 9. Compliance note: Go vs PAYG

OpenCode Go's terms say it is for "OpenCode and other coding agents that
produce similar types of requests", with abuse monitoring. This workload — two
one-shot JSON calls, no tools, no repo, no multi-turn agent loop — is outside
that stated envelope. The volume is tiny (tens of calls/day) and the calls are
structured, but enforcement is discretionary and undocumented. The adapter
does not try to disguise the traffic: it sends an honest
`commodities-news/0.1` user agent, a real per-analysis `x-opencode-session`,
temperature 0 and no fake coding prompts.

OpenCode Console **pay-as-you-go** is the intended production path: its docs
describe Console as the API for scripts and integrations, it has no
coding-agent terms ambiguity, and a monthly budget fails closed with a
documented `429`. The switch is two config values (`provider` and `base_url`).
Go is acceptable as the interim credential while it is the only one available.

Free-tier models are not suitable: they are restricted to calls from inside
OpenCode (`403` from other clients), and several are free because the provider
retains or trains on the data. DeepSeek V4.1 Flash on Go is documented as
0-day retention / ZDR, with the current ZDR agreement valid through
2026-11-30; re-check that date at renewal. The tool stores the full request and
response for audit, never the key.

## 10. Deviations and spec ambiguities

1. **Anthropic vs OpenCode.** SPEC.md says both calls use Anthropic. The
   research document supersedes that for the current deployment; the
   Anthropic client remains available and the prompts are unchanged.
2. **Schema reminder placement.** `LLMRequest` has one system string and one
   user string, so the compact schema reminder is appended to the user message
   rather than sent as a separate user turn. The system prompts are verbatim.
3. **Pass requires bullets.** `parse_verifier` rejects a `pass` with no
   bullets, because the email is built from them. This is stricter than the
   bare JSON schema and is intentional.
4. **429 retry.** The task's transport rule is "one retry for 5xx/timeout
   only", so a 429 is not retried even when `Retry-After` is present. The value
   is parsed and exposed for the health path. (Research §8.3 suggested an
   optional Retry-After retry; the stricter task rule wins.)
5. **Connection reset.** Treated as timeout-class and retried once, per
   research §8.3, even though the task names only 5xx/timeout.
6. **Context token cap.** The 6,000-token cap and headline truncation belong to
   the context assembler. This layer sends the pack it is given, unchanged, so
   a replay is byte-identical.
7. **Budget-blocked outcome.** It is `verdict="blocked"` with
   `fallback_used=False`, because it is an operational stop, not a content
   fallback. Integration should send a health note, not a move alert.
8. **Reasoning tokens.** `max_tokens` may be consumed by reasoning before JSON
   is emitted. A live replay truncated the analyst at 2048, so the seed config
   uses 262144 (the model supports up to 384k). Do not impose a low ceiling;
   reasoning tokens count against this budget.
9. **`llm.max_retries`.** The old config key is not used for transport
   retries; the transport is capped at one retry by design. Use
   `llm.transport_retries` (0 or 1) if an explicit switch is wanted.
