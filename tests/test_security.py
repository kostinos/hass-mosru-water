"""Security regressions; real methods with synthetic sensors/HTTP and no live writes."""
from __future__ import annotations
import ast
import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import functools
import importlib.util
import io
import json
import logging
from pathlib import Path
import re
import secrets
import os
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

import requests
from test_api import api, FakeResponse

ROOT = Path(__file__).parents[1] / 'custom_components' / 'mosru_water'
spec = importlib.util.spec_from_file_location('security_constants', ROOT / 'const.py')
const = importlib.util.module_from_spec(spec)
spec.loader.exec_module(const)
tree = ast.parse((ROOT / 'coordinator.py').read_text())
cls = next(node for node in tree.body if isinstance(node, ast.ClassDef))
cls.bases = []
cls.body = [node for node in cls.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name != '__init__']
namespace = {key: value for key, value in vars(const).items() if not key.startswith('__')}
namespace.update(dict(threading=threading, time=time, functools=functools,
    datetime=datetime, timedelta=timedelta, _LOGGER=logging.getLogger(__name__),
    dt_util=SimpleNamespace(now=lambda: datetime.now(timezone.utc)),
    MosRuClient=api.MosRuClient, MosRuAuthError=api.MosRuAuthError,
    MosRuApiError=api.MosRuApiError, MosRuTemporaryError=api.MosRuTemporaryError,
    MosRuAlreadySubmittedError=api.MosRuAlreadySubmittedError,
    MosRuUncertainWriteError=api.MosRuUncertainWriteError,
    normalized_reading=api.normalized_reading, _period_end_of_month=api._period_end_of_month,
    UpdateFailed=type('UpdateFailed', (Exception,), {}),
    ConfigEntryAuthFailed=type('ConfigEntryAuthFailed', (Exception,), {})))
module = ast.Module(body=[ast.ImportFrom(module='__future__', names=[ast.alias(name='annotations')], level=0), cls], type_ignores=[])
exec(compile(ast.fix_missing_locations(module), str(ROOT / 'coordinator.py'), 'exec'), namespace)


class ReadingSafetyTests(unittest.TestCase):
    def setUp(self):
        self.coordinator = namespace['MosRuWaterCoordinator']()
        self.coordinator._io_lock = threading.Lock()
        self.coordinator._last_write_at = float('-inf')
        self.coordinator._manual_pending = False
        self.coordinator._invalidate_client = Mock()
        self.config = {const.CONF_COLD_ENTITY: 'sensor.cold', const.CONF_HOT_ENTITY: 'sensor.hot',
                       const.CONF_COLD_ID: 'cold', const.CONF_HOT_ID: 'hot'}
        self.coordinator._get_effective_config = Mock(return_value=self.config)
        now = datetime(2026, 12, 20, tzinfo=timezone.utc)
        clock = patch.object(namespace['dt_util'], 'now', return_value=now)
        self.now = clock.start()
        self.addCleanup(clock.stop)
        self.states = {entity: SimpleNamespace(state=value, attributes={'unit_of_measurement': 'm³'},
            last_reported=now, last_updated=now) for entity, value in [('sensor.cold', '105.6'), ('sensor.hot', '52.2')]}
        self.coordinator.hass = SimpleNamespace(states=SimpleNamespace(get=self.states.get))
        self.client = Mock()
        self.info = {'cold': {'current_reading': 100, 'readonly': False,
            'reading_period': '2026-11-30'}, 'hot': {'current_reading': 50,
            'readonly': False, 'reading_period': '2026-11-30'}}
        self.client.get_device_info.return_value = self.info
        self.coordinator._prepare_client = Mock(return_value=(self.client, 'synthetic-place'))

    def set_current_period(self):
        for info in self.info.values():
            info['reading_period'] = api._period_end_of_month(self.now().date())

    def assert_no_writes(self):
        self.client.send_reading.assert_not_called()
        self.client.remove_last_indication.assert_not_called()

    def configure_four_meters(self):
        self.config[const.CONF_EXTRA_METERS] = {
            'cold-extra': 'sensor.cold_extra', 'hot-extra': 'sensor.hot_extra',
        }
        self.states['sensor.cold_extra'] = SimpleNamespace(**vars(self.states['sensor.cold']))
        self.states['sensor.hot_extra'] = SimpleNamespace(**vars(self.states['sensor.hot']))
        self.info['cold-extra'] = dict(self.info['cold'])
        self.info['hot-extra'] = dict(self.info['hot'])

    def test_submits_four_meters_in_one_operation(self):
        self.configure_four_meters()
        result = self.coordinator._submit()
        self.assertEqual(result['last_status'], 'success')
        self.assertEqual(
            [call.args for call in self.client.send_reading.call_args_list],
            [('synthetic-place', meter_id, reading) for meter_id, reading in
             [('cold', 106), ('hot', 52), ('cold-extra', 106), ('hot-extra', 52)]],
        )
        self.assertEqual(result['operation_results']['ID hot-extra']['stage'], 'submitted')

    def test_bad_extra_meter_prevents_any_replace(self):
        self.configure_four_meters()
        del self.info['hot-extra']
        with self.assertRaises(namespace['UpdateFailed']):
            self.coordinator._submit(replace=True)
        self.assert_no_writes()

    def test_extra_meter_failure_preserves_partial_result(self):
        self.configure_four_meters()
        self.client.send_reading.side_effect = [{}, {}, {}, api.MosRuTemporaryError('timeout')]
        result = self.coordinator._submit()
        self.assertEqual(result['last_status'], 'partial')
        self.assertEqual(result['last_cold'], 106)
        self.assertEqual(result['operation_results']['ID cold-extra']['stage'], 'submitted')
        self.assertEqual(result['operation_results']['ID hot-extra']['stage'], 'send_unknown')

    def test_invalid_values_never_reach_network(self):
        self.set_current_period()
        for value in ('nan', 'inf', '-1', '1e100', 'unknown'):
            with self.subTest(value=value):
                self.coordinator._last_write_at = float('-inf')
                self.states['sensor.hot'].state = value
                with self.assertRaises((namespace['UpdateFailed'], api.MosRuApiError)):
                    self.coordinator._submit(replace=True)
                self.assert_no_writes()
        self.coordinator._prepare_client.assert_not_called()

    def test_stale_sensor_and_changed_unit_rejected(self):
        self.states['sensor.hot'].last_reported -= timedelta(days=3)
        with self.assertRaises(namespace['UpdateFailed']):
            self.coordinator._submit()
        self.assert_no_writes()
        self.coordinator._last_write_at = float('-inf')
        self.states['sensor.hot'].last_reported = self.now()
        self.states['sensor.hot'].attributes['unit_of_measurement'] = 'L'
        with self.assertRaises(namespace['UpdateFailed']):
            self.coordinator._submit()
        self.assert_no_writes()

    def test_both_counters_validated_before_first_delete(self):
        self.set_current_period()
        for changed in ({'readonly': True}, {'current_reading': None},
                        {'current_reading': 500}, {'current_reading': -1000},
                        {'reading_period': '2000-01-31'}):
            with self.subTest(changed=changed):
                original = dict(self.info['hot'])
                self.info['hot'].update(changed)
                self.coordinator._last_write_at = float('-inf')
                with self.assertRaises(namespace['UpdateFailed']):
                    self.coordinator._submit(replace=True)
                self.assert_no_writes()
                self.info['hot'] = original

    def test_unknown_or_duplicate_targets_rejected(self):
        self.info.pop('hot')
        with self.assertRaises(namespace['UpdateFailed']):
            self.coordinator._submit(replace=True)
        self.assert_no_writes()
        self.coordinator._last_write_at = float('-inf')
        self.config[const.CONF_HOT_ENTITY] = self.config[const.CONF_COLD_ENTITY]
        with self.assertRaises(namespace['UpdateFailed']):
            self.coordinator._submit(replace=True)
        self.assert_no_writes()

    def test_sent_audit_values_match_rounded_payload(self):
        result = self.coordinator._submit()
        self.assertEqual(result['last_cold'], 106)
        self.assertEqual(result['last_hot'], 52)
        self.assertEqual([call.args[2] for call in self.client.send_reading.call_args_list], [106, 52])
        self.assertEqual(result['last_status'], 'success')

    def test_unknown_put_after_delete_reports_partial_and_stops(self):
        self.set_current_period()
        self.client.send_reading.side_effect = api.MosRuTemporaryError('synthetic timeout')
        result = self.coordinator._submit(replace=True)
        self.assertEqual(result['last_status'], 'partial')
        self.assertEqual(result['operation_results']['холодная']['stage'], 'send_unknown_after_delete')
        self.client.remove_last_indication.assert_called_once_with('synthetic-place', 'cold')
        self.assertNotIn('last_cold', result)

    def test_partial_second_write_keeps_only_confirmed_audit(self):
        self.client.send_reading.side_effect = [{}, api.MosRuTemporaryError('synthetic timeout')]
        result = self.coordinator._submit()
        self.assertEqual(result['last_status'], 'partial')
        self.assertEqual(result['last_cold'], 106)
        self.assertNotIn('last_hot', result)
        self.client.remove_last_indication.assert_not_called()

    def test_first_put_rejection_does_not_block_month(self):
        self.client.send_reading.side_effect = api.MosRuApiError('rejected')
        with self.assertRaises(namespace['UpdateFailed']):
            self.coordinator._submit()
        self.assertNotIn("last_submission", self.config)

    def test_first_put_auth_failure_requests_reauth_without_block(self):
        self.client.send_reading.side_effect = api.MosRuAuthError('expired')
        with self.assertRaises(namespace['ConfigEntryAuthFailed']):
            self.coordinator._submit()
        self.assertNotIn("last_submission", self.config)

    def test_conflict_after_delete_stops_before_second_meter(self):
        self.set_current_period()
        client = api.MosRuClient()
        client._session = Mock()
        self.coordinator._prepare_client.return_value = (client, "1")
        primary = FakeResponse(200, {"data": [{"userPlaceId": 1, "activeCounters": [
            {"counterId": key, "enableTransfer": True,
             "lastIndication": {"period": info["reading_period"], "indication": info["current_reading"]}}
            for key, info in self.info.items()
        ]}]})
        client._session.request.side_effect = [
            primary, primary, FakeResponse(200, {"data": {"result": True}}),
            FakeResponse(400, {"error": "Показание за данный период уже внесено."}),
        ]
        result = self.coordinator._submit(replace=True)
        self.assertEqual(result["last_status"], "partial")
        self.assertEqual(result["operation_results"]["холодная"]["stage"], "send_rejected_after_delete")
        calls = client._session.request.call_args_list
        self.assertEqual([call.args[0] for call in calls], ["GET", "GET", "DELETE", "PUT"])
        self.assertEqual([call.kwargs["params"]["counterId"] for call in calls[2:]], ["cold", "cold"])
        self.assertNotIn("горячая", result["operation_results"])

    def test_unknown_write_result_blocks_automatic_retry_after_restart(self):
        self.client.send_reading.side_effect = api.MosRuUncertainWriteError()
        result, saved = self.poll_after_restart(self.config)
        self.assertEqual(result["last_status"], "partial")
        self.assertEqual(result["operation_results"]["холодная"]["stage"], "send_unknown")
        self.client.send_reading.assert_called_once()
        self.client.reset_mock()
        restored, _ = self.poll_after_restart(saved)
        self.assertEqual(restored["last_status"], "partial")
        self.assert_no_writes()

    def test_unknown_delete_result_stops_before_put(self):
        self.set_current_period()
        self.client.remove_last_indication.side_effect = api.MosRuUncertainWriteError()
        result = self.coordinator._submit(replace=True)
        self.assertEqual(result["last_status"], "partial")
        self.assertEqual(result["operation_results"]["холодная"]["stage"], "delete_unknown")
        self.client.remove_last_indication.assert_called_once()
        self.client.send_reading.assert_not_called()

    def test_changed_portal_fields_block_both_writes(self):
        client = api.MosRuClient()
        client._session = Mock()
        self.coordinator._prepare_client.return_value = (client, "1")
        for field, value in (("enableTransfer", None), ("enableTransfer", "false"), ("period", None)):
            with self.subTest(field=field, value=value):
                self.coordinator._last_write_at = float("-inf")
                client._session.reset_mock()
                counters = [
                    {"counterId": key, "enableTransfer": True,
                     "lastIndication": {"period": "2026-11-30", "indication": info["current_reading"]}}
                    for key, info in self.info.items()
                ]
                target = counters[1] if field == "enableTransfer" else counters[1]["lastIndication"]
                if value is None:
                    del target[field]
                else:
                    target[field] = value
                client._session.request.return_value = FakeResponse(200, {
                    "data": [{"userPlaceId": 1, "activeCounters": counters}],
                })
                with self.assertRaises(namespace["UpdateFailed"]):
                    self.coordinator._submit()
                client._session.request.assert_called_once()
                self.assertEqual(client._session.request.call_args.args[0], "GET")

    def test_rejected_put_after_delete_is_still_partial(self):
        self.set_current_period()
        self.client.send_reading.side_effect = api.MosRuApiError('rejected')
        result = self.coordinator._submit(replace=True)
        self.assertEqual(result['last_status'], 'partial')
        self.assertEqual(result['operation_results']['холодная']['stage'], 'send_rejected_after_delete')

    def test_auth_failure_after_first_write_preserves_guard_for_reauth(self):
        self.client.send_reading.side_effect = [{}, api.MosRuAuthError('expired')]
        with self.assertRaises(namespace['ConfigEntryAuthFailed']) as caught:
            self.coordinator._submit()
        self.assertEqual(caught.exception.operation_result['last_status'], 'partial')
        self.assertEqual(caught.exception.operation_result['last_cold'], 106)

    def test_already_submitted_is_not_a_new_sent_reading(self):
        self.client.send_reading.side_effect = api.MosRuAlreadySubmittedError()
        result = self.coordinator._submit()
        self.assertEqual(result['last_status'], 'already_submitted')
        self.assertNotIn('last_cold', result)
        self.assertNotIn('last_submitted_at', result)

    def test_current_closed_period_is_already_submitted_without_put(self):
        self.set_current_period()
        for info in self.info.values():
            info['readonly'] = True
        result = self.coordinator._submit()
        self.assertEqual(result['last_status'], 'already_submitted')
        self.assert_no_writes()

    def test_current_period_with_transfer_enabled_skips_only_submitted_counter(self):
        self.info['cold']['reading_period'] = '2026-12-31'
        result = self.coordinator._submit()
        self.assertEqual(result['operation_results']['холодная']['stage'], 'already_submitted')
        self.client.send_reading.assert_called_once_with('synthetic-place', 'hot', 52, period='2026-12-31')
        self.client.remove_last_indication.assert_not_called()

    def test_period_used_for_replace_and_duplicate_check_on_january_third(self):
        self.now.return_value = datetime(2027, 1, 3, tzinfo=timezone.utc)
        for state in self.states.values():
            state.last_reported = self.now()
        self.set_current_period()
        self.assertEqual(self.coordinator._submit()['last_status'], 'already_submitted')
        self.assert_no_writes()
        self.coordinator._last_write_at = float('-inf')
        self.coordinator._submit(replace=True)
        self.assertEqual(self.client.remove_last_indication.call_count, 2)
        self.assertEqual([call.kwargs['period'] for call in self.client.send_reading.call_args_list],
                         ['2026-12-31', '2026-12-31'])

    def poll_after_restart(self, data, options=None):
        # New coordinator, JSON round-trip through the config entry, no in-memory state.
        entry = SimpleNamespace(data=json.loads(json.dumps(data)), options=options or {})
        coordinator = namespace['MosRuWaterCoordinator']()
        coordinator._entry = entry
        coordinator._io_lock = threading.Lock()
        coordinator._last_write_at = float('-inf')
        coordinator._invalidate_client = Mock()
        coordinator._prepare_client = self.coordinator._prepare_client
        coordinator._persist_user_place_id = Mock()
        coordinator._persist_cookies = Mock()
        coordinator.hass = SimpleNamespace(
            states=self.coordinator.hass.states,
            async_add_executor_job=AsyncMock(side_effect=lambda fn: fn()),
            config_entries=SimpleNamespace(
                async_update_entry=lambda entry, data: setattr(entry, 'data', data)
            ),
        )
        result = asyncio.run(coordinator._async_update_data())
        return result, entry.data

    def test_incomplete_sources_do_not_trigger_writes_or_merge_snapshots(self):
        client = api.MosRuClient()
        client._session = Mock()
        self.coordinator._prepare_client.return_value = (client, "1")
        client._session.request.side_effect = [
            FakeResponse(200, {"data": [{"userPlaceId": 1, "activeCounters": [{
                "counterId": "cold", "enableTransfer": True,
                "lastIndication": {"period": "2026-11-30", "indication": 100},
            }]}]}),
            FakeResponse(200, {"data": {"userPlaceId": 1, "counters": [{
                "counterId": "hot", "isActive": True, "lastPeriodValue": 50,
                "lastPeriod": "2026-11-30",
            }]}}),
        ]
        result, _ = self.poll_after_restart(self.config)
        self.assertIsNone(result["cold_current"])
        self.assertEqual(result["hot_current"], 50)
        self.assertTrue(result["cold_readonly"])
        self.assertTrue(result["hot_readonly"])
        self.assertEqual([x.args[0] for x in client._session.request.call_args_list], ["GET", "GET"])

    def test_poll_checks_all_configured_meter_ids(self):
        self.configure_four_meters()
        self.poll_after_restart(self.config)
        self.assertEqual(self.client.get_device_info.call_args_list[0].kwargs["expected_ids"],
                         {"cold", "hot", "cold-extra", "hot-extra"})

    def test_fallback_is_read_only_for_auto_manual_and_replace(self):
        for info in self.info.values():
            info.update(fallback=True, readonly=True)
        result, _ = self.poll_after_restart(self.config)
        self.assertTrue(result["cold_readonly"])
        self.assertTrue(result["hot_readonly"])
        self.assertEqual(result["cold_current"], 100)
        self.assert_no_writes()
        for replace in (False, True):
            self.coordinator._last_write_at = float("-inf")
            with self.assertRaises(namespace["UpdateFailed"]):
                self.coordinator._submit(replace=replace)
            self.assert_no_writes()

    def test_existing_pair_uses_options_over_entry_data(self):
        options = {**self.config, "submit_day": 20}
        data = {**self.config, "cold_counter_id": "old-cold", "hot_counter_id": "old-hot",
                "cold_entity": "sensor.old_cold", "hot_entity": "sensor.old_hot", "submit_day": 15}
        result, saved = self.poll_after_restart(data, options)
        self.assertEqual(result["last_status"], "success")
        self.assertEqual([call.args[1] for call in self.client.send_reading.call_args_list],
                         ["cold", "hot"])
        self.assertEqual(saved["last_submission"]["scope"]["meters"],
                         {"холодная": "cold", "горячая": "hot"})
        self.assertEqual(saved["cold_counter_id"], "old-cold")
        self.client.reset_mock()
        restored, _ = self.poll_after_restart(saved, options)
        self.assert_no_writes()
        self.assertEqual(restored["operation_results"], result["operation_results"])

    def test_single_meter_submit_and_restart(self):
        for kind, label, value in (("cold", "холодная", 106), ("hot", "горячая", 52)):
            with self.subTest(kind=kind):
                config = {kind + "_counter_id": kind, kind + "_entity": "sensor." + kind}
                self.client.reset_mock()
                initial, saved = self.poll_after_restart(config)
                self.client.send_reading.assert_called_once_with(
                    "synthetic-place", kind, value, period="2026-12-31"
                )
                self.client.remove_last_indication.assert_not_called()
                self.assertEqual(initial["last_status"], "success")
                self.assertEqual(initial["operation_results"], {label: {"stage": "submitted", "value": value}})
                self.assertEqual(initial["last_" + kind], value)
                self.assertEqual(saved["last_submission"]["scope"]["meters"], {label: kind})
                self.client.reset_mock()
                restored, _ = self.poll_after_restart(saved)
                self.assert_no_writes()
                self.assertEqual(restored["last_status"], "success")
                self.assertTrue(restored[kind + "_readonly"])
                other = "cold" if kind == "hot" else "hot"
                self.assertNotIn(other + "_readonly", restored)
                self.assertNotIn("last_" + other, restored)

    def test_single_meter_already_submitted_and_explicit_replacement(self):
        for kind in ("cold", "hot"):
            with self.subTest(kind=kind):
                self.config.clear()
                self.config.update({kind + "_counter_id": kind, kind + "_entity": "sensor." + kind})
                self.set_current_period()
                self.client.reset_mock()
                self.coordinator._last_write_at = float("-inf")
                self.assertEqual(self.coordinator._submit()["last_status"], "already_submitted")
                self.assert_no_writes()
                self.coordinator._last_write_at = float("-inf")
                self.assertEqual(self.coordinator._submit(replace=True)["last_status"], "success")
                self.client.remove_last_indication.assert_called_once_with("synthetic-place", kind)
                self.client.send_reading.assert_called_once()

    def test_missing_or_incomplete_primary_binding_rejected_before_writes(self):
        for config in ({}, {"cold_counter_id": "cold"}, {"hot_entity": "sensor.hot"},
                       {"cold_counter_id": "cold", "cold_entity": "sensor.cold", "hot_counter_id": "hot"}):
            with self.subTest(config=config):
                self.config.clear()
                self.config.update(config)
                self.coordinator._last_write_at = float("-inf")
                with self.assertRaises(namespace["UpdateFailed"]):
                    self.coordinator._submit()
                self.assert_no_writes()
                self.coordinator._prepare_client.assert_not_called()

    def test_restart_restores_success_and_skips_stale_portal(self):
        initial, saved = self.poll_after_restart(self.config)
        self.assertEqual(self.client.send_reading.call_count, 2)
        self.client.reset_mock()
        restored, _ = self.poll_after_restart(saved)
        self.assert_no_writes()
        self.assertEqual(restored['last_status'], 'success')
        self.assertEqual(restored['last_submitted_at'], initial['last_submitted_at'].isoformat())
        self.assertEqual(restored['operation_results'], initial['operation_results'])
        self.assertTrue(restored['cold_readonly'])
        self.assertTrue(restored['hot_readonly'])

    def test_restart_without_saved_state_skips_both_current_counters(self):
        self.set_current_period()
        result, _ = self.poll_after_restart(self.config)
        self.assert_no_writes()
        self.assertEqual(result['last_status'], 'already_submitted')
        self.assertNotIn('last_submitted_at', result)
        self.assertTrue(result['cold_readonly'])
        self.assertTrue(result['hot_readonly'])

    def test_upgrade_after_submit_day_recognizes_portal_without_inventing_timestamp(self):
        self.now.return_value += timedelta(days=4)
        self.set_current_period()
        result, _ = self.poll_after_restart(self.config)
        self.assert_no_writes()
        self.assertEqual(result['last_status'], 'already_submitted')
        self.assertNotIn('last_submitted_at', result)

    def test_restart_after_success_on_a_later_day(self):
        initial, saved = self.poll_after_restart(self.config)
        self.now.return_value += timedelta(days=4)
        self.client.reset_mock()
        result, _ = self.poll_after_restart(saved)
        self.assert_no_writes()
        self.assertEqual(result['last_status'], 'success')
        self.assertEqual(result['last_submitted_at'], initial['last_submitted_at'].isoformat())
        self.assertTrue(result['cold_readonly'])

    def test_restart_after_partial_does_not_retry_unknown_write(self):
        self.client.send_reading.side_effect = [{}, api.MosRuTemporaryError('timeout')]
        initial, saved = self.poll_after_restart(self.config)
        self.assertEqual(initial['last_status'], 'partial')
        self.client.reset_mock()
        restored, _ = self.poll_after_restart(saved)
        self.assert_no_writes()
        self.assertEqual(restored['last_status'], 'partial')
        self.assertEqual(restored['operation_results'], initial['operation_results'])

    def test_http_error_after_put_persists_partial_instead_of_retrying(self):
        client = api.MosRuClient()
        client._session = Mock()
        self.coordinator._prepare_client.return_value = (client, "1")
        primary = FakeResponse(200, {"data": [{"userPlaceId": 1, "activeCounters": [
            {"counterId": key, "enableTransfer": True,
             "lastIndication": {"period": info["reading_period"], "indication": info["current_reading"]}}
            for key, info in self.info.items()
        ]}]})
        client._session.request.side_effect = [
            primary, primary, FakeResponse(200, {"error": "Ошибка сервиса"}), primary,
        ]
        result, saved = self.poll_after_restart(self.config)
        self.assertEqual(result["last_status"], "partial")
        restored, _ = self.poll_after_restart(saved)
        self.assertEqual(restored["last_status"], "partial")
        self.assertEqual([x.args[0] for x in client._session.request.call_args_list],
                         ["GET", "GET", "PUT", "GET"])

    def test_partial_blocks_button_and_replace_until_confirmed_retry(self):
        self.client.send_reading.side_effect = [{}, api.MosRuUncertainWriteError()]
        _, saved = self.poll_after_restart(self.config)
        self.client.reset_mock()
        self.client.send_reading.side_effect = None
        self.coordinator._entry = SimpleNamespace(data=saved, options={})
        self.coordinator._get_effective_config.side_effect = lambda: self.coordinator._entry.data
        self.coordinator._persist_user_place_id = Mock()
        self.coordinator._persist_cookies = Mock()
        self.coordinator.hass.async_add_executor_job = AsyncMock(side_effect=lambda fn: fn())
        self.coordinator.hass.config_entries = SimpleNamespace(
            async_update_entry=lambda entry, data: setattr(entry, "data", data)
        )
        for operation in (self.coordinator.async_submit_now, self.coordinator.async_replace_readings):
            self.coordinator._last_manual_at = self.coordinator._last_write_at = float("-inf")
            with self.assertRaises(namespace["UpdateFailed"]):
                asyncio.run(operation())
            self.assert_no_writes()
        self.coordinator._last_manual_at = self.coordinator._last_write_at = float("-inf")
        result = asyncio.run(self.coordinator.async_retry_readings())
        self.assertEqual(result["last_status"], "success")
        self.client.send_reading.assert_called_once_with("synthetic-place", "hot", 52, period="2026-12-31")
        self.client.remove_last_indication.assert_not_called()
        self.client.reset_mock()
        restored, _ = self.poll_after_restart(self.coordinator._entry.data)
        self.assertEqual(restored["last_status"], "success")
        self.assert_no_writes()

    def test_confirmed_retry_resolves_portal_confirmed_partial_without_writes(self):
        self.client.send_reading.side_effect = api.MosRuUncertainWriteError()
        _, saved = self.poll_after_restart(self.config)
        self.client.reset_mock()
        self.set_current_period()
        self.config.update(saved)
        self.coordinator._entry = SimpleNamespace(data=self.config, options={})
        self.coordinator.hass.config_entries = SimpleNamespace(
            async_update_entry=lambda entry, data: setattr(entry, "data", data)
        )
        result = self.coordinator._submit(confirmed_retry=True)
        self.assertEqual(result["last_status"], "already_submitted")
        self.coordinator._persist_operation_guard(result, confirmed_retry=True)
        restored, _ = self.poll_after_restart(self.coordinator._entry.data)
        self.assertEqual(restored["last_status"], "already_submitted")
        self.assert_no_writes()

    def restart_after_failed_replacement(self, stage="send_unknown_after_delete"):
        _, saved = self.poll_after_restart(self.config)
        self.assertEqual(saved["last_submission"]["confirmed_ids"], ["cold", "hot"])
        self.set_current_period()
        self.coordinator._entry = SimpleNamespace(data=saved, options={})
        self.coordinator._get_effective_config.side_effect = lambda: self.coordinator._entry.data
        self.coordinator.hass.config_entries = SimpleNamespace(
            async_update_entry=lambda entry, data: setattr(entry, "data", data)
        )
        self.client.reset_mock()
        if stage == "delete_unknown":
            self.client.remove_last_indication.side_effect = api.MosRuUncertainWriteError()
        elif stage == "send_rejected_after_delete":
            self.client.send_reading.side_effect = api.MosRuApiError("rejected")
        else:
            self.client.send_reading.side_effect = api.MosRuUncertainWriteError()
        result = self.coordinator._submit(replace=True)
        self.assertEqual(result["operation_results"]["холодная"]["stage"], stage)
        self.coordinator._persist_operation_guard(result)
        stored = self.coordinator._entry.data
        self.assertEqual(stored["last_submission"]["confirmed_ids"], ["hot"])
        self.client.reset_mock(side_effect=True)
        self.client.get_device_info.return_value = self.info
        self.coordinator._last_write_at = float("-inf")
        return stored

    def assert_retry_only_sends_missing_meter(self, stage):
        stored = self.restart_after_failed_replacement(stage)
        self.info["cold"]["reading_period"] = "2026-11-30"
        restored, self.coordinator._entry.data = self.poll_after_restart(stored)
        self.assertEqual(restored["last_status"], "partial")
        self.assert_no_writes()
        result = self.coordinator._submit(confirmed_retry=True)
        self.assertEqual(result["last_status"], "success")
        self.client.remove_last_indication.assert_not_called()
        self.client.send_reading.assert_called_once_with(
            "synthetic-place", "cold", 106, period="2026-12-31"
        )
    def test_retry_after_replacement_only_sends_missing_meter(self):
        self.assert_retry_only_sends_missing_meter("send_unknown_after_delete")

    def test_retry_after_rejected_replacement_only_sends_missing_meter(self):
        self.assert_retry_only_sends_missing_meter("send_rejected_after_delete")

    def test_retry_after_uncertain_delete_only_sends_missing_meter(self):
        self.assert_retry_only_sends_missing_meter("delete_unknown")

    def test_retry_after_replacement_respects_current_portal_period(self):
        stored = self.restart_after_failed_replacement()
        restored, self.coordinator._entry.data = self.poll_after_restart(stored)
        self.assertEqual(restored["last_status"], "partial")
        result = self.coordinator._submit(confirmed_retry=True)
        self.assertEqual(result["last_status"], "already_submitted")
        self.assert_no_writes()

    def test_retry_after_replacement_ignores_stale_confirmation_from_old_build(self):
        stored = self.restart_after_failed_replacement()
        stored["last_submission"]["confirmed_ids"] = ["cold", "hot"]
        self.info["cold"]["reading_period"] = "2026-11-30"
        _, self.coordinator._entry.data = self.poll_after_restart(stored)
        self.assert_no_writes()
        self.coordinator._submit(confirmed_retry=True)
        self.client.send_reading.assert_called_once_with(
            "synthetic-place", "cold", 106, period="2026-12-31"
        )
        self.client.remove_last_indication.assert_not_called()

    def test_confirmed_retry_requires_partial_and_unchanged_bindings(self):
        with self.assertRaises(namespace["UpdateFailed"]):
            self.coordinator._submit(confirmed_retry=True)
        self.assert_no_writes()
        self.client.send_reading.side_effect = api.MosRuUncertainWriteError()
        _, saved = self.poll_after_restart(self.config)
        self.config.update(saved)
        self.configure_four_meters()
        self.client.reset_mock()
        self.coordinator._last_write_at = float("-inf")
        with self.assertRaises(namespace["UpdateFailed"]):
            self.coordinator._submit(confirmed_retry=True)
        self.assert_no_writes()

    def test_legacy_partial_blocks_ordinary_manual_submit(self):
        self.config["submission_blocked_month"] = "2026-12"
        with self.assertRaises(namespace["UpdateFailed"]):
            self.coordinator._submit()
        self.assert_no_writes()

    def test_partial_survives_added_meter_and_restart_with_old_config_entry(self):
        self.config[const.CONF_USER_PLACE_ID] = "synthetic-place"
        self.client.send_reading.side_effect = api.MosRuUncertainWriteError()
        initial, saved = self.poll_after_restart(self.config)
        saved["last_submission"].pop("confirmed_ids")
        self.client.reset_mock()
        self.configure_four_meters()
        options = {const.CONF_EXTRA_METERS: {"cold-extra": "sensor.cold_extra"}}
        restored, entry = self.poll_after_restart(saved, options)
        self.assert_no_writes()
        self.assertEqual(restored["last_status"], "partial")
        self.assertEqual(restored["operation_results"], initial["operation_results"])
        self.assertEqual(entry["last_submission"], saved["last_submission"])
        self.config.update(entry)
        self.config.update(options)
        with self.assertRaises(namespace["UpdateFailed"]):
            self.coordinator._submit()
        self.assert_no_writes()

    def test_added_meter_after_success_only_sends_new_meter(self):
        _, saved = self.poll_after_restart(self.config)
        saved["last_submission"].pop("confirmed_ids")
        self.client.reset_mock()
        self.configure_four_meters()
        options = {const.CONF_EXTRA_METERS: {"cold-extra": "sensor.cold_extra"}}
        result, entry = self.poll_after_restart(saved, options)
        self.client.send_reading.assert_called_once_with(
            "synthetic-place", "cold-extra", 106, period="2026-12-31"
        )
        self.assertEqual(result["last_status"], "success")
        self.assertEqual(result["operation_results"]["холодная"]["stage"], "already_submitted")
        self.assertEqual(result["operation_results"]["горячая"]["stage"], "already_submitted")
        self.client.reset_mock()
        self.poll_after_restart(entry, options)
        self.assert_no_writes()

    def test_removed_and_readded_meter_is_not_sent_again(self):
        self.configure_four_meters()
        _, saved = self.poll_after_restart(self.config)
        self.client.reset_mock()
        _, saved = self.poll_after_restart(saved, {const.CONF_EXTRA_METERS: {}})
        self.assert_no_writes()
        self.poll_after_restart(saved, self.config)
        self.assert_no_writes()

    def test_confirmed_id_survives_intervening_send_while_meter_is_unbound(self):
        self.configure_four_meters()
        first = {**self.config, const.CONF_EXTRA_METERS: {"cold-extra": "sensor.cold_extra"}}
        _, saved = self.poll_after_restart(first)
        self.client.reset_mock()
        second = {const.CONF_EXTRA_METERS: {"hot-extra": "sensor.hot_extra"}}
        _, saved = self.poll_after_restart(saved, second)
        self.client.send_reading.assert_called_once_with(
            "synthetic-place", "hot-extra", 52, period="2026-12-31"
        )
        self.client.reset_mock()
        self.poll_after_restart(saved, self.config)
        self.assert_no_writes()

    def test_rebound_primary_id_does_not_inherit_previous_meter_status(self):
        _, saved = self.poll_after_restart(self.config)
        self.client.reset_mock()
        self.configure_four_meters()
        options = {const.CONF_COLD_ID: "cold-extra", const.CONF_COLD_ENTITY: "sensor.cold_extra"}
        self.now.return_value += timedelta(days=1)
        result, _ = self.poll_after_restart(saved, options)
        self.assertNotIn("last_cold", result)
        self.assertFalse(result["cold_readonly"])
        self.assertTrue(result["hot_readonly"])
        self.assert_no_writes()

    def test_partial_does_not_block_next_period_or_other_place(self):
        self.client.send_reading.side_effect = api.MosRuUncertainWriteError()
        _, saved = self.poll_after_restart(self.config)
        self.client.send_reading.side_effect = None
        self.client.reset_mock()
        self.poll_after_restart({**saved, const.CONF_USER_PLACE_ID: "new-place"})
        self.assertEqual(self.client.send_reading.call_count, 2)
        self.client.reset_mock()
        self.now.return_value = datetime(2027, 1, 20, tzinfo=timezone.utc)
        for state in self.states.values():
            state.last_reported = self.now()
        self.poll_after_restart(saved)
        self.assertEqual(self.client.send_reading.call_count, 2)

    def test_saved_result_does_not_block_next_period_or_another_place(self):
        _, saved = self.poll_after_restart(self.config)
        self.client.reset_mock()
        self.poll_after_restart({**saved, const.CONF_USER_PLACE_ID: 'new-place'})
        self.assertEqual(self.client.send_reading.call_count, 2)
        self.client.reset_mock()
        self.now.return_value = datetime(2027, 1, 20, tzinfo=timezone.utc)
        for state in self.states.values():
            state.last_reported = self.now()
        self.poll_after_restart(saved)
        self.assertEqual(self.client.send_reading.call_count, 2)
        self.assertEqual(self.client.send_reading.call_args.kwargs['period'], '2027-01-31')

    def test_repeated_manual_submit_skips_stale_portal_after_restart(self):
        _, saved = self.poll_after_restart(self.config)
        self.client.reset_mock()
        self.config.update(saved)
        result = self.coordinator._submit()
        self.assertEqual(result['last_status'], 'already_submitted')
        self.assert_no_writes()

    def test_partial_guard_is_persisted_and_cleared_only_after_confirmed_write(self):
        self.coordinator._entry = SimpleNamespace(data=self.config, options={})
        self.coordinator._get_effective_config.side_effect = lambda: self.coordinator._entry.data
        updates = []
        def update(entry, *, data):
            entry.data = data
            updates.append(data)
        self.coordinator.hass.config_entries = SimpleNamespace(async_update_entry=update)
        partial = {'last_status': 'partial', 'submission_period': '2026-12-31',
                   'operation_results': {'холодная': {'stage': 'send_unknown'}}}
        self.coordinator._persist_operation_guard(partial)
        self.assertEqual(updates[-1]['last_submission']['last_status'], 'partial')
        self.coordinator._persist_operation_guard({**partial, 'last_status': 'already_submitted'})
        self.assertEqual(updates[-1]['last_submission']['last_status'], 'partial')
        self.coordinator._persist_operation_guard({**partial, 'last_status': 'success'})
        self.assertEqual(updates[-1]['last_submission']['last_status'], 'success')

    def test_legacy_partial_guard_survives_upgrade(self):
        result, _ = self.poll_after_restart({
            **self.config, 'submission_blocked_month': '2026-12',
            'last_operation': {'холодная': {'stage': 'send_unknown'}},
        })
        self.assert_no_writes()
        self.assertEqual(result['last_status'], 'partial')

    def test_concurrent_replace_and_poll_do_not_share_session(self):
        self.set_current_period()
        started, release = threading.Event(), threading.Event()
        def send(*args, **kwargs):
            started.set()
            self.assertTrue(release.wait(2))
            return {}
        self.client.send_reading.side_effect = send
        with ThreadPoolExecutor(max_workers=2) as executor:
            future = executor.submit(self.coordinator._submit, replace=True)
            self.assertTrue(started.wait(2))
            try:
                with self.assertRaises(namespace['UpdateFailed']):
                    self.coordinator._submit(replace=True)
                with self.assertRaises(api.MosRuTemporaryError):
                    self.coordinator._fetch_device_info()
                self.assertEqual(self.client.remove_last_indication.call_count, 1)
            finally:
                release.set()
            future.result()
        self.assertEqual(self.client.remove_last_indication.call_count, 2)

    def test_writes_have_cooldown(self):
        self.coordinator._submit()
        with self.assertRaises(namespace['UpdateFailed']):
            self.coordinator._submit(replace=True)
        self.client.remove_last_indication.assert_not_called()


class HttpBoundaryTests(unittest.TestCase):
    def test_urls_reject_untrusted_origins(self):
        for url in ('http://login.mos.ru/x', 'https://login.mos.ru.evil.example/x',
                    'https://127.0.0.1/x', 'https://user:pass@login.mos.ru/x',
                    'https://login.mos.ru:8443/x', 'https://login.mos.ru/x\n',
                    'https://login.mos.ru/x)[injected](https://evil.example)'):
            with self.subTest(url=url), self.assertRaises(api.MosRuApiError):
                api.trusted_url(url)
        self.assertEqual(api.trusted_url('https://login.mos.ru/qr/mm/?code=test', qr=True),
                         'https://login.mos.ru/qr/mm/?code=test')
        with self.assertRaises(api.MosRuApiError):
            api.trusted_url('https://www.mos.ru/qr', qr=True)

    def test_redirect_is_checked_before_second_request(self):
        calls = []
        class Adapter(requests.adapters.BaseAdapter):
            def send(self, request, **kwargs):
                calls.append(request.url)
                response = requests.Response()
                response.status_code = 302
                response.headers['Location'] = 'https://evil.example/steal'
                response.url = request.url
                response.request = request
                response.raw = io.BytesIO(b'')
                return response
            def close(self): pass
        session = api.MosRuSession()
        session.mount('https://', Adapter())
        with self.assertRaises(api.MosRuApiError):
            session.post('https://login.mos.ru/sps/login/methods/sms', data={'sms-code': 'synthetic'})
        self.assertEqual(calls, ['https://login.mos.ru/sps/login/methods/sms'])

    def test_response_limit(self):
        response = requests.Response()
        response.raw = io.BytesIO(b'x' * (api._MAX_RESPONSE_BYTES + 1))
        with self.assertRaises(requests.RequestException):
            api.MosRuSession._bounded_response(response)

    def test_poll_does_not_log_redirect_tokens_or_html(self):
        client = api.MosRuClient()
        response = Mock(status_code=302, headers={'Location': 'https://login.mos.ru/?code=SECRET'})
        client._session = Mock()
        client._session.get.return_value = response
        with self.assertLogs(api._LOGGER, level='ERROR') as captured:
            with self.assertRaises(api.MosRuApiError) as error:
                client.poll_qr()
        self.assertNotIn('SECRET', str(error.exception) + ''.join(captured.output))


class QrArtifactTests(unittest.TestCase):
    def setUp(self):
        tree = ast.parse((ROOT / 'config_flow.py').read_text())
        nodes = [node for node in tree.body if isinstance(node, ast.FunctionDef)
                 and node.name in ('_write_qr_svg', '_delete_qr_svg')]
        module = ast.Module(body=nodes, type_ignores=[])
        self.namespace = dict(os=os, re=re, secrets=secrets, time=time,
            trusted_url=api.trusted_url, _QR_FILE='mosru_water_qr.svg', _LOGGER=Mock())
        exec(compile(ast.fix_missing_locations(module), 'qr_artifacts', 'exec'), self.namespace)

    def test_random_per_flow_files_cleanup_and_no_cross_flow_delete(self):
        with tempfile.TemporaryDirectory() as directory:
            legacy = Path(directory) / 'mosru_water_qr.svg'
            legacy.write_text('obsolete')
            urls = [self.namespace['_write_qr_svg'](directory, 'https://login.mos.ru/qr/mm/?code=test', 1)
                    for _ in range(2)]
            self.assertNotEqual(urls[0], urls[1])
            self.assertFalse(legacy.exists())
            self.assertEqual(len(list(Path(directory).glob('*.svg'))), 2)
            self.namespace['_delete_qr_svg'](directory, urls[0])
            self.assertEqual(len(list(Path(directory).glob('*.svg'))), 1)
            self.namespace['_delete_qr_svg'](directory, '/local/../unrelated.svg')
            self.assertEqual(len(list(Path(directory).glob('*.svg'))), 1)
            self.namespace['_delete_qr_svg'](directory, urls[1])
            self.assertFalse(list(Path(directory).glob('*.svg')))


class ServiceAuthorizationTests(unittest.IsolatedAsyncioTestCase):
    async def test_unload_refuses_running_portal_operation(self):
        tree = ast.parse((ROOT / '__init__.py').read_text())
        method = next(node for node in tree.body if isinstance(node, ast.AsyncFunctionDef)
                      and node.name == 'async_unload_entry')
        module = ast.Module(body=[ast.ImportFrom(module='__future__', names=[ast.alias(name='annotations')], level=0), method], type_ignores=[])
        ns = dict(DOMAIN='mosru_water', PLATFORMS=['sensor', 'button'],
                  SERVICE_REPLACE_READINGS='replace_readings', SERVICE_RETRY_READINGS='retry_readings')
        exec(compile(ast.fix_missing_locations(module), 'unload_entry', 'exec'), ns)
        lock = threading.Lock()
        coordinator = SimpleNamespace(_io_lock=lock, _manual_pending=False)
        hass = SimpleNamespace(data={'mosru_water': {'entry': coordinator}},
            config_entries=SimpleNamespace(async_unload_platforms=AsyncMock(return_value=True)),
            services=SimpleNamespace(async_remove=Mock()))
        with lock:
            self.assertFalse(await ns['async_unload_entry'](hass, SimpleNamespace(entry_id='entry')))
        hass.config_entries.async_unload_platforms.assert_not_called()
        self.assertTrue(await ns['async_unload_entry'](hass, SimpleNamespace(entry_id='entry')))
        self.assertEqual([x.args[1] for x in hass.services.async_remove.call_args_list],
                         ["replace_readings", "retry_readings"])

    async def test_confirmation_and_admin_registration(self):
        tree = ast.parse((ROOT / '__init__.py').read_text())
        method = next(node for node in tree.body if isinstance(node, ast.FunctionDef)
                      and node.name == '_async_register_services')
        module = ast.Module(body=[ast.ImportFrom(module='__future__', names=[ast.alias(name='annotations')], level=0), method], type_ignores=[])
        registration = Mock()
        validation = type('ServiceValidationError', (Exception,), {})
        ns = dict(DOMAIN='mosru_water', SERVICE_REPLACE_READINGS='replace_readings',
                  SERVICE_RETRY_READINGS='retry_readings', ATTR_ENTRY_ID='entry_id',
                  _REPLACE_SCHEMA=None, _RETRY_SCHEMA=None,
                  async_register_admin_service=registration, ServiceValidationError=validation)
        exec(compile(ast.fix_missing_locations(module), 'service_registration', 'exec'), ns)
        coordinator = SimpleNamespace(async_replace_readings=AsyncMock(return_value={'last_status': 'success'}),
            data={}, async_set_updated_data=Mock())
        hass = SimpleNamespace(services=SimpleNamespace(has_service=lambda *args: False),
                               data={'mosru_water': {'entry': coordinator}})
        ns['_async_register_services'](hass)
        handlers = {call.args[2]: call.args[3] for call in registration.call_args_list}
        handler = handlers["replace_readings"]
        with self.assertRaises(validation):
            await handler(SimpleNamespace(data={}))
        coordinator.async_replace_readings.assert_not_called()
        await handler(SimpleNamespace(data={'confirm': True}))
        coordinator.async_replace_readings.assert_awaited_once()
        retry = handlers["retry_readings"]
        coordinator.async_retry_readings = AsyncMock(return_value={"last_status": "success"})
        for data in ({}, {"confirm_checked": False}, {"confirm": True}, {"confirm_checked": 1}):
            with self.assertRaises(validation):
                await retry(SimpleNamespace(data=data))
        coordinator.async_retry_readings.assert_not_called()
        hass.data["mosru_water"]["other"] = Mock()
        with self.assertRaises(validation):
            await retry(SimpleNamespace(data={"confirm_checked": True}))
        await retry(SimpleNamespace(data={"entry_id": "entry", "confirm_checked": True}))
        coordinator.async_retry_readings.assert_awaited_once()
        coordinator.async_replace_readings.assert_awaited_once()
        coordinator.async_set_updated_data.assert_called_with({"last_status": "success"})


if __name__ == '__main__':
    unittest.main()
