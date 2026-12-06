"""Independent observer with separate storage; no production writes."""
import logging
import math
from datetime import datetime,timedelta,timezone
from homeassistant.components.sensor import SensorEntity
from homeassistant.helpers.storage import Store
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.util import dt as dt_util
from .v3_intelligent_model import forecast,observed,REVISION
from .v3_physical_weather import enrich
from .v3_forecast_evidence import latest_comparison
_LOGGER=logging.getLogger(__name__)
class V3IntelligentShadowSensor(SensorEntity):
    _attr_name='Forecast V3 Intelligent Physical Shadow'
    _attr_native_unit_of_measurement='kWh'
    _attr_should_poll=False
    _attr_native_value=None
    def __init__(self,core,entry_id):
        self.core=core; self.entry_id=entry_id; self._busy=False
        self._attr_unique_id=f'aion_ems_zeus_forecast_v3_intelligent_shadow_{entry_id}'
        self.entity_id='sensor.aion_ems_zeus_forecast_v3_intelligent_shadow'
        self._attr_extra_state_attributes=self.status('waiting')
    def status(self,s):return dict(status=s,model_revision=REVISION,mode='read_only_shadow',production_applied=False,control_permission=False,accuracy_validated=False)
    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        self.store=Store(self.hass,1,f'aion_ems_zeus_v3_intelligent_{self.entry_id}')
        self.data=await self.store.async_load() or {'history':{},'captures':{},'actuals':{}}
        self.async_on_remove(async_track_time_interval(self.hass,self.refresh,timedelta(minutes=15)))
        await self.refresh(None)
    async def refresh(self,_):
        if self._busy:return
        self._busy=True
        try:
            source=getattr(self.core,'v3_shadow_sensor',None)
            if source is None:return
            now=datetime.now(timezone.utc); today=dt_util.as_local(now).date(); target=today+timedelta(days=1)
            lat,lon=self.hass.config.latitude,self.hass.config.longitude
            yesterday=today-timedelta(days=1); key=str(yesterday)
            if key not in self.data['history']:
                report=source.day_export(yesterday)
                if report:
                    await enrich(self.hass,self.core,report)
                    try: row=await self.hass.async_add_executor_job(observed,report,lat,lon)
                    except (ValueError,KeyError,TypeError):row=None
                    if row:row['available']=now.isoformat();self.data['history'][key]=row
            for d in {r['date'] for r in self.data['captures'].values()}:
                if d<str(today) and d not in self.data['actuals']:
                    from datetime import date
                    r=source.day_export(date.fromisoformat(d)) or {}; a=r.get('verified_ha_energy_solar_kwh')
                    if r.get('day_completed') and type(a) in (int,float) and math.isfinite(a) and a>=0:self.data['actuals'][d]=a
            report=source.day_export(target) or {}
            alternative=report.get('v3_only_capture') or {}
            if alternative.get('forecast_captured_at_utc') and (not report.get('forecast_captured_at_utc') or datetime.fromisoformat(alternative['forecast_captured_at_utc']) > datetime.fromisoformat(report['forecast_captured_at_utc'])):
                report=alternative
            capture=report.get('forecast_captured_at_utc'); result=None
            if capture:
                result=self.data['captures'].get(capture)
                if result is None:
                    history=[r for r in self.data['history'].values() if datetime.fromisoformat(r['available'])<datetime.fromisoformat(capture)]
                    result=await self.hass.async_add_executor_job(forecast,report,lat,lon,history)
                    if result:self.data['captures'][capture]=result
            self.data['history']={k:v for k,v in self.data['history'].items() if k>=str(today-timedelta(days=90))}
            self.data['captures']={k:v for k,v in self.data['captures'].items() if v['date']>=str(today-timedelta(days=90))}
            self.data['actuals']={k:v for k,v in self.data['actuals'].items() if k>=str(today-timedelta(days=90))}
            await self.store.async_save(self.data)
            self._attr_native_value=result['candidate_kwh'] if result else None
            self._attr_extra_state_attributes={**self.status('experimental_unvalidated' if result else 'waiting_for_capture'),**(result or {}),'model_revision': (result or {}).get('model_revision', 'intelligent-physical-shadow-v1' if result else REVISION),'archive_count':len(self.data['captures']),'completed_actual_count':len(self.data['actuals']),'observed_training_archive_days':len(self.data['history']),'latest_completed_comparison':latest_comparison(self.data['captures'].values(), self.data['actuals'])}
        except Exception:
            _LOGGER.exception('Intelligent physical shadow refresh failed');self._attr_native_value=None;self._attr_extra_state_attributes=self.status('refresh_error')
        finally:self._busy=False;self.async_write_ha_state()
