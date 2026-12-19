# Rain Radar Nowcast

A Home Assistant integration that tells you **how many minutes until rain reaches a location**, using real radar images. It works anywhere [RainViewer](https://www.rainviewer.com) has radar coverage, including places where no country-specific nowcast integration exists.

Every few minutes it downloads the last two hours of radar frames around your location. It then works out which way and how fast the rain is moving and projects it forward. The results are sensors you can use in automations, plus a radar image and an animated loop for your dashboard.

## Features

- **Minutes until rain**, with a 5-minute forecast in the attributes, and the clock time it starts. A time is only given up to 60 minutes ahead; rain farther out sets `possible_rain_later` instead. Slow (under 15 km/h) light (under 2 mm/h) rain is not timed at all: in testing it rarely kept its course.
- **Minutes until the rain stops** and the clock time it stops, while it is raining.
- **Raining now** and **Rain expected** (within a window you choose) binary sensors.
- Rain intensity now, on arrival (strongest in the first 30 minutes of rain) and the forecast maximum, in mm/h.
- A **Rain approaching** binary sensor: rain closing in from some direction (followed in 8 directions, seen in each of the last three frames) while it is still dry, with its distance and direction. It works even when the motion estimate has no confidence; its timing is rough, so show where the rain is rather than when it arrives.
- A 'strong rain approaching' alert when strong rain within 60 km is closing in (followed separately in 8 directions, expected within an hour) or spreading nearby (a cell that suddenly appears much nearer is not taken as fast-moving rain), with its expected arrival time, intensity (a high percentile of the strong echoes, plus a category: light, moderate, heavy, violent) and whether it is growing (measured on a window that moves with the rain, so rain entering the area is not mistaken for growth). While it is already raining it only warns when strong rain is clearly closing in within 30 minutes, and a warning is dropped once its predicted time passes or that rain moves away, even when its motion cannot be measured (storms that build towards you). It stays on during light rain until the strong part arrives; an arrival estimate is given only when it is within an hour.
- Whether the arriving rain is growing, steady or weakening; rain that is shrinking fast enough to vanish before it arrives is not announced.
- Distance and direction of the nearest rain, the direction the arriving rain comes from, and how much of the area within 25 km is wet.
- Speed and direction the rain is moving.
- **Experimental** (diagnostic) sensors: minutes until rain and until strong rain from a second, optical-flow model that runs alongside the main one without driving any alert. See below.
- **Radar** (PNG) and **Radar loop** (GIF: past two hours plus a 30-minute projection) camera entities, with your location, distance rings and a motion arrow.
- Any location: pick it on a map during setup. Add the integration again to watch more places.
- Image labels in English or Portuguese, following the system language or set per location.
- No account or API key.

## Installation

### HACS

1. In HACS, open the menu, choose **Custom repositories** and add `https://github.com/brunocpadua/rain-radar-nowcast` as an **Integration**.
2. Install **Rain Radar Nowcast** and restart Home Assistant.

### Manual

Copy `custom_components/rain_radar_nowcast` into your `config/custom_components` folder and restart Home Assistant.

## Setup

**Settings → Devices & services → Add integration → Rain Radar Nowcast.** The location defaults to your Home Assistant home; drag the pin to watch somewhere else.

| Option | Default | Meaning |
|---|---|---|
| Radar radius | 150 km | How far around the location to look for rain. |
| Rain threshold | 20 dBZ | Reflectivity counted as rain. 20 dBZ ≈ 0.6 mm/h. Raise it to ignore drizzle and ground clutter. |
| Forecast horizon | 120 min | How far ahead to project. |
| Alert window | 30 min | `Rain expected` turns on when rain is due within this time. |
| Show map | on | OpenStreetMap background behind the radar image. |
| Image language | Automatic | Language of the text on the radar images. Automatic follows the Home Assistant system language. |

All of them except the location can be changed later under **Configure**.

## Example automation

```yaml
automation:
  - alias: Rain is coming
    triggers:
      - trigger: state
        entity_id: binary_sensor.rain_radar_rain_expected
        to: "on"
    actions:
      - action: notify.notify
        data:
          message: >
            Rain in about {{ states('sensor.rain_radar_minutes_until_rain') }} min,
            {{ states('sensor.rain_radar_intensity_on_arrival') }} mm/h.
```

## How it works

1. RainViewer publishes a radar composite every 10 minutes. The integration downloads the frames covering the chosen radius at zoom level 7 (about 1 km per pixel near the equator).
2. Each pixel's colour is converted back to reflectivity (dBZ) using RainViewer's published colour table, and then to rain rate with the Marshall–Palmer relation (Z = 200 R^1.6).
3. Phase correlation between several pairs of recent frames gives the motion of the rain field. The median of those estimates is used, and their spread becomes the motion confidence. Below 30 % confidence (too little rain on the map, or estimates that disagree) the motion is ignored, so no arrival time is invented.
4. The mean strength of the rain near the location is compared with the same rain about 30 minutes earlier. If it is weakening, that trend is continued, which keeps the rain-end estimate from running long.
5. The newest frame is moved along that vector in 5-minute steps, and the reflectivity that would sit over your location is read at each step. The search radius grows with lead time to allow for uncertainty.
6. Arrivals more than 60 minutes out, and slow light rain, are reported without a time. In a replay of 47 days of radar about half of the arrivals forecast beyond 30–60 minutes did not happen, and those beyond 90 minutes were early by over an hour.

### Experimental model

The two "(experimental)" sensors come from a second model that is being evaluated before it replaces the main one. It computes dense optical flow (Farnebäck, numpy only) between the last two frames, follows your location backward along the flow to find the rain that will reach it, and requires a smoothed share of rain around that point (25 % for any rain; 40 % and at least 35 dBZ for strong rain). Rain that shrank by more than 20 % (50 % for strong rain) since the previous frame is ignored. Its settings were chosen on one rain season of radar history and checked on another season and on a dry season: it caught more rain with fewer false alarms than the main model. It adds about a second of CPU per update.

## Limitations

- **This is extrapolation, not a weather model.** It works well for organised rain bands and fronts moving across the map. It cannot predict showers that form directly overhead, and it does not model rain growing or dying out. Treat anything beyond 60 minutes as a rough guide.
- RainViewer frames usually arrive 10–20 minutes late. The integration accounts for this, but the very first minutes of a fast storm can still be missed.
- Quality depends on the radar network in your country. Check RainViewer's coverage map for your area.
- The end of the rain is harder to predict than its arrival: rain cells change shape and fade as they pass. Expect the stop time to be off by 10-20 minutes.

## Terms of use

The free RainViewer API is meant for personal, educational and small community use, and requires visible credit ("Weather data by RainViewer" with a link to rainviewer.com). The integration puts that credit on every entity and on the radar images. Do not use this integration commercially or to redistribute the radar data; for that, contact [RainViewer](https://www.rainviewer.com/api.html) for commercial terms.

The background map comes from the OpenStreetMap tile servers under their [tile usage policy](https://operations.osmfoundation.org/policies/tiles/). It is downloaded once per location and kept in memory; turn **Show map** off if you prefer not to use it.

## Privacy

Your coordinates never leave Home Assistant. Radar and map data are requested as standard 256-pixel map tiles at zoom level 7, so RainViewer and OpenStreetMap only see which few tiles (each several hundred kilometres wide) are being downloaded.

## Credits

- Text on the images uses [DejaVu Sans](https://dejavu-fonts.github.io/) (Bitstream Vera license, included in `fonts/`).

Weather data by [RainViewer](https://www.rainviewer.com). Map data © [OpenStreetMap](https://www.openstreetmap.org/copyright) contributors.

## License

MIT
