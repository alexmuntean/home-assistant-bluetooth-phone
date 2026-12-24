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

## Security

- The app uses the host network, the system D-Bus, `NET_ADMIN` and `NET_RAW`,
  because Bluetooth call audio is not available to an isolated container.
- The panel accepts connections only from Home Assistant, which handles sign-in.
  The phone service listens only on the loopback address, with a random token.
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
