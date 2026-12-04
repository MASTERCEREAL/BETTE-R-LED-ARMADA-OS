# BETTE-R-LED-ARMADA-OS
A Better LED Controller alternative with game profiles and LED management control features

A [Decky Loader](https://decky.xyz) plugin for Armada OS on the Retroid Pocket Nova, Retroid Pocket 5 and Retroid Pocket 6 that takes over the analog-stick RGB LEDs (tested on the Nova).

## Features
- **LEDs** master switch and **Home color** for the home screen (and games without their own color)
- **LED Rain Mode**: raindrops on the home screen
  - **BLOOD MODE**: slow red drops, easier on the eyes at night
  - **Battery Mode**: drop color shows the battery: blue over 80%, green 40-80%, yellow 10-40%, red under 10%
- **Breathe while charging**: orange breath while plugged in, red below 10%; a white dance when unplugged
- **Per-game LED colors** with color and brightness, saved automatically for the running game
- **LED React**: each stick follows the main color on its half of the screen and pulses with the game's sound
- Lights stay dark while the device sleeps (or show the charging color while plugged in)

Leave Armada Control's own LEDs switched off; BETT-R LED drives the lights itself.

## Install
Download `bettr-led.zip` from the latest [release](../../releases) and install it from Decky's developer settings ("Install plugin from ZIP").

## Build
```bash
pnpm install
pnpm run build
```

Made by ILLMENTALITYAPPS.
