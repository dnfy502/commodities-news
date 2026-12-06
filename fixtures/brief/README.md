# Brief and heartbeat fixtures

These JSON files are **synthetic**. Every feed, headline, price, recipient and
failure is invented for offline rendering tests. Nothing here is fetched from a
network source. The `heartbeat_seed.json` failure text contains a fake
`password=`/`token=` string only to prove the redaction path; it is not a real
credential.

| File | Used by | Contains |
|---|---|---|
| `brief_seed.json` | `tests/test_brief_fixture.py` | previous morning brief, four-instrument session ticks (one deliberately `n/a`), two events in the next 24 h, two excluded events, observations with/without a previous value, and three verified analyses (one deduped bullet, one top-driver fallback) |
| `heartbeat_seed.json` | `tests/test_heartbeat_fixture.py` | one healthy and one stale feed, one stopped and three fresh instruments, a failed send, a failed cycle run, and an LLM spend over the synthetic allowance |

`tests/test_brief_common.py` is the loader. It writes only to a temporary
database and a temporary `var/outbox`; the repository's `var/` is untouched.

To see the same content without running the tests:

```bash
cd /home/dnfy/Desktop/commodities-news
python3 -m unittest discover -s tests -p 'test_*_fixture.py' -v
```

The rendered `.eml` files land under the temporary config's
`paths.outbox_dir` (for example `/tmp/.../var/outbox/`). Open one with any mail
client to read it.
