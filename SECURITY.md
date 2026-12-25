# Security

EasyCat holds the keys of your providers, accepts connections from the network, and writes down conversations. Problems in
any of these are security problems.

## Report a problem

**Please do not open a public issue.** Write a [private report on
GitHub](https://github.com/yisding/easycat/security/advisories/new) with:

- the commit, and the provider and server that you used;
- what an attacker can do, and what they need first: the network address, a phone number, an account on the machine;
- the smallest way to show it, such as a setting, a request or a failing test.

Remove your own keys first. `easycat export` makes a copy of a recording without private data.

If you cannot send a private report, open an issue that only says that you have one, and we will find another way. Please
give us time to fix the problem before you publish it. There is no bounty.

Leaving a key where it does not belong always counts: in a log line, a recording, the command line of a process or an error
message. These do not count:

- a mistake in a provider's own service, unless EasyCat uses it wrongly;
- a setup that the documentation warns about, such as a public server with `unsafe_allow_no_auth=True`;
- what the only user of a machine can do to that machine.

## Supported versions

There is no release yet. Fixes go to `main`, and nowhere else.

## Before strangers can call your bot

| Question | Answer |
|---|---|
| Who can connect, and how many at once? | [Production servers](docs/deployment/production-servers.md#who-may-connect) |
| Is a webhook really from Twilio or Telnyx? Who may make the bot call somebody? | [Phone calls](docs/reference/telephony.md), and [chapter 10](docs/using-easycat/10-telephony/README.md) of the tutorial |
| Can one caller see or slow down another? | [Chapter 9](docs/using-easycat/09-multi-caller/README.md) of the tutorial |
| What is in a recording, and who can read it? | [Observability](docs/observability.md#what-a-recording-gives-away) |
| Where do the keys go in a container? | [Docker](docs/deployment/docker.md) |

EasyCat reads keys from environment variables or from a `.env` file, and removes them from what it records. The model
sees what callers say, so give its tools no more power than you would give a stranger.
