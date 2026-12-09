import logging
import time
import asyncio
import json
from datetime import datetime, timedelta
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.config_entries import ConfigEntry
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.helpers.storage import Store

from .client import Shaobor95598ApiClient, StateGridAuthError, StateGridConnectionError
from .const import DOMAIN, CONF_USER_TOKEN, CONF_USER_ID, CONF_ACCESS_TOKEN, CONF_REFRESH_TOKEN

_LOGGER = logging.getLogger(__name__)

class Shaobor95598Coordinator(DataUpdateCoordinator):
    """Class to manage fetching data from the API with SQLite backend."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        api: Shaobor95598ApiClient,
        store: Store,
        data_store: Store,
        db: Any = None,
    ) -> None:
        """Initialize."""
        self.entry = entry
        self.api = api
        self.store = store
        self.data_store = data_store
        self._data_mode = "local_cache"
        self._last_api_success: float | None = None
        self._last_error_reason: str | None = None

        # 数据源路由：数据库(system_settings.upstream_source)说了算，刷新前热切换
        from .helpers.upstream import SOURCE_WEB
        self._current_source = getattr(api, "_upstream_source", SOURCE_WEB)
        self._upstream_lock = asyncio.Lock()
        
        self.cons_no = entry.data.get("cons_no") or entry.data.get("selected_cons_no")
        if not self.cons_no:
            pl = entry.data.get("power_user_list") or []
            idx = entry.data.get("selected_account_index", 0)
            try:
                idx = int(idx)
                if pl and 0 <= idx < len(pl):
                    raw = pl[idx].get("consNo_dst") or pl[idx].get("consNoDst") or pl[idx].get("consNo") or ""
                    self.cons_no = str(raw).split("-")[0].strip() if raw else ""
            except (ValueError, TypeError):
                pass

        _LOGGER.debug(f"[数据中心] 初始化 Coordinator, 识别到户号: {self.cons_no}")
        suffix = self.cons_no if self.cons_no else entry.entry_id
        
        # 1. 核心状态存储 (仅存余额、户名、Token 等小数据)
        self.status_cache_store = Store(hass, version=1, key=f"{DOMAIN}/shaobor_status_{suffix}")
        
        # 2. SQLite 数据库初始化
        if db:
            self.db = db
        else:
            from .helpers.database import StateGridDatabase
            db_path = hass.config.path(".storage", DOMAIN, "shaobor_electricity.db")
            self.db = StateGridDatabase(hass, db_path)

        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=timedelta(minutes=10),
        )
        
        # 启动后台初始化任务
        async def _init_task():
            await self.db.async_init()
            # 【清理任务】：彻底移除 2.0.0 之前的所有旧版 JSON 存储文件，全面转向 SQLite
            try:
                # 1. 移除旧的统合数据与历史文件
                for key_pattern in [
                    f"{DOMAIN}/shaobor_usage_{suffix}",
                    f"{DOMAIN}/shaobor_history_{suffix}",
                    f"{DOMAIN}/shaobor_data_{self.entry.entry_id}",
                    f"{DOMAIN}/shaobor_history_{self.entry.entry_id}",
                    # 2. 移除新架构过渡期产生的冗余 JSON 文件
                    f"{DOMAIN}/shaobor_imported_{suffix}",
                    f"{DOMAIN}/shaobor_monthly_{suffix}",
                    f"{DOMAIN}/shaobor_yearly_{suffix}",
                    f"{DOMAIN}/shaobor_monthly_{self.entry.entry_id}",
                    f"{DOMAIN}/shaobor_yearly_{self.entry.entry_id}",
                    "shaobor_electricity/shaobor_electricity_auth", # 彻底移除最后的 auth 缓存
                ]:
                    try:
                        legacy_store = Store(hass, version=1, key=key_pattern)
                        await legacy_store.async_remove()
                    except Exception: pass
                _LOGGER.info("[数据清理] 已完成旧版 JSON 缓存文件的清理工作")
            except Exception as e:
                _LOGGER.debug(f"[数据清理] 清理过程中出现非致命错误: {e}")
            
        # 将数据库对象注入 API，方便后续精准查询历史
        self.api.set_db(self.db)
        
        hass.async_create_task(_init_task())

    @property
    def data_mode(self) -> str:
        """Return the current source of the displayed electricity data."""
        return self._data_mode

    @property
    def last_api_success(self) -> float | None:
        """Return the timestamp of the last successful live API request."""
        return self._last_api_success

    @property
    def last_error_reason(self) -> str | None:
        """Return a non-sensitive reason for the last failed live request."""
        return self._last_error_reason

    async def _async_sync_upstream_source(self) -> None:
        """查询数据库数据源配置，与当前不一致时热切换客户端。

        system_settings.upstream_source 一条配置管所有前端：'mobile' 走手机
        App 链路，其余（含未设置）一律 web。resolve 失败（后端不可达等）
        时保持现状，不切换、不报错。
        """
        from homeassistant.helpers.aiohttp_client import async_get_clientsession

        from .helpers.upstream import (
            build_mobile_client,
            build_web_client,
            resolve_upstream_source,
            SOURCE_MOBILE,
        )

        entry = self.entry
        async with self._upstream_lock:
            target = await resolve_upstream_source(self.hass, entry)
            if target is None or target == self._current_source:
                return

            session = async_get_clientsession(self.hass)
            try:
                if target == SOURCE_MOBILE:
                    new_api = build_mobile_client(self.hass, entry, session, self.db)
                else:
                    new_api = await build_web_client(self.hass, entry, session, self.db)
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning(
                    "[数据源路由] 热切换到 %s 失败，保持原数据源: %s", target, err
                )
                return

            old_source = self._current_source
            self.api = new_api
            self._current_source = target
            # 同步替换全局注册表里的 api 引用（卸载流程等会读取）
            entry_store = self.hass.data.get(DOMAIN, {}).get(entry.entry_id)
            if isinstance(entry_store, dict):
                entry_store["api"] = new_api
            _LOGGER.info(
                "[数据源路由] 已按数据库路由热切换数据源: %s → %s",
                old_source,
                target,
            )

    async def _async_update_data(self) -> dict[str, Any]:
        """100% Database-centric update flow. 数据库优先，API 仅作为增量补充。"""
        # 0. 数据源路由：每次刷新前询问后端数据库，变化即热切换（无需重载集成）
        await self._async_sync_upstream_source()

        login_acc = self.api._login_account or self.entry.data.get("login_account")
        api_data = None
        
        _LOGGER.debug(f"[数据中心] 开始更新流程，户号: {self.cons_no}")

        # 1. 第一步：尝试从 API 获取增量数据并存入数据库
        try:
            # 认证与 Token 刷新
            db_auth = await self.db.async_get_auth(login_acc) if login_acc else None
            async with self.hass.data[DOMAIN]["auth_lock"]:
                try:
                    if db_auth and (db_auth.get("user_token") or db_auth.get("access_token")):
                        self.api.load_auth_state(
                            user_token=db_auth.get("user_token"),
                            user_id=db_auth.get("user_id"),
                            access_token=db_auth.get("access_token"),
                            refresh_token=db_auth.get("refresh_token"),
                        )
                    await self.api.refresh_access_token()
                except StateGridAuthError:
                    # 明确认证失效（如 O10011、user_token 失效）必须向上抛出，
                    # 交由下方 except StateGridAuthError 触发持久通知与 reauth 提醒
                    raise
                except Exception as e:
                    _LOGGER.debug(f"[认证] 预刷新 Token 失败 (非致命): {e}")

            # 抓取最新数据
            api_data = await self.api.get_electricity_data(cons_no=self.cons_no)

            if api_data and (
                api_data.get("balance") is not None
                or api_data.get("esti_amt") is not None
                or bool((api_data.get("daily_usage") or {}).get("sevenEleList"))
            ):
                self._data_mode = "network"
                self._last_api_success = time.time()
                self._last_error_reason = None
            else:
                self._data_mode = "local_cache"
            
            if api_data:
                # 【自动补全户号】：如果初始化时没拿到户号（首次登录），则从 API 返回结果中提取
                if not self.cons_no:
                    self.cons_no = api_data.get("selected_cons_no")
                    if self.cons_no:
                        self.cons_no = str(self.cons_no).split("-")[0].strip()
                        _LOGGER.info(f"[数据库] 自动探测并补全当前活跃户号: {self.cons_no}")

                # 存入数据库
                daily_usage_data = api_data.get("daily_usage", {})
                all_history = daily_usage_data.get("all_daily_data")
                if all_history:
                    history_list = list(all_history.values()) if isinstance(all_history, dict) else all_history
                    await self.db.async_save_daily_usage(self.cons_no, history_list)
                else:
                    live_daylist = daily_usage_data.get("sevenEleList") or []
                    if live_daylist:
                        await self.db.async_save_daily_usage(self.cons_no, live_daylist)

                monthlist = daily_usage_data.get("monthlist")
                if monthlist:
                    await self.db.async_save_monthly_usage(self.cons_no, monthlist)
                
                yearlist = daily_usage_data.get("yearlist")
                if yearlist:
                    await self.db.async_save_yearly_usage(self.cons_no, yearlist)
                
                payment_data = api_data.get("payment_records", {})
                pay_list = payment_data.get("payList") or []
                if pay_list:
                    await self.db.async_save_payments(self.cons_no, pay_list)
                
                # 仅在非全空数据包时写入账户信息，配合 database 增量保护
                await self.db.async_save_account_info({**api_data, "cons_no": self.cons_no})
                
                # 仅网页源持有本地 Token；手机源 Token 由后端持有（空值写入会
                # 覆盖网页源的登录态，导致切回网页源时无法恢复认证）
                auth_acc = login_acc or f"account_{self.entry.entry_id[:8]}"
                if getattr(self.api, "_user_token", ""):
                    await self.db.async_save_auth(auth_acc, {
                        "user_token": self.api._user_token,
                        "access_token": self.api._access_token,
                        "refresh_token": self.api._refresh_token,
                        "user_id": self.api._user_id,
                        "power_user_list": self.api._power_user_list
                    })

        except StateGridAuthError as err:
            self._data_mode = "local_cache"
            self._last_error_reason = "auth_expired"
            _LOGGER.warning(f"[认证失效] 认证已过期，将使用本地数据库缓存展示: {err}")
            # 清除本地过期的手机会话，防止残留死 token
            if hasattr(self.api, "clear_session"):
                try:
                    await self.api.clear_session()
                except Exception as clear_err:
                    _LOGGER.debug(f"[认证失效] 清理本地会话异常: {clear_err}")
            # 1. 触发持久化通知
            self.hass.async_create_task(
                self.hass.services.async_call(
                    "persistent_notification",
                    "create",
                    {
                        "title": "国家电网认证已过期",
                        "message": f"账户 {self.cons_no or ''} 的登录认证已失效，请前往集成页面重新认证。提示: {err}",
                        "notification_id": f"{DOMAIN}_auth_error_{self.entry.entry_id}",
                    },
                )
            )
            # 2. 触发 Home Assistant 的重新认证流程 (UI 会出现“重新配置”按钮)
            self.entry.async_start_reauth(self.hass)

        except StateGridConnectionError as err:
            self._data_mode = "local_cache"
            self._last_error_reason = "network_error"
            _LOGGER.warning(f"[网络异常] 无法获取实时数据，将使用本地数据库缓存展示: {err}")
            
        except Exception as err:
            self._data_mode = "local_cache"
            self._last_error_reason = "unknown_error"
            _LOGGER.error(f"[更新失败] API 刷新出现非认证异常: {err}")

        # 2. 第二步：无论 API 是否成功，都从数据库读回全量数据进行展示
        return await self._async_update_data_from_db(api_data)

    async def async_load_from_db(self) -> None:
        """从数据库加载历史数据到 coordinator.data，通常用于启动初始化。"""
        if not self.db or not self.cons_no:
            return
        try:
            self.data = await self._async_update_data_from_db()
            _LOGGER.info(f"[数据中心] 启动时已从数据库加载缓存数据: {self.cons_no}")
        except Exception as e:
            _LOGGER.error(f"[数据中心] 启动加载数据库失败: {e}")

    async def _async_update_data_from_db(self, api_data: dict[str, Any] | None = None) -> dict[str, Any]:
        """内部方法：仅执行数据库读取与数据组装逻辑。"""
        if not self.cons_no:
            return {}

        db_info = await self.db.async_get_account_info(self.cons_no)
        db_days = await self.db.async_get_all_daily_usage(self.cons_no)
        db_payments = await self.db.async_get_all_payments(self.cons_no)
        db_monthly = await self.db.async_get_all_monthly_usage(self.cons_no)
        db_yearly = await self.db.async_get_all_yearly_usage(self.cons_no)
        
        # 聚合计算
        from .helpers.usage_aggregator import UsageAggregator
        aggregator = UsageAggregator(self.hass, self.entry.entry_id, suffix=self.cons_no)
        official_yearly_map = {f"YEAR_{y['year']}": y for y in db_yearly if y.get("is_official")}
        official_monthly_map = {m['month']: m for m in db_monthly if m.get("is_official")}
        aggregated = aggregator.aggregate(
            db_days, self.entry.data, official_yearly_map, {}, {}, official_monthly_map
        )
        
        # 组装展示数据
        final_data = {
            "daylist": db_days,
            "payment_records": db_payments,
            "last_update": self._last_api_success,
            "selected_cons_no": self.cons_no,
        }
        final_data.update(aggregated)
        
        if len(db_days) >= 3:
            # 用聚合器重算过电费的 daylist 求日均——手机源（c11/f01）不返回
            # 每日电费，db_days 原始值可能为 0，直接求和会把日均算成 0。
            calc_days = final_data.get("daylist") or db_days
            last_days = calc_days[:7]
            avg = sum(d.get("dayEleCost", 0) for d in last_days) / len(last_days)
            final_data["daily_avg"] = round(avg, 2)
        
        if db_info:
            balance = db_info.get("balance")
            final_data.update({
                "balance": balance,
                "selected_owner_name": db_info.get("owner_name"),
                "selected_elec_addr": db_info.get("elec_addr"),
            })
            daily_avg = final_data.get("daily_avg")
            if balance is not None and daily_avg and daily_avg > 0:
                final_data["remaining_days"] = int(balance / daily_avg)
            try:
                extra = json.loads(db_info.get("extra_status", "{}"))
                for k, v in extra.items():
                    if k not in final_data or final_data[k] is None:
                        final_data[k] = v
            except Exception: pass

            # 兼容恢复：若 balance 为 None，但 extra 存有 esti_amt 或 prepayBal/sumMoney
            if final_data.get("balance") is None:
                fee_detail = final_data.get("electricity_fee_detail") or {}
                if fee_detail.get("prepayBal") is not None:
                    final_data["balance"] = fee_detail.get("prepayBal")
                elif fee_detail.get("sumMoney") is not None:
                    final_data["balance"] = fee_detail.get("sumMoney")
                elif final_data.get("esti_amt") is not None:
                    final_data["balance"] = final_data.get("esti_amt")

            # 兜底恢复 remaining_days
            if final_data.get("remaining_days") is None:
                cur_bal = final_data.get("balance")
                cur_avg = final_data.get("daily_avg")
                if cur_bal is not None and cur_avg and cur_avg > 0:
                    try:
                        final_data["remaining_days"] = int(float(cur_bal) / cur_avg)
                    except Exception:
                        pass

        if api_data:
             for k, v in api_data.items():
                 if (k not in final_data or final_data[k] is None) and k not in ["daily_usage", "payment_records"]:
                     final_data[k] = v
        
        return final_data
