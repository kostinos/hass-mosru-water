"""DataUpdateCoordinator для mosru_water."""
from __future__ import annotations

import functools
import logging
import time
import threading
from datetime import datetime, timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import (
    MosRuAlreadySubmittedError,
    MosRuAuthError,
    MosRuApiError,
    MosRuClient,
    MosRuTemporaryError,
    MosRuUncertainWriteError,
    _period_end_of_month,
    normalized_reading,
)
from .const import (
    DOMAIN,
    CONF_PAYCODE, CONF_FLAT, CONF_USER_PLACE_ID,
    CONF_EXTRA_METERS, CONF_SUBMIT_DAY,
    CONF_SESSION_COOKIES, PRIMARY_METERS,
    UPDATE_INTERVAL_MINUTES,
    ED_SESSION_REFRESH_SECONDS,
)

_LOGGER = logging.getLogger(__name__)


class MosRuWaterCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Координатор: периодически проверяет нужно ли отправить показания."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self._entry = entry
        self._client: MosRuClient | None = None
        # Authorization ed.mos.ru expires after one hour independently of acst.
        self._ed_authorized_at: float | None = None
        self._pending_user_place_id: str | None = None
        self._io_lock = threading.Lock()
        self._last_write_at = float('-inf')
        self._manual_pending = False

        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=timedelta(minutes=UPDATE_INTERVAL_MINUTES),
        )

    def _submission_scope(self, cfg: dict[str, Any]) -> dict[str, Any]:
        """Зафиксировать привязки на момент операции для восстановления по ID."""
        return {
            "place": str(cfg.get(CONF_USER_PLACE_ID) or ""),
            "meters": {
                **{label: cfg[id_key] for id_key, _, label in PRIMARY_METERS.values()
                   if cfg.get(id_key)},
                **{f"ID {key}": key for key in cfg.get(CONF_EXTRA_METERS, {})},
            },
        }

    def _saved_submission(self, cfg: dict[str, Any]) -> dict[str, Any]:
        saved = cfg.get("last_submission") or {}
        scope = saved.get("scope") or {}
        if scope.get("place") != str(cfg.get(CONF_USER_PLACE_ID) or ""):
            return {}
        return saved

    @staticmethod
    def _confirmed_ids(saved: dict[str, Any], period: str) -> set[str]:
        if saved.get("period") != period:
            return set()
        # В старых записях есть только соответствие меток и ID на момент отправки.
        confirmed = set(saved.get("confirmed_ids", ()))
        for label, meter_id in saved["scope"]["meters"].items():
            operation = saved.get("operation_results", {}).get(label, {})
            stage = operation.get("stage")
            if stage in ("submitted", "already_submitted"):
                confirmed.add(meter_id)
            elif stage in ("delete_unknown", "send_unknown_after_delete", "send_rejected_after_delete"):
                # После удаления прежнее подтверждение устарело, в том числе в старых записях.
                confirmed.discard(meter_id)
        return confirmed

    def _get_effective_config(self) -> dict[str, Any]:
        data = dict(self._entry.data)
        if self._entry.options:
            data.update(self._entry.options)
        return data

    def _get_client(self) -> MosRuClient:
        """Вернуть кешированный клиент или создать из сохранённых cookies."""
        if self._client is None:
            cookies = self._get_effective_config().get(CONF_SESSION_COOKIES, {})
            if not cookies:
                raise ConfigEntryAuthFailed(
                    "Нет сохранённой сессии, требуется повторная авторизация"
                )
            client = MosRuClient()
            client.restore_session(cookies)
            self._client = client
        return self._client

    def _invalidate_client(self) -> None:
        """Сбросить кешированный клиент (вызывать при ошибке авторизации)."""
        self._client = None
        self._ed_authorized_at = None

    def _prepare_client(self) -> tuple[MosRuClient, str]:
        """Подготовить клиент к работе с ed.mos.ru и вернуть его с userPlaceId.

        Выполняется синхронно в executor. Порядок важен: probe обновляет acst
        (иначе OAuth для ed.mos.ru не пройдёт), затем вход в ed.mos.ru, и лишь
        потом можно спрашивать userPlaceId.
        """
        client = self._get_client()

        # probe обновляет acst через silent OAuth если тот истёк (как браузер).
        if not client.try_refresh_acst():
            self._invalidate_client()
            raise ConfigEntryAuthFailed(
                "Сессия mos.ru истекла, требуется повторная авторизация"
            )

        if (self._ed_authorized_at is None
                or time.monotonic() - self._ed_authorized_at >= ED_SESSION_REFRESH_SECONDS):
            try:
                client.authorize_ed()
            except MosRuAuthError as err:
                self._invalidate_client()
                raise ConfigEntryAuthFailed(str(err)) from err
            self._ed_authorized_at = time.monotonic()
            _LOGGER.debug("Сессия ed.mos.ru обновлена через mos.ru")

        cfg = self._get_effective_config()
        user_place_id = cfg.get(CONF_USER_PLACE_ID)
        if not user_place_id:
            # Запись создана до перехода на ed.mos.ru — определяем и запоминаем,
            # чтобы не искать заново при каждом обновлении.
            user_place_id = client.find_user_place_id(
                cfg[CONF_PAYCODE], cfg.get(CONF_FLAT, "")
            )
            self._pending_user_place_id = user_place_id
            _LOGGER.debug('Определён профиль Электронного дома')

        return client, str(user_place_id)

    def _persist_user_place_id(self) -> None:
        """Сохранить найденный userPlaceId в config entry (из event loop)."""
        upid = self._pending_user_place_id
        if not upid:
            return
        self._pending_user_place_id = None
        self.hass.config_entries.async_update_entry(
            self._entry,
            data={**self._entry.data, CONF_USER_PLACE_ID: upid},
        )

    def _persist_cookies(self) -> None:
        """Сохранить текущие cookies клиента обратно в config entry.

        Вызывать из event loop после успешного API-вызова.
        mos.ru обновляет TTL cookie при каждом запросе — без этого
        сохранённые cookies стареют даже при активном использовании.
        """
        if self._client is None:
            return
        new_cookies = self._client.get_session_cookies()
        current = self._get_effective_config().get(CONF_SESSION_COOKIES, {})
        if new_cookies == current:
            return
        self.hass.config_entries.async_update_entry(
            self._entry,
            data={**self._entry.data, CONF_SESSION_COOKIES: new_cookies},
        )

    @staticmethod
    def _already_submitted(info: dict[str, Any], meter_id: str, period: str, confirmed: set[str]) -> bool:
        return info.get("reading_period") == period or meter_id in confirmed

    def _persist_operation_guard(self, result: dict[str, Any], *, confirmed_retry: bool = False) -> None:
        """Сохранять подтверждённые операции и неопределённые исходы между запусками."""
        data = dict(self._entry.data)
        cfg = self._get_effective_config()
        previous = self._saved_submission(cfg)
        period = result["submission_period"]
        if (result.get("last_status") == "already_submitted"
                and previous.get("period") == period
                and previous.get("last_status") in ("success", "partial")
                and not confirmed_retry):
            return
        scope = self._submission_scope(cfg)
        saved = {
            "scope": scope,
            "period": period,
            "last_status": result["last_status"],
            "operation_results": result.get("operation_results", {}),
            "confirmed_ids": self._confirmed_ids(previous, period),
        }
        # Сохранить подтверждения даже для временно отвязанных приборов.
        saved["confirmed_ids"] = sorted(self._confirmed_ids(saved, period))
        previous_meters = previous.get("scope", {}).get("meters", {})
        for kind, (_, _, label) in PRIMARY_METERS.items():
            key = f"last_{kind}"
            if key in result:
                saved[key] = result[key]
            elif key in previous and previous_meters.get(label) == scope["meters"].get(label):
                saved[key] = previous[key]
        submitted_at = result.get("last_submitted_at", previous.get("last_submitted_at"))
        if submitted_at is not None:
            saved["last_submitted_at"] = (
                submitted_at.isoformat() if isinstance(submitted_at, datetime) else submitted_at
            )
        data["last_submission"] = saved
        # Старые записи хранили только блокировку частичной отправки.
        data.pop('submission_blocked_month', None)
        data.pop('last_operation', None)
        if data != self._entry.data:
            self.hass.config_entries.async_update_entry(self._entry, data=data)

    @staticmethod
    def _update_availability(result: dict[str, Any]) -> None:
        """Обновить сенсор сразу после отправки, не дожидаясь нового опроса."""
        for label, operation in result["operation_results"].items():
            if operation["stage"] not in ("submitted", "already_submitted"):
                continue
            if label == "холодная":
                result["cold_readonly"] = True
            elif label == "горячая":
                result["hot_readonly"] = True
            else:
                result.setdefault("extra_readonly", {})[label.removeprefix("ID ")] = True

    def _read_sensor(self, entity_id: str) -> float:
        state = self.hass.states.get(entity_id)
        if state is None or state.state in ("unavailable", "unknown", ""):
            raise UpdateFailed(f"Сенсор {entity_id} недоступен")
        try:
            value = float(state.state)
            normalized_reading(value)
            reported = getattr(state, 'last_reported', None) or state.last_updated
            if (dt_util.now() - reported).total_seconds() > 48 * 3600:
                raise UpdateFailed(f'Сенсор {entity_id} не обновлялся более 48 часов')
            if state.attributes.get('unit_of_measurement') != 'm³':
                raise UpdateFailed(f'Сенсор {entity_id} должен возвращать м³')
            return value
        except (ValueError, MosRuApiError) as err:
            raise UpdateFailed(
                f"Недопустимое значение сенсора {entity_id}"
            ) from err

    def _fetch_device_info(self) -> dict[str, Any]:
        """Получить текущий статус счётчиков из API (синхронно)."""
        if not self._io_lock.acquire(blocking=False):
            raise MosRuTemporaryError('Операция с mos.ru уже выполняется')
        try:
            return self._fetch_device_info_unlocked()
        finally:
            self._io_lock.release()

    def _fetch_device_info_unlocked(self) -> dict[str, Any]:
        cfg = self._get_effective_config()
        client, user_place_id = self._prepare_client()

        expected_ids = set(self._submission_scope(cfg)["meters"].values())
        try:
            try:
                device_map = client.get_device_info(user_place_id, expected_ids=expected_ids)
            except MosRuAuthError:
                # Reading is safe to repeat; never retry PUT/DELETE this way.
                _LOGGER.info("Сессия ed.mos.ru отклонена; восстанавливаем перед повторным чтением")
                self._ed_authorized_at = None
                client, user_place_id = self._prepare_client()
                device_map = client.get_device_info(user_place_id, expected_ids=expected_ids)
        except MosRuAuthError as err:
            self._invalidate_client()
            raise ConfigEntryAuthFailed(str(err)) from err
        except MosRuTemporaryError:
            raise  # обрабатывается в _async_update_data — не роняем данные
        except MosRuApiError as err:
            raise UpdateFailed(f"Ошибка получения статуса: {err}") from err

        period = _period_end_of_month(dt_util.now().date())
        saved = self._saved_submission(cfg)
        confirmed = self._confirmed_ids(saved, period)

        def unavailable(meter_id: str) -> bool:
            info = device_map.get(meter_id, {})
            return info.get("readonly", True) or self._already_submitted(info, meter_id, period, confirmed)

        result = {
            "available_meters": device_map,
            "extra_readonly": {
                meter_id: unavailable(meter_id)
                for meter_id in cfg.get(CONF_EXTRA_METERS, {})
            },
        }
        for kind, (id_key, _, _) in PRIMARY_METERS.items():
            if not (meter_id := cfg.get(id_key)):
                continue
            info = device_map.get(meter_id, {})
            result.update({
                f"{kind}_current": info.get("current_reading"),
                f"{kind}_readonly": unavailable(meter_id),
                f"{kind}_inspection_date": info.get("inspection_date"),
                f"{kind}_inspection_status": info.get("inspection_status", ""),
                f"{kind}_reading_period": info.get("reading_period"),
                f"{kind}_number": info.get("number"),
            })
        return result

    async def async_submit_now(self) -> dict[str, Any]:
        """Отправить показания прямо сейчас (вызывается из button.py)."""
        return await self._async_manual_submit(replace=False)

    async def async_retry_readings(self) -> dict[str, Any]:
        """Повторить обычную отправку после явного подтверждения проверки портала."""
        return await self._async_manual_submit(replace=False, confirmed_retry=True)

    async def _async_manual_submit(
        self, *, replace: bool, confirmed_retry: bool = False,
    ) -> dict[str, Any]:
        last = max(self._last_write_at, getattr(self, '_last_manual_at', float('-inf')))
        if self._manual_pending or self._io_lock.locked() or time.monotonic() - last < 60:
            raise UpdateFailed('Операция уже выполняется или недавно выполнялась; попробуйте позже')
        self._manual_pending = True
        self._last_manual_at = time.monotonic()
        try:
            result = await self.hass.async_add_executor_job(
                functools.partial(self._submit, replace=replace, confirmed_retry=confirmed_retry))
            self._persist_user_place_id()
            self._persist_operation_guard(result, confirmed_retry=confirmed_retry)
            self._persist_cookies()
            self._update_availability(result)
            return result
        except ConfigEntryAuthFailed as err:
            if getattr(err, "operation_result", None):
                self._persist_operation_guard(err.operation_result)
            raise
        finally:
            self._manual_pending = False

    async def async_replace_readings(self) -> dict[str, Any]:
        """Перезаписать показания за текущий период.

        Удаляет последнее показание каждого счётчика и отправляет новое. Вызывается
        только вручную (сервис mosru_water.replace_readings): удаляется последняя
        запись независимо от того, кто её внёс — она могла прийти от управляющей
        компании, а не от интеграции.
        """
        return await self._async_manual_submit(replace=True)

    def _submit(self, *, replace: bool = False, confirmed_retry: bool = False) -> dict[str, Any]:
        """Serialize reads/writes on the Session and reject overlapping mutations."""
        if not self._io_lock.acquire(blocking=False):
            raise UpdateFailed('Операция с mos.ru уже выполняется')
        try:
            if time.monotonic() - self._last_write_at < 60:
                raise UpdateFailed('Подождите минуту перед повторной отправкой')
            self._last_write_at = time.monotonic()
            return self._submit_unlocked(replace=replace, confirmed_retry=confirmed_retry)
        finally:
            self._io_lock.release()

    def _submit_unlocked(self, *, replace: bool = False, confirmed_retry: bool = False) -> dict[str, Any]:
        """Отправить показания на ed.mos.ru.

        replace=True — сначала удалить последнее показание, чтобы перезаписать
        значение за уже закрытый период. Вызывается только по явной команде
        пользователя (сервис mosru_water.replace_readings).
        """
        cfg = self._get_effective_config()
        extra_meters = cfg.get(CONF_EXTRA_METERS, {})
        bindings = []
        for id_key, entity_key, label in PRIMARY_METERS.values():
            meter_id, entity = cfg.get(id_key), cfg.get(entity_key)
            if bool(meter_id) != bool(entity):
                raise UpdateFailed("Для счётчика нужны ID и сенсор показаний")
            if meter_id:
                bindings.append((meter_id, entity, label))
        if not bindings:
            raise UpdateFailed("Настройте хотя бы один счётчик воды")
        bindings.extend(
            (meter_id, entity_id, f"ID {meter_id}")
            for meter_id, entity_id in extra_meters.items()
        )
        if (len({meter_id for meter_id, _, _ in bindings}) != len(bindings)
                or len({entity_id for _, entity_id, _ in bindings}) != len(bindings)):
            raise UpdateFailed("Для каждого счётчика нужен отдельный сенсор и уникальный ID")
        period = _period_end_of_month(dt_util.now().date())
        saved = self._saved_submission(cfg)
        confirmed = self._confirmed_ids(saved, period)
        partial = saved.get("period") == period and saved.get("last_status") == "partial"
        legacy_partial = cfg.get("submission_blocked_month") == period[:7]
        if confirmed_retry and not (partial or legacy_partial):
            raise UpdateFailed("Нет частичной отправки за текущий расчётный период")
        if partial or legacy_partial:
            if not confirmed_retry or replace:
                raise UpdateFailed("Проверьте портал и подтвердите повтор через mosru_water.retry_readings")
            if partial and saved["scope"] != self._submission_scope(cfg):
                raise UpdateFailed("После частичной отправки изменились привязки. Проверьте показания на портале")
        readings = [
            (meter_id, normalized_reading(self._read_sensor(entity_id)), label)
            for meter_id, entity_id, label in bindings
        ]
        client, user_place_id = self._prepare_client()

        # Validate all targets before any PUT/DELETE, including manually supplied IDs.
        try:
            device_map = client.get_device_info(user_place_id)
        except MosRuAuthError as err:
            self._invalidate_client()
            raise ConfigEntryAuthFailed('Сессия портала истекла') from err
        closed_current = set()
        for counter_id, value, label in readings:
            info = device_map.get(counter_id)
            if not info:
                raise UpdateFailed('Счётчик не найден в выбранной квартире')
            if info.get("fallback"):
                raise UpdateFailed("Доступно только резервное чтение. Отправка и замена приостановлены")
            if not replace and self._already_submitted(info, counter_id, period, confirmed):
                closed_current.add(counter_id)
                continue
            if info.get('readonly', True):
                raise UpdateFailed('Портал не разрешает изменение показаний этого счётчика')
            previous = info.get('current_reading')
            try:
                previous = float(previous)
                normalized_reading(previous)
            except (ValueError, TypeError, MosRuApiError) as err:
                raise UpdateFailed('Не удалось проверить предыдущее показание портала') from err
            if value < previous or value - previous > 100:
                raise UpdateFailed('Показание уменьшилось или выросло более чем на 100 м³; проверьте его на портале')
            if replace and info.get('reading_period') != period:
                raise UpdateFailed('Можно заменять только показания текущего месяца')

        already: list[str] = []
        outcomes: dict[str, Any] = {}

        def submit_one(counter_id: str, value: int, label: str) -> dict[str, Any] | None:
            if counter_id in closed_current:
                already.append(label)
                outcomes[label] = {'stage': 'already_submitted'}
                return None
            if replace:
                latest = client.get_device_info(user_place_id).get(counter_id, {})
                expected = device_map[counter_id]
                if (latest.get('readonly', True)
                        or latest.get('reading_period') != expected.get('reading_period')
                        or latest.get('current_reading') != expected.get('current_reading')):
                    raise MosRuApiError('Показание на портале изменилось; удаление отменено')
                outcomes[label] = {'stage': 'delete_unknown', 'value': value}
                try:
                    client.remove_last_indication(user_place_id, counter_id)
                except (MosRuAuthError, MosRuApiError) as err:
                    if not isinstance(err, (MosRuTemporaryError, MosRuUncertainWriteError)):
                        outcomes[label]["stage"] = "delete_rejected"
                    raise
                outcomes[label]['stage'] = 'send_unknown_after_delete'
            else:
                outcomes[label] = {'stage': 'send_unknown', 'value': value}
            try:
                response = client.send_reading(user_place_id, counter_id, value, period=period)
                outcomes[label]['stage'] = 'submitted'
                return response
            except MosRuAlreadySubmittedError:
                if replace:
                    # DELETE уже подтверждён, а новое значение не принято.
                    outcomes[label]["stage"] = "send_rejected_after_delete"
                    raise
                # Портал не перезаписывает показание за период: это не сбой,
                # а сигнал «уже сдано». Перезапись — отдельной командой.
                _LOGGER.info("%s: показание за период уже внесено на портале", label)
                already.append(label)
                outcomes[label]['stage'] = 'already_submitted'
                return None
            except (MosRuAuthError, MosRuApiError) as err:
                if not isinstance(err, (MosRuTemporaryError, MosRuUncertainWriteError)):
                    outcomes[label]["stage"] = "send_rejected_after_delete" if replace else "send_rejected"
                raise

        try:
            responses = {
                label: submit_one(counter_id, value, label)
                for counter_id, value, label in readings
            }
        except (MosRuAuthError, MosRuApiError) as err:
            changed_or_unknown = any(item['stage'] in {
                'submitted', 'delete_unknown', 'send_unknown',
                'send_unknown_after_delete', 'send_rejected_after_delete'
            } for item in outcomes.values())
            if not changed_or_unknown:
                if isinstance(err, MosRuAuthError):
                    self._invalidate_client()
                    raise ConfigEntryAuthFailed('Сессия портала истекла') from err
                if isinstance(err, MosRuTemporaryError):
                    raise
                raise UpdateFailed('Портал отклонил запись; показания не изменены') from err
            # A timed-out PUT/DELETE may have succeeded remotely. Never delete again
            # automatically, and make uncertainty visible rather than reporting success.
            _LOGGER.error('Запись показаний завершилась частично или с неопределённым результатом')
            if isinstance(err, MosRuAuthError):
                self._invalidate_client()
            partial = {'last_status': 'partial', 'operation_results': outcomes,
                       'submission_period': period}
            for kind, (_, _, label) in PRIMARY_METERS.items():
                if outcomes.get(label, {}).get('stage') == 'submitted':
                    partial[f"last_{kind}"] = outcomes[label]['value']
                    partial['last_submitted_at'] = dt_util.now()
            if isinstance(err, MosRuAuthError):
                auth_failure = ConfigEntryAuthFailed("Сессия портала истекла после частичной записи")
                auth_failure.operation_result = partial
                raise auth_failure from err
            return partial

        all_already_submitted = len(already) == len(readings)
        result = {
            "submission_period": period,
            "last_status": "already_submitted" if all_already_submitted else "success",
            **{f"{kind}_response": responses[label]
               for kind, (_, _, label) in PRIMARY_METERS.items() if label in responses},
            "operation_results": outcomes,
        }
        if all_already_submitted:
            _LOGGER.info("Показания за текущий период уже внесены на портале")
        else:
            _LOGGER.info("Отправлены показания %d счётчиков", len(readings) - len(already))
            result["last_submitted_at"] = dt_util.now()
        for kind, (_, _, label) in PRIMARY_METERS.items():
            if outcomes.get(label, {}).get("stage") == "submitted":
                result[f"last_{kind}"] = outcomes[label]["value"]
        return result

    async def _async_update_data(self) -> dict[str, Any]:
        """Вызывается каждые 45 минут. Всегда опрашивает статус; отправляет в нужный день."""
        try:
            device_data = await self.hass.async_add_executor_job(self._fetch_device_info)
        except MosRuTemporaryError as err:
            # mos.ru периодически отвечает retry_later. Ретраи внутри клиента уже
            # исчерпаны — держим прошлые показания, чтобы сенсоры не уходили
            # в unavailable до следующего цикла.
            if self.data:
                _LOGGER.warning(
                    "mos.ru временно недоступен (%s), оставляем предыдущие данные", err
                )
                return self.data
            raise UpdateFailed(f"mos.ru временно недоступен: {err}") from err
        except (UpdateFailed, ConfigEntryAuthFailed):
            raise
        except Exception as err:
            raise UpdateFailed(f"Неожиданная ошибка: {err}") from err

        # Сохраняем обновлённые cookies (mos.ru обновляет TTL при каждом запросе)
        self._persist_cookies()
        self._persist_user_place_id()

        cfg = self._get_effective_config()
        now = dt_util.now()
        period = _period_end_of_month(now.date())
        saved = self._saved_submission(cfg)
        result = dict(device_data)
        scope = self._submission_scope(cfg)
        if "last_submitted_at" in saved:
            result["last_submitted_at"] = saved["last_submitted_at"]
        previous_meters = saved.get("scope", {}).get("meters", {})
        for kind, (_, _, label) in PRIMARY_METERS.items():
            key = f"last_{kind}"
            if key in saved and previous_meters.get(label) == scope["meters"].get(label):
                result[key] = saved[key]
        if saved.get("period") == period and (
                saved["last_status"] == "partial" or saved["scope"] == scope):
            result["last_status"] = saved["last_status"]
            result["operation_results"] = saved["operation_results"]
        elif cfg.get('submission_blocked_month') == period[:7]:
            result['last_status'] = 'partial'
            result['operation_results'] = cfg.get('last_operation', {})

        if "last_status" not in result:
            meters = device_data["available_meters"]
            targets = scope["meters"]
            confirmed = self._confirmed_ids(saved, period)
            if targets and all(self._already_submitted(meters.get(key, {}), key, period, confirmed)
                               for key in targets.values()):
                result["last_status"] = "already_submitted"
                result["operation_results"] = {
                    label: {"stage": "already_submitted"} for label in targets
                }

        submit_day = int(cfg.get(CONF_SUBMIT_DAY, 20))
        fallback = any(info.get("fallback") for info in device_data["available_meters"].values())
        if now.day == submit_day and "last_status" not in result and not fallback:
            try:
                submit_result = await self.hass.async_add_executor_job(self._submit)
                self._persist_operation_guard(submit_result)
                self._persist_cookies()
                result.update(submit_result)
                self._update_availability(result)
            except MosRuTemporaryError as err:
                # До начала записи произошёл временный сбой. Повторим при следующем опросе.
                _LOGGER.warning(
                    "mos.ru временно недоступен, отправка показаний отложена: %s", err
                )
            except ConfigEntryAuthFailed as err:
                if getattr(err, "operation_result", None):
                    self._persist_operation_guard(err.operation_result)
                raise
            except UpdateFailed:
                raise
            except Exception as err:
                raise UpdateFailed(f"Неожиданная ошибка при отправке: {err}") from err

        return result

    def update_config(self, new_data: dict[str, Any]) -> None:
        """Обновить конфиг (вызывается при изменении options).

        Самого _entry обновлять не нужно — HA уже сделал это до вызова.
        Сбрасываем кешированный клиент, чтобы он пересоздался из актуальных cookies.
        """
        self._invalidate_client()
