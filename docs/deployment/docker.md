# Docker

The image in [`docker/`](../../docker) runs [`examples/ws_server.py`](../../examples/ws_server.py): a bot behind a
WebSocket, on port 8765. Use it as it is to try the image, and then [put your own bot in](#your-own-bot).

## Start it

Write the two secrets into `docker/.env`. Git and the image leave that file out:

```bash
OPENAI_API_KEY=sk-...
EASYCAT_SERVE_TOKEN=...   # a password for your clients, such as the output of: openssl rand -hex 24
```

```bash
docker compose --env-file docker/.env -f docker/compose.yaml up --build
```

To talk to it, serve the page from the examples in a second terminal, and open
`http://localhost:8080/ws_browser_client.html?token=<EASYCAT_SERVE_TOKEN>`:

```bash
python -m http.server 8080 --directory examples
```

`docker compose -f docker/compose.yaml down` stops it.

Only your own computer can connect, because `compose.yaml` publishes the port on `127.0.0.1`. It also sets
`EASYCAT_WS_ALLOW_QUERY_TOKEN=1`, so that the page can send the token in its address. Remove that line before you let
other machines connect, and see [Production servers](production-servers.md) for what else they need: HTTPS in front, and
clients that send `Authorization: Bearer <token>`.

| Variable | Default | What it is |
|---|---|---|
| `EASYCAT_WS_HOST`, `EASYCAT_WS_PORT` | `0.0.0.0` in Compose, 8765 | where the server listens inside the container |
| `EASYCAT_WS_MAX_SESSIONS` | 10 in Compose | callers at the same time |
| `EASYCAT_DATA_DIR` | `.easycat` | where recordings go |

Never pass a key as a build argument. Everybody who has the image can read it.

## Your own bot

Replace `examples/ws_server.py`, or copy your program into the image and change `CMD`. The providers need nothing but
their keys, so `VoiceApp(agent, stt="deepgram/nova-3", tts="elevenlabs")` works in this image as soon as
`DEEPGRAM_API_KEY` and `ELEVENLABS_API_KEY` are set.

The image has the extras `openai`, `openai-agents` and `silero-vad`. Name the ones that you need when you build:

```bash
docker build -f docker/Dockerfile -t my-bot \
  --build-arg EXTRAS="--extra pydantic-ai --extra silero-vad --extra rnnoise" .
```

It uses Python 3.14, because `silero-vad` needs a package that has no version for 3.15 yet. The program runs as the user
`easycat` with the id 1000.

**WebRTC and phone calls.** The page of `app.run("browser")` sends its sound over UDP, on ports that change with every
call. Docker's own network does not let them through, so use `network_mode: host`. A phone server needs two published
ports, 8000 and 8766.

**Without a token**, a server that listens on `0.0.0.0` does not start. If a proxy in front checks who may connect, pass
`unsafe_allow_no_auth=True` to `app.run`.

## Is it healthy?

Docker asks `GET /health/live` every 30 seconds and shows the answer in `docker compose ps`. If your bot listens
elsewhere, set `EASYCAT_HEALTH_URL=http://127.0.0.1:8080/health/live`. A WebTransport server cannot answer, so turn
the check off for it.

Let a load balancer ask [`/health/ready`](production-servers.md#health-and-metrics) instead. That one says no when the
server is full.

Docker kills a container 10 seconds after it asked it to stop. A server wants up to 40 seconds to let the bot finish its
sentences, so add `stop_grace_period: 45s` to the service in `compose.yaml`.

## Persisting the journal across restarts

EasyCat writes nothing to the disk unless you ask for it with `VoiceApp(agent, debug="full")`. Then each session leaves a
[recording](../observability.md#files-and-space) in `/app/.easycat`, and `compose.yaml` keeps that directory in a volume:

```yaml
volumes:
  - easycat-journal:/app/.easycat
```

Without a volume, the recordings go with the container. To have them in a directory of the host, create it for the user
of the container and name it in `compose.yaml`:

```bash
sudo mkdir -p /srv/easycat-journal && sudo chown 1000:1000 /srv/easycat-journal
```

```yaml
volumes:
  - /srv/easycat-journal:/app/.easycat
```

The commands for recordings work on that directory:

```bash
uv run easycat list --path /srv/easycat-journal
uv run easycat show /srv/easycat-journal/journals/SESSION_ID.sqlite
```

To back it up, stop the container first, or take a snapshot of the whole volume. A file that is being written cannot
simply be copied.

## Copying journals to object storage with Litestream

A volume survives a restart, but not the loss of its disk. [Litestream](https://litestream.io) can run next to the bot and
copy new records to object storage about once a second.

Save this as `litestream.yml` next to `compose.yaml`:

```yaml
dbs:
  - dir: /app/.easycat/journals
    pattern: "*.sqlite"
    watch: true
    replica:
      url: s3://your-bucket/easycat-journals
```

Then add the service to `compose.yaml`, on the same volume as the bot:

```yaml
services:
  litestream:
    image: litestream/litestream:0.5.14
    command: replicate
    volumes:
      - easycat-journal:/app/.easycat
      - ./litestream.yml:/etc/litestream.yml:ro
    environment:
      LITESTREAM_ACCESS_KEY_ID: ${LITESTREAM_ACCESS_KEY_ID}
      LITESTREAM_SECRET_ACCESS_KEY: ${LITESTREAM_SECRET_ACCESS_KEY}
```

It finds the journal of each new session by itself, with its [directory
watcher](https://litestream.io/guides/directory-watcher/). Only the user 1000 and root can read the journals, so run it as
one of the two. Keep its credentials in `docker/.env`, and do not give them to the bot.

Litestream copies the journals and not the sound in `/app/.easycat/artifacts`. Back that up separately if you need it.

## How many callers fit

Start with ten callers per CPU core, watch `GET /metrics` and the memory, and raise the limit step by step. Most of the
work is telling speech from silence, and judging whether a turn is over.
