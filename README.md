<div align="center">

<img width="1207" height="781" alt="AION EMS Zeus Dashboard" src="https://github.com/user-attachments/assets/3b7b15d5-8ff1-416c-991e-357597be5deb" />

# ⚡ AION EMS Zeus

**Energy Management & Intelligence for Home Assistant**

*Monitor. Understand. Forecast. Optimize.*

An integrated energy management platform bringing together solar production, battery storage, household consumption, EV charging, heating, weather intelligence and energy optimization within Home Assistant.

[![Latest release](https://img.shields.io/github/v/release/showupch/AION-EMS-Zeus?label=stable%20release)](https://github.com/showupch/AION-EMS-Zeus/releases/latest)
[![GitHub stars](https://img.shields.io/github/stars/showupch/AION-EMS-Zeus?style=flat)](https://github.com/showupch/AION-EMS-Zeus/stargazers)
[![Issues](https://img.shields.io/github/issues/showupch/AION-EMS-Zeus)](https://github.com/showupch/AION-EMS-Zeus/issues)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue)](LICENSE)
![Research](https://img.shields.io/badge/research-active-blue)
![Experimental](https://img.shields.io/badge/research%20build-v16.0.741-orange)

**[Installation](#installation)** · **[Features](#what-zeus-does)** · **[Forecast Intelligence](#forecast-intelligence)** · **[Development Status](#development-status)** · **[Latest Release](https://github.com/showupch/AION-EMS-Zeus/releases/latest)**

</div>

---

## What is Zeus?

**AION EMS Zeus** is a custom Home Assistant integration designed to bring energy monitoring, management, analysis, forecasting and intelligent decision-support tools together in a unified platform.

Zeus is designed for modern residential energy systems combining:

- Photovoltaic installations.
- Home battery storage.
- Grid import and export.
- Electric vehicle charging.
- Heat pumps and domestic hot water.
- Smart switches and controllable electrical loads.
- Local weather stations and weather forecast providers.

Rather than simply displaying energy measurements, Zeus aims to help users understand how their energy system behaves, anticipate future energy availability and make better use of locally generated solar energy.

Zeus works with compatible entities exposed to Home Assistant, independently of specific hardware manufacturers. Available functionality depends on the configured devices, sensors, integrations and permissions.

Zeus is a community project and is **not an official Home Assistant Core integration**.

## What Zeus does

| Area | Functionality |
| --- | --- |
| ☀️ **Solar & energy flow** | Live PV production, household consumption, grid import/export and battery energy flows |
| 🔋 **Battery management** | State of charge, charging/discharging activity, energy history and battery projections |
| 🚗 **EV charging** | Charger activity, individual charger monitoring and energy management |
| 🔌 **Switch Hub** | Configurable electrical loads and solar surplus-based device management |
| 🌡️ **Heat pump** | Electrical and thermal measurements, consumption analysis and efficiency insights |
| 🚿 **Domestic hot water** | DHW monitoring and energy management with compatible entities |
| ⚡ **Grid management** | Import/export monitoring, energy balance and grid dependency analysis |
| 🏠 **Household consumption** | Live consumption, historical analysis and individual device insights |
| 📈 **Statistics & history** | Daily, weekly, monthly and yearly energy statistics |
| 🌦️ **Weather intelligence** | Weather forecasts, local weather station measurements and provider comparisons |
| ☀️ **Solar forecasting** | Weather-informed solar production forecasts and multi-array modelling |
| 🎯 **Energy planning** | Solar surplus windows, battery projections and device suitability analysis |
| 💰 **Energy finance** | Energy costs, tariffs, savings and energy-value analysis |
| 🧠 **Intelligence & diagnostics** | Energy observations, data-quality checks, forecast diagnostics and decision support |
| 🕒 **Activity timeline** | Recent energy system and device activity |
| 🖥️ **Dashboard & kiosk** | Unified energy monitoring interface and dedicated kiosk display |

Feature availability varies between stable and experimental releases and depends on the configured Home Assistant entities.

---

## Current Releases

| Version | Release status |
| --- | --- |
| **[v16.0.713](https://github.com/showupch/AION-EMS-Zeus/releases/tag/v16.0.713)** | 🟢 Public stable release — recommended |
| **v16.0.741 EXPERIMENTAL** | 🟠 Internal research and validation baseline |

Version **v16.0.713** is the current public stable release and is recommended for regular installations.

Version **v16.0.741 EXPERIMENTAL** represents the latest research development baseline and is currently undergoing real-world validation.

The next public experimental release is provisionally planned for **7 December 2026**, subject to successful runtime and stability checks.

[Download the latest stable release](https://github.com/showupch/AION-EMS-Zeus/releases/latest)

---

## Forecast Intelligence

Solar production forecasting is an important part of the Zeus energy management architecture.

Accurate forecasts can support better decisions about battery charging, EV charging, heating, domestic hot water and the use of available solar surplus.

Zeus is developing a multi-engine forecasting architecture that allows different forecasting approaches to be evaluated independently.

### Forecast engines

The current experimental research architecture includes five forecast engines:

| Engine | Description | Role |
| --- | --- | --- |
| **Forecast V2** | Existing operational solar production forecast | Production |
| **V3 Meteo 1** | Physical solar forecasting using the first meteorological data source | Experimental |
| **V3 Meteo 2** | Physical solar forecasting using the second meteorological data source | Experimental |
| **Adaptive V5** | Guarded multi-provider adaptive forecasting with conservative fallback strategies | Experimental |
| **Intelligent Physical V2** | Advanced physical PV modelling using radiation, array geometry and thermal weather conditions | Experimental |

All experimental engines remain independent of operational device-control decisions.

### Weather provider architecture

Zeus is designed around a flexible meteorological data architecture rather than relying exclusively on one national or international weather service.

The research architecture uses the following generic provider designations:

- **Meteo 1** — First meteorological data source.
- **Meteo 2** — Second meteorological data source.
- **Local Weather Station** — Optional measured environmental conditions.

Users may have different weather providers depending on their geographical location, country and available Home Assistant integrations.

Depending on provider capabilities, Zeus can use:

- Global horizontal solar irradiance.
- Cloud coverage.
- Sunshine duration.
- Outdoor temperature.
- Wind speed.
- Precipitation.
- Weather conditions.

Provider compatibility depends on the available forecast fields, units, timestamp conventions and integration support.

Two integrations using the same underlying weather data are not treated as independent meteorological evidence.

### Multi-array photovoltaic modelling

Real photovoltaic installations are rarely identical.

Zeus is developing physical solar forecasting that considers individual PV array characteristics, including:

- Installed PV capacity.
- Array orientation and azimuth.
- Panel inclination.
- Solar position and elevation.
- Direct and diffuse solar radiation.
- Plane-of-array irradiance.
- Ambient temperature.
- Wind speed.
- Estimated module temperature.
- Individual array performance.

This architecture supports the investigation of installations with multiple roof orientations and different PV array configurations.

---

## Forecast Research Lab

The experimental Forecast Research Lab provides a dedicated environment for analysing and validating solar forecasting performance.

Its purpose is to determine whether more advanced forecasting methods can deliver measurable improvements over the existing production forecast.

### Research capabilities

| Research module | Purpose |
| --- | --- |
| **Historical evidence inventory** | Identify available measurements and eligible forecast comparisons |
| **Weather regime classification** | Analyse clear-sky, partly cloudy, overcast, fog and twilight conditions |
| **Provider accuracy analysis** | Compare independent weather forecasts against measured solar radiation |
| **Adaptive provider weighting** | Investigate evidence-based weather provider weighting |
| **Physical calibration** | Evaluate individual PV array performance against comparable physical predictions |
| **Raw DC forecasting** | Archive geometry-tagged hourly DC production predictions |
| **Kalman bias estimation** | Investigate experimental estimation of systematic forecast errors |
| **Forecast uncertainty** | Analyse provider disagreement and forecast scenario ranges |
| **Forward validation** | Compare forecasts captured before the target day against actual solar production |

### Persistent research archives

Zeus maintains dedicated research archives for:

- Hourly weather forecasts.
- Local solar irradiance measurements.
- Weather provider forecast errors.
- Daily solar production forecasts.
- Actual daily solar production.
- Individual PV array DC measurements.
- Raw DC forecast predictions.
- Matched forecast-to-measurement comparisons.

Historical evidence is preserved across normal Home Assistant restarts and integration upgrades, subject to the configured archive retention policies.

Forecast revisions are not treated as independent validation samples.

Missing historical forecasts are not reconstructed and presented as genuine prospective predictions.

### Forecast accuracy metrics

Experimental forecasting performance is evaluated using established statistical metrics:

| Metric | Description |
| --- | --- |
| **MAE** | Mean Absolute Error |
| **RMSE** | Root Mean Square Error |
| **Bias** | Systematic overprediction or underprediction |
| **Skill Score** | Forecast performance relative to the production V2 reference |
| **Matched Days** | Number of eligible daily forecast comparisons |
| **Common Evaluation Days** | Identical dates available for comparing multiple forecast engines |

Provider scenario ranges are not statistical confidence or prediction intervals.

A forecast must be evaluated against real measurements before its accuracy can be established.

---

## Intelligent Energy Management

The long-term objective of Zeus is to connect reliable energy forecasting with practical household energy management.

This includes investigating smarter decisions about:

- When to charge a home battery.
- When solar surplus may become available.
- When to charge an electric vehicle.
- When to operate a heat pump.
- When to heat domestic hot water.
- When to activate flexible electrical loads.
- How to reduce unnecessary grid imports.
- How to improve the utilization of locally generated solar energy.
- How to reduce energy costs without compromising household comfort.

The objective is not simply to introduce more algorithms, but to establish whether intelligent energy management can provide measurable benefits under real operating conditions.

Experimental research outputs are not automatically applied to production controls.

---

## Development Status

### Real-world validation — November / December 2026

Following extensive development, testing and optimization, the experimental research infrastructure has been completed for the current observation phase.

On **30 November 2026**, development was temporarily frozen at **v16.0.741 EXPERIMENTAL** to allow uninterrupted collection of real-world evidence.

The initial observation period is planned for 30 days.

During this period, Zeus will collect and evaluate:

- Actual daily solar production.
- Independent meteorological forecasts.
- Local measured solar radiation.
- Individual PV array measurements.
- Forecast errors and systematic bias.
- Weather regime performance.
- Comparative forecasting accuracy.
- Long-term system stability.

Further development will be driven by measured evidence rather than assumptions.

### Research roadmap

| Date | Milestone |
| --- | --- |
| 30 November 2026 | Experimental development freeze |
| 1–6 December 2026 | Internal stability and evidence collection |
| 7 December 2026 | Target public experimental release |
| 14 December 2026 | Preliminary weather provider evaluation |
| 30 December 2026 | Initial 30-day research review |

All future release and evaluation dates are provisional and depend on successful testing and sufficient eligible measurements.

### Research validation requirements

The initial research evaluation gates include:

| Research area | Initial evidence requirement |
| --- | --- |
| Weather provider evaluation | 50 matched daylight hours across at least 10 distinct days |
| Weather regime evaluation | At least 20 eligible hours for a specific regime |
| Physical calibration | Comparable raw DC forecasts and verified measurement evidence |
| Kalman bias estimation | At least 50 eligible observations across 10 distinct days |
| Daily forecast validation | At least 30 eligible paired evaluation days |

Meeting these initial requirements does not automatically establish statistical significance or authorize production deployment.

### Why real-world validation matters

More sophisticated algorithms do not automatically mean better forecasts.

Early experimental comparisons have demonstrated that the existing operational Forecast V2 can outperform more advanced physical forecasting models under certain weather conditions.

This is precisely why Zeus maintains independent forecast engines and evaluates their performance against real measurements before considering production integration.

The long-term objective is to understand which forecasting methods perform best under different weather conditions, geographical locations, seasons and photovoltaic installation configurations.

### Experimental safety policy

All experimental forecast engines operate in **read-only shadow mode**.

- Automatic learning is disabled.
- Automatic calibration is disabled.
- Experimental device control is disabled.
- Experimental production application is disabled.
- Forecast accuracy validation remains pending.
- Existing operational forecast logic remains protected.

Experimental forecasts must demonstrate consistent, measurable improvements before production integration is considered.

---

## Installation

### HACS (recommended)

1. Install **HACS** in Home Assistant if you have not already.
2. Open **HACS** and search for **AION EMS Zeus**.
3. Install the integration from its repository.
4. Restart Home Assistant.
5. Go to **Settings → Devices & services → Add integration**.
6. Search for **AION EMS Zeus**.
7. Complete the configuration flow and map the relevant Home Assistant entities.

If the integration does not appear in HACS, add this repository as a **custom repository** of category **Integration**:

```text
https://github.com/showupch/AION-EMS-Zeus
```

Then search for Zeus again.

See [HACS setup notes](HACS_SETUP.md) for additional installation details.

### Manual installation

Download the `aion_ems_zeus.zip` asset from the [latest stable release](https://github.com/showupch/AION-EMS-Zeus/releases/latest).

Extract the integration into the correct Home Assistant configuration location:

```text
config/
└── custom_components/
    └── aion_ems_zeus/
        ├── __init__.py
        ├── manifest.json
        └── ...
```

Restart Home Assistant and add **AION EMS Zeus** under **Settings → Devices & services**.

**Important:** Use the uploaded release ZIP. GitHub's automatically generated source code archives are not the HACS installation asset.

Avoid mixing files from different releases.

Experimental builds should only be installed when explicitly made available for testing.

---

## Getting started

After installation:

1. **Map your source entities** for solar production, household consumption, grid import/export and any battery, EV charger or heat pump devices.
2. **Check measurement units.** Live power is typically W or kW; accumulated energy is Wh or kWh.
3. **Verify energy accounting** against the Home Assistant Energy dashboard using identical time periods.
4. **Configure compatible weather entities** where supported by your installed version.
5. **Explore the Zeus dashboard** and review available diagnostics.
6. **Enable optional management features deliberately**, verifying their required sensors, permissions and operating limits.

> **Self-consumption and self-sufficiency are different metrics.** Solar self-consumption measures how much generated solar energy stays on site. Self-sufficiency measures how much household demand is supplied without grid imports. Battery flows and sensor selection can affect the accounting.

### Data quality matters

The quality of Zeus calculations depends on the quality of the underlying Home Assistant measurements.

Correct entity mappings, consistent units, valid timestamps and accurate energy accounting are essential.

Always verify unexpected values against their original Home Assistant sensor readings.

---

## Stable versus experimental releases

### 🟢 Stable — v16.0.713

The public stable release remains the recommended version for regular installations.

Forecast V2 remains the operational production forecast engine.

Experimental forecast candidates are not automatically authorized to control devices or replace production forecasting.

**[Download v16.0.713](https://github.com/showupch/AION-EMS-Zeus/releases/tag/v16.0.713)**

### 🟠 Experimental — v16.0.741

The experimental research baseline introduces additional research infrastructure, physical forecasting, adaptive forecasting, weather provider evaluation, persistent evidence archives and independent forward validation capabilities.

This version is currently undergoing internal real-world testing.

Experimental functionality should not be interpreted as a guarantee of improved forecasting accuracy, energy savings or production readiness.

Public experimental availability will be announced following successful stability checks.

For available downloads and release information, see [GitHub Releases](https://github.com/showupch/AION-EMS-Zeus/releases).

---

## Safety and scope

- Zeus depends on Home Assistant sensor data and the quality of entity mappings.
- Forecasts, monitoring and recommendations do not guarantee energy savings or forecast accuracy.
- Device-control capabilities must respect existing Home Assistant permissions and equipment safety constraints.
- Keep manual control available.
- Verify critical loads, battery limits and electrical equipment settings independently.
- Back up Home Assistant before significant upgrades or configuration changes.
- Experimental forecasting engines are not authorized to control devices or modify production forecasts.

---

## Troubleshooting and support

If Zeus values differ from Home Assistant Energy, compare the same date and time range.

Check the mapped entities for:

- PV production and household consumption.
- Grid import and export.
- Battery charging and discharging.
- Power-versus-energy units.
- Energy counter resets.
- Missing or unavailable sensor readings.
- Weather forecast availability.
- Timestamp and timezone consistency.

When opening an issue, please include:

- AION EMS Zeus version.
- Home Assistant version.
- Description of the problem.
- Relevant sensor entity IDs and readings.
- Relevant logs or screenshots.
- Steps to reproduce the issue.

Redact tokens, coordinates, personal details and private network information before sharing diagnostics.

**[Open an issue](https://github.com/showupch/AION-EMS-Zeus/issues/new)** · **[Browse issues](https://github.com/showupch/AION-EMS-Zeus/issues)** · **[View releases](https://github.com/showupch/AION-EMS-Zeus/releases)**

---

## Contributing

AION EMS Zeus is a community-driven project.

Contributions are welcome, including:

- Bug reports.
- Reproducible testing examples.
- Translation corrections.
- Hardware compatibility feedback.
- Weather provider compatibility feedback.
- Energy management feature suggestions.
- Forecast validation observations.

Testing across different countries, climates, photovoltaic configurations and energy systems can provide valuable insights into the future development of Zeus.

Please keep reports focused and include sufficient evidence to distinguish incorrect sensor inputs from calculation or display issues.

If you find AION EMS Zeus useful, consider giving the repository a ⭐ on GitHub to support its continued development.

---

## Project philosophy

**More sophisticated algorithms do not automatically mean better results.**

AION EMS Zeus follows an evidence-driven development approach:

**Measure → Understand → Forecast → Validate → Optimize**

Our objective is to build an intelligent energy management platform whose decisions are supported by real-world measurements rather than assumptions.

The next phase of AION EMS Zeus is not about adding more intelligence. It is about proving that the intelligence we have developed actually works.

---

## License

Released under the [MIT License](LICENSE).

---

<div align="center">

# ⚡ AION EMS Zeus

**Energy Management. Physical Modelling. Adaptive Intelligence.**

*Built for the Home Assistant energy community.*

**Monitor today. Understand tomorrow. Optimize with evidence.**

![Stable](https://img.shields.io/badge/stable-v16.0.713-brightgreen)
![Research](https://img.shields.io/badge/research-v16.0.741-orange)
![Validation](https://img.shields.io/badge/validation-in%20progress-blue)

[Repository](https://github.com/showupch/AION-EMS-Zeus) · [Stable releases](https://github.com/showupch/AION-EMS-Zeus/releases) · [Issues & feedback](https://github.com/showupch/AION-EMS-Zeus/issues)

</div>
