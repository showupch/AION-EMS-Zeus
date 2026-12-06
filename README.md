<div align="center">

<img width="1207" height="781" alt="AION EMS Zeus Dashboard" src="https://github.com/user-attachments/assets/3b7b15d5-8ff1-416c-991e-357597be5deb" />

# ⚡ AION EMS Zeus

**Energy Management & Intelligence for Home Assistant**

*Monitor. Understand. Forecast. Optimize. Learn.*

An integrated energy management platform bringing together solar production, battery storage, household consumption, EV charging, heating, weather intelligence, adaptive forecasting and energy optimization within Home Assistant.

[![Latest release](https://img.shields.io/github/v/release/showupch/AION-EMS-Zeus?label=stable%20release)](https://github.com/showupch/AION-EMS-Zeus/releases/latest)
[![GitHub stars](https://img.shields.io/github/stars/showupch/AION-EMS-Zeus?style=flat)](https://github.com/showupch/AION-EMS-Zeus/stargazers)
[![Issues](https://img.shields.io/github/issues/showupch/AION-EMS-Zeus)](https://github.com/showupch/AION-EMS-Zeus/issues)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue)](LICENSE)
![Research](https://img.shields.io/badge/research-active-blue)
![Adaptive Learning](https://img.shields.io/badge/adaptive%20learning-active-blue)
![Forecast Authority](https://img.shields.io/badge/forecast%20authority-V2-brightgreen)

**[Installation](#installation)** · **[Features](#what-zeus-does)** · **[Forecast Intelligence](#forecast-intelligence)** · **[Development Status](#development-status)** · **[Latest Release](https://github.com/showupch/AION-EMS-Zeus/releases/latest)**

</div>

---

## What is Zeus?

**AION EMS Zeus** is a free, open-source Home Assistant integration designed to bring energy monitoring, management, analysis, forecasting, adaptive learning and intelligent decision-support tools together in a unified platform.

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

**Observe → Learn → Predict → Recommend → Verify → Improve**

> **If Zeus doesn't know it, Zeus shouldn't invent it.**

Zeus is an independent community project and is not an official Home Assistant Core integration.

## What Zeus does

| Area | Functionality |
| --- | --- |
| ☀️ **Solar & energy flow** | Live PV production, household consumption, grid import/export and battery energy flows |
| 🔋 **Battery management** | State of charge, charging/discharging activity, energy history, battery projections and planning verification |
| 🚗 **EV charging** | Charger activity, individual charger monitoring and energy management |
| 🔌 **Switch Hub** | Configurable electrical loads and solar surplus-based device management |
| 🌡️ **Heat pump** | Electrical and thermal measurements, consumption analysis, COP and efficiency insights |
| 🚿 **Domestic hot water** | DHW monitoring and energy management with compatible entities |
| ⚡ **Grid management** | Import/export monitoring, energy balance and grid dependency analysis |
| 🏠 **Household consumption** | Live consumption, historical analysis and demand forecasting |
| 📈 **Statistics V2** | Daily, weekly, monthly and yearly energy statistics |
| 🌦️ **Weather intelligence** | Weather forecasts, solar irradiance, local weather station measurements and provider analysis |
| ☀️ **Solar forecasting** | Weather-informed solar production forecasts and multi-array modelling |
| 📊 **Forecast versus Reality** | Historical comparison of predicted and measured energy performance |
| 🧠 **Adaptive forecast learning** | Evidence collection, historical evaluation and prospective shadow validation |
| 🎯 **Energy planning** | Solar surplus windows, battery projections and device suitability analysis |
| 💰 **Energy finance** | Energy costs, tariffs, savings and energy-value analysis |
| 🧠 **Energy Intelligence** | Energy observations, data-quality checks, learning diagnostics and decision support |
| 🤖 **Zeus Copilot** | Intelligent assistance, energy insights and evidence-based explanations |
| 🕒 **Activity timeline** | Recent energy system and device activity |
| 🖥️ **Command Center & kiosk** | Unified energy monitoring, dedicated kiosk display and individual PV DC array visualization |

Feature availability depends on the configured Home Assistant entities and equipment.

---

## Current Releases

| Version | Release status |
| --- | --- |
| **[v16.1.0](https://github.com/showupch/AION-EMS-Zeus/releases/tag/v16.1.0)** | 🟢 Current public stable release — recommended |
| **v16.0.716** | Previous public stable release |
| **RC4.4** | Final independently verified development checkpoint for v16.1.0 |

### ⚡ v16.1.0 — Next Generation Forecast Intelligence

**Released: 6 December 2026**

Version 16.1.0 introduces a new integrated Forecast experience, adaptive forecast learning infrastructure, historical measurement qualification, improved forecast verification and enhanced Energy Intelligence.

The release successfully completed comprehensive independent verification and production installation acceptance.

Forecast V2 remains the official operating forecast while adaptive forecasting collects and evaluates real-world evidence.

[Download the latest stable release](https://github.com/showupch/AION-EMS-Zeus/releases/latest)

---

## Forecast Intelligence

Solar production forecasting is an important part of the Zeus energy management architecture.

Reliable forecasts can support better decisions about battery charging, EV charging, heating, domestic hot water and the use of available solar surplus.

### Integrated Forecast interface

Introduced in v16.1.0, the new Forecast interface combines:

- Seven-day solar production forecasting.
- Weather information and solar irradiance.
- Home consumption forecasting.
- Forecast versus Reality analysis.
- Historical forecast accuracy evaluation.
- Adaptive learning progression.
- Evidence availability and validation status.
- Weather provider attribution.
- Multi-array photovoltaic configurations.

The interface provides a unified view of expected production, measured performance and forecast learning.

### Forecast engines

Zeus maintains a multi-engine forecasting research architecture that allows different forecasting approaches to be evaluated independently.

| Engine | Description | Role |
| --- | --- | --- |
| **Forecast V2** | Existing operational solar production forecast | Production |
| **V3 Meteo 1** | Physical solar forecasting using the first meteorological data source | Research |
| **V3 Meteo 2** | Physical solar forecasting using the second meteorological data source | Research |
| **Adaptive V5** | Guarded multi-provider adaptive forecasting with conservative fallback strategies | Research |
| **Intelligent Physical V2** | Advanced physical PV modelling using radiation, array geometry and thermal weather conditions | Research |

The research engines are not automatically authorized to replace Forecast V2 or control electrical equipment.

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

Zeus supports research into physical solar forecasting that considers individual PV array characteristics, including:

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

This architecture supports installations with multiple roof orientations and different PV array configurations.

---

## Adaptive Forecast Learning

### Zeus is learning

Every photovoltaic installation has individual characteristics.

Geographical location, array orientation, weather, shading, temperature and equipment performance can influence actual solar production.

Zeus collects and evaluates real-world evidence to develop a better understanding of each installation.

The adaptive learning architecture includes:

- Persistent forecast evidence.
- Frozen pre-day predictions.
- Verified Home Assistant Recorder measurements.
- Historical forecast evaluation.
- Prospective shadow forecast validation.
- Measurement provenance and evidence qualification.
- Duplicate prevention.
- Transaction-protected persistence.
- Conservative fallback strategies.
- Protected forecast authority.

### Learning and promotion requirements

Adaptive forecast promotion is governed by strict validation and authority safeguards.

| Requirement | Minimum evidence |
| --- | --- |
| Paired learning days | 21 qualified days |
| Prospective scored days | 7 qualified days |
| Measurement evidence | Valid and qualified |
| Forecast evidence | Eligible and captured before the evaluated period |
| Promotion safeguards | All applicable checks must pass |
| Operational reference | Forecast V2 |

Meeting the minimum day counts does not automatically authorize promotion.

Calendar days without sufficient measurement or forecast evidence do not count as qualified learning days.

**Forecast V2 remains the official operating forecast.**

Adaptive learning and shadow evaluation do not automatically change battery strategies, device controls or existing automation authority.

Improved adaptive forecast accuracy must be demonstrated through real-world validation.

---

## Forecast Research Lab

The Forecast Research Lab provides an administrator-only environment for analysing and validating solar forecasting performance.

Its purpose is to determine whether more advanced forecasting methods can deliver measurable improvements over the existing production forecast.

The public Forecast interface presents operational forecasting and learning diagnostics, while detailed research functionality remains isolated from ordinary device-control decisions.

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

Research capabilities do not imply authorization for automatic production deployment.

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

Historical evidence is preserved across normal Home Assistant restarts and integration upgrades, subject to configured archive retention policies.

Forecast revisions are not treated as independent validation samples.

Missing historical forecasts are not reconstructed and presented as genuine prospective predictions.

### Forecast accuracy metrics

Forecasting performance is evaluated using established statistical metrics:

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

## Measurement Integrity

Zeus follows an evidence-driven approach to energy measurements and historical analysis.

Version 16.1.0 introduces comprehensive measurement qualification across historical energy comparisons and forecast diagnostics.

### Measurement principles

- Missing measurements are not treated as genuine zero readings.
- Valid measured zeros are preserved.
- Invalid or unavailable measurements are withheld from comparisons.
- Historical comparisons require sufficient measurement provenance.
- Forecast errors require both valid forecast and actual measurement operands.
- Unavailable accuracy is not displayed as 0%.
- Ambiguous legacy records remain stored but may be excluded from diagnostic comparisons.
- Incomplete Recorder source sets cannot qualify as complete measurement evidence.

### Example

| Forecast | Actual measurement | Forecast error |
| --- | --- | --- |
| 10 kWh | 8 kWh | −2 kWh |
| 10 kWh | Confirmed 0 kWh | −10 kWh |
| 10 kWh | Unavailable | Unavailable |
| Unavailable | 8 kWh | Unavailable |

Existing historical records and learning archives are preserved.

The objective is not to maximize the number of available comparisons, but to ensure that the comparisons Zeus presents are supported by evidence.

---

## Energy Intelligence

Energy Intelligence brings together observations, diagnostics, forecast evidence and learning progression.

Depending on the available measurements and configuration, Zeus can provide insights into:

- Solar production and consumption patterns.
- Energy balance.
- Forecast performance.
- Historical measurement availability.
- Adaptive learning progression.
- Battery planning.
- Energy efficiency.
- Data-quality issues.
- Potential optimization opportunities.

Zeus Copilot provides intelligent assistance and explanations based on available system information.

Recommendations and diagnostic results remain subject to measurement quality and evidence availability.

---

## Statistics V2

The Energy Analytics Center provides historical analysis across the connected energy system.

Available functionality includes:

- Solar production and household consumption comparisons.
- Grid import and export.
- Battery charging and discharging.
- Daily, weekly, monthly and yearly energy statistics.
- Heating and DHW thermal energy.
- Heat pump electrical consumption.
- COP and compressor performance.
- Energy costs and savings estimates.
- Forecast accuracy and historical comparisons.

Historical analysis uses Home Assistant measurements and Recorder data where applicable.

---

## Command Center & Kiosk

The Zeus Command Center provides a unified visualization of the home's energy ecosystem.

- Live solar production.
- Individual PV array DC power.
- Total PV DC power.
- Household consumption.
- Grid import and export.
- Battery status.
- EV charging.
- Active flexible loads.
- Weather and forecast information.
- Energy activity timeline.

Version 16.1.0 includes dynamic PV DC array visualization with internal scrolling for larger array configurations.

The kiosk interface was independently verified at:

| Resolution | Verification |
| --- | --- |
| 1280 × 720 | Passed |
| 1920 × 1080 | Passed |

Configurations with three and twelve PV arrays were tested, including live updates, mixed measurement units, unavailable sensors and genuine zero readings.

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

## Engineering & Independent Verification

AION EMS Zeus v16.1.0 underwent comprehensive independent verification using OpenAI Codex, together with production installation testing.

### Final release verification

| Verification area | Result |
| --- | --- |
| Python regression | 544 passed |
| Python subtests | 51 passed |
| Frontend regression | 20 passed |
| Isolated backend cases | 10 passed |
| Upgrade paths | 5 passed |
| Home Assistant Core 2026.12.0 | Passed |
| Fresh installation | Passed |
| Restart and reload | Passed |
| Administrator access | Passed |
| Recorder measurement qualification | Passed |
| MWh normalization | Passed |
| Historical data preservation | Passed |
| SQLite concurrency | Passed |
| Forecast authority safeguards | Passed |
| Adaptive promotion safeguards | Passed |
| Package integrity | 254 members verified |
| Production installation acceptance | Passed |

The final independently verified development checkpoint was RC4.4.

### Database performance

The populated Forecast Lab benchmark included:

- 1,200 forecast archive captures.
- 403,200 historical weather records.

| Metric | Final benchmark |
| --- | --- |
| Cached publication median | 0.007 ms |
| Cached publication p95 | 0.008 ms |
| Cached publication maximum | 0.053 ms |
| Performance acceptance limit | 50 ms |
| Native Recorder query median | 4.120 ms |
| Native Recorder query maximum | 6.229 ms |

SQLite contention testing verified committed reads, duplicate prevention, bounded lock handling and recovery without evidence loss.

These results describe controlled verification workloads and are not guaranteed performance figures for every Home Assistant installation.

---

## Development Status

### Public stable observation phase — December 2026 / January 2027

Following extensive development, testing and independent verification, AION EMS Zeus v16.1.0 was publicly released on **6 December 2026**.

Version 16.1.0 is the protected public stable baseline for the current observation phase.

The initial observation period is planned for approximately 30 days.

During this period, Zeus will collect and evaluate:

- Actual daily solar production.
- Independent meteorological forecasts.
- Local measured solar radiation.
- Individual PV array measurements.
- Forecast errors and systematic bias.
- Weather regime performance.
- Comparative forecasting accuracy.
- Adaptive learning progression.
- Long-term system stability.

Development during this phase will focus on genuine defects and measured evidence rather than unnecessary changes.

### Observation roadmap

| Date | Milestone |
| --- | --- |
| 6 December 2026 | Public stable release v16.1.0 |
| 7 December 2026 | Initial overnight production review |
| 13 December 2026 | First weekly observation review |
| 20 December 2026 | Two-week learning review |
| 27 December 2026 | Three-week learning review |
| 5 January 2027 | Initial 30-day observation review |

All evaluation dates are provisional and depend on sufficient eligible measurements.

### Research validation requirements

The research architecture uses evidence requirements appropriate to each evaluation area.

| Research area | Initial evidence requirement |
| --- | --- |
| Weather provider evaluation | 50 matched daylight hours across at least 10 distinct days |
| Weather regime evaluation | At least 20 eligible hours for a specific regime |
| Physical calibration | Comparable raw DC forecasts and verified measurement evidence |
| Kalman bias estimation | At least 50 eligible observations across 10 distinct days |
| Extended daily forecast research | At least 30 eligible paired evaluation days |

These research evaluation targets are separate from the minimum adaptive promotion requirements.

Meeting initial evidence requirements does not automatically establish statistical significance or authorize production deployment.

### Why real-world validation matters

More sophisticated algorithms do not automatically mean better forecasts.

Early experimental comparisons demonstrated that the existing operational Forecast V2 can outperform more advanced physical forecasting models under certain weather conditions.

This is precisely why Zeus maintains independent forecast engines and evaluates their performance against real measurements before considering production integration.

The long-term objective is to understand which forecasting methods perform best under different weather conditions, geographical locations, seasons and photovoltaic installation configurations.

### Forecast safety policy

| Capability | Current status |
| --- | --- |
| Operational Forecast V2 | Active |
| Adaptive evidence collection | Available and active when enabled |
| Historical forecast evaluation | Available |
| Prospective shadow validation | Available |
| Adaptive production promotion | Protected by validation and authority safeguards |
| Experimental device control | Not authorized |
| Experimental production forecast replacement | Not authorized by default |
| Improved adaptive accuracy | Under real-world evaluation |

---

## Installation

### HACS (recommended)

**AION EMS Zeus is available through the HACS default catalog.**

[![Open your Home Assistant instance and open a repository inside the Home Assistant Community Store.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?repository=AION-EMS-Zeus&category=Integration&owner=showupch)

1. Install **HACS** in Home Assistant if you have not already.
2. Open **HACS** and search for **AION EMS Zeus**.
3. Install the integration.
4. Restart Home Assistant.
5. Go to **Settings → Devices & services → Add integration**.
6. Search for **AION EMS Zeus**.
7. Complete the configuration flow and map the relevant Home Assistant entities.

If the integration does not appear in HACS, add this repository as a custom repository of category **Integration**:

https://github.com/showupch/AION-EMS-Zeus

Then search for Zeus again.

See [HACS setup notes](HACS_SETUP.md) for additional installation details.

### Updating an existing installation

1. Back up Home Assistant.
2. Open HACS.
3. Update AION EMS Zeus to the latest stable version.
4. Restart Home Assistant.
5. Verify the Zeus dashboard and configured energy inputs.

Existing configuration entries, entity mappings and learning history are preserved during normal upgrades.

No database reset is required.

### Manual installation

Download the `aion_ems_zeus.zip` asset from the [latest stable release](https://github.com/showupch/AION-EMS-Zeus/releases/latest).

Extract the integration into:

`/config/custom_components/aion_ems_zeus/`

The integration directory must contain `manifest.json`, `__init__.py` and the remaining integration files.

Restart Home Assistant and add **AION EMS Zeus** under **Settings → Devices & services**.

**Important:**

- Use the uploaded release ZIP.
- GitHub's automatically generated source code archives are not the HACS installation asset.
- Avoid mixing files from different releases.
- Preserve existing configuration and learning stores.
- Experimental builds should only be installed when explicitly made available for testing.

---

## Getting started

After installation:

1. **Map your source entities** for solar production, household consumption, grid import/export and any battery, EV charger or heat pump devices.
2. **Check measurement units.** Live power is typically W or kW; accumulated energy may be Wh, kWh or MWh.
3. **Verify energy accounting** against the Home Assistant Energy dashboard using identical time periods.
4. **Configure compatible weather entities** where supported.
5. **Configure your PV installation geometry**, including individual arrays where applicable.
6. **Explore the Forecast interface** and available Energy Intelligence diagnostics.
7. **Enable optional learning and management features deliberately**, verifying their required sensors, permissions and operating limits.
8. Allow Zeus to collect sufficient real-world evidence before evaluating adaptive forecast performance.

> **Self-consumption and self-sufficiency are different metrics.** Solar self-consumption measures how much generated solar energy stays on site. Self-sufficiency measures how much household demand is supplied without grid imports. Battery flows and sensor selection can affect the accounting.

### Data quality matters

The quality of Zeus calculations depends on the quality of the underlying Home Assistant measurements.

Correct entity mappings, consistent units, valid timestamps and accurate energy accounting are essential.

Always verify unexpected values against their original Home Assistant sensor readings.

---

## Stable versus research functionality

### 🟢 Stable — v16.1.0

The public stable release is recommended for regular installations.

It includes the integrated Forecast interface, adaptive learning infrastructure, qualified historical comparisons and protected research functionality.

Forecast V2 remains the operational production forecast engine.

**[Download v16.1.0](https://github.com/showupch/AION-EMS-Zeus/releases/tag/v16.1.0)**

### 🔬 Forecast research

Research functionality evaluates alternative forecasting approaches using historical and prospective evidence.

Research functionality should not be interpreted as a guarantee of improved forecasting accuracy, energy savings or production readiness.

The availability of research infrastructure within a stable release does not mean that experimental forecast engines have been promoted to production authority.

For available downloads and release information, see [GitHub Releases](https://github.com/showupch/AION-EMS-Zeus/releases).

---

## Safety and scope

- Zeus depends on Home Assistant sensor data and the quality of entity mappings.
- Forecasts, monitoring and recommendations do not guarantee energy savings or forecast accuracy.
- Device-control capabilities must respect existing Home Assistant permissions and equipment safety constraints.
- Keep manual control available.
- Verify critical loads, battery limits and electrical equipment settings independently.
- Back up Home Assistant before significant upgrades or configuration changes.
- Research forecast engines are not automatically authorized to control devices.
- Adaptive promotion safeguards must remain enforced.
- Missing or insufficient measurement evidence must not be treated as confirmed energy production or consumption.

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
- Recorder history availability.
- Measurement evidence qualification.

If historical forecast comparisons are unavailable, verify that sufficient valid forecast and measurement evidence exists.

Unavailable comparisons do not necessarily indicate a system defect.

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
- Real-world learning and stability feedback.

Testing across different countries, climates, photovoltaic configurations and energy systems can provide valuable insights into the future development of Zeus.

Please keep reports focused and include sufficient evidence to distinguish incorrect sensor inputs from calculation or display issues.

If you find AION EMS Zeus useful, consider giving the repository a ⭐ on GitHub to support its continued development.

---

## Community & Resources

- [Official Website](https://aion-ems.ch/)
- [Setup Guide](https://aion-ems.ch/setup-guide/)
- [Home Assistant Community](https://community.home-assistant.io/t/aion-ems-zeus-energy-management-intelligence-for-home-assistant/1021982)
- [GitHub Releases](https://github.com/showupch/AION-EMS-Zeus/releases)
- [Issues & Feedback](https://github.com/showupch/AION-EMS-Zeus/issues)

A special thank-you to Colm, Martin, Kaspar and the entire Zeus community for your continued testing, feedback and real-world installation experience.

---

## Project philosophy

**More sophisticated algorithms do not automatically mean better results.**

AION EMS Zeus follows an evidence-driven development approach:

**Observe → Learn → Predict → Recommend → Verify → Improve**

> **If Zeus doesn't know it, Zeus shouldn't invent it.**

Our objective is to build an intelligent energy management platform whose decisions are supported by real-world measurements rather than assumptions.

Version 16.1.0 establishes the foundation for the next generation of adaptive forecast intelligence.

The next phase is not about adding more intelligence. It is about proving that the intelligence we have developed actually works.

**AION — Adaptive Intelligence & Optimization Network**

---

## License

Released under the [MIT License](LICENSE).

Free and open-source.

Independent community project; not officially affiliated with Home Assistant or Nabu Casa.

---

<div align="center">

# ⚡ AION EMS Zeus

**Next Generation Forecast Intelligence**

**Energy Management. Physical Modelling. Adaptive Intelligence.**

*Built for the Home Assistant energy community.*

**Monitor today. Understand tomorrow. Optimize with evidence.**

![Stable](https://img.shields.io/badge/stable-v16.1.0-brightgreen)
![Learning](https://img.shields.io/badge/adaptive%20learning-active-blue)
![Authority](https://img.shields.io/badge/production%20forecast-V2-brightgreen)
![Verification](https://img.shields.io/badge/verification-passed-brightgreen)
![Validation](https://img.shields.io/badge/real--world%20validation-in%20progress-blue)

[Repository](https://github.com/showupch/AION-EMS-Zeus) · [Stable releases](https://github.com/showupch/AION-EMS-Zeus/releases) · [Issues & feedback](https://github.com/showupch/AION-EMS-Zeus/issues)

**VT — 6 December 2026**

</div>
