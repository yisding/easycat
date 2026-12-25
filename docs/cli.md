# Command line

In this repository, write `uv run easycat ...`. `easycat COMMAND --help` lists the options of a command.

## Commands

For your bot:

```text
easycat demo                      run one scripted turn, without a key
easycat init my-agent             start a project
easycat doctor                    find out what this machine lacks
easycat doctor bot.py twilio      find out what this bot lacks to run there
easycat serve bot.py browser      run the bot
easycat explain E203              look up an error
```

For [recorded conversations](observability.md):

```text
easycat list                      what is there
easycat show PATH                 what was said and how long it took. --issues adds what went wrong
easycat latency PATH              where the time went in each turn
easycat diff PATH_A PATH_B        compare two conversations turn by turn
easycat grep PATH --query TEXT    search
easycat tail PATH                 follow a conversation that is running
easycat replay PATH               read the records in order
easycat export PATH               a folder without private data, for a coding agent
easycat promote PATH TURN_ID --out turn.zip   keep one turn as a test fixture
easycat debug PATH                open it in the browser
```

`PATH` is a debug bundle or a `.sqlite` journal. `easycat list` prints both. None of these commands runs your bot, a
provider or a tool.

## Run a bot

`easycat serve bot.py twilio` imports the file, takes the `VoiceApp` called `app`, and calls `app.run("twilio")`. Any
place works, and `browser` is the default. Write `bot.py:support` for another
name, or `my_package.bots:support` for a module. `--host` and `--port` change where a server listens. On a phone server,
`--port` is the port of the webhook.

Keep your own `app.run()` under `if __name__ == "__main__":`, or importing the file starts it.

`serve` and `doctor` read `.env` in the current directory. `--env-file` names another file.

## Start a project

```bash
easycat init --list-templates
easycat init my-agent --template pydantic-ai
```

Each template is a project with a bot, a `README.md`, an `AGENTS.md` for coding agents, and tests that need no key. The
templates `provider-stt`, `provider-tts` and `provider-vad` are packages with a provider of your own.

The project installs EasyCat from the checkout that you ran the command from. To install it anywhere else, add
`--easycat-git https://github.com/yisding/easycat.git --easycat-git-rev COMMIT`. `--config` takes every answer at once,
as JSON; `easycat explain init-schema` describes it.

## In scripts

`doctor`, `init`, `explain` and the commands for recordings take `--json`. They print one JSON object with a
`schema_version` and a `status`, which is `"ok"` or `"error"`. `easycat explain json-schema` describes it, and
`easycat explain exit-codes` lists the exit codes. `easycat tail --json` prints one object per line instead.

Each row of `doctor --json` has a `probe` field. It says whether the row comes from reading (`static`), or from trying an
`import`, the `filesystem`, the `hardware` or the `network`.
