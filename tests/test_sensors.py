"""Проверка состава сущностей без запуска Home Assistant."""
import ast
import importlib.util
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock


ROOT = Path(__file__).resolve().parents[1] / "custom_components" / "mosru_water"


class CoordinatorEntity:
    def __class_getitem__(cls, item):
        return cls

    def __init__(self, coordinator):
        self.coordinator = coordinator


def load_sensors():
    spec = importlib.util.spec_from_file_location("water_constants", ROOT / "const.py")
    const = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(const)
    tree = ast.parse((ROOT / "sensor.py").read_text())
    tree.body = [
        node for node in tree.body
        if isinstance(node, (ast.ClassDef, ast.AsyncFunctionDef))
        or isinstance(node, ast.ImportFrom) and node.module in ("__future__", "datetime")
    ]
    namespace = {
        **vars(const),
        "CoordinatorEntity": CoordinatorEntity,
        "SensorEntity": object,
        "SensorDeviceClass": Mock(),
        "SensorStateClass": Mock(),
        "MosRuWaterCoordinator": object,
        "build_device_info": Mock(),
    }
    exec(compile(tree, str(ROOT / "sensor.py"), "exec"), namespace)
    return namespace["async_setup_entry"]


class SensorSetupTest(unittest.IsolatedAsyncioTestCase):
    async def sensors(self, kinds):
        data = {kind + "_counter_id": kind for kind in kinds}
        data.update({kind + "_entity": "sensor." + kind for kind in kinds})
        entry = SimpleNamespace(entry_id="entry", data=data, options={"submit_day": 20})
        coordinator = SimpleNamespace(data={kind + "_readonly": False for kind in kinds})
        hass = SimpleNamespace(data={"mosru_water": {"entry": coordinator}})
        add = Mock()
        await load_sensors()(hass, entry, add)
        sensors = add.call_args.args[0]
        ids = {sensor._attr_unique_id for sensor in sensors}
        expected = {"entry_status", "entry_submitted_at", "entry_submit_available"}
        for kind in kinds:
            expected.update("entry_" + kind + suffix for suffix in (
                "", "_cur", "_inspection", "_inspection_status", "_reading_period"
            ))
        self.assertEqual(ids, expected)
        self.assertEqual(len(sensors), len(expected))
        return next(sensor for sensor in sensors if sensor._attr_unique_id == "entry_submit_available")

    async def test_single_meter_availability(self):
        for kind in ("cold", "hot"):
            with self.subTest(kind=kind):
                sensor = await self.sensors([kind])
                self.assertEqual(sensor.native_value, "да")
                self.assertEqual(sensor.extra_state_attributes, {kind + "_readonly": False})
                sensor.coordinator.data[kind + "_readonly"] = True
                self.assertEqual(sensor.native_value, "нет")

    async def test_partial_blocks_availability_until_resolved(self):
        for kinds in (["hot"], ["cold", "hot"]):
            with self.subTest(kinds=kinds):
                sensor = await self.sensors(kinds)
                sensor.coordinator.data["last_status"] = "partial"
                self.assertEqual(sensor.native_value, "нет")
                self.assertEqual(sensor.extra_state_attributes["blocked_reason"], "partial")
                sensor.coordinator.data["last_status"] = "success"
                self.assertNotIn("blocked_reason", sensor.extra_state_attributes)
                self.assertEqual(sensor.native_value, "да")

    async def test_pair_keeps_all_existing_ids_and_partial_status(self):
        sensor = await self.sensors(["cold", "hot"])
        self.assertEqual(sensor.native_value, "да")
        sensor.coordinator.data["hot_readonly"] = True
        self.assertEqual(sensor.native_value, "частично (заблокирована: горячая)")
        sensor.coordinator.data["cold_readonly"] = True
        self.assertEqual(sensor.native_value, "нет")
