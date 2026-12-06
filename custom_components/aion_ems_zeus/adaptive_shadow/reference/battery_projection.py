"""Read-only battery energy balance for a remaining hourly interval."""

def battery_projection_step(soc, net_w, hours, capacity_kwh, reserve, max_charge_w, max_discharge_w, charge_efficiency, discharge_efficiency):
    if soc is None or hours <= 0:
        return soc, 0.0, 0.0
    stored = soc / 100 * capacity_kwh
    charge = min(max(net_w, 0), max_charge_w, max(0, capacity_kwh - stored) * 1000 / (hours * charge_efficiency))
    discharge = min(max(-net_w, 0), max_discharge_w, max(0, stored - reserve / 100 * capacity_kwh) * 1000 * discharge_efficiency / hours)
    stored += (charge * charge_efficiency - discharge / discharge_efficiency) * hours / 1000
    return max(0.0, min(100.0, stored / capacity_kwh * 100)), charge, discharge
