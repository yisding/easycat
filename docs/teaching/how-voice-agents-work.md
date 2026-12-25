# How a voice agent works

> One page, no code to write. Follow a single question from your mouth to the bot's reply, see
> where the waiting comes from, and see what has to happen when you interrupt. The chapters then
> build each part.

EasyCat has two courses, and this page opens both. The chapter numbers here belong to the
[voice-pipeline ladder](./README.md), which builds every part by hand. The
[feature ladder](../using-easycat/README.md) has chapter numbers of its own.

## A phone call has no send button

A text chatbot gets a finished message. You type, you fix a typo, you press Enter, and the program
starts from a complete sentence. If the answer takes three seconds, you look at a spinner.

A voice agent gets none of that. It receives a stream of air-pressure measurements that never stops,
including while you breathe, think, and listen. From that stream alone it has to work out four things:

1. **Is someone speaking?** A cough, a fan and a television all make sound.
2. **What did they say?** The words have to be guessed from the sound, and the guess improves as more
   sound arrives.
3. **Have they finished?** Nobody presses Enter. A pause might be the end of the question or a breath
   in the middle of it.
4. **Do they want me to stop?** People talk over each other, and the bot is expected to give way.

Most of a voice framework is there to answer those four questions quickly.

## The path of one turn

A *turn* is one side speaking and then giving up the floor. Here is what happens in one exchange:

```mermaid
flowchart TB
    subgraph hear [Listening, all the time]
        direction LR
        Mic([Your voice]) --> AEC[Remove the<br/>bot's echo] --> VAD{Speech?} --> STT[Speech<br/>to text] --> Turn{Finished?}
    end
    subgraph speak [Answering]
        direction LR
        LLM[Agent writes<br/>a reply] --> Split[Cut into<br/>sentences] --> TTS[Text<br/>to speech] --> Spk([Bot's voice])
    end
    hear -- "your turn is over" --> speak
```

| Step | Receives | Produces | Built in |
|---|---|---|---|
| **Transport** | sound from a microphone, browser or phone line | small chunks of numbers, usually 20 ms each | [0](./00-hello-audio/), [1](./01-echo/) |
| **Echo cancellation** | the microphone, plus what the speaker is playing | the microphone without the bot's own voice | [10](./10-cleaning-signal/) |
| **VAD** (voice activity detection) | chunks | "speech started", "speech stopped" | [4](./04-vad-preroll/) |
| **STT** (speech to text) | chunks | words: first a guess, then a settled version | [2](./02-transcribe/) |
| **Endpointing** | the silence, the words, the tone | "their turn is over" | [3](./03-parrot-naive/), [8](./08-smart-turn/) |
| **Agent** | the transcript and the conversation so far | a reply, a few letters at a time | [5](./05-blocking-agent/), [7](./07-tools/), [14](./14-bring-your-own-agent/) |
| **TTS** (text to speech) | one sentence at a time | chunks of audio | [3](./03-parrot-naive/), [6](./06-streaming-agent/) |

Drawn like that it looks like a relay race, each runner waiting for the last. A bot built that way
works, and you will build one in [chapter 5](./05-blocking-agent/). It is painfully slow. In a good
agent the steps overlap: speech is being transcribed while you are still talking, and the first sentence
is being spoken while the model is still writing the third.

## Watch one

This runs a real EasyCat session. The microphone, the recognizer, the agent and the voice are small
scripted stand-ins, so you need no API key and no headset. The decisions between them are EasyCat's own.

```bash
uv sync --group dev
uv run python docs/teaching/one_turn.py
```

Here is its first exchange with some lines removed. Times are in milliseconds and vary a little from
run to run.

```text
     0  user starts talking    What's the weather like?
    60  VADStartSpeaking
    61  TurnStarted
   501  user goes quiet
   552  VADStopSpeaking
   553  STTFinal               "What's the weather like?"
   753  TurnEnded
   753  AgentRequestStarted
   760  AgentDelta             'It '
   776  next for TTS           'It is sunny today, '
   779  TTSAudio               first piece of sound exists
   818  AudioOut               first piece of sound is delivered
   836  AgentFinal             the whole answer is written
  1644  BotStoppedSpeaking     the last sound has been played
```

Four things to notice:

- **The turn starts late.** The user began at 0 and the VAD was sure at 60. EasyCat always keeps the
  last 450 ms of sound (the *pre-roll*) and hands it to the recognizer first, so the opening syllable
  is not lost. A real VAD wants 250 ms of speech before it commits, which makes this matter much more.
- **The words arrive before the decision.** `STTFinal` comes at 553 and `TurnEnded` at 753. For those
  200 ms EasyCat has the text and is waiting in case the user carries on. A sentence that
  ends in a full stop, a question mark or an exclamation mark earns this short wait. Without such an
  ending the default is 500 ms.
- **The bot speaks before it has finished writing.** The first few words go to the voice at 776. The
  agent finishes at 836.
- **The sound outlasts the work.** The agent was done at 836 and the last sound was played at 1644.
  For most of the time in between, the bot was only playing audio it had already made. EasyCat counts
  it as speaking until the end of that, and the next exchange shows why.

## Where the wait comes from

When people call a voice agent slow, they mean one number: the time from their last sound to the bot's
first sound. We call it the **voice-to-voice gap**.

People are extremely quick at this. In a study of ten languages, answers to questions began
[about 208 ms after the question ended](https://pmc.ncbi.nlm.nih.gov/articles/PMC2705608/), on average.
Saying even one word from a standing start
[takes about 600 ms](https://pmc.ncbi.nlm.nih.gov/articles/PMC4464110/), so listeners must be predicting
the end and preparing an answer while the other person is still talking. Today's voice agents mostly
wait for the end, then start.

A typical budget for a well-built agent looks like this:

| Part of the gap | Typical time | What it is |
|---|---|---|
| Endpointing | 300 to 550 ms | deliberate waiting, to be sure you have finished |
| Agent, first words | 375 to 650 ms | the model reads the prompt and starts writing |
| Voice, first audio | 100 to 250 ms | the TTS service starts producing sound |
| Network and buffers | about 200 ms | getting sound to and from the user |
| **Total** | **about 1.1 to 1.4 s** | |

These ranges combine
[Twilio's published targets](https://www.twilio.com/en-us/blog/developers/best-practices/guide-core-latency-ai-voice-agents),
[one developer's measurements](https://huggingface.co/blog/dvalle08/voice-agent-latency-playbook) and
[the Pipecat authors' breakdown](https://voiceaiandvoiceagents.com/). The last row is what these three
give for a whole turn, so it is narrower than the sum of the rows above it. All of this describes a
typical turn. In the developer's measurements half the turns took 1.4 s or less, and one in twenty took
3.4 s or more.

Two lessons follow. For each step, ask **how long until its first output**, because that is what the
user waits for. How long the whole step takes hardly matters once sound is playing. And the largest
part you control directly is often the waiting. In the run above the agent and the voice answer almost
instantly, yet the gap is still 317 ms, and about 250 ms of that is spent making sure the user has
finished.

You could cut that wait to nothing. Then the bot would talk over everyone who pauses to think.
Every endpointing rule sits somewhere between those two mistakes, cutting people off and leaving dead
air. Chapters [3](./03-parrot-naive/), [4](./04-vad-preroll/) and [8](./08-smart-turn/) are about getting
less of both.

## When you interrupt

The same script then asks for a week's forecast and talks over the answer:

```text
  2741  next for TTS           'Monday will be sunny and warm. '
  2784  next for TTS           'Tuesday brings some rain in the morning. '
  2922  AgentFinal             the whole week is written
  3542  user starts talking    Just tomorrow, please.
  3603  VADStartSpeaking
  3604  speaker cleared        EasyCat called transport.clear_audio()
  3604  TurnStarted
  3605  Interruption           140 frames made, 41 played
```

By the time the user speaks, the agent has written all six sentences and the TTS has turned them all
into sound. Cancelling either would change nothing, because both have finished. What has to stop is the
sound that is made but not yet played, here 99 frames of 20 ms, about two seconds. EasyCat throws away
what is left in its own queue and asks the transport to empty the speaker. It knows that it has to,
because it still counts the bot as speaking, although every other part of the answer was finished half
a second before the user spoke.

(The last two lines can swap places. EasyCat starts the new turn while it cleans up the old one.)

That leaves a question no text chatbot ever faces: **what does the user think the bot said?** The model
wrote about a whole week. The user heard a sentence and a half. If the conversation history keeps the
full text, the agent will later refer to a sunny weekend it never mentioned aloud. So EasyCat estimates
from the amount of sound played how far the user got, and has the agent's memory corrected:

```text
What the agent remembers
  user  Give me the whole week.
  bot   Monday will be sunny and warm. Tuesday brings some...
  user  Just tomorrow, please.
```

Written, made, played and heard are four different things. Keep them apart and most of the odd
behaviour of voice bots becomes easy to explain. Chapter [9](./09-interruption/) builds this.

A real bot does not fall silent the instant you open your mouth. The VAD first wants its 250 ms of
speech, so that a cough does not stop the bot. And sound that has already left for a browser or a phone
provider has to be cancelled there, so that request must travel first.

One thing makes interruption go wrong altogether. If the bot's own voice reaches the microphone, the
VAD hears speech and the bot interrupts itself. That is why the echo is removed before the VAD listens,
and why the early chapters ask you to wear headphones.

## Three models in a row, or one

The design above chains three models with text between them. It is called a *cascade*. The alternative
is a *speech-to-speech* model that takes in audio and gives back audio.

| | Cascade | Speech-to-speech |
|---|---|---|
| Tone of voice | lost when speech becomes text | kept |
| Choice of model and tools | any | whatever is built in |
| Reading, testing and filtering what happens | possible at every text step | the transcript is a side product |
| Replacing one part | yes | no |

Neither removes the hard parts of this page. A speech-to-speech service still has to decide when you
have finished and what to do when you interrupt. EasyCat runs cascades, so this ladder does too.

## Where EasyCat fits

You bring an agent. EasyCat is the machinery around it: moving audio, deciding whose turn it is,
overlapping the steps, stopping cleanly, and writing down what happened. The record it keeps is called
the *journal*. The lines marked `journal` in the script's output are read from it.

Two tasks run for the whole call, one reading the microphone and one feeding the speaker. Each user
turn adds more, which read the agent's words and turn them into sound. That is how the bot can listen
while it talks.

| Question | Who answers it in `src/easycat/` |
|---|---|
| Whose turn is it? | `session/turn_manager.py` |
| In what order is each chunk cleaned, checked and transcribed? | `session/_audio_router.py` |
| What happens once the user stops? | `session/_turn_runner.py`, then `session/_spoken_reply.py` |
| How does text become queued sound? | `session/_tts_scheduler.py` |
| How does everything stop? | `session/_cancellation.py` |
| What did the user hear? | `session/interruption.py` |

## Words you will meet

- **Chunk** or **frame**: a small piece of audio, usually 20 ms.
- **Turn**: one side speaking and then giving up the floor.
- **VAD**: decides whether a chunk contains speech.
- **Endpointing**: decides whether the user's turn is over. A VAD notices silence; endpointing decides
  what the silence means.
- **Pre-roll**: the sound kept from just before the VAD was sure.
- **STT partial** and **final**: a guess that may still change, and a settled piece of text. One turn
  can contain several finals.
- **First audio**: the moment a reply's first sound is ready.
- **Voice-to-voice gap**: from the user's last sound to the bot's first.
- **Barge-in**: the user speaks over the bot.
- **Reference signal**: a copy of what the speaker is playing, used to cancel echo.
- **Transport**: whatever carries the audio, such as a sound card, WebRTC, a WebSocket or a phone line.
- **Journal**: EasyCat's ordered record of everything that happened in a session.

## Next

- To understand each part by building it, start with [chapter 0](./00-hello-audio/).
- To build an app now, use the [feature ladder](../using-easycat/).
- To see how the source is put together, read the [developer textbook](../development/).
