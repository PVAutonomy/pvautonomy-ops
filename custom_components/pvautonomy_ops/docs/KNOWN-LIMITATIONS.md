# Known limitations

What is checked on hardware, and what does not work yet or is not verified,
in the current release. The release notes of each release say what is new on
this list.

## Growatt SPH10K

Tested in our test setup with an Edge101 connected to a real SPH10K inverter.

- **Checked with the firmware of November 2026**, built with ESPHome
  2026.8.2: the operating mode (Load First, Battery First, Grid First), and
  Grid First slot 1 with its discharge power and stop SoC, set with *Apply*
  and switched on and off with *Schedule Enabled*.
- **Checked with the firmware of September 2026:** reading the measurements,
  a restart of the controller while the inverter runs, and limiting the
  output power (active power rate).
- **Checked in spring 2026 with older firmware, not repeated since:** the
  export limit and the Battery First charge stop SoC.
- **Not checked yet:** changing the Load First settings, the Battery First
  charge power and AC charging.
- **AC Charge Power Limit** (disabled by default) uses register 1076, which
  version 1.24 of the Growatt Modbus protocol does not list as a setting.
  Leave it disabled. The same applies to *Grid Peak Shaving Power*
  (register 1077) in the unsafe tier.

## Grid First slot

- **The slot runs every day** while *Schedule Enabled* is on.
- **It follows the inverter's clock**, not Home Assistant's. On our test
  inverter that clock was about one minute behind, so the slot started
  about one minute late. PVAutonomy does not set the inverter's clock.
- **The stop minute belongs to the slot.** The slot ends when the stop
  minute is over. On our test inverter a slot set to 15:58–16:02 ran from
  about 15:59 to 16:04 by Home Assistant's clock.
- **After the slot the inverter runs Load First**, also when Battery First
  was selected before.
- **Choosing Grid First in *Operating Mode* switches slot 1 on.** Outside the
  slot the inverter runs Load First.
- **While Battery First is selected, *Schedule Enabled* stays off.**
- **Start and stop must differ.** With equal times *Apply* writes nothing and
  shows a message, *Schedule Enabled* does not switch on, and choosing Grid
  First in *Operating Mode* is refused.
- **Grid First windows 2 and 3 are read only.** They appear after you build
  and flash the firmware of this release.
- **Other writers.** The Growatt app or another device on the RS485 line can
  change these settings too. The dashboard shows what the inverter reports.

## ESPHome version

Tested with ESPHome 2026.8.2. ESPHome 2026.9.0 and newer are not tested.
From 2026.9.0, ESPHome reads every setting of the inverter in each 10-second
cycle; with 2026.8 most settings are read only about every five minutes. This
puts more load on the RS485 line.

## Growatt MIC600

Supported by the configuration generator; not yet tested on hardware.

## Wi-Fi

2.4 GHz only, and the firmware has no fallback access point. Change the
network as the
[self-build guide](LOCAL-ESPHOME-SELF-BUILD.md#changing-wi-fi-later--plan-it-and-you-will-not-need-usb)
describes, or you need the USB cable again.

## Setup

- **The adoption asks for model, location and number before you select the
  controller.** It warns about a differing name only when it knows the name
  the controller calls itself. Compare the name and the MAC suffix in the
  device list yourself.

## Dashboards

- **An update does not rebuild a device dashboard.** When the release notes
  ask for it, rebuild it: **PVAutonomy** in the sidebar → **Maintenance** →
  **Refresh device dashboard**.
- **Refresh device dashboard shows no confirmation.** Open the device
  dashboard to see the result.
- **Grid First schedule on a controller set up earlier under another name.**
  If Home Assistant still lists the controller's controls under that earlier
  name, the schedule rows of the card *Grid First Settings* stay missing or
  unavailable, and *Apply* writes nothing and names the missing entity.
- **Removing the integration leaves its dashboards in the sidebar.** The
  *Uninstall* section of [INSTALLATION.md](INSTALLATION.md#uninstall) says how
  to delete them.
