# Bluetooth Phone for Home Assistant

Makes your Home Assistant device act as a hands-free kit for a mobile phone, so
software can place calls through the phone and its own SIM. No VoIP provider is
involved. The panel is available in English and Romanian.

> **Status: early test release.** This version checks Bluetooth, pairs a phone
> and makes a test call that measures sound in both directions. It has no
> network API yet, so other programs cannot place calls through it.

## Requirements

- Home Assistant OS on a 64-bit ARM or x86 device
- A Bluetooth adapter that carries call audio (SCO over HCI). On a Raspberry Pi
  the app switches the built-in adapter to this mode when it starts.
- A mobile phone with a SIM, kept within a few metres

Support depends on the adapter and the phone. The panel's checks tell you what works.

## Install

1. In Home Assistant, open **Settings > Apps > App store** (formerly Add-ons).
2. Open the menu, choose **Repositories** and add
   `https://github.com/alexmuntean/home-assistant-bluetooth-phone`.
3. Install **Bluetooth Phone**, start it and open its panel.
4. Run the check, pair the phone, then make a test call to a number you can answer.

## Configuration

| Option | Meaning |
| --- | --- |
| `device_name` | Name that phones see when they search for the device |
| `adapter` | Bluetooth adapter, `hci0` by default |
| `country` | Two-letter country, needed only for numbers without a country prefix |
| `sim_number` | Number of the paired SIM, so that it does not call itself |
| `voice_address`, `voice_code` | Voice program to use for assistant calls, see below |
| `max_call_minutes` | Longest assistant call, 15 by default |

## Voice assistant (preview)

[`voice`](voice) runs on a computer, not on the Home Assistant device. It connects a phone call
to OpenAI GPT-Live and keeps a recording, a transcript and a summary of it. For now the assistant
only makes calls that you start; it does not answer incoming calls.

1. Install [uv](https://docs.astral.sh/uv/) and run `uv sync` in the `voice` folder.
2. Put your OpenAI API key in `~/.config/phone-voice/openai.key` and run `chmod 600` on that file.
3. Optional: copy `config.example.toml` to `~/.config/phone-voice/config.toml` and change it.
4. Try it without a phone: put on headphones, so that the assistant does not hear itself, and run
   `uv run python -m phone_voice mic`. Ctrl+C ends the conversation.
5. Run `uv run python -m phone_voice serve` and leave it running. The app connects to it, on port 8797.
   The computer's firewall must accept that connection.
6. In the app's configuration set `voice_address` to the computer's address and port, such as
   `192.0.2.10:8797`, and `voice_code` to what `uv run python -m phone_voice code` prints.
   Restart the app, then press "Check the voice program" in the panel.

Before it dials, the app checks that the voice program answers. It hangs up by itself when either side
goes away, when the sound stops, or after `max_call_minutes` (15 if empty).

To play your own recorded announcement first, set `announcement` in `[persona]`. The connection to OpenAI is made meanwhile, so that
the greeting follows at once, and OpenAI hears nothing of the caller until the announcement is over.

### Calls from other programs, and questions to people

While `serve` runs, programs of the same user on that computer can start a call through a private socket:

```sh
curl --unix-socket ~/.config/phone-voice/server/control.sock http://voice/calls \
  -H 'Content-Type: application/json' \
  -d '{"number": "+40700000000", "task": "Remind Ana of her visit tomorrow at ten.", "reference": "team-chat"}'
```

With `"profile": "name"`, the settings in `~/.config/phone-voice/profiles/name.toml` replace those in `config.toml` for that call,
so that one phone can speak for several companies. `"language": "it"`, an ISO code, tells the assistant in which language to start.

`GET /calls/<id>` returns the state, and after the call its summary. With a `reference`, the assistant can ask for help in the middle of
the call: the program in `[questions]` gets `{"question", "reference"}` as JSON on its input, passes the question to a person or another
system, and prints the answer, which the assistant then tells the caller. The program is stopped when the call ends. The program in
`[result]` gets the outcome, the summary and the folder with the recording after the call. Treat the question as
untrusted: it is written from what a stranger said on the phone.

When the caller speaks into the assistant's words, it falls silent at once and listens; `interrupt_ms` in `[voice]` sets how long they must
speak for that.

The assistant ends the call after a goodbye, or when nobody speaks for a long time; see `[ending]` in the settings file.

Each conversation gets its own folder in `~/call-records`: `recording.wav` (not with `record_sound = false`; caller on the left,
assistant on the right), `transcript.txt`, `summary.md` and `call.json`. Sound and text are sent
to OpenAI, with storage on their side turned off in each request. OpenAI bills your key.

## Security

- The app uses the host network, the system D-Bus, `NET_ADMIN` and `NET_RAW`,
  because Bluetooth call audio is not available to an isolated container.
- The panel accepts connections only from Home Assistant, which handles sign-in.
  The phone service listens only on the loopback address, with a random token.
- The link to the voice program is encrypted. The app accepts only the certificate named in the link code, and the
  voice program accepts only the app that knows the code's secret part. The number that was called is stored in `call.json`.
- The test call says a short message, plays your voice back once and keeps no sound. Incoming calls are not answered.
- Laws on automated calls and on recording differ by country. You are responsible
  for telling the other person when it is required.

## Credits

Call control and Bluetooth audio come from
[hermes-phone-hfp](https://github.com/virusz4274/hermes-phone-hfp) by virusz4274
and contributors (MIT), installed unmodified at a fixed commit.

The spoken test message was made with [Flite](http://cmuflite.org), Carnegie Mellon University.

## License

[MIT](LICENSE)
