"""Independent experimental observer; never supplies production forecasts."""
import logging
import math
import statistics
from datetime import datetime, timedelta, timezone, date
from homeassistant.components.sensor import SensorEntity
from homeassistant.helpers.storage import Store
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.util import dt as dt_util
from .v3_adaptive_model import evaluate, REVISION
from .v3_forecast_evidence import latest_comparison, provider_spread

_LOGGER = logging.getLogger(__name__)

class V3AdaptiveShadowSensor(SensorEntity):
    _attr_name = 'Forecast V3 Adaptive Shadow'
    _attr_icon = 'mdi:weather-sunny-alert'
    _attr_should_poll = False
    _attr_native_unit_of_measurement = 'kWh'
    _attr_native_value = None

    def __init__(self, core, entry_id):
        self.core = core
        self._attr_unique_id = f'aion_ems_zeus_forecast_v3_adaptive_shadow_{entry_id}'
        self.entity_id = 'sensor.aion_ems_zeus_forecast_v3_adaptive_shadow'
        self._entry_id = entry_id
        self._busy = False
        self._rows = {}
        self._actuals = {}
        self._attr_extra_state_attributes = self._status('waiting')

    def _status(self, status):
        return dict(status=status, mode='read_only_shadow', production_applied=False,
                    control_permission=False, accuracy_validated=False, model_revision=REVISION)

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        self._store = Store(self.hass, 1, f'aion_ems_zeus_v3_adaptive_{self._entry_id}')
        try:
            saved = await self._store.async_load() or {}
            self._rows = saved.get('captures', {})
            self._actuals = saved.get('actuals', {})
        except Exception:
            self._attr_extra_state_attributes = self._status('storage_load_error')
            self.async_write_ha_state()
            return
        self.async_on_remove(async_track_time_interval(self.hass, self._refresh, timedelta(minutes=5)))
        await self._refresh(None)

    async def _refresh(self, _now):
        if self._busy:
            return
        self._busy = True
        try:
            source = getattr(self.core, 'v3_shadow_sensor', None)
            now = datetime.now(timezone.utc)
            today = dt_util.as_local(now).date()
            target = today + timedelta(days=1)
            if source is None:
                return
            # Actual availability is recorded when first observed, never backdated.
            for day in sorted({r['date'] for r in self._rows.values()}):
                if day >= today.isoformat() or day in self._actuals:
                    continue
                report = source.day_export(date.fromisoformat(day)) or {}
                actual = report.get('verified_ha_energy_solar_kwh')
                if report.get('day_completed') and type(actual) in (float, int) and math.isfinite(actual) and actual >= 0:
                    self._actuals[day] = {'kwh': actual, 'available': now.isoformat()}
            report = source.day_export(target) or {}
            result = evaluate(report, self.hass.config.latitude, self.hass.config.longitude) if report else self._status('waiting_for_capture')
            if result.get('candidate_kwh') is not None:
                key = REVISION + ':' + result['capture']
                if key not in self._rows:
                    # Use only same-model forecasts with actuals known before capture.
                    prior = {}
                    for r in sorted(self._rows.values(), key=lambda r:r['capture']):
                        a = self._actuals.get(r['date'])
                        if a and r.get('model_revision') == REVISION and r['date'] < result['date'] and datetime.fromisoformat(a['available']) < datetime.fromisoformat(result['capture']):
                            prior[r['date']] = r['base_kwh'], a['kwh']
                    ratios = [a/p for p,a in prior.values() if p >= .5]
                    n = len(ratios)
                    factor = 1.0  # Guarded revision remains uncalibrated until separately qualified.
                    result.update(base_kwh=result['candidate_kwh'], correction_factor=factor, training_days=n, calibration_enabled=False)
                    result['candidate_kwh'] = round(result['base_kwh']*factor,4)
                    self._rows[key] = result
                result = self._rows[key]
            await self._store.async_save({'captures':self._rows,'actuals':self._actuals})
            self._attr_native_value = result.get('candidate_kwh')
            self._attr_extra_state_attributes = {**self._status(result['status']), **result, 'archive_count':len(self._rows), 'completed_actual_count':len(self._actuals), **provider_spread(result), 'latest_completed_comparison':latest_comparison(self._rows.values(), self._actuals)}
        except Exception:
            _LOGGER.exception('Adaptive V3 shadow refresh failed')
            self._attr_native_value = None
            self._attr_extra_state_attributes = self._status('refresh_error')
        finally:
            self._busy = False
            self.async_write_ha_state()
