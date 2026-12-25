# Known limitations

What is checked on hardware, and what does not work yet or is not verified,
in the current release. The release notes of each release say what is new on
this list.

## Growatt SPH10K

Tested in our test setup with an Edge101 connected to a real SPH10K inverter.

- **Checked with the firmware of November 2026**, built with ESPHome
  2026.8.2: the operating mode (Load First, Battery First, Grid First), and
  Grid First slot 1 with its times, discharge power and stop SoC, switched on
  and off with *Schedule Enabled*.
- **Checked with the firmware of December 2026**, built with ESPHome
  2026.11.1: reading the measurements, the settings and the Battery First
  windows; the operating mode; changing the Grid First stop SoC, its
  discharge power and *Schedule Enabled*; switching Battery First window 1
  on and off and changing its times; charging the battery from the grid
  with Battery First and AC charging up to the Battery First charge stop
  SoC. Changing the Battery First charge power was accepted; its effect on
  the charging power was not measured.
- **Checked with the firmware of this release** (December 2026, built with
  ESPHome 2026.11.3) and its dashboard: setting the times of Battery First
  window 1 and Grid First slot 1 on the dashboard and switching both on and
  off; switching Grid First on while an overlapping Battery First window was
  on, which the inverter refused; choosing Battery First or Grid First in
  *Operating Mode*. With Home Assistant 2026.12.2: the notification that
  names why *Schedule Enabled* did not switch on, for an overlapping window
  and for equal start and stop.
- **Checked with the firmware of September 2026:** reading the measurements,
  a restart of the controller while the inverter runs, and limiting the
  output power (active power rate).
- **Checked in spring 2026 with older firmware, not repeated since:** the
  export limit.
- **Not checked yet:** changing the Load First settings, and switching a
  window off while its times are not known.
- **AC Charge Power Limit** (disabled by default) uses register 1076, which
  version 1.24 of the Growatt Modbus protocol does not list as a setting.
  Leave it disabled. The same applies to *Grid Peak Shaving Power*
  (register 1077) in the unsafe tier.

## Window 1 on the dashboard

The cards *Battery First Settings* and *Grid First Settings* show window 1 the
same way: *Schedule Enabled*, *Slot 1 Start* and *Slot 1 Stop*. This needs the
feature level *Extended*.

- **To change a window**, switch *Schedule Enabled* off, set the times and
  switch it on again. A running window pauses while it is off.
- **A time is written as soon as you set it.** While *Schedule Enabled* is on,
  the times cannot be changed.
- **The inverter changes the operating mode itself** at the window's times.
- **If *Schedule Enabled* goes back to off**, a notification in Home
  Assistant names the reason within about 10 seconds: equal or unknown times,
  or an overlap with the other window while that one is on. The reason is
  worked out from the times Home Assistant shows; for any other refusal it
  says only that the inverter refused.
- **Start and stop must differ.** With equal times *Schedule Enabled* does not
  switch on.

## Grid First slot

- **The slot runs every day** while *Schedule Enabled* is on.
- **It follows the inverter's clock**, not Home Assistant's. On our test
  inverter that clock was about one minute behind, so the slot started
  one to two minutes late; in December 2026 about two minutes. PVAutonomy
  does not set the inverter's clock.
- **The stop minute belongs to the slot.** The slot ends when the stop
  minute is over. On our test inverter a slot set to 15:58–16:02 ran from
  about 15:59 to 16:04 by Home Assistant's clock.
- **After the slot the inverter runs Load First**, also when Battery First
  was selected before.
- **Choosing Grid First in *Operating Mode* switches slot 1 on.** Outside the
  slot the inverter runs Load First. With equal start and stop the choice is
  refused.
- **While Load First or Battery First is selected**, *Schedule Enabled* can
  be switched on if slot 1 does not overlap an enabled Battery First window.
  Otherwise the inverter refuses it and the switch goes back off.
- **Grid First windows 2 and 3 are read only.** They appear after you build
  and flash the firmware of this release.
- **Other writers.** The Growatt app or another device on the RS485 line can
  change these settings too. The dashboard shows what the inverter reports.

## Battery First windows

- **The dashboard shows window 1; windows 2 and 3 are read only.** With the
  feature level *Extended*, the device page also lists start, stop and enable
  of the three Battery First windows.
- **On the device page start and stop show a raw number:** hour × 256 +
  minute, for example 2851 = 11:35.
- **Window 1 can be enabled only with different start and stop.** With
  equal times the firmware does not switch it on.
- **They are read about every five minutes.** A change made elsewhere shows
  up that much later.
- **An enabled window switches the operating mode by itself.** On our test
  inverter, which ran Load First before, *Operating Mode* changed to Battery
  First when the window began and back to Load First after it, without any
  action in Home Assistant.
- **Choosing Battery First in *Operating Mode* switches window 1 on**;
  choosing Grid First switches it off. The inverter does this itself;
  measured on our test inverter in December 2026; the device page shows it
  within about five minutes. Outside the window, *Operating Mode* keeps
  showing Load First.
- **With older firmware a window could take over the other window's times**
  when it was switched. Now each switch writes its own times along, and in our
  test this did not happen again. Build and flash the firmware of this release
  for that. While the times are not known, as right after a restart, switching
  off writes only the enable.
- **They appear after you build and flash the firmware of this release.**

## Time fields on the device page

With the feature level *Extended*, the device page shows start and stop of
Grid First slot 1 and Battery First window 1 as raw numbers, hour × 256 +
minute, and lets you change them. These fields are meant for experts. The
firmware does not check the minute: one arrow step up from 15:59 (3899)
gives 3900, which is no valid time. These fields also change a window that is
switched on; the lock of the dashboard does not apply to them. Set the window
times on the dashboard.

## ESPHome version

The firmware of this release needs ESPHome 2026.11.1 or newer and was tested
on hardware with 2026.11.3. Other versions are not tested with it. The
controller reads the measurements about every 10 seconds and most settings
about every five minutes.

- **Most SPH10K settings are read back after a change.** A switch or a
  number shows your value at once; the value read back from the inverter
  follows, in our tests within about six seconds. If the inverter refused
  the change, the control then goes back to the inverter's value.
- **Wait a few seconds between two changes to the same control.** A new
  change drops any earlier writes of that control that have not been sent
  to the inverter yet, even if the new change is then refused.
- **A change can be lost.** If the inverter does not answer several requests
  in a row, ESPHome drops the requests still waiting for it, including a
  change you just made. The ESPHome log then shows *Write not sent*. The
  control can still show the value you entered, although the inverter did
  not receive it. Before you set it again, check the log and wait for the
  next value read from the inverter; most settings are read about every five
  minutes. On our test setup this did not happen in about 50 minutes of
  logging.

## Installing over USB

The firmware of this release is built on ESP-IDF instead of Arduino. An
update over Wi-Fi from firmware built on Arduino was tested on hardware.
Installing this firmware over USB was not tested on hardware yet: neither
the first setup nor an update over USB, which the
[self-build guide](LOCAL-ESPHOME-SELF-BUILD.md#updating-the-firmware-of-a-running-controller)
asks for when the controller is offline or used the generic secret names.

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
- **Window times on a controller set up earlier under another name.** If Home
  Assistant still lists the controller's controls under that earlier name, the
  time rows of the cards *Battery First Settings* and *Grid First Settings*
  stay missing or unavailable.
- **Removing the integration leaves its dashboards in the sidebar.** The
  *Uninstall* section of [INSTALLATION.md](INSTALLATION.md#uninstall) says how
  to delete them.
