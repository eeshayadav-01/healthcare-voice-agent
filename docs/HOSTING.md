# Hosting the public demo

The demo runs as one container with public mode switched on (`CLINIC_PUBLIC=true`, set in the [`Dockerfile`](../Dockerfile)). [`fly.toml`](../fly.toml) has the settings for Fly.io. Any host works that can run one always-on container with WebSockets and a small persistent disk.

## What public mode does

| Protection | How it works |
|---|---|
| Daily spending cap | $2 a day for Claude, Deepgram and Twilio calls together, by default. The most a request can cost is set aside before it is sent, then corrected to its actual cost. The total is on disk, so a restart does not clear it. The day changes at midnight UTC |
| At the cap | New calls stop when less than $0.40 is left, so calls in progress can finish. The other pages keep working. Emergency messages are still given, because they need no model call |
| Separate data | Each visitor has a database of their own, linked to a random cookie. It is deleted after 30 minutes without use, and at every restart. The reset button affects only that visitor |
| Limits on calls | 5 calls at once and 2 per address; 15 calls an hour and 30 a day per address; 10 minutes or 60 turns per call. A full demo refuses new calls and never ends someone else's |
| Closed by default | The admin endpoints, the clinic backend and the API documentation are off, whatever the other settings say |
| Privacy | Addresses are kept in memory to count calls, and are not logged. Deepgram requests opt out of its Model Improvement Program |

The cap uses estimates at list prices ([`pricing.py`](../src/clinic_agent/pricing.py)). Set a spending limit in the Anthropic Console as well, as a second line of defense.

The code is in [`budget.py`](../src/clinic_agent/web/budget.py) and [`visitors.py`](../src/clinic_agent/web/visitors.py), and the tests are in [`test_public.py`](../tests/test_public.py).

## Try it locally

Without API keys the container uses the offline stand-in, so this costs nothing:

```bash
docker build -t voice-agent .
docker run --rm -p 127.0.0.1:8090:8080 -v voice-agent-data:/data voice-agent
# open http://localhost:8090
```

## Deploy to Fly.io

App names are shared by all Fly.io users, so change `app` in `fly.toml` if the name is taken.

```bash
fly auth login
fly apps create sunrise-voice-agent
fly volumes create data --size 1 --region sjc
fly secrets import            # paste ANTHROPIC_API_KEY=... and DEEPGRAM_API_KEY=..., then press Ctrl+D
fly deploy --ha=false         # exactly one machine
```

`fly secrets import` reads the keys from the terminal, so they are not saved in the shell history.

## Phone calls

Off by default. [PHONE.md](PHONE.md) has the settings, the Twilio steps, the test calls and the limits. The number's monthly fee is not part of the daily cap.

## Operate it

- **Close the demo:** `fly secrets set CLINIC_DAILY_CAP_USD=0`. The pages stay up and calls are refused.
- **Undo a deploy:** `fly releases --image` lists earlier images. Deploy one with `fly deploy --image <image> --ha=false`.
- **Keep one machine.** Calls are held in memory, so a second machine would not know about them. For the same reason, a deploy ends the calls in progress.
