# free-ai-quota-tracker

Made by [Pixel Agent Office](https://pixel-agent-office.pages.dev): pixel art offices and live dashboards for AI agents and bots.

Keeps count of your daily calls to free AI API tiers (Groq, OpenRouter, Gemini and others) and tells your router which provider still has calls left, so you stop burning requests on providers that are already out.

> **Support this project:** if it saves you time, [buy me a coffee on Ko-fi](https://ko-fi.com/wholescode). Need a custom bot, data logger or dashboard? See [our website](https://pixel-agent-office.pages.dev) or [hire me on Fiverr](https://www.fiverr.com/wholescode/build-a-live-pixel-art-office-dashboard-for-your-ai-agents-or-bots).

- Python 3.8+, standard library only. No installs, no keys, no network calls.
- One JSON state file, written atomically. Safe across threads, and across processes on Linux (file lock).
- Each provider gets its own daily reset time (UTC).
- 27 tests: `python3 test_quota_tracker.py -v`

## Use

```python
import os
from quota_tracker import QuotaTracker, load_config

qt = QuotaTracker(os.path.expanduser("~/.hub/quota_state.json"), load_config("providers.json"))
name = qt.pick(["groq", "openrouter", "gemini"])   # reserves one call on the first provider with calls left
if name is None:
    ...                                             # every provider is out until its reset
# make the call; if it never left your machine:   qt.release(name)
# on HTTP 429:                                    qt.record_429(name, retry_after_seconds)
```

Status from the command line:
```
python3 quota_tracker.py --state ~/.hub/quota_state.json --config providers.json status
```

## How 429s are handled
- A short Retry-After (up to `short_cooldown_max_seconds`, default 1 hour) is treated as a cooldown.
- No Retry-After, or a long one, blocks the provider until its next daily reset.
- If a provider sends per-minute 429s without Retry-After, pass a small number so it isn't blocked for the day.

## Limits
`providers.example.json` holds example limits only. Free-tier limits change often; check each provider's own limits page and set your own figures and reset times. On Windows only the in-process lock works, so run one router process there.

MIT licence (see LICENSE).
