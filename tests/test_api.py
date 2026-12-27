"""Тесты клиента ed.mos.ru. Сеть не используется: сессия подменяется заглушкой.

Запуск:  python3 -m unittest discover -s tests -v
Требуется requests (импортируется api.py). Homeassistant не нужен — api.py от него
не зависит.

Ответы портала взяты из реальных HAR-записей: важно, чтобы тесты проверяли
фактические форматы ed.mos.ru, а не представление о них.
"""
from __future__ import annotations

import importlib.util
import json
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

# Грузим api.py напрямую, минуя пакет: mosru_water/__init__.py импортирует
# homeassistant и voluptuous, а сам api.py от них не зависит.
_API_PATH = (
    Path(__file__).resolve().parents[1]
    / "custom_components" / "mosru_water" / "api.py"
)
_spec = importlib.util.spec_from_file_location("mosru_water_api", _API_PATH)
api = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(api)

MosRuAlreadySubmittedError = api.MosRuAlreadySubmittedError
MosRuApiError = api.MosRuApiError
MosRuAuthError = api.MosRuAuthError
MosRuClient = api.MosRuClient
MosRuTemporaryError = api.MosRuTemporaryError
_parse_api_response = api._parse_api_response
_parse_form = api._parse_form
_period_end_of_month = api._period_end_of_month
_auth_controls_summary = api._auth_controls_summary


class FakeResponse:
    """Минимальная замена requests.Response для _parse_api_response."""

    def __init__(self, status_code: int, payload, *, text: str | None = None):
        self.status_code = status_code
        self._payload = payload
        self.text = text if text is not None else json.dumps(payload)

    @property
    def ok(self) -> bool:
        return 200 <= self.status_code < 400

    def json(self):
        if self._payload is _INVALID:
            raise ValueError("not json")
        return self._payload


_INVALID = object()


class PeriodTest(unittest.TestCase):
    """period в запросе — конец расчётного месяца, а не дата отправки."""

    def test_end_of_month(self):
        self.assertEqual(_period_end_of_month(date(2026, 8, 19)), "2026-08-31")

    def test_february_leap(self):
        self.assertEqual(_period_end_of_month(date(2024, 2, 5)), "2024-02-29")

    def test_february_non_leap(self):
        self.assertEqual(_period_end_of_month(date(2026, 2, 5)), "2026-02-28")

    def test_last_day_stays(self):
        self.assertEqual(_period_end_of_month(date(2026, 4, 30)), "2026-04-30")

    def test_first_three_days_use_previous_month(self):
        for day in (1, 2, 3):
            with self.subTest(day=day):
                self.assertEqual(_period_end_of_month(date(2027, 1, day)), "2026-12-31")
        self.assertEqual(_period_end_of_month(date(2027, 1, 4)), "2027-01-31")
        self.assertEqual(_period_end_of_month(date(2024, 3, 3)), "2024-02-29")


class ParseResponseTest(unittest.TestCase):
    """Разбор ответов: главное — не считать провал успехом."""

    def test_success_passthrough(self):
        payload = {"data": {"result": True, "counterId": 900101}}
        self.assertEqual(_parse_api_response(FakeResponse(200, payload)), payload)

    def test_already_submitted_is_dedicated_error(self):
        # Реальный ответ ed.mos.ru при повторной отправке за тот же период.
        resp = FakeResponse(400, {"code": 400, "error": "Показание за данный период уже внесено."})
        with self.assertRaises(MosRuAlreadySubmittedError):
            _parse_api_response(resp)


class AuthControlsProbeTest(unittest.TestCase):
    def test_reports_control_shape_without_hidden_values_or_query_values(self):
        html = """
        <form action="/sps/login/methods2/sms?bo=SECRET&lang=ru">
          <input type="hidden" name="csrf" value="SECRET-CSRF">
          <button type="submit" name="action" value="sendSms">SMS</button>
          <a href="/sps/login/resend?token=SECRET">Resend</a>
        </form>
        """

        summary = _auth_controls_summary(html)

        self.assertIn(
            {"tag": "form", "action": "/sps/login/methods2/sms",
             "action_query_keys": "bo,lang"}, summary)
        self.assertIn({"tag": "input"}, summary)
        self.assertIn(
            {"tag": "button", "type": "submit", "name": "action",
             "value": "sendSms"}, summary)
        self.assertIn(
            {"tag": "a", "href": "/sps/login/resend",
             "href_query_keys": "token"}, summary)
        self.assertNotIn("SECRET", repr(summary))

    def test_404_is_error_not_success(self):
        """Регресс: POST /reading отдавал 404, а код считал это успехом."""
        payload = {"code": "NOT_FOUND", "data": None,
                   "message": 'No route found for "POST /api/utility-meter/v1/reading"',
                   "errors": []}
        with self.assertRaises(MosRuApiError) as ctx:
            _parse_api_response(FakeResponse(404, payload))
        self.assertNotIsInstance(ctx.exception, MosRuTemporaryError)
        self.assertIn("404", str(ctx.exception))

    def test_auth_errors(self):
        for code in (401, 403):
            with self.subTest(code=code), self.assertRaises(MosRuAuthError):
                _parse_api_response(FakeResponse(code, {}))

    def test_transient_statuses_are_retryable(self):
        for code in (429, 500, 502, 503, 504):
            with self.subTest(code=code), self.assertRaises(MosRuTemporaryError):
                _parse_api_response(FakeResponse(code, {}))

    def test_retry_later_code_is_transient(self):
        resp = FakeResponse(200, {"code": "retry_later", "message": "позже"})
        with self.assertRaises(MosRuTemporaryError):
            _parse_api_response(resp)

    def test_other_error_string_is_api_error(self):
        resp = FakeResponse(400, {"code": 400, "error": "Некорректное показание"})
        with self.assertRaises(MosRuApiError) as ctx:
            _parse_api_response(resp)
        self.assertNotIsInstance(ctx.exception, MosRuAlreadySubmittedError)

    def test_non_json_body(self):
        with self.assertRaises(MosRuApiError):
            _parse_api_response(FakeResponse(200, _INVALID, text="<html>"))

    def test_non_dict_json(self):
        with self.assertRaises(MosRuApiError):
            _parse_api_response(FakeResponse(200, [1, 2, 3]))


class ClientCallsTest(unittest.TestCase):
    """Форма запросов к ed.mos.ru: метод, URL и параметры."""

    def setUp(self):
        self.client = MosRuClient()
        self.session = mock.Mock()
        self.client._session = self.session

    def _reply(self, status, payload):
        self.session.request.return_value = FakeResponse(status, payload)

    def test_send_reading_uses_put_and_int_indication(self):
        self._reply(200, {"data": {"result": True}})
        self.client.send_reading("900001", "900101", 483.74, period="2026-08-31")

        method, url = self.session.request.call_args[0]
        params = self.session.request.call_args.kwargs["params"]
        self.assertEqual(method, "PUT")
        self.assertTrue(url.endswith("/efp/counters/addIndications/"))
        self.assertEqual(params["userPlaceId"], "900001")
        self.assertEqual(params["counterId"], "900101")
        # Портал принимает только целые м³
        self.assertEqual(params["indication"], 484)
        self.assertIsInstance(params["indication"], int)
        self.assertEqual(params["period"], "2026-08-31")

    def test_send_reading_defaults_period_to_end_of_month(self):
        self._reply(200, {"data": {"result": True}})
        self.client.send_reading("900001", "900101", 100.0)
        params = self.session.request.call_args.kwargs["params"]
        self.assertEqual(params["period"], _period_end_of_month())

    def test_send_reading_rejects_result_false(self):
        self._reply(200, {"data": {"result": False}})
        with self.assertRaises(MosRuApiError):
            self.client.send_reading("900001", "900101", 100.0)

    def test_unknown_write_response_is_uncertain_without_retry(self):
        for method in (self.client.send_reading, self.client.remove_last_indication):
            args = ("900001", "900101", 100.0) if method == self.client.send_reading else ("900001", "900101")
            for payload in ({"data": {"success": True}}, {"data": {"result": "false"}},
                            {"data": {"result": 1}}, {"data": None}, [], _INVALID):
                with self.subTest(method=method.__name__, payload=payload):
                    self.session.request.reset_mock()
                    self.session.request.return_value = FakeResponse(200, payload, text="response")
                    with self.assertRaises(api.MosRuUncertainWriteError):
                        method(*args)
                    self.session.request.assert_called_once()

    def test_write_response_must_match_requested_meter_when_id_present(self):
        for method, args in (
            (self.client.send_reading, ("900001", "900101", 100.0)),
            (self.client.remove_last_indication, ("900001", "900101")),
        ):
            with self.subTest(method=method.__name__):
                self._reply(200, {"data": {"result": True, "counterId": 900102}})
                with self.assertRaises(api.MosRuUncertainWriteError):
                    method(*args)
                self._reply(200, {"data": {"result": True, "counterId": 900101}})
                method(*args)

    def test_http_success_with_error_does_not_confirm_write(self):
        for error in ("Ошибка сервиса", True, {"message": "unknown"}, "Показание за данный период уже внесено."):
            with self.subTest(error=error):
                self._reply(200, {"error": error, "data": {"result": True}})
                with self.assertRaises(api.MosRuUncertainWriteError):
                    self.client.send_reading("900001", "900101", 100.0)
                with self.assertRaises(api.MosRuUncertainWriteError):
                    self.client.remove_last_indication("900001", "900101")

    def test_only_known_duplicate_message_is_accepted(self):
        for message in ("Заявление уже внесено в реестр", "Показание за данный период уже внесено. Ошибка"):
            with self.subTest(message=message):
                self._reply(400, {"error": message})
                with self.assertRaises(MosRuApiError) as caught:
                    self.client.send_reading("900001", "900101", 100.0)
                self.assertNotIsInstance(caught.exception, MosRuAlreadySubmittedError)
        self._reply(400, {"error": " Показание за данный период уже внесено "})
        with self.assertRaises(MosRuAlreadySubmittedError):
            self.client.send_reading("900001", "900101", 100.0)

    def test_send_reading_propagates_already_submitted(self):
        self._reply(400, {"code": 400, "error": "Показание за данный период уже внесено."})
        with self.assertRaises(MosRuAlreadySubmittedError):
            self.client.send_reading("900001", "900101", 100.0)

    def test_send_reading_does_not_retry(self):
        """Повтор PUT мог бы создать дубль — ретраи здесь запрещены."""
        self._reply(503, {})
        with self.assertRaises(MosRuTemporaryError):
            self.client.send_reading("900001", "900101", 100.0)
        self.assertEqual(self.session.request.call_count, 1)

    def test_remove_last_indication_uses_delete(self):
        self._reply(200, {"data": {"result": True}})
        self.client.remove_last_indication("900001", "900101")

        method, url = self.session.request.call_args[0]
        params = self.session.request.call_args.kwargs["params"]
        self.assertEqual(method, "DELETE")
        self.assertTrue(url.endswith("/efp/counters/removeLastValue/"))
        self.assertEqual(params, {"counterId": "900101", "userPlaceId": "900001"})


# Synthetic household identifiers; only the response shape follows the API.
_COUNTERS_PAYLOAD = {
    "data": [{
        "userPlaceId": 900001,
        "fls": "0000000101",
        "flat": "12",
        "activeCounters": [
            {
                "counterId": 900101,
                "typeName": "ХВС",
                "num": "TEST-COLD-001",
                "checkUpDate": "2032-07-16",
                "checkupStatus": "OK",
                "enableTransfer": True,
                "lastIndication": {"period": "2026-08-31", "indication": 483.0, "source": "22"},
            },
            {
                "counterId": 900102,
                "typeName": "ГВС",
                "num": "TEST-HOT-001",
                "checkUpDate": "2032-07-16",
                "checkupStatus": "OK",
                "enableTransfer": False,
                "lastIndication": {"period": "2026-08-31", "indication": 279.0, "source": "22"},
            },
        ],
    }]
}


class CountersParsingTest(unittest.TestCase):
    def setUp(self):
        self.client = MosRuClient()
        self.session = mock.Mock()
        self.client._session = self.session
        self.session.request.return_value = FakeResponse(200, _COUNTERS_PAYLOAD)

    def fallback_response(self, **fields):
        counter = {
            "counterId": 900101, "typeName": "ХВС", "num": "TEST-COLD-001",
            "isActive": True, "checkUpDate": "2032-07-16", "lastPeriod": "2026-08-31",
            "lastPeriodValue": 10.5, "currentPeriodValue": None, **fields,
        }
        return FakeResponse(200, {"data": {
            "userPlaceId": 900001, "enableTransfer": True,
            "counters": [counter, {**counter, "counterId": 900102, "isActive": False}],
        }})

    def test_primary_success_does_not_call_fallback(self):
        self.client.get_device_info("900001")
        self.session.request.assert_called_once()
        self.assertTrue(self.session.request.call_args.args[1].endswith("/listByPayerCode/"))

    def test_fallback_for_discovery_and_reading(self):
        for method in (self.client.get_counters, self.client.get_device_info):
            with self.subTest(method=method):
                self.session.request.reset_mock()
                self.session.request.side_effect = [FakeResponse(404, _INVALID, text="Not found"), self.fallback_response()]
                result = method("900001")
                self.assertEqual(self.session.request.call_count, 2)
                call = self.session.request.call_args
                self.assertEqual(call.args[0], "GET")
                self.assertTrue(call.args[1].endswith("/getWaterInformation"))
                self.assertEqual(call.kwargs["params"], {"userPlaceId": "900001"})
                if method == self.client.get_counters:
                    self.assertEqual(result, [{"id": "900101", "name": "TEST-COLD-001", "type": "ХВС"}])
                else:
                    self.assertEqual(set(result), {"900101"})
                    info = result["900101"]
                    self.assertEqual(info["current_reading"], 10.5)
                    self.assertEqual(info["reading_period"], "2026-08-31")
                    self.assertEqual(info["inspection_date"], "2032-07-16")
                    self.assertEqual(info["inspection_status"], "")
                    self.assertTrue(info["readonly"])
                    self.assertTrue(info["fallback"])

    def test_fallback_preserves_zero_and_does_not_assign_uncertain_period(self):
        for current, previous, period in [(0, 0, "2026-08-31"), (12.125, 10.5, None)]:
            with self.subTest(current=current):
                self.session.request.side_effect = [
                    FakeResponse(200, {"data": None}),
                    self.fallback_response(currentPeriodValue=current, lastPeriodValue=previous),
                ]
                info = self.client.get_device_info("900001")["900101"]
                self.assertEqual(info["current_reading"], current)
                self.assertEqual(info["reading_period"], period)

    def test_auth_failure_does_not_fall_back(self):
        for code in (401, 403):
            self.session.request.reset_mock()
            self.session.request.return_value = FakeResponse(code, {})
            with self.assertRaises(MosRuAuthError):
                self.client.get_device_info("900001")
            self.session.request.assert_called_once()

    @mock.patch.object(api.time, "sleep")
    def test_exhausted_retries_use_fallback(self, sleep):
        self.session.request.side_effect = [FakeResponse(503, {})] * 3 + [self.fallback_response()]
        self.assertTrue(self.client.get_device_info("900001")["900101"]["fallback"])
        self.assertEqual(sleep.call_count, 2)

    def test_fallback_rejects_wrong_place_and_invalid_values(self):
        for response in (FakeResponse(200, {"data": {"userPlaceId": 1, "counters": []}}),
                         self.fallback_response(currentPeriodValue=True),
                         self.fallback_response(lastPeriodValue=-1),
                         self.fallback_response(currentPeriodValue=float("nan"))):
            self.session.request.side_effect = [FakeResponse(404, {}), response]
            with self.assertRaises(MosRuApiError):
                self.client.get_device_info("900001")

    def test_missing_configured_meter_triggers_second_source(self):
        first = _COUNTERS_PAYLOAD["data"][0]["activeCounters"][0]
        self.session.request.side_effect = [
            FakeResponse(200, {"data": [{"userPlaceId": 900001, "activeCounters": [first]}]}),
            self.fallback_response(counterId=900102, typeName="ГВС"),
        ]
        info = self.client.get_device_info("900001", expected_ids={"900101", "900102"})
        self.assertEqual(set(info), {"900102"})
        self.assertTrue(info["900102"]["readonly"])
        self.assertEqual(self.session.request.call_count, 2)

    def test_single_configured_meter_needs_no_second_source(self):
        first = _COUNTERS_PAYLOAD["data"][0]["activeCounters"][0]
        self.session.request.return_value = FakeResponse(200, {
            "data": [{"userPlaceId": 900001, "activeCounters": [first]}],
        })
        info = self.client.get_device_info("900001", expected_ids={"900101"})
        self.assertEqual(set(info), {"900101"})
        self.session.request.assert_called_once()

    def test_invalid_primary_record_uses_fallback_without_mixing_sources(self):
        first = _COUNTERS_PAYLOAD["data"][0]["activeCounters"][0]
        for change in ({"counterId": "900101"}, {"counterId": True}, {"counterId": None},
                       {"num": "<html>login</html>"}, {"typeName": ["ХВС"]},
                       {"lastIndication": {"indication": "12.5"}}, {"lastIndication": {"indication": False}}):
            with self.subTest(change=change):
                second = {**first, "counterId": 900102, **change}
                self.session.request.side_effect = [
                    FakeResponse(200, {"data": [{"userPlaceId": 900001, "activeCounters": [first, second]}]}),
                    self.fallback_response(),
                ]
                info = self.client.get_device_info("900001")
                self.assertEqual(set(info), {"900101"})
                self.assertTrue(info["900101"]["fallback"])

    def test_duplicate_or_html_in_fallback_rejected(self):
        duplicate = self.fallback_response()
        counters = duplicate._payload["data"]["counters"]
        counters[1] = {**counters[0], "counterId": str(counters[0]["counterId"])}
        for response in (self.fallback_response(num="<b>login</b>"), duplicate):
            self.session.request.side_effect = [FakeResponse(404, {}), response]
            with self.assertRaises(MosRuApiError):
                self.client.get_device_info("900001")

    def test_same_sample_from_both_sources_preserves_common_fields(self):
        primary = self.client.get_device_info("900001")["900101"]
        self.session.request.side_effect = [
            FakeResponse(404, {}), self.fallback_response(currentPeriodValue=483.0, lastPeriodValue=483.0),
        ]
        fallback = self.client.get_device_info("900001")["900101"]
        for field in ("number", "type", "current_reading", "reading_period", "inspection_date"):
            self.assertEqual(primary[field], fallback[field], field)
        self.assertEqual(fallback["inspection_status"], "")
        self.assertTrue(fallback["readonly"])

    def test_get_counters(self):
        self.assertEqual(self.client.get_counters("900001"), [
            {"id": "900101", "name": "TEST-COLD-001", "type": "ХВС"},
            {"id": "900102", "name": "TEST-HOT-001", "type": "ГВС"},
        ])

    def test_get_device_info_maps_fields(self):
        info = self.client.get_device_info("900001")
        self.assertEqual(set(info), {"900101", "900102"})
        cold = info["900101"]
        self.assertEqual(cold["type"], "ХВС")
        self.assertEqual(cold["number"], "TEST-COLD-001")
        self.assertEqual(cold["current_reading"], 483.0)
        self.assertEqual(cold["reading_period"], "2026-08-31")
        self.assertEqual(cold["inspection_date"], "2032-07-16")
        self.assertEqual(cold["inspection_status"], "OK")

    def test_readonly_inverts_enable_transfer(self):
        info = self.client.get_device_info("900001")
        self.assertFalse(info["900101"]["readonly"])   # enableTransfer: True
        self.assertTrue(info["900102"]["readonly"])    # enableTransfer: False

    def test_unexpected_payload_raises(self):
        self.session.request.return_value = FakeResponse(200, {"data": None})
        with self.assertRaises(MosRuApiError):
            self.client.get_device_info("900001")

    def test_missing_active_counters_uses_fallback(self):
        self.session.request.side_effect = [
            FakeResponse(200, {"data": [{"userPlaceId": 900001, "counters": []}]}),
            self.fallback_response(),
        ]
        self.assertEqual(self.client.get_counters("900001")[0]["id"], "900101")
        self.assertTrue(self.session.request.call_args.args[1].endswith("/getWaterInformation"))

    def test_explicit_empty_active_counters_does_not_use_fallback(self):
        self.session.request.return_value = FakeResponse(200, {"data": [{"userPlaceId": 1, "activeCounters": []}]})
        self.assertEqual(self.client.get_counters("1"), [])
        self.session.request.assert_called_once()

    def test_unconfirmed_transfer_permission_or_period_is_readonly(self):
        for field, value in (("enableTransfer", None), ("enableTransfer", "false"),
                             ("enableTransfer", 1), ("period", None), ("period", "2026-02-31")):
            with self.subTest(field=field, value=value):
                counter = {"counterId": 1, "enableTransfer": True,
                           "lastIndication": {"indication": 12, "period": "2026-08-31"}}
                target = counter if field == "enableTransfer" else counter["lastIndication"]
                if value is None:
                    del target[field]
                else:
                    target[field] = value
                self.session.request.return_value = FakeResponse(200, {
                    "data": [{"userPlaceId": 1, "activeCounters": [counter]}],
                })
                info = self.client.get_device_info("1")["1"]
                self.assertTrue(info["readonly"])
                self.assertEqual(info["current_reading"], 12)


# Ответ getInfo: квартиры лежат в data.addresses, flat приходит числом.
_PROFILE_PAYLOAD = {
    "data": {
        "user": {"nickName": "Тестовый профиль"},
        "addresses": [
            {"userPlaceId": 999001, "fls": "1111111111", "flat": 5},
            {"userPlaceId": 900001, "fls": "0000000101", "flat": 12},
        ],
    }
}


class FindUserPlaceIdTest(unittest.TestCase):
    def setUp(self):
        self.client = MosRuClient()
        self.session = mock.Mock()
        self.client._session = self.session
        self.session.request.return_value = FakeResponse(200, _PROFILE_PAYLOAD)

    def test_finds_by_paycode_and_flat(self):
        self.assertEqual(self.client.find_user_place_id("0000000101", "12"), "900001")

    def test_flat_compared_as_string(self):
        """flat в ответе — число, в конфиге строка: сравнение должно совпасть."""
        self.assertEqual(self.client.find_user_place_id("0000000101", 12), "900001")

    def test_paycode_only(self):
        self.assertEqual(self.client.find_user_place_id("1111111111", ""), "999001")

    def test_wrong_flat_not_matched(self):
        with self.assertRaises(MosRuApiError):
            self.client.find_user_place_id("0000000101", "999")

    def test_unknown_paycode_raises(self):
        with self.assertRaises(MosRuApiError):
            self.client.find_user_place_id("0000000000", "")

    def test_empty_addresses(self):
        self.session.request.return_value = FakeResponse(200, {"data": {}})
        with self.assertRaises(MosRuApiError):
            self.client.find_user_place_id("0000000101", "12")


# Ответ getInfo с полями, которые нужны для выбора квартиры (ключи — из живого ответа).
_PLACES_PAYLOAD = {
    "data": {
        "addresses": [
            {"userPlaceId": 3395115, "fls": "1344364128", "flat": "46",
             "addressCaption": "ул. Тестовая, д. 1", "caption": "Дом"},
            {"userPlaceId": 999001, "fls": "1111111111", "flat": 5, "caption": "Дача"},
            # повтор той же квартиры
            {"userPlaceId": 3395115, "fls": "1344364128", "flat": "46"},
            # без userPlaceId — адресовать нельзя
            {"fls": "2222222222", "flat": "7"},
            {"userPlaceId": 777, "fls": None, "flat": None},
            "garbage",
        ],
    }
}


class ListPlacesTest(unittest.TestCase):
    def setUp(self):
        self.client = MosRuClient()
        self.session = mock.Mock()
        self.client._session = self.session
        self.session.request.return_value = FakeResponse(200, _PLACES_PAYLOAD)

    def test_requests_profile(self):
        self.client.list_places()
        method, url = self.session.request.call_args[0]
        self.assertEqual(method, "GET")
        self.assertTrue(url.endswith("/profile/user/getInfo/"))

    def test_normalizes_and_deduplicates(self):
        self.assertEqual(self.client.list_places(), [
            {"user_place_id": "3395115", "paycode": "1344364128", "flat": "46",
             "address": "ул. Тестовая, д. 1"},
            {"user_place_id": "999001", "paycode": "1111111111", "flat": "5",
             "address": "Дача"},
            {"user_place_id": "777", "paycode": "", "flat": "", "address": ""},
        ])

    def test_empty_profile(self):
        self.session.request.return_value = FakeResponse(200, {"data": {}})
        self.assertEqual(self.client.list_places(), [])


_COLD = {"id": "1", "name": "TEST-COLD-001", "type": "ХВС"}
_HOT = {"id": "2", "name": "TEST-HOT-001", "type": "ГВС"}


class PickCountersTest(unittest.TestCase):
    def test_one_cold_one_hot(self):
        self.assertEqual(api.pick_counters([_HOT, _COLD]), ("1", "2"))

    def test_two_cold_meters_are_ambiguous(self):
        cold2 = {"id": "3", "name": "x", "type": "ХВС"}
        self.assertEqual(api.pick_counters([_COLD, cold2, _HOT]), (None, "2"))

    def test_unknown_types(self):
        self.assertEqual(
            api.pick_counters([{"id": "5", "name": "x", "type": ""},
                               {"id": "6", "name": "y", "type": "ЭЛ"}]),
            (None, None),
        )

    def test_empty(self):
        self.assertEqual(api.pick_counters([]), (None, None))

    def test_type_case_and_spaces(self):
        self.assertEqual(
            api.pick_counters([{"id": "1", "name": "a", "type": " хвс "},
                               {"id": "2", "name": "b", "type": "гвс"}]),
            ("1", "2"),
        )


class CountersOfTypeTest(unittest.TestCase):
    def test_filters_by_type(self):
        self.assertEqual(api.counters_of_type([_COLD, _HOT], api.COLD_TYPE), [_COLD])

    def test_falls_back_to_all_when_type_missing(self):
        other = {"id": "9", "name": "z", "type": ""}
        self.assertEqual(api.counters_of_type([other], api.HOT_TYPE), [other])

    def test_type_argument_is_normalized(self):
        spaced = {"id": "2", "name": "b", "type": " гвс "}
        self.assertEqual(api.counters_of_type([_COLD, spaced], api.HOT_TYPE), [spaced])
        self.assertEqual(api.counters_of_type([_COLD, spaced], " гвс "), [spaced])


class PlaceLabelTest(unittest.TestCase):
    def test_full(self):
        self.assertEqual(
            api.place_label({"user_place_id": "1", "paycode": "1344364128",
                             "flat": "46", "address": "ул. Тестовая, д. 1"}),
            "ул. Тестовая, д. 1, кв. 46 — ЕПД 1344364128",
        )

    def test_without_address(self):
        self.assertEqual(
            api.place_label({"user_place_id": "1", "paycode": "1344364128",
                             "flat": "46", "address": ""}),
            "кв. 46 — ЕПД 1344364128",
        )

    def test_paycode_only(self):
        self.assertEqual(
            api.place_label({"user_place_id": "1", "paycode": "1344364128",
                             "flat": "", "address": ""}),
            "ЕПД 1344364128",
        )

    def test_only_id(self):
        self.assertEqual(
            api.place_label({"user_place_id": "777", "paycode": "", "flat": "", "address": ""}),
            "777",
        )


class AuthorizeEdTest(unittest.TestCase):
    """OAuth ed.mos.ru: code из финального URL меняется на сессию."""

    def setUp(self):
        self.client = MosRuClient()
        self.session = mock.Mock()
        self.session.cookies = api.requests.cookies.RequestsCookieJar()
        self.client._session = self.session

    def test_authorize_success(self):
        self.session.get.return_value = mock.Mock(
            url="https://ed.mos.ru/security/callback/sudir/login?code=ABC123")
        self.session.post.return_value = FakeResponse(200, {})

        self.client.authorize_ed()

        self.assertEqual(self.session.post.call_args.kwargs["params"], {"code": "ABC123"})
        self.assertIn("/profile/auth/web", self.session.post.call_args[0][0])

    def test_no_code_means_session_expired(self):
        # Сессия истекла: цепочка осталась на форме логина, code не выдан.
        self.session.get.return_value = mock.Mock(
            url="https://login.mos.ru/sps/login/methods/password?bo=%2Fsps")
        with self.assertRaises(MosRuAuthError):
            self.client.authorize_ed()
        self.session.post.assert_not_called()

    def test_auth_web_rejection(self):
        self.session.get.return_value = mock.Mock(
            url="https://ed.mos.ru/security/callback/sudir/login?code=ABC123")
        self.session.post.return_value = FakeResponse(403, {})
        with self.assertRaises(MosRuAuthError):
            self.client.authorize_ed()


class SessionNetworkTest(unittest.TestCase):
    def setUp(self):
        self.client = MosRuClient()
        self.session = mock.Mock()
        self.client._session = self.session

    def test_probe_timeout_is_temporary(self):
        self.session.get.side_effect = api.requests.Timeout()
        with self.assertRaises(MosRuTemporaryError): self.client.try_refresh_acst()

    def test_probe_503_is_temporary(self):
        self.session.get.return_value = mock.Mock(status_code=503, url="https://www.mos.ru/error")
        with self.assertRaises(MosRuTemporaryError): self.client.try_refresh_acst()

    def test_oauth_503_does_not_request_qr(self):
        self.session.get.return_value = mock.Mock(status_code=503, url="https://login.mos.ru/error")
        with self.assertRaises(MosRuTemporaryError): self.client.authorize_ed()
        self.session.post.assert_not_called()

    def test_auth_503_is_temporary(self):
        self.session.get.return_value = mock.Mock(status_code=200,
            url="https://ed.mos.ru/security/callback/sudir/login?code=test")
        self.session.post.return_value = FakeResponse(503, {})
        with self.assertRaises(MosRuTemporaryError): self.client.authorize_ed()


_TOTP_URL = "https://login.mos.ru/sps/login/methods2/totp?bo=%2Fsps%2Foauth%2Fae"
_SMS_PAGE_URL = "https://login.mos.ru/sps/login/methods2/sms?bo=%2Fsps%2Foauth%2Fae"
_TRUST_URL = "https://login.mos.ru/sps/login/ur/askToTrust?bo=%2Fsps%2Foauth%2Fae"
_SATISFY_URL = "https://www.mos.ru/api/acs/v1/login/satisfy?code=test"


def _page(status: int, url: str, *, location: str | None = None, text: str = ""):
    """Ответ login.mos.ru: для редиректов — Location, для страниц — HTML."""
    return mock.Mock(
        status_code=status, url=url, text=text, history=[],
        headers={"Location": location} if location else {},
    )


class QrSecondFactorTest(unittest.TestCase):
    """После сканирования QR mos.ru может запросить второй фактор.

    Цепочка из реального входа аккаунта с приложением-аутентификатором:
    POST qrCode/complete → 303 → /sps/login/methods2/totp. Пока код не введён,
    SSO-сессии нет, и вход в ed.mos.ru уходит на форму пароля.
    """

    def setUp(self):
        self.client = MosRuClient()
        self.session = mock.Mock()
        self.session.cookies = []
        self.client._session = self.session

    def test_totp_page_requires_code(self):
        self.session.post.return_value = _page(200, _TOTP_URL)
        self.assertEqual(self.client.complete_qr_auth(), "totp_required")

    def test_leaving_login_host_is_done(self):
        self.session.post.return_value = _page(200, "https://www.mos.ru/")
        self.assertEqual(self.client.complete_qr_auth(), "done")

    def test_unknown_login_step_is_not_reported_as_done(self):
        # Раньше любой неизвестный шаг считался успехом, а ошибка всплывала
        # позже как «сессия истекла».
        self.session.post.return_value = _page(
            200, "https://login.mos.ru/sps/login/methods/password?bo=%2Fsps")
        with self.assertRaises(MosRuAuthError) as ctx:
            self.client.complete_qr_auth()
        self.assertIn("/sps/login/methods/password", str(ctx.exception))

    def _start_totp(self):
        self.session.post.return_value = _page(200, _TOTP_URL)
        self.client.complete_qr_auth()
        self.session.reset_mock()

    def test_totp_code_is_posted_to_totp_page(self):
        self._start_totp()
        self.session.post.return_value = _page(303, _TOTP_URL, location=_SATISFY_URL)
        self.session.get.side_effect = [
            _page(302, _SATISFY_URL, location="https://www.mos.ru/"),
            _page(200, "https://www.mos.ru/"),
        ]

        self.client.submit_totp("123456")

        args, kwargs = self.session.post.call_args
        self.assertEqual(args[0], _TOTP_URL)
        self.assertEqual(kwargs["data"], {"otp": "123456"})
        self.assertFalse(kwargs["allow_redirects"])
        # satisfy требует навигационных заголовков, как у браузера.
        first_hop = self.session.get.call_args_list[0]
        self.assertEqual(first_hop.args[0], _SATISFY_URL)
        self.assertEqual(first_hop.kwargs["headers"]["Sec-Fetch-Mode"], "navigate")

    def test_wrong_totp_code_stays_on_totp_page(self):
        self._start_totp()
        self.session.post.return_value = _page(200, _TOTP_URL)
        with self.assertRaises(MosRuAuthError):
            self.client.submit_totp("000000")

    def test_totp_then_trust_device(self):
        self._start_totp()
        trust_form = (
            '<form action="/sps/login/ur/askToTrust?bo=%2Fsps" method="post">'
            '<input type="hidden" name="csrf" value="tok"></form>'
        )
        self.session.post.side_effect = [
            _page(303, _TOTP_URL, location=_TRUST_URL),
            _page(302, _TRUST_URL, location="https://www.mos.ru/"),
        ]
        self.session.get.side_effect = [
            _page(200, _TRUST_URL, text=trust_form),
            _page(200, "https://www.mos.ru/"),
        ]
        self.session.cookies = [mock.Mock(name="cookie")]
        self.session.cookies[0].name = "Ltpatoken2"

        self.client.submit_totp("123456")

        trust_call = self.session.post.call_args_list[1]
        self.assertEqual(trust_call.kwargs["data"], {"csrf": "tok", "action": "trust"})

    def test_totp_without_pending_login_fails(self):
        with self.assertRaises(MosRuAuthError):
            self.client.submit_totp("123456")
        self.session.post.assert_not_called()


class QrSmsSecondFactorTest(unittest.TestCase):
    """SMS flow must prove that login finished, not merely receive HTTP 200."""

    def setUp(self):
        self.client = MosRuClient()
        self.session = mock.Mock()
        self.session.cookies = []
        self.client._session = self.session
        self.client._sms_page_url = _SMS_PAGE_URL
        self.client._sms_form_action = ""
        self.client._sms_hidden = {}

    def test_sms_fallback_form_is_saved_but_not_submitted_after_qr(self):
        html = """
        <form action="/sps/login/methods/sms?bo=state" method="POST">
          <input name="csrf" type="hidden" value="code-token">
        </form>
        <form id="resendBysms" action="/sps/login/methods/sms/resend?bo=state"
              method="POST">
          <input name="channel" type="hidden" value="sms">
          <button type="submit">Отправить код по SMS</button>
        </form>
        """
        self.session.post.return_value = _page(200, _SMS_PAGE_URL, text=html)

        self.assertEqual(self.client.complete_qr_auth(), "sms_required")

        self.session.post.assert_called_once()
        self.assertEqual(
            self.client._sms_resend_action,
            "/sps/login/methods/sms/resend?bo=state",
        )
        self.assertEqual(self.client._sms_resend_hidden, {"channel": "sms"})
        self.assertFalse(getattr(self.client, "_sms_resend_requested", False))

    def test_sms_fallback_is_only_requested_once(self):
        html = """
        <form id="resendBysms" action="/sps/login/methods/sms/resend?bo=state"
              method="POST">
          <input name="channel" type="hidden" value="sms">
        </form>
        """
        self.client._sms_resend_action, self.client._sms_resend_hidden = (
            _parse_form(html, form_id="resendBysms")
        )
        self.session.post.return_value = _page(200, _SMS_PAGE_URL, text=html)

        self.client.request_sms_code()
        self.client.request_sms_code()

        self.session.post.assert_called_once()

    def test_sms_fallback_rejects_external_action(self):
        html = """
        <form id="resendBysms" action="https://evil.example/resend" method="POST">
          <input name="channel" type="hidden" value="sms">
        </form>
        """
        self.client._sms_resend_action, self.client._sms_resend_hidden = (
            _parse_form(html, form_id="resendBysms")
        )

        with self.assertRaises(MosRuApiError):
            self.client.request_sms_code()

        self.session.post.assert_not_called()

    def test_sms_fallback_requires_sms_channel(self):
        html = """
        <form id="resendBysms" action="/sps/login/methods/sms/resend" method="POST">
          <input name="channel" type="hidden" value="push">
        </form>
        """
        self.client._sms_resend_action, self.client._sms_resend_hidden = (
            _parse_form(html, form_id="resendBysms")
        )

        with self.assertRaises(MosRuAuthError):
            self.client.request_sms_code()

        self.session.post.assert_not_called()

    def test_expired_sms_code_stays_on_sms_page(self):
        # mos.ru returns the form again with HTTP 200 for an invalid/expired code.
        # This used to be silently accepted as a successful login.
        self.session.post.return_value = _page(200, _SMS_PAGE_URL)

        with self.assertRaises(MosRuAuthError) as ctx:
            self.client.submit_sms_and_trust("123456")

        self.assertIn("просроченный", str(ctx.exception))

    def test_sms_cannot_finish_without_session_cookie(self):
        self.session.post.return_value = _page(200, "https://www.mos.ru/")

        with self.assertRaises(MosRuAuthError) as ctx:
            self.client.submit_sms_and_trust("123456")

        self.assertIn("Ltpatoken2", str(ctx.exception))

    def test_sms_success_requires_session_cookie(self):
        cookie = mock.Mock()
        cookie.name = "Ltpatoken2"
        self.session.cookies = [cookie]
        self.session.post.return_value = _page(200, "https://www.mos.ru/")

        self.client._sms_form_action = "/sps/login/methods/sms?bo=test-state"
        self.client._sms_hidden = {"csrf": "test-token"}

        self.client.submit_sms_and_trust("123456")

        self.session.post.assert_called_once_with(
            "https://login.mos.ru/sps/login/methods/sms?bo=test-state",
            data={"csrf": "test-token", "sms-code": "123456"},
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "Referer": _SMS_PAGE_URL,
            },
            allow_redirects=True,
            timeout=api._TIMEOUT,
        )

    def test_sms_unknown_login_step_is_not_success(self):
        self.session.post.return_value = _page(
            200, "https://login.mos.ru/sps/login/methods/password?bo=%2Fsps")

        with self.assertRaises(MosRuAuthError) as ctx:
            self.client.submit_sms_and_trust("123456")

        self.assertIn("/sps/login/methods/password", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()


class AuthorizeEdStaleCookiesTest(unittest.TestCase):
    """Вход в ed.mos.ru после restore_session(): устаревшие cookies ed.mos.ru
    не должны приводить к повторному входу по QR, пока жива сессия mos.ru."""

    def _client(self, statuses, *, ed_cookies=True):
        client = MosRuClient()
        client.restore_session({
            "Ltpatoken2": {"value": "sso", "domain": ".mos.ru", "path": "/"},
            **({
                "Authorization": {"value": "old", "domain": ".ed.mos.ru", "path": "/"},
                "Refresh": {"value": "old", "domain": ".ed.mos.ru", "path": "/"},
            } if ed_cookies else {}),
        })
        session = client._session
        sent = []  # имена cookies, с которыми ушёл каждый обмен кода
        oauth = mock.Mock(status_code=200, url="https://ed.mos.ru/callback?code=abc")
        responses = iter(statuses)

        def post(url, **kwargs):
            sent.append(sorted(c.name for c in session.cookies))
            return FakeResponse(next(responses), {})

        session.get = mock.Mock(return_value=oauth)
        session.post = mock.Mock(side_effect=post)
        return client, sent

    def test_fresh_session_logs_in_once(self):
        client, sent = self._client([200])
        client.authorize_ed()
        self.assertEqual(sent, [["Authorization", "Ltpatoken2", "Refresh"]])

    def test_stale_ed_cookies_are_dropped_and_login_retried(self):
        client, sent = self._client([401, 200])
        client.authorize_ed()
        self.assertEqual(sent, [["Authorization", "Ltpatoken2", "Refresh"], ["Ltpatoken2"]])

    def test_rejection_without_ed_cookies_needs_reauth(self):
        client, sent = self._client([401], ed_cookies=False)
        with self.assertRaises(MosRuAuthError):
            client.authorize_ed()
        self.assertEqual(len(sent), 1)

    def test_rejection_after_retry_needs_reauth(self):
        client, sent = self._client([403, 403])
        with self.assertRaises(MosRuAuthError):
            client.authorize_ed()
        self.assertEqual(len(sent), 2)

    def test_server_error_is_not_retried(self):
        client, sent = self._client([500])
        with self.assertRaises((MosRuTemporaryError, MosRuApiError)):
            client.authorize_ed()
        self.assertEqual(len(sent), 1)
