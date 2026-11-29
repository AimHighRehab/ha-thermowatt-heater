# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [1.6.0] - 2026-11-29

### Added

- Grid share of hot water energy, hour by hour: min(tank kWh, house grid import kWh) using Home Assistant history of `grid_power_entity` (W, positive = import). New sensors: `Grid Energy`, `Grid Energy Today`, and (when `grid_rate` $/kWh is set) `Grid Cost`, `Grid Cost Today`. Needs `homeassistant_api`.

---

## [1.5.0] - 2026-11-29

### Added

- Energy sensors from the tank's own heating log (the data behind the app's Consumption Monitor, `GET /stats` with a `mode: lastday|prevday` header), fetched hourly: `Energy` (lifetime, for the Energy dashboard), `Energy Today` (with hourly minutes as attributes), `Heating Minutes Today` and `Energy Yesterday`. kWh = heating minutes x the power set in the app.

### Removed

- The temporary `probe_endpoints` option.

---

## [1.4.1] - 2026-11-29

### Added

- `probe_endpoints` option (default off): one-off, read-only search at startup for the API endpoint behind the app's consumption monitor. Results go to the add-on log.

---

## [1.4.0] - 2026-11-29

### Added

- `heating_poll_interval` option (default 180s): polls faster while the element is heating, so heating start/stop times and energy estimates are more accurate. Set to 0 to disable.
- `daily_budget` option (default 250): caps bridge requests per day; fast polling pauses once reached, so the shared Thermann/Thermowatt daily limit isn't hit.

---

## [1.3.0] - 2026-01-27

### Removed

- AWS MQTT bridge for real-time status updates
- Certificate-based AWS IoT authentication

### Added

- Added polling loop to avoid rate limiting issues

### Fixed

- Rate limiting issues from frequent API polling, by performing polling in the correct, acceptable way.

---

## [1.2.0] - 2026-01-25

### Added

- AWS MQTT bridge for real-time status updates (replaces polling)
- Support for multiple devices with per-device AWS MQTT clients
- Certificate-based AWS IoT authentication
- Command cooldown mechanism to prevent stale status updates after commands

### Changed

- Commands now use REST API (matching app behavior)
- Status updates come from AWS MQTT instead of polling
- Removed polling loop to avoid rate limiting issues
- Updated status format handling to match AWS MQTT format

### Fixed

- Rate limiting issues from frequent API polling
- Status update cooldown after commands to prevent stale values overwriting optimistic updates

---

## [1.1.1] - 2026-01-24

### Changed

- Polling interval set to 60 seconds
- Updated HomeAssistant mode names to match app behavior

---

## [1.1.0] - 2026-01-24

### Changed

- Upgraded to support breaking backend changes observed after the release of app version 3.14

---

## [1.0.0] - 2026-01-18

### Added

- Initial release
- Basic MQTT bridge functionality
- Home Assistant discovery integration
- Support for temperature and mode control

---

[1.2.0]: https://github.com/waterheater-dev/ha-thermowatt-heater/compare/1.1.1...1.2.0
[1.1.1]: https://github.com/waterheater-dev/ha-thermowatt-heater/compare/1.1.0...1.1.1
[1.1.0]: https://github.com/waterheater-dev/ha-thermowatt-heater/compare/1.0.0...1.1.0
[1.0.0]: https://github.com/waterheater-dev/ha-thermowatt-heater/releases/tag/1.0.0
