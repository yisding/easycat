# EasyCat documentation

New here? The [README](../README.md) takes you to a talking bot. Then follow one of the two courses.

## Learn

- [Use EasyCat feature by feature](using-easycat/README.md) builds one bot in 12 chapters, from your laptop to
  production. Start here if you want to ship something.
- [Voice pipelines from scratch](teaching/README.md) builds the machinery itself in 16 chapters. Its first page,
  [How a voice agent works](teaching/how-voice-agents-work.md), is worth ten minutes on any route.
- The [examples](../examples/README.md) are complete programs.

## Look up

- [Installation](install.md): every extra, keys, and EasyCat in a project of your own.
- [VoiceApp](reference/voice-app.md): the settings of a bot, the places where it runs, and what to import.
- [Session](reference/session.md): one conversation, and how to steer it from your code.
- [Events](reference/events.md): what a session tells you while it runs.
- [Phone calls](reference/telephony.md): Twilio, Telnyx, key presses and outbound calls.
- [Command line](cli.md), and the [error codes](reference/error-codes.md) that `easycat explain` describes.
- [The browser protocol](reference/browser-protocol.md): for a client of your own.

## Run it for others

- [Testing](testing-and-evals.md): from one turn without a key to scored conversations.
- [Latency](latency.md): find out which part of the wait is too long.
- [Production servers](deployment/production-servers.md): access, limits, health checks and shutdown.
- [Docker](deployment/docker.md): the image, and where recordings go.
- [Observability](observability.md): recordings, the debugger, logs, metrics and traces.
  [Journal records](reference/journal-records.md) lists every kind of record.
- [Security](../SECURITY.md): what to check before strangers can call your bot.

## Extend it

- [Extending EasyCat](extending/README.md): your own speech provider, transport or agent framework.
- [Architecture](architecture.md): the pipeline, the packages, and the decisions behind them.
- [Developer textbook](development/README.md): a guided tour of the source, for contributors.
- [Contributing](../CONTRIBUTING.md): set up, test and send a change.
