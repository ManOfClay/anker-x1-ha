"""The fork's two additions on top of upstream, driven through the real coordinator.

1. Inverter-temperature hold-over (register 10156): fw 1.0.16.1 intermittently
   reports 0x0000 while the rest of the same response is valid (25 of 90 live
   reads on 2026-12-16), so the coordinator holds the last good value.
2. `third_party_pv_power` (register 10004-10005): exposed as a sensor and,
   unlike the X1's own strings, not pinned to 0 when pv_connected is off.

Upstream's tests/test_gridpv.py still asserts that the internal name
`third_party_pv` is not a return key. That stays true -- the published key is
`third_party_pv_power` -- and the file is left untouched to keep merges clean.

Re-uses the Home Assistant stubs and fake Modbus client from
test_tiered_polling.py.
"""

from __future__ import annotations

import ast
import asyncio
from pathlib import Path

import pytest

from tests.test_tiered_polling import _make, coordinator_module  # noqa: F401

SENSOR_PY = Path(__file__).resolve().parent.parent / "custom_components" / "anker_x1" / "sensor.py"


def _block(count: int, **at: int) -> list[int]:
    regs = [0] * count
    for idx, value in at.items():
        regs[int(idx.lstrip("_"))] = value
    return regs


def _poll(coord, temperature_raw: int, third_party_w: int = 0) -> dict:
    lo, hi = third_party_w & 0xFFFF, (third_party_w >> 16) & 0xFFFF
    coord._client.values[10156] = _block(60, _0=temperature_raw)
    coord._client.values[10000] = _block(40, _4=lo, _5=hi)
    return asyncio.run(coord._async_update_data())


# -- temperature hold-over --------------------------------------------------


def test_cold_start_zero_read_is_unknown_not_zero(coordinator_module, monkeypatch):
    coord, _ = _make(coordinator_module, monkeypatch)
    assert _poll(coord, 0)["inverter_temperature"] is None


def test_zero_read_holds_last_good_temperature(coordinator_module, monkeypatch):
    coord, _ = _make(coordinator_module, monkeypatch)
    assert _poll(coord, 364)["inverter_temperature"] == 36.4
    assert _poll(coord, 0)["inverter_temperature"] == 36.4
    assert _poll(coord, 0)["inverter_temperature"] == 36.4
    assert _poll(coord, 371)["inverter_temperature"] == 37.1


def test_negative_temperature_is_not_treated_as_glitch(coordinator_module, monkeypatch):
    coord, _ = _make(coordinator_module, monkeypatch)
    assert _poll(coord, 0xFFF6)["inverter_temperature"] == -1.0  # i16 -10 -> -1.0 °C


# -- 3rd-party PV -----------------------------------------------------------


def test_third_party_pv_is_published(coordinator_module, monkeypatch):
    coord, _ = _make(coordinator_module, monkeypatch)
    assert _poll(coord, 364, third_party_w=319)["third_party_pv_power"] == 319


def test_third_party_pv_survives_pv_connected_off(coordinator_module, monkeypatch):
    coord, _ = _make(coordinator_module, monkeypatch)
    coord.pv_connected = False
    data = _poll(coord, 364, third_party_w=4100)
    assert data["third_party_pv_power"] == 4100
    assert data["pv_power"] == 0


def test_third_party_pv_sensor_description():
    tree = ast.parse(SENSOR_PY.read_text())
    found = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "AnkerX1SensorEntityDescription":
            kw = {k.arg: ast.unparse(k.value) for k in node.keywords}
            if kw.get("key") == "'third_party_pv_power'":
                found = kw
    assert found, "third_party_pv_power sensor description missing"
    assert found["name"] == "'PV3rd Party Power'"
    assert found["native_unit_of_measurement"] == "UnitOfPower.WATT"
    assert found["device_class"] == "SensorDeviceClass.POWER"
    assert found["state_class"] == "SensorStateClass.MEASUREMENT"


# -- load_energy_today ------------------------------------------------------


def _poll_load(coord, raw: int, sw: str) -> dict:
    coord._client.values[10000] = _block(40, _24=raw & 0xFFFF, _25=raw >> 16)
    raw_sw = sw.ljust(12, "\0").encode()
    sw_regs = [raw_sw[i] | (raw_sw[i + 1] << 8) for i in range(0, 12, 2)]  # low byte first
    coord._client.values[10090] = _block(43, **{f"_{22 + i}": r for i, r in enumerate(sw_regs[:6])})
    return asyncio.run(coord._async_update_data())


def test_load_energy_today_uses_the_firmware_energy_gain(coordinator_module, monkeypatch):
    coord, _ = _make(coordinator_module, monkeypatch)
    assert _poll_load(coord, 2254, "1.0.16.1")["load_energy_today"] == 22.54


def test_load_energy_today_on_018_firmware(coordinator_module, monkeypatch):
    coord, _ = _make(coordinator_module, monkeypatch)
    assert _poll_load(coord, 2254, "1.0.18.8")["load_energy_today"] == 225.4


def test_load_energy_today_sensor_description():
    tree = ast.parse(SENSOR_PY.read_text())
    keys = {
        ast.unparse(k.value)
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "AnkerX1SensorEntityDescription"
        for k in node.keywords
        if k.arg == "key"
    }
    assert "'load_energy_today'" in keys


# -- re-adding a configured unit updates its address -------------------------


class _Abort(Exception):
    pass


class _ConfigFlow:
    def __init_subclass__(cls, **_kw):
        pass

    async def async_set_unique_id(self, unique_id):
        self.unique_id = unique_id

    def _abort_if_unique_id_configured(self, updates=None, **_kw):
        self.abort_updates = updates
        raise _Abort("already_configured")

    def async_create_entry(self, **kw):
        return {"type": "create_entry", **kw}

    def async_show_form(self, **kw):
        return {"type": "form", **kw}


@pytest.fixture()
def config_flow_module():
    import importlib.util
    import sys
    import types

    pkg_dir = SENSOR_PY.parent
    saved = dict(sys.modules)

    def stub(name, **attrs):
        mod = types.ModuleType(name)
        mod.__dict__.update(attrs)
        sys.modules[name] = mod

    stub("homeassistant")
    stub(
        "homeassistant.config_entries",
        ConfigEntry=object,
        ConfigFlow=_ConfigFlow,
        ConfigFlowResult=dict,
        OptionsFlow=object,
    )
    stub("homeassistant.const", CONF_HOST="host", CONF_PORT="port", CONF_SCAN_INTERVAL="scan_interval")
    stub("homeassistant.core", HomeAssistant=object, callback=lambda f: f)
    pkg = types.ModuleType("anker_x1_flow")
    pkg.__path__ = [str(pkg_dir)]
    sys.modules["anker_x1_flow"] = pkg
    spec = importlib.util.spec_from_file_location("anker_x1_flow.config_flow", pkg_dir / "config_flow.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    yield module
    sys.modules.clear()
    sys.modules.update(saved)


def test_readding_same_unit_updates_host_port_and_slave(config_flow_module, monkeypatch):
    async def fake_validate(_hass, host, port, slave):
        return {"serial": "TARH0EF131041057", "model": "X1-H12K-T"}

    monkeypatch.setattr(config_flow_module, "_validate_connection", fake_validate)
    flow = config_flow_module.AnkerX1ConfigFlow()
    flow.hass = None
    with pytest.raises(_Abort):
        asyncio.run(flow.async_step_user({"host": "127.0.0.1", "port": 502, "slave": 1}))
    assert flow.unique_id == "TARH0EF131041057"
    assert flow.abort_updates == {"host": "127.0.0.1", "port": 502, "slave": 1}
