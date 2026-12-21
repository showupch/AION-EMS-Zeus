<div align="center">

<img width="1207" height="781" alt="AION EMS Zeus Dashboard" src="https://github.com/user-attachments/assets/3b7b15d5-8ff1-416c-991e-357597be5deb" />

# ⚡ AION EMS Zeus

**Energy Management & Intelligence for Home Assistant**

*Monitor. Understand. Forecast. Optimize. Learn.*

An integrated energy management platform bringing together solar production, battery storage, household consumption, EV charging, heat pumps, optional natural gas monitoring, financial intelligence, weather intelligence, adaptive forecasting and energy optimization within Home Assistant.

[![Latest release](https://img.shields.io/github/v/release/showupch/AION-EMS-Zeus?label=stable%20release)](https://github.com/showupch/AION-EMS-Zeus/releases/latest)
[![GitHub stars](https://img.shields.io/github/stars/showupch/AION-EMS-Zeus?style=flat)](https://github.com/showupch/AION-EMS-Zeus/stargazers)
[![Issues](https://img.shields.io/github/issues/showupch/AION-EMS-Zeus)](https://github.com/showupch/AION-EMS-Zeus/issues)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue)](LICENSE)
![Research](https://img.shields.io/badge/research-active-blue)
![Adaptive Learning](https://img.shields.io/badge/adaptive%20learning-supported-blue)

**[Installation](#installation)** · **[Features](#what-zeus-does)** · **[Gas Monitoring](#gas-monitoring)** · **[Finance Intelligence](#finance-intelligence)** · **[Forecast Intelligence](#forecast-intelligence)** · **[Energy Flow](#energy-flow--responsive-layouts)** · **[Latest Release](https://github.com/showupch/AION-EMS-Zeus/releases/latest)**

</div>

---

## What is Zeus?

**AION EMS Zeus** is a free, open-source Home Assistant integration designed to bring energy monitoring, management, financial analysis, forecasting, adaptive learning and intelligent decision support together in a unified platform.

Zeus is designed for modern residential energy systems combining:

- Photovoltaic installations.
- Home battery storage.
- Grid import and export.
- Electric vehicle charging.
- Heat pumps and domestic hot water.
- Optional natural gas meters for independent consumption and usage-cost monitoring.
- Smart switches and controllable electrical loads.
- Local weather stations and weather forecast providers.
- Electricity tariffs and energy financial management.

Rather than simply displaying energy measurements, Zeus helps users understand how their energy system behaves, what their energy is worth, anticipate future energy availability and make better use of locally generated solar energy.

Zeus works with compatible entities exposed to Home Assistant, independently of specific hardware manufacturers.

Available functionality depends on configured devices, sensors, integrations and permissions.

**Observe → Learn → Predict → Recommend → Verify → Improve**

> **If Zeus doesn't know it, Zeus shouldn't invent it.**

Zeus is an independent community project and is not an official Home Assistant Core integration.

---

## What Zeus does

| Area | Functionality |
| --- | --- |
| ☀️ Solar & energy flow | Live PV production, individual mapped arrays, household demand, grid import/export and battery power flows |
| 🔋 Battery Intelligence | Battery status, charging/discharging analysis, financial contribution and energy projections |
| 🚗 EV charging | Individual charger monitoring, consumption and energy management |
| 🔌 Switch Hub | Configurable electrical loads and solar surplus-based device management |
| ♨️ Heat Pump Intelligence | Electrical and thermal measurements, COP, efficiency, compressor activity and runtime analysis |
| 🚿 Domestic hot water | DHW monitoring, consumption and financial analysis |
| 🔥 Gas monitoring | Optional metered gas consumption in m³ or kWh, historical charts, supplier tariffs and usage charges |
| ⚡ Grid management | Import/export monitoring, energy balance and grid dependency analysis |
| 🏠 Household consumption | Live consumption, historical analysis and demand forecasting |
| 📈 Energy Analytics | Daily, weekly, monthly and yearly energy statistics |
| 🌦️ Weather Intelligence | Weather forecasts, solar irradiance and local weather measurements |
| ☀️ Forecast Intelligence | Weather-informed solar production forecasting and multi-array research |
| 📊 Forecast versus Reality | Historical comparison of predicted and measured energy production |
| 🧠 Adaptive Learning | Evidence collection, historical evaluation and prospective shadow validation |
| 🎯 Energy Planning | Solar surplus windows, battery projections and device suitability analysis |
| 💰 Finance Intelligence | Electricity costs, optional gas usage charges, historical tariffs, export revenue and financial performance |
| 📉 System Payback | Investment analysis, indicative payback and estimated investment recovery |
| 🔌 Device Economics | Individual device consumption and financial attribution |
| 🧠 Energy Intelligence | Observations, data-quality checks, learning diagnostics and decision support |
| 🤖 Zeus Copilot | Intelligent assistance and evidence-based explanations |
| 🕒 Day Status | Daily energy, financial and equipment activity summaries |
| 🖥️ Command Center & Energy Flow | Visual energy ecosystem, directional power flows and dedicated large-display views |

Feature availability depends on the configured Home Assistant entities and equipment.

---

## Latest Stable Release

The latest public stable release is recommended for regular installations.

[![Latest stable release](https://img.shields.io/github/v/release/showupch/AION-EMS-Zeus?label=download%20latest%20release&style=for-the-badge)](https://github.com/showupch/AION-EMS-Zeus/releases/latest)

Detailed release notes, improvements, compatibility information and installation packages are available through [GitHub Releases](https://github.com/showupch/AION-EMS-Zeus/releases).

---

## Gas Monitoring

Zeus supports optional, independent natural gas monitoring alongside electrical energy management.

### Metering and statistics

- Map a compatible cumulative gas meter from Home Assistant.
- Track measured gas volume (m³) and energy (kWh), according to the available meter and conversion data.
- Convert measured gas volume to energy using the configured supplier conversion factor (kWh/m³).
- Review hourly or daily consumption charts using the selected day, week, month or accounting year.
- Review gas volume, energy and usage charges in the dedicated Gas Statistics and Finance views.
- Preserve historical data and distinguish measured zero consumption from incomplete or missing Recorder intervals.

### Gas tariffs and financial integration

- Configure supplier pricing per m³ or kWh, according to the available measurements.
- Save dated gas tariffs and conversion factors so that historical usage charges reflect the applicable rate.
- Display combined electricity and gas net energy charges only when the compared periods have complete compatible coverage and matching currencies.
- Gas usage charges exclude fixed fees; the current incomplete Recorder hour is excluded.

Gas monitoring is read-only and does not control gas boilers. It does not alter electrical energy accounting, device management or forecasting. Gas support is optional; homes without a gas meter can continue using Zeus as before.

The initial public gas implementation is available in [v16.1.23](https://github.com/showupch/AION-EMS-Zeus/releases/tag/v16.1.23) for extended community testing with physical meters and different supplier billing configurations.

---

## Finance Intelligence

Understanding energy consumption is only part of intelligent energy management. Understanding its financial impact is equally important.

Finance Intelligence brings energy measurements, electricity tariffs, optional gas usage charges, historical accounting and investment analysis together.

### Financial analysis

- Grid electricity costs.
- Solar self-consumption value.
- Battery energy contribution.
- Export revenue.
- Standing electricity charges.
- Optional metered gas usage charges and combined net energy charges where supported by complete evidence.
- Net grid expenditure.
- Covered gross avoided import costs.
- Grid-only cost comparisons.
- Historical financial charts and tables.
- Daily, monthly, yearly and historical financial analysis.
- Automatic financial updates based on available completed measurement periods.

### Tariff management

Zeus supports configurable electricity pricing, including:

- Fixed electricity tariffs.
- Time-of-use tariffs.
- Day and night electricity rates.
- Export compensation.
- Standing charges.
- Historical tariff versions.
- Configurable accounting start dates.

Historical tariff records allow financial calculations to respect the electricity prices applicable to the evaluated period.

### System Payback

System Payback helps users understand the estimated financial performance of their energy investments.

Available information includes:

- Total net investment.
- Estimated annual financial benefit.
- Indicative payback period.
- Estimated break-even date.
- Estimated recovered investment value.
- Qualified measurement days.
- Seasonal financial projections.

Investment configuration can include installation costs, subsidies, maintenance costs and commissioning dates.

Indicative investment estimates are clearly distinguished from verified financial results.

### Financial integrity

Zeus distinguishes between:

- Measured energy.
- Proportional energy attribution.
- Partially covered financial values.
- Estimated financial benefits.
- Verified financial results.

Incomplete evidence is not presented as a guaranteed saving or a fabricated zero.

Financial estimates depend on measurement quality, tariff configuration, historical coverage and the physical boundaries of the energy system.

---

## Heat Pump Intelligence

Heat Pump Intelligence provides a dedicated view of heating system operation, energy consumption and efficiency.

### Monitoring and analysis

- Electrical input power and energy.
- Thermal output power and energy.
- Live coefficient of performance (COP).
- Historical COP analysis.
- Heating operation status.
- Compressor activity.
- Compressor speed where available.
- Heating and compressor runtime.
- Starts, stops and operating cycles.
- Daily activity timelines.
- Outdoor temperature.
- Domestic hot water operation.
- Heating and DHW financial analysis.

Heating activity and compressor activity are evaluated independently where suitable measurements are available.

Activity timelines support operation continuing across midnight and distinguish known operating states from unavailable measurement periods.

Zeus supports compatible heat pump entities exposed through Home Assistant rather than requiring a specific equipment manufacturer.

The accuracy of operating statistics depends on the semantics and quality of the mapped sensors.

---

## Battery Intelligence

Battery Intelligence helps users understand the role of energy storage within their household energy system.

Available functionality includes:

- Battery state of charge.
- Charging and discharging power.
- Historical charging and discharging energy.
- Battery contribution to household consumption.
- Estimated financial contribution.
- Registered-device battery attribution.
- Battery energy projections.
- Energy planning and forecast comparisons.

Measured battery energy and estimated device-level allocations are clearly distinguished.

Financial allocations are designed to respect site-level energy and accounting boundaries.

---

## Device Economics

Zeus can provide individual energy and financial analysis for registered electrical devices.

Depending on available measurements, this includes:

- Device electricity consumption.
- Estimated solar energy contribution.
- Estimated battery energy contribution.
- Estimated grid electricity contribution.
- Covered electricity costs.
- Covered gross avoided import costs.
- Historical device energy analysis.
- Portfolio-level financial reconciliation.

Device-level energy allocations are estimates where direct source measurements are unavailable.

Zeus is designed to prevent double counting of financial benefits across registered devices.

---

## Forecast Intelligence

Solar production forecasting is an important part of the Zeus energy management architecture.

Reliable forecasts can support better decisions about battery charging, EV charging, heating, domestic hot water and the use of available solar surplus.

### Integrated Forecast interface

The Forecast interface brings together:

- Seven-day solar production forecasting.
- Weather information and solar irradiance.
- Household consumption forecasting.
- Forecast versus Reality analysis.
- Historical forecast accuracy evaluation.
- Adaptive learning progression.
- Evidence availability and validation status.
- Weather provider attribution.
- Multi-array photovoltaic configurations.
- Battery projections.
- Expected solar surplus.
- Energy planning information.

The interface provides a unified view of expected production, measured performance and forecast learning.

### Weather provider architecture

Zeus is designed around a flexible meteorological data architecture rather than relying exclusively on one national or international weather service.

Depending on provider capabilities, Zeus can use:

- Global horizontal solar irradiance.
- Cloud coverage.
- Sunshine duration.
- Outdoor temperature.
- Wind speed.
- Precipitation.
- Weather conditions.
- Local weather station measurements.

Users may have different weather providers depending on their geographical location, country and available Home Assistant integrations.

Provider compatibility depends on available forecast fields, units, timestamp conventions and integration support.

Two integrations using the same underlying weather data are not treated as independent meteorological evidence.

### Multi-array photovoltaic modelling

Real photovoltaic installations are rarely identical.

Zeus supports research into physical solar forecasting that considers:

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

This architecture supports installations with multiple roof orientations and different photovoltaic array configurations.

---

## Adaptive Forecast Learning

### Zeus is learning

Every photovoltaic installation has individual characteristics.

Geographical location, array orientation, weather, shading, temperature and equipment performance can influence actual solar production.

Zeus collects and evaluates real-world evidence to develop a better understanding of each installation.

The adaptive learning architecture includes:

- Persistent forecast evidence.
- Frozen pre-day predictions.
- Qualified Home Assistant Recorder measurements.
- Historical forecast evaluation.
- Prospective shadow forecast validation.
- Measurement provenance and evidence qualification.
- Duplicate prevention.
- Transaction-protected persistence.
- Conservative fallback strategies.
- Protected forecast authority.

### Learning and validation

Adaptive forecast promotion is governed by strict validation and authority safeguards.

The evaluation process considers:

- Sufficient qualified learning days.
- Consecutive prospective validation days.
- Valid measurement evidence.
- Forecasts captured before the evaluated period.
- Measurement and forecast coverage.
- Demonstrated forecasting improvement.
- Applicable confidence and safety requirements.
- Explicit production authorization.

Meeting minimum evidence requirements does not automatically authorize promotion.

Calendar days without sufficient measurement or forecast evidence do not count as qualified learning days.

Adaptive learning and shadow evaluation do not automatically change battery strategies, device controls or existing automation authority.

The currently authorized production forecast remains in operation until an alternative has successfully completed the applicable validation and authorization process.

Improved adaptive forecast accuracy must be demonstrated through real-world validation.

---

## Forecast Research

Zeus maintains a protected forecasting research environment for evaluating alternative forecasting approaches.

Its purpose is to determine whether more advanced forecasting methods can deliver measurable improvements over the authorized production forecast.

Research areas include:

- Physical photovoltaic modelling.
- Meteorological provider comparison.
- Historical forecast evaluation.
- Weather regime analysis.
- Adaptive forecast correction.
- Forecast uncertainty.
- Individual photovoltaic array analysis.
- Prospective forecast validation.

Detailed research functionality remains separated from ordinary device-control decisions.

Research capabilities do not imply authorization for automatic production deployment.

### Forecast accuracy metrics

Forecasting performance is evaluated using established statistical metrics.

| Metric | Description |
| --- | --- |
| MAE | Mean Absolute Error |
| RMSE | Root Mean Square Error |
| Bias | Systematic overprediction or underprediction |
| Skill Score | Performance relative to the reference forecast |
| Matched Days | Number of eligible daily forecast comparisons |
| Common Evaluation Days | Identical dates available for comparing forecast approaches |

Provider scenario ranges are not statistical confidence or prediction intervals.

Forecast revisions are not treated as independent validation samples.

Missing historical forecasts are not reconstructed and presented as genuine prospective predictions.

A forecast must be evaluated against real measurements before its accuracy can be established.

---

## Measurement Integrity

Zeus follows an evidence-driven approach to energy measurements and historical analysis.

### Measurement principles

- Missing measurements are not treated as genuine zero readings.
- Valid measured zeros are preserved.
- Invalid or unavailable measurements are withheld from comparisons.
- Historical comparisons require sufficient measurement provenance.
- Forecast errors require valid forecast and actual measurement operands.
- Unavailable accuracy is not displayed as zero accuracy.
- Ambiguous legacy records may be excluded from diagnostic comparisons.
- Incomplete Recorder source sets cannot qualify as complete measurement evidence.
- Partial financial coverage is clearly identified.
- Missing gas meter intervals are not treated as zero; gas energy and cost depend on applicable conversion data and tariffs.
- Unsupported financial results remain unavailable.

The objective is not to maximize the number of available calculations, but to ensure that the results Zeus presents are supported by evidence.

---

## Energy Intelligence

Energy Intelligence brings together observations, diagnostics, forecast evidence and learning progression.

Depending on available measurements and configuration, Zeus can provide insights into:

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

Technical information is presented through dedicated diagnostics where applicable, keeping operational interfaces focused and accessible.

---

## Energy Analytics

The Energy Analytics Center provides historical analysis across the connected energy system.

Available functionality includes:

- Solar production and household consumption comparisons.
- Grid import and export.
- Battery charging and discharging.
- Daily, weekly, monthly and yearly energy statistics.
- Heating and DHW thermal energy.
- Heat pump electrical consumption.
- Optional metered gas volume, energy and usage charges.
- COP and compressor performance.
- Energy costs and estimated financial benefits.
- Forecast accuracy and historical comparisons.

Historical analysis uses Home Assistant measurements and Recorder data where applicable.

---

## Day Status

Day Status provides a consolidated view of daily energy system operation.

Depending on the configured installation, users can review:

- Solar production.
- Household consumption.
- Grid import and export.
- Battery activity.
- Financial performance.
- Heat pump operation.
- Compressor activity.
- Device activity.
- Energy and operating timelines.

Financial information distinguishes completed pricing periods from live energy measurements.

Unavailable or partially covered calculations are clearly identified.

---

## Energy Flow & Responsive Layouts

Zeus combines live energy visualization with dedicated operational views for desktop, mobile and large displays. Energy flow scenes use directional connections to make active power transfers easy to understand, with measured power values for the mapped solar, house, grid, battery and equipment entities.

The latest layout development focuses on a consistent, compact experience: less empty space, readable values, aligned cards and fewer redundant indicators.

### New app layouts — in internal testing

The following refreshed layouts are being tested for a future public release:

- **App landing page:** A live energy flow scene at the top, with individual PV array power where mapped.
- **Day Status → Live:** A directional flow scene connecting solar, grid, the house, EV chargers, heat pump and flexible loads, replacing the separate gauges.
- **Day Status → Battery:** A live battery–house–grid scene with charging and discharging direction, battery state, state of charge, and energy charged and discharged today, replacing four separate summary cards.
- **Mobile layout:** Compact, responsive flow scenes designed for the available screen width.

Only mapped equipment and supported measurement data are displayed. Directional flow visualization is not a claim of source-level energy attribution.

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

The dedicated kiosk interfaces include the Command Center and Energy Flow views for continuous energy monitoring on larger displays.

Responsive interfaces support desktop and mobile access, while dedicated kiosk layouts are designed for landscape displays.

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
- How to improve utilization of locally generated solar energy.
- How to reduce energy costs without compromising household comfort.

The objective is not simply to introduce more algorithms, but to establish whether intelligent energy management can provide measurable benefits under real operating conditions.

Experimental research outputs are not automatically applied to production controls.

---

## Engineering & Quality Assurance

AION EMS Zeus follows an evidence-driven engineering and release process.

Development combines automated regression testing, independent verification using OpenAI Codex and real-world Home Assistant installation testing.

Verification includes, where applicable:

- Python backend regression testing.
- Frontend regression testing.
- Isolated backend verification.
- Home Assistant compatibility testing.
- Fresh installation and upgrade testing.
- Restart, reload and startup testing.
- Desktop and mobile interface verification.
- Recorder measurement qualification.
- Energy unit normalization.
- Historical data preservation.
- Database integrity and SQLite concurrency.
- Forecast authority safeguards.
- Adaptive promotion safeguards.
- Financial reconciliation.
- Package integrity and checksum verification.
- Production installation acceptance.

[![Hassfest](https://github.com/showupch/AION-EMS-Zeus/actions/workflows/hassfest.yaml/badge.svg)](https://github.com/showupch/AION-EMS-Zeus/actions)
[![GitHub Actions](https://img.shields.io/github/actions/workflow/status/showupch/AION-EMS-Zeus/validate.yaml?label=validation)](https://github.com/showupch/AION-EMS-Zeus/actions)

Release-specific verification results are documented in the corresponding [GitHub release notes](https://github.com/showupch/AION-EMS-Zeus/releases).

### Database integrity and performance

Zeus is designed to preserve historical evidence and maintain efficient operation within Home Assistant.

Development and verification consider:

- Bounded historical data retrieval.
- Database transaction integrity.
- Duplicate prevention.
- Concurrent database access.
- Bounded lock handling.
- Recovery after interruptions.
- Historical evidence retention.
- Non-blocking database operations where applicable.

Performance depends on installation size, hardware, Recorder configuration and available system resources.

---

## Development Status

AION EMS Zeus is actively developed and maintained.

Development focuses on:

- Reliable energy management.
- Financial transparency.
- Heat pump and battery intelligence.
- Improved forecasting.
- Adaptive learning.
- Historical data integrity.
- System stability.
- Efficient database operations.
- Clean and accessible user interfaces.

### Real-world validation

Zeus evaluates forecasting and learning performance using real-world evidence collected across different installations, weather conditions, seasons and photovoltaic configurations.

More sophisticated algorithms do not automatically mean better forecasts.

Alternative forecasting approaches must demonstrate measurable improvements before being considered for production integration.

Development priorities are guided by genuine defects, qualified measurements, community feedback and demonstrated improvements.

### Production safety policy

| Capability | Policy |
| --- | --- |
| Production forecast | Authorized operational engine |
| Adaptive evidence collection | Available when enabled |
| Historical forecast evaluation | Supported |
| Prospective shadow validation | Supported |
| Adaptive production promotion | Protected by validation and authority safeguards |
| Experimental device control | Not automatically authorized |
| Experimental forecast replacement | Not automatically authorized |
| Improved adaptive accuracy | Requires real-world validation |

For current development milestones and release information, see [GitHub Releases](https://github.com/showupch/AION-EMS-Zeus/releases).

---

## Installation

### Home Assistant Marketplace (recommended)

**AION EMS Zeus is available through the HACS catalog in Home Assistant's Marketplace.**

[![Open your Home Assistant instance and open a repository inside the Home Assistant Community Store.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?repository=AION-EMS-Zeus&category=Integration&owner=showupch)

1. Install **HACS** in Home Assistant if you have not already.
2. Open **Marketplace** (provided by HACS) and search for **AION EMS Zeus**.
3. Install the integration.
4. Restart Home Assistant.
5. Go to **Settings → Devices & services → Add integration**.
6. Search for **AION EMS Zeus**.
7. Complete the configuration flow and map the relevant Home Assistant entities.

If the integration does not appear in the Marketplace, add this repository as a custom repository of category **Integration**:

https://github.com/showupch/AION-EMS-Zeus

Then search for Zeus again.

See [HACS setup notes](HACS_SETUP.md) for additional installation details.

### Updating an existing installation

1. Back up Home Assistant.
2. Open Marketplace.
3. Update AION EMS Zeus to the latest stable release.
4. Restart Home Assistant.
5. Refresh your browser if necessary.
6. Verify the Zeus dashboard and configured energy inputs.

Existing configuration entries, entity mappings, historical financial records and learning history are preserved during normal upgrades.

No database reset is required during normal updates.

Always review the corresponding release notes for any special upgrade requirements.

### Manual installation

Download the `aion_ems_zeus.zip` asset from the [latest stable release](https://github.com/showupch/AION-EMS-Zeus/releases/latest).

Extract the integration into:

`/config/custom_components/aion_ems_zeus/`

The integration directory must contain `manifest.json`, `__init__.py` and the remaining integration files.

Restart Home Assistant and add **AION EMS Zeus** under **Settings → Devices & services** if it is not already configured.

**Important:**

- Use the uploaded release ZIP.
- GitHub's automatically generated source code archives are not the HACS installation asset.
- Avoid mixing files from different releases.
- Preserve existing configuration and learning stores.
- Experimental builds should only be installed when explicitly made available for testing.

---

## Getting Started

After installation:

1. Map your source entities for solar production, household consumption, grid import/export and any battery, EV charger or heat pump devices.
2. Check measurement units. Live power is typically W or kW; accumulated energy may be Wh, kWh or MWh.
3. Verify energy accounting against the Home Assistant Energy dashboard using identical time periods.
4. Configure compatible weather entities where supported.
5. Configure your photovoltaic installation geometry, including individual arrays where applicable.
6. Configure electricity tariffs and the appropriate financial accounting start date.
7. If you have a gas meter, optionally enable gas monitoring, map the cumulative meter and configure the correct supplier conversion factor and dated usage tariff.
8. Configure investment information if you want to use System Payback.
9. Explore the Energy Flow, Forecast Intelligence and Energy Intelligence views.
10. Enable optional learning and management features deliberately, verifying their required sensors, permissions and operating limits.
11. Allow Zeus to collect sufficient real-world evidence before evaluating adaptive forecast performance.

### Data quality matters

The quality of Zeus calculations depends on the quality of the underlying Home Assistant measurements.

Correct entity mappings, consistent units, valid timestamps and accurate energy accounting are essential.

Always verify unexpected values against their original Home Assistant sensor readings.

> **Self-consumption and self-sufficiency are different metrics.** Solar self-consumption measures how much generated solar energy stays on site. Self-sufficiency measures how much household demand is supplied without grid imports. Battery flows and sensor selection can affect the accounting.

---

## Stable versus Research Functionality

### 🟢 Stable

The public stable release is recommended for regular installations.

[Download the latest stable release](https://github.com/showupch/AION-EMS-Zeus/releases/latest)

### 🔬 Research

Research functionality evaluates alternative forecasting and optimization approaches using historical and prospective evidence.

Research functionality should not be interpreted as a guarantee of improved forecasting accuracy, energy savings or production readiness.

The availability of research infrastructure within a stable release does not mean that experimental algorithms have been promoted to production authority.

---

## Safety and Scope

- Zeus depends on Home Assistant sensor data and the quality of entity mappings.
- Forecasts, monitoring and recommendations do not guarantee energy savings or forecast accuracy.
- Financial projections do not guarantee investment returns.
- Device-control capabilities must respect existing Home Assistant permissions and equipment safety constraints.
- Keep manual control available.
- Verify critical loads, battery limits and electrical equipment settings independently.
- Back up Home Assistant before significant upgrades or configuration changes.
- Research forecast engines are not automatically authorized to control devices.
- Adaptive promotion safeguards must remain enforced.
- Missing or insufficient measurement evidence must not be treated as confirmed energy production or consumption.

---

## Troubleshooting and Support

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
- Electricity tariffs and accounting boundaries.
- Gas meter units, cumulative counter changes, Recorder coverage and dated supplier tariffs.
- Heat pump sensor operating-state definitions.

If historical forecast comparisons or financial results are unavailable, verify that sufficient valid measurement evidence exists.

Unavailable results do not necessarily indicate a system defect.

When opening an issue, please include:

- Installed AION EMS Zeus version.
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
- Financial analysis feedback.
- Heat pump compatibility feedback.
- Gas meter compatibility and supplier tariff feedback.
- Desktop and mobile layout feedback.
- Forecast validation observations.
- Real-world learning and stability feedback.

Testing across different countries, climates, photovoltaic configurations and energy systems provides valuable insights into the continued development of Zeus.

Please keep reports focused and include sufficient evidence to distinguish incorrect sensor inputs from calculation or display issues.

If you find AION EMS Zeus useful, consider giving the repository a ⭐ on GitHub to support its continued development.

---

## Community & Resources

- [Official Website](https://aion-ems.ch/)
- [Setup Guide](https://aion-ems.ch/setup-guide/)
- [Home Assistant Community](https://community.home-assistant.io/t/aion-ems-zeus-energy-management-intelligence-for-home-assistant/1021982)
- [Latest Stable Release](https://github.com/showupch/AION-EMS-Zeus/releases/latest)
- [GitHub Releases](https://github.com/showupch/AION-EMS-Zeus/releases)
- [Issues & Feedback](https://github.com/showupch/AION-EMS-Zeus/issues)

A special thank-you to Colm, Martin, Kaspar and the entire Zeus community for your continued testing, feedback and real-world installation experience.

---

## Project Philosophy

**More sophisticated algorithms do not automatically mean better results.**

AION EMS Zeus follows an evidence-driven development approach:

**Observe → Learn → Predict → Recommend → Verify → Improve**

> **If Zeus doesn't know it, Zeus shouldn't invent it.**

Our objective is to build an intelligent energy management platform whose decisions are supported by real-world measurements rather than assumptions.

From understanding where your energy goes to understanding what your energy is worth.

**AION — Adaptive Intelligence & Optimization Network**

---

## License

Released under the [MIT License](LICENSE).

Free and open-source.

Independent community project; not officially affiliated with Home Assistant or Nabu Casa.

---

<div align="center">

# ⚡ AION EMS Zeus

**Next Generation Energy Intelligence**

**Energy Management. Financial Intelligence. Adaptive Learning.**

*Built for the Home Assistant energy community.*

**Monitor today. Understand tomorrow. Optimize with evidence.**

[![Stable Release](https://img.shields.io/github/v/release/showupch/AION-EMS-Zeus?label=stable&color=brightgreen)](https://github.com/showupch/AION-EMS-Zeus/releases/latest)
![Learning](https://img.shields.io/badge/adaptive%20learning-supported-blue)
![Development](https://img.shields.io/badge/development-active-blue)
![License](https://img.shields.io/badge/license-MIT-blue)

[Repository](https://github.com/showupch/AION-EMS-Zeus) · [Stable releases](https://github.com/showupch/AION-EMS-Zeus/releases) · [Issues & feedback](https://github.com/showupch/AION-EMS-Zeus/issues)

**VT — AION EMS Zeus**

</div>
