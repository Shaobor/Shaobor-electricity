"""Config flow for shaobor_electricity."""
import logging
from typing import Any

import voluptuous as vol  # type: ignore[import-untyped]

from homeassistant import config_entries  # type: ignore[import-untyped]
from homeassistant.config_entries import SOURCE_REAUTH, ConfigEntry  # type: ignore[import-untyped]
from homeassistant.core import HomeAssistant  # type: ignore[import-untyped]
try:
    from homeassistant.config_entries import ConfigFlowResult as FlowResult  # type: ignore[import-untyped]
except ImportError:
    from homeassistant.data_entry_flow import FlowResult  # type: ignore[import-untyped]

from homeassistant.helpers.aiohttp_client import async_get_clientsession  # type: ignore[import-untyped]
from homeassistant.helpers.selector import SelectSelector, SelectSelectorConfig, SelectSelectorMode  # type: ignore[import-untyped]

from .client import Shaobor95598ApiClient, StateGridAuthError, STORAGE_KEY, STORAGE_VERSION
from .storage import AuthStore
from .helpers.machine_id import async_get_machine_id, get_machine_id
from .login_methods import QRCodeLoginHandler, PasswordLoginHandler, SMSLoginHandler
from .mobile import MobileIosLoginMixin
from .helpers.schemas import (
    get_year_ladder_tou_schema,
    get_month_ladder_tou_seasonal_schema,
    get_charging_pile_schema,
    get_year_ladder_schema,
    get_month_ladder_tou_variable_schema,
    get_month_ladder_tou_schema,
    get_month_ladder_schema,
    get_average_config_schema,
)

from .const import (
    DOMAIN,
    CONF_AUTH_TOKEN,
    CONF_LOGIN_METHOD,
    LOGIN_METHOD_PASSWORD,
    LOGIN_METHOD_QRCODE,
    LOGIN_METHOD_SMS,
    CONF_USERNAME,
    CONF_PASSWORD,
    CONF_AUTO_RELOGIN,
    CONF_PHONE_NUMBER,
    CONF_SMS_CODE,
    CONF_USER_TOKEN,
    CONF_USER_ID,
    CONF_ACCESS_TOKEN,
    CONF_REFRESH_TOKEN,
    CONF_POWER_USER_LIST,
    CONF_SELECTED_ACCOUNT_INDEX,
    CONF_LOGIN_ACCOUNT,
    CONF_USER_INFO,
    CONF_BILLING_MODE,
    BILLING_STANDARD_CHARGING_PILE,
    BILLING_STANDARD_YEAR_LADDER_TOU,
    BILLING_STANDARD_YEAR_LADDER_TOU_SEASONAL,
    BILLING_STANDARD_MONTH_LADDER_TOU_SEASONAL,
    BILLING_STANDARD_YEAR_LADDER,
    BILLING_STANDARD_MONTH_LADDER_TOU_VARIABLE,
    BILLING_STANDARD_MONTH_LADDER_TOU,
    BILLING_STANDARD_MONTH_LADDER,
    BILLING_STANDARD_AVERAGE,
    BILLING_WIDGET_TOKEN,
    CONF_LADDER_LEVEL_1,
    CONF_LADDER_LEVEL_2,
    CONF_YEAR_LADDER_START,
    CONF_LADDER_PRICE_1,
    CONF_LADDER_PRICE_2,
    CONF_LADDER_PRICE_3,
    CONF_PRICE_TIP,
    CONF_PRICE_PEAK,
    CONF_PRICE_FLAT,
    CONF_PRICE_VALLEY,
    CONF_AVERAGE_PRICE,
    CONF_LADDER_PRICE_1_TIP,
    CONF_LADDER_PRICE_1_PEAK,
    CONF_LADDER_PRICE_1_FLAT,
    CONF_LADDER_PRICE_2_TIP,
    CONF_LADDER_PRICE_2_PEAK,
    CONF_LADDER_PRICE_2_FLAT,
    CONF_LADDER_PRICE_3_TIP,
    CONF_LADDER_PRICE_3_PEAK,
    CONF_LADDER_PRICE_3_FLAT,
    CONF_MACHINE_ID,
    CONF_DATA_SOURCE,
    DATA_SOURCE_MOBILE_IOS,
)
try:
    import pyqrcode  # type: ignore[import-untyped]
    HAS_PYQRCODE = True
except ImportError:
    HAS_PYQRCODE = False
    pyqrcode = None  # type: ignore[assignment]
import io
import base64

_LOGGER = logging.getLogger(__name__)


class InvalidAuthToken(Exception):
    """Error to indicate we cannot authorize."""


async def validate_token(
    hass: HomeAssistant, token: str, machine_id: str | None = None
) -> None:
    """Validate the user input token."""
    session = async_get_clientsession(hass)
    machine_id = machine_id or await async_get_machine_id(hass)
    # 授权密钥校验必须与数据源无关：mobile 模式下没有网页链路，
    # 先走 /mobile/ios/capabilities（后端纯库校验 token↔machineId 绑定，
    # 不请求 95598），失败再回退网页 initialize（f02 会话握手）。
    from .mobile import MobileIosApiClient

    mobile_api = MobileIosApiClient(
        token=token, session=session, hass=hass, machine_id=machine_id
    )
    try:
        if await mobile_api.validate_token():
            return
    except Exception as err:  # noqa: BLE001 任何 mobile 链路异常都回退网页校验
        _LOGGER.warning("[配置流程] mobile 授权校验异常，回退网页校验: %s", err)
    api = Shaobor95598ApiClient(token=token, session=session, machine_id=machine_id)
    valid = await api.validate_token()
    if not valid:
        raise InvalidAuthToken

class ConfigFlow(MobileIosLoginMixin, config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Shaobor_95598."""

    VERSION = 1

    def __init__(self) -> None:
        """Initialize the config flow."""
        self._auth_token: str | None = None
        self._login_method: str | None = None
        self._phone_number: str | None = None
        self._api: Shaobor95598ApiClient | None = None
        self._store: AuthStore | None = None
        self._qr_serial: str | None = None
        self._qr_image_md: str | None = None
        self._pending_entry_data: dict[str, Any] | None = None  # 登录成功后待创建 entry 的数据（户号选择前）
        self._skip_auto_load_token: bool = False  # 是否跳过自动加载 token（用于重新配置授权码）
        self._reauth_machine_id: str | None = None
        
        # 登录处理器（延迟初始化）
        self._qrcode_handler: QRCodeLoginHandler | None = None
        self._password_handler: PasswordLoginHandler | None = None
        self._sms_handler: SMSLoginHandler | None = None
        # 手机App（iOS 链路）登录流程状态由 MobileIosLoginMixin 持有

    async def _async_get_effective_machine_id(self) -> str:
        """获取当前配置流有效的 Machine ID (兼容 HA 2026.10+)."""
        if self._reauth_machine_id:
            return self._reauth_machine_id
        return await async_get_machine_id(self.hass)

    @staticmethod
    def async_get_options_flow(config_entry):
        """Get the options flow for this handler."""
        from .helpers.options_flow import OptionsFlowHandler
        return OptionsFlowHandler(config_entry)

    def _get_store(self) -> AuthStore:
        """Get or create the auth Store."""
        if self._store is None:
            self._store = AuthStore(self.hass, STORAGE_VERSION, STORAGE_KEY)
        return self._store

    async def _get_stored_token(self) -> str | None:
        """Get token from persistent storage or existing entries."""
        # 1. 尝试从共享 Store 读取
        try:
            data = await self._get_store().async_load()
            if isinstance(data, dict) and data.get("token"):
                return data.get("token")
        except Exception:
            pass

        # 2. 兜底：从现有集成条目中查找
        for entry in self.hass.config_entries.async_entries(DOMAIN):
            token = entry.data.get(CONF_AUTH_TOKEN)
            if token:
                _LOGGER.debug("[配置流程] 从现有条目 %s 中找到备份 token", entry.title)
                return token
        return None

    async def _get_stored_auth(self) -> dict[str, Any] | None:
        """Get full auth session from SQLite (single source of truth), Store, or existing entries."""
        entries = list(self.hass.config_entries.async_entries(DOMAIN))
        # 先从现有条目或 Store 获取授权码和首选登录账号，用于关联 SQLite 中的最新会话
        fallback_token = self._auth_token or ""
        preferred_account: str | None = None
        fallback_entry: config_entries.ConfigEntry | None = None
        for entry in entries:
            if not fallback_token and entry.data.get(CONF_AUTH_TOKEN):
                fallback_token = str(entry.data.get(CONF_AUTH_TOKEN))
            if not preferred_account and entry.data.get(CONF_LOGIN_ACCOUNT):
                preferred_account = str(entry.data.get(CONF_LOGIN_ACCOUNT))
            if not fallback_entry and entry.data.get(CONF_AUTH_TOKEN):
                fallback_entry = entry

        store_data: dict[str, Any] | None = None
        try:
            raw = await self._get_store().async_load()
            if isinstance(raw, dict):
                store_data = raw
                if not fallback_token and raw.get("token"):
                    fallback_token = str(raw.get("token"))
        except Exception:
            pass

        # 1. 优先从 SQLite 单点真值表读取最新有效登录会话（避免读到 entry.data 中的过期旧 token）
        if fallback_token:
            try:
                from .helpers.database import StateGridDatabase
                db_path = self.hass.config.path(".storage", DOMAIN, "shaobor_electricity.db")
                db = StateGridDatabase(self.hass, db_path)
                await db.async_init()
                db_auth = await db.async_get_latest_auth(preferred_account=preferred_account)
                if db_auth and db_auth.get("user_token"):
                    power_list = db_auth.get("power_user_list")
                    if not isinstance(power_list, list) or not power_list:
                        if fallback_entry:
                            power_list = fallback_entry.data.get(CONF_POWER_USER_LIST) or []
                        else:
                            power_list = []
                    _LOGGER.debug(
                        "[配置流程] 从 SQLite 数据库恢复最新认证会话（账号: %s）",
                        db_auth.get("login_account") or "",
                    )
                    return {
                        "token": fallback_token,
                        "user_token": db_auth.get("user_token"),
                        "user_id": db_auth.get("user_id") or "",
                        "access_token": db_auth.get("access_token") or "",
                        "refresh_token": db_auth.get("refresh_token") or "",
                        "power_user_list": power_list,
                        "login_account": db_auth.get("login_account") or preferred_account or "",
                        "username": (store_data or {}).get("username")
                        or (fallback_entry.data.get(CONF_USERNAME) if fallback_entry else "")
                        or "",
                        "password": (store_data or {}).get("password")
                        or (fallback_entry.data.get(CONF_PASSWORD) if fallback_entry else "")
                        or "",
                        "auto_relogin": (store_data or {}).get("auto_relogin")
                        if store_data and "auto_relogin" in store_data
                        else (fallback_entry.data.get(CONF_AUTO_RELOGIN, False) if fallback_entry else False),
                    }
            except Exception as err:
                _LOGGER.debug("[配置流程] 从 SQLite 读取认证会话失败，回退 Store/条目: %s", err)

        # 2. 尝试从共享 Store 读取（要求同时包含 token 与 user_token，防止仅含授权码草稿阻断兜底）
        if store_data and store_data.get("token") and store_data.get("user_token"):
            return store_data

        # 3. 兜底：从现有集成条目中重建
        for entry in entries:
            if entry.data.get(CONF_AUTH_TOKEN) and entry.data.get(CONF_USER_TOKEN):
                _LOGGER.debug("[配置流程] 从现有条目 %s 中重建认证会话", entry.title)
                return {
                    "token": entry.data.get(CONF_AUTH_TOKEN),
                    "user_token": entry.data.get(CONF_USER_TOKEN),
                    "user_id": entry.data.get(CONF_USER_ID),
                    "access_token": entry.data.get(CONF_ACCESS_TOKEN),
                    "refresh_token": entry.data.get(CONF_REFRESH_TOKEN),
                    "power_user_list": entry.data.get(CONF_POWER_USER_LIST),
                    "login_account": entry.data.get(CONF_LOGIN_ACCOUNT),
                    "username": entry.data.get(CONF_USERNAME),
                    "password": entry.data.get(CONF_PASSWORD),
                    "auto_relogin": entry.data.get(CONF_AUTO_RELOGIN, False),
                }
        return None

    async def _save_token(self, token: str) -> None:
        """持久化保存授权码草稿，即使未完成后续登录也能记住。"""
        try:
            store = self._get_store()
            data = await store.async_load() or {}
            data["token"] = token
            await store.async_save(data)
            _LOGGER.info("[配置流程] 授权码已成功持久化保存到 .storage/%s", STORAGE_KEY)
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("[配置流程] 持久化保存授权码失败: %s", err)

    async def _save_auth_store(
        self,
        *,
        token: str,
        user_token: str,
        user_id: str | None = None,
        access_token: str | None = None,
        refresh_token: str | None = None,
        power_user_list: list | None = None,
        login_account: str | None = None,
        user_info: Any = None,
        username: str | None = None,
        password: str | None = None,
        auto_relogin: bool = False,
        machine_id: str | None = None,
    ) -> None:
        """Save all key values to Store and Database when login successful."""
        payload: dict[str, Any] = {
            "token": token,
            "user_token": user_token,
            "user_id": user_id or "",
            "access_token": access_token or "",
            "refresh_token": refresh_token or "",
            "power_user_list": power_user_list or [],
            "login_account": login_account or "",
            "user_info": user_info,
            "username": username or "",
            "password": password or "",
            "auto_relogin": auto_relogin,
            "machine_id": machine_id or await self._async_get_effective_machine_id(),
        }
        # 1. 【核心变更】：直接保存到数据库 (2.0.0 单点真值)
        try:
            from .helpers.database import StateGridDatabase
            db_path = self.hass.config.path(".storage", DOMAIN, "shaobor_electricity.db")
            db = StateGridDatabase(self.hass, db_path)
            await db.async_init()
            if login_account:
                await db.async_save_auth(login_account, payload)
                _LOGGER.info("[配置流程] 已成功将授权信息同步至 SQLite 数据库")
        except Exception as e:
            _LOGGER.error("[配置流程] 同步授权到数据库失败: %s", e)

    @staticmethod
    def _get_cons_no_from_entry_data(data: dict[str, Any]) -> str:
        """从 entry data 中取出当前所选户号（仅数字部分，用于条目标题与去重）."""
        pl = data.get(CONF_POWER_USER_LIST) or []
        idx = min(int(data.get(CONF_SELECTED_ACCOUNT_INDEX, 0)), len(pl) - 1) if pl else -1
        if idx < 0 or not pl:
            return ""
        raw = pl[idx].get("consNo_dst") or pl[idx].get("consNoDst") or pl[idx].get("consNo") or ""
        return str(raw).split("-")[0].strip() if raw else ""

    async def _finish_entry(self, title: str, data: dict[str, Any]) -> FlowResult:
        """创建或更新配置项：条目名用户号；若该户号已添加则提示已添加."""        # 生成唯一 ID 和名称
        cons_no = self._get_cons_no_from_entry_data(data)
        entry_title = cons_no or title or "Shaobor_95598"
        if self.context.get("source") == SOURCE_REAUTH:
            entry_id = self.context.get("entry_id")
            entry = self.hass.config_entries.async_get_entry(entry_id)
            if entry:
                data = {
                    **data,
                    CONF_MACHINE_ID: data.get(CONF_MACHINE_ID)
                    or entry.data.get(CONF_MACHINE_ID)
                    or await self._async_get_effective_machine_id(),
                }
                self.hass.config_entries.async_update_entry(entry, data=data)
                
                # 关键修复：强制保存最新认证信息到全局 Store，供其他联动户号读取
                await self._save_auth_store(
                    token=data.get(CONF_AUTH_TOKEN),
                    user_token=data.get(CONF_USER_TOKEN),
                    user_id=data.get(CONF_USER_ID),
                    access_token=data.get(CONF_ACCESS_TOKEN),
                    refresh_token=data.get(CONF_REFRESH_TOKEN),
                    power_user_list=data.get(CONF_POWER_USER_LIST),
                    login_account=data.get(CONF_LOGIN_ACCOUNT),
                    user_info=data.get(CONF_USER_INFO),
                )
                
                # 清除全局重连标志位，允许后续再次触发提醒
                auth_token = data.get(CONF_AUTH_TOKEN)
                if auth_token:
                    reauth_key = f"reauth_active_{auth_token}"
                    if DOMAIN in self.hass.data and reauth_key in self.hass.data[DOMAIN]:
                        self.hass.data[DOMAIN].pop(reauth_key)
                
                # 重新加载本项目下的所有集成条目（包含当前条目），实现联动刷新
                # 这样用户只需要在一个条目上重新配置，其他同账号条目也会自动恢复
                login_account = data.get(CONF_LOGIN_ACCOUNT)
                for other_entry in self.hass.config_entries.async_entries(DOMAIN):
                    # 通过 auth_token 或 login_account (手机号) 匹配联动
                    if (auth_token and other_entry.data.get(CONF_AUTH_TOKEN) == auth_token) or \
                       (login_account and other_entry.data.get(CONF_LOGIN_ACCOUNT) == login_account):
                        _LOGGER.info("正在强制同步并刷新受影响的条目: %s", other_entry.title)
                        self.hass.async_create_task(
                            self.hass.config_entries.async_reload(other_entry.entry_id)
                        )
                
                return self.async_abort(reason="reauth_successful")
        # 检查该户号是否已被添加（含旧版未设 unique_id 的条目）
        for entry in self.hass.config_entries.async_entries(DOMAIN):
            if entry.data.get(CONF_POWER_USER_LIST) and self._get_cons_no_from_entry_data(entry.data) == cons_no:
                return self.async_abort(reason="already_configured")
        
        # 新添加集成时，确保 Store 中保存的是最新的登录数据
        # 这样可以避免使用旧的、已失效的缓存数据
        await self._save_auth_store(
            token=data.get(CONF_AUTH_TOKEN, ""),
            user_token=data.get(CONF_USER_TOKEN, ""),
            user_id=data.get(CONF_USER_ID),
            access_token=data.get(CONF_ACCESS_TOKEN),
            refresh_token=data.get(CONF_REFRESH_TOKEN),
            power_user_list=data.get(CONF_POWER_USER_LIST),
            login_account=data.get(CONF_LOGIN_ACCOUNT),
            username=data.get(CONF_USERNAME),
            password=data.get(CONF_PASSWORD),
            auto_relogin=data.get(CONF_AUTO_RELOGIN, False),
            machine_id=data.get(CONF_MACHINE_ID),
        )
        
        data[CONF_MACHINE_ID] = data.get(CONF_MACHINE_ID) or await self._async_get_effective_machine_id()
        await self.async_set_unique_id(cons_no or entry_title)
        return self.async_create_entry(title=entry_title, data=data)

    async def async_step_reauth(self, entry_data: dict[str, Any]) -> FlowResult:
        """Reauth 时先执行刷新 token：优先尝试从共享 Store 静默修复，失败才要求重新登录."""
        # HA 通过 reauth flow 传入原配置数据；必须先恢复授权码，后续
        # 数据源判断、后端校验和登录方式流程才能沿用首次配置的授权码。
        self._auth_token = entry_data.get(CONF_AUTH_TOKEN) or ""
        effective_mid = (
            entry_data.get(CONF_MACHINE_ID) or await self._async_get_effective_machine_id()
        )
        self._reauth_machine_id = effective_mid
        
        # 数据源分流：手机源（mobile）直接进入手机源重新认证登录闸门，无需初始化网页版客户端
        from .helpers.upstream import resolve_upstream_source_raw, SOURCE_MOBILE
        auto_source = await resolve_upstream_source_raw(
            self.hass,
            self._auth_token,
            effective_mid,
        )
        # 数据源分流：后台配置优先；若后台指定为 web，必须走 web 重新登录
        if auto_source == SOURCE_MOBILE or (auto_source is None and entry_data.get(CONF_DATA_SOURCE) == DATA_SOURCE_MOBILE_IOS):
            return await self.async_step_mobile_login_gate()

        # 【静默修复】首先检查 SQLite 或共享 Store 中是否有其他同账号条目更新了更新的登录态
        current_login = entry_data.get(CONF_LOGIN_ACCOUNT)
        stored: dict[str, Any] | None = None
        if current_login:
            try:
                from .helpers.database import StateGridDatabase
                db_path = self.hass.config.path(".storage", DOMAIN, "shaobor_electricity.db")
                db = StateGridDatabase(self.hass, db_path)
                await db.async_init()
                db_auth = await db.async_get_auth(str(current_login))
                if db_auth and db_auth.get("user_token"):
                    stored = db_auth
            except Exception as err:
                _LOGGER.debug("[重新认证] 读取 SQLite 共享凭证失败: %s", err)
        if not stored:
            store = AuthStore(self.hass, STORAGE_VERSION, STORAGE_KEY)
            raw_store = await store.async_load()
            if isinstance(raw_store, dict) and raw_store.get("user_token"):
                stored = raw_store

        if stored and isinstance(stored, dict) and stored.get("user_token"):
            stored_login = stored.get("login_account")

            # 如果账号匹配，且共享凭证里的 user_token 与当前条目不同，才尝试真实刷新校验
            if current_login and stored_login == current_login:
                stored_user_token = stored.get("user_token")
                current_user_token = entry_data.get(CONF_USER_TOKEN)

                if stored_user_token and stored_user_token == current_user_token:
                    _LOGGER.debug("共享凭证中的授权与当前条目一致（均已失效），跳过静默修复")
                elif stored_user_token and self._auth_token:
                    _LOGGER.info("检测到共享凭证中有不同授权，尝试真实刷新校验以静默修复")
                    temp_api = Shaobor95598ApiClient(
                        token=self._auth_token,
                        session=async_get_clientsession(self.hass),
                        machine_id=self._reauth_machine_id,
                    )
                    try:
                        await temp_api.initialize()
                        temp_api.load_auth_state(
                            user_token=stored_user_token,
                            user_id=stored.get("user_id") or entry_data.get(CONF_USER_ID),
                            access_token=stored.get("access_token"),
                            refresh_token=stored.get("refresh_token"),
                            power_user_list=stored.get("power_user_list") or entry_data.get(CONF_POWER_USER_LIST),
                            login_account=current_login,
                        )
                        tokens = await temp_api.refresh_access_token()
                        if tokens.get("access_token"):
                            _LOGGER.info("静默修复成功！已自动同步最新有效授权。")
                            new_data = {
                                **entry_data,
                                CONF_USER_TOKEN: stored_user_token,
                                CONF_USER_ID: stored.get("user_id") or entry_data.get(CONF_USER_ID),
                                CONF_ACCESS_TOKEN: tokens["access_token"],
                                CONF_REFRESH_TOKEN: tokens.get("refresh_token")
                                or stored.get("refresh_token")
                                or entry_data.get(CONF_REFRESH_TOKEN)
                                or "",
                                CONF_POWER_USER_LIST: stored.get("power_user_list")
                                or entry_data.get(CONF_POWER_USER_LIST),
                            }
                            return await self._finish_entry(None, new_data)
                    except Exception as err:
                        _LOGGER.info("共享凭证静默修复校验失败，转为要求用户重新登录: %s", err)

        if not self._auth_token:
            return self.async_abort(reason="missing_token")
        self._api = Shaobor95598ApiClient(
            token=self._auth_token,
            session=async_get_clientsession(self.hass),
            machine_id=self._reauth_machine_id,
        )
        try:
            await self._api.initialize()
        except Exception as err:
            # 授权密钥仅在首次安装时录入。国家电网登录会话过期或初始化
            # 临时失败时，仍保留已有授权密钥，直接让用户选择登录方式完成
            # 重新认证；各登录方式会自行再次初始化并重试。
            _LOGGER.warning("[重新认证] 初始化失败，保留授权密钥并进入登录方式选择: %s", err)
            return await self.async_step_login_method()
        # 先尝试刷新 token（authorize + getWebToken），能返回 access_token 即视为有效
        user_token = entry_data.get(CONF_USER_TOKEN) or ""
        if user_token:
            self._api.load_auth_state(
                user_token=user_token,
                user_id=entry_data.get(CONF_USER_ID),
                power_user_list=entry_data.get(CONF_POWER_USER_LIST),
                selected_account_index=entry_data.get(CONF_SELECTED_ACCOUNT_INDEX, 0),
                login_account=entry_data.get(CONF_LOGIN_ACCOUNT),
            )
            try:
                tokens = await self._api.refresh_access_token()
                if tokens.get("access_token"):
                    entry = self.hass.config_entries.async_get_entry(self.context["entry_id"])
                    if entry:
                        # 保留原有的户号选择信息
                        new_data = {
                            **entry.data,
                            CONF_ACCESS_TOKEN: tokens["access_token"],
                            CONF_REFRESH_TOKEN: tokens.get("refresh_token") or entry.data.get(CONF_REFRESH_TOKEN) or "",
                            CONF_SELECTED_ACCOUNT_INDEX: entry.data.get(CONF_SELECTED_ACCOUNT_INDEX, 0),
                        }
                        self.hass.config_entries.async_update_entry(entry, data=new_data)
                        
                        # 保存到 Store 时也保留户号选择信息
                        stored_auth = await self._get_stored_auth()
                        await self._save_auth_store(
                            token=self._auth_token,
                            user_token=user_token,
                            user_id=entry_data.get(CONF_USER_ID),
                            access_token=tokens["access_token"],
                            refresh_token=tokens.get("refresh_token"),
                            power_user_list=entry_data.get(CONF_POWER_USER_LIST),
                            login_account=entry_data.get(CONF_LOGIN_ACCOUNT),
                            username=stored_auth.get("username") if stored_auth else "",
                            password=stored_auth.get("password") if stored_auth else "",
                            auto_relogin=stored_auth.get("auto_relogin", False) if stored_auth else False,
                        )
                        # 重新加载集成以应用新的 token
                        await self.hass.config_entries.async_reload(entry.entry_id)
                        return self.async_abort(reason="reauth_successful")
            except Exception:
                pass
        return await self.async_step_login_method()

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Handle the initial step - Auth Token Verification."""
        errors: dict[str, str] = {}
        try:
            return await self._async_step_user_impl(user_input, errors)
        except Exception as err:  # pylint: disable=broad-except
            _LOGGER.exception("[配置流程] 初始用户认证步骤发生异常: %s", err)
            errors["base"] = "unknown"
            stored_token = await self._get_stored_token()
            return self.async_show_form(
                step_id="user",
                data_schema=vol.Schema({vol.Required(CONF_AUTH_TOKEN, default=stored_token or ""): str}),
                errors=errors,
            )

    async def _async_step_user_impl(
        self, user_input: dict[str, Any] | None, errors: dict[str, str]
    ) -> FlowResult:
        """Implementation of user step to allow exception handling."""
        # 尝试从 Store 读取已保存的 token 用于预填充
        stored_token = await self._get_stored_token()
        # 预填逻辑：优先使用用户刚才输入的值，其次使用存储的值
        default_token = (user_input or {}).get(CONF_AUTH_TOKEN) or stored_token or ""

        # Try to auto-load token if user hasn't input anything yet
        if user_input is None:
            # 如果设置了跳过自动加载标志，则重置标志并直接显示表单（带预填充）
            if self._skip_auto_load_token:
                self._skip_auto_load_token = False
                return self.async_show_form(
                    step_id="user",
                    data_schema=vol.Schema({
                        vol.Required(CONF_AUTH_TOKEN, default=default_token): str
                    }),
                    errors=errors,
                )
            
            if stored_token:
                try:
                    await validate_token(
                        self.hass, stored_token, self._reauth_machine_id
                    )
                    self._auth_token = stored_token
                    # 数据源分流（对齐 web 自动检测跳转）：mobile 源不走网页链路
                    # （initialize / 网页会话自检 / 网页档案自动跳转均不适用，
                    # 且残留网页会话会劫持流程建出网页条目），直接进手机源登录
                    # 闸门——本地已有有效会话时免登录直达户号选择。
                    from .helpers.upstream import resolve_upstream_source_raw, SOURCE_MOBILE

                    effective_mid = await self._async_get_effective_machine_id()
                    auto_source = await resolve_upstream_source_raw(
                        self.hass,
                        stored_token,
                        # resolve 走绑定码校验，首次安装 _reauth_machine_id 为 None，
                        # 必须兜底 instance_id，否则后端 403 误判 web 源
                        effective_mid,
                    )
                    if auto_source == SOURCE_MOBILE:
                        return await self.async_step_mobile_login_gate()
                    self._api = Shaobor95598ApiClient(
                        token=self._auth_token,
                        session=async_get_clientsession(self.hass),
                        machine_id=effective_mid,
                    )
                    await self._api.initialize()
                    # 登录有效时，若 Store 中已有户号列表，尝试校验会话并进入选择户号（或仅一户则直接创建），跳过「选择登录方式」
                    stored_auth = await self._get_stored_auth()
                    if stored_auth and isinstance(stored_auth.get("power_user_list"), list) and len(stored_auth["power_user_list"]) > 0:
                        user_token = stored_auth.get("user_token")
                        if user_token:
                            self._api.load_auth_state(
                                user_token=user_token,
                                user_id=stored_auth.get("user_id"),
                                access_token=stored_auth.get("access_token"),
                                refresh_token=stored_auth.get("refresh_token"),
                                power_user_list=stored_auth.get("power_user_list"),
                                login_account=stored_auth.get("login_account"),
                            )
                            # 尝试验证会话是否依然有效
                            try:
                                await self._api.refresh_access_token()
                                # 验证成功，准备跳转
                                power_list = stored_auth["power_user_list"]
                                entry_data = {
                                    CONF_AUTH_TOKEN: self._auth_token,
                                    CONF_LOGIN_METHOD: self._login_method or LOGIN_METHOD_PASSWORD,
                                    CONF_USER_TOKEN: user_token,
                                    CONF_USER_ID: stored_auth.get("user_id") or "",
                                    CONF_ACCESS_TOKEN: self._api._access_token or "",
                                    CONF_REFRESH_TOKEN: self._api._refresh_token or "",
                                    CONF_POWER_USER_LIST: power_list,
                                    CONF_LOGIN_ACCOUNT: stored_auth.get("login_account") or "",
                                }
                                if len(power_list) == 1:
                                    entry_data[CONF_SELECTED_ACCOUNT_INDEX] = 0
                                    self._pending_entry_data = {**entry_data, "_title": "Shaobor_95598"}
                                    return await self.async_step_billing_mode()
                                self._pending_entry_data = {**entry_data, "_title": "Shaobor_95598"}
                                return await self.async_step_select_account()
                            except Exception as refresh_err:
                                # 刷新失败说明登录已过期，继续走常规流程（选择登录方式）
                                _LOGGER.info("[配置流程] 自动跳转前会话校验失败，需要重新登录: %s", refresh_err)
                                pass
                        
                    _LOGGER.info("[配置流程] 找到有效授权码，自动进入登录方式选择")
                    return await self.async_step_login_method()
                except Exception as val_err:
                    _LOGGER.warning("[配置流程] 自动校验授权码失败: %s", val_err)
                    pass

        if user_input is not None:
            try:
                # Validate the token
                token = user_input[CONF_AUTH_TOKEN]
                await validate_token(self.hass, token, self._reauth_machine_id)
                
                # Store it globally for future setups
                await self._save_token(token)
                
                # Store the token safely and initialize instance API
                self._auth_token = token
                # mobile 源下不需要网页链路初始化（keyCode/publicKey 是网页
                # 加密会话概念）；此时打 /api/initialize 会因网页链路不可用
                # 被误判为授权密钥无效。登录方式闸门会自行按源分流。
                from .helpers.upstream import resolve_upstream_source_raw, SOURCE_MOBILE

                effective_mid = await self._async_get_effective_machine_id()
                source = await resolve_upstream_source_raw(
                    self.hass,
                    token,
                    # resolve 走绑定码校验，首次安装 _reauth_machine_id 为 None，
                    # 必须兜底 instance_id，否则后端 403"未提供绑定码"→ 误判 web 源
                    effective_mid,
                )
                if source != SOURCE_MOBILE:
                    self._api = Shaobor95598ApiClient(
                        token=self._auth_token, 
                        session=async_get_clientsession(self.hass),
                        machine_id=effective_mid,
                    )
                    try:
                        await self._api.initialize()
                    except Exception as err:  # noqa: BLE001
                        # 网页链路初始化失败不拦截授权（与 reauth 路径同策略），
                        # 各登录方式会自行再次初始化并重试
                        _LOGGER.warning(
                            "[配置流程] 网页链路初始化失败，交由登录方式处理: %s", err
                        )
                
                # Validation successful, move to next step
                # mobile 源直接进登录闸门（本地会话有效即直达户号选择），
                # 免去登录方式页的二次 source resolve
                if source == SOURCE_MOBILE:
                    return await self.async_step_mobile_login_gate()
                return await self.async_step_login_method()
                
            except InvalidAuthToken:
                errors["base"] = "invalid_token"
            except Exception:  # pylint: disable=broad-except
                errors["base"] = "unknown"

        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_AUTH_TOKEN, default=default_token): str,
                }
            ),
            errors=errors,
        )

    async def async_step_login_method(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Handle choice of login method."""
        # 数据源闸门：后端 system_settings.upstream_source 为 'mobile' 时走手机App
        # iOS 登录链路（无扫码选项；登录态/设备指纹由后端持有），网页登录方式不适用。
        from .helpers.upstream import resolve_upstream_source_raw, SOURCE_MOBILE
        if user_input is None:
            effective_mid = await self._async_get_effective_machine_id()
            source = await resolve_upstream_source_raw(
                self.hass,
                self._auth_token,
                # 同上：首次安装兜底 instance_id，否则 resolve 403 误判 web 源
                effective_mid,
            )
            if source == SOURCE_MOBILE:
                return await self.async_step_mobile_login_gate()
        if user_input is not None:
            self._login_method = user_input[CONF_LOGIN_METHOD]
            if self._login_method == LOGIN_METHOD_PASSWORD:
                return await self.async_step_password()
            elif self._login_method == LOGIN_METHOD_QRCODE:
                return await self.async_step_qrcode()
            elif self._login_method == LOGIN_METHOD_SMS:
                return await self.async_step_sms()
            elif self._login_method == "reconfigure_token":
                # 重新配置授权码：清空当前 token 和 API，设置标志跳过自动加载，返回到输入 token 步骤
                self._auth_token = None
                self._api = None
                self._skip_auto_load_token = True  # 设置标志，跳过自动加载 token
                return await self.async_step_user()

        options = [{"value": LOGIN_METHOD_PASSWORD, "label": "password"}]
        if HAS_PYQRCODE:
            options.append({"value": LOGIN_METHOD_QRCODE, "label": "qrcode"})
        options.append({"value": LOGIN_METHOD_SMS, "label": "sms"})
        options.append({"value": "reconfigure_token", "label": "reconfigure_token"})
        default = LOGIN_METHOD_PASSWORD
        return self.async_show_form(
            step_id="login_method",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_LOGIN_METHOD, default=default): SelectSelector(
                        SelectSelectorConfig(
                            options=options,
                            mode=SelectSelectorMode.LIST,
                            translation_key="login_method",
                        )
                    )
                }
            ),
        )

    # ------------------------------------------------------------------
    # 手机App（iOS 链路）登录钩子：流程步骤（闸门/方式选择/短信/密码）在
    # mobile/login_flow.py 的 MobileIosLoginMixin 中，此处只实现配置流特有的收尾
    # ------------------------------------------------------------------

    def _mobile_auth_token(self) -> str | None:
        """当前授权码。"""
        return self._auth_token

    def _mobile_machine_id(self) -> str | None:
        """当前 machineId（reauth 场景优先用原机器，保证查到原登录档案）。"""
        return self._reauth_machine_id or get_machine_id(self.hass)

    async def _async_mobile_invalid_token(self) -> FlowResult:
        """授权码校验失败时返回授权码输入页（保留已输入值）。"""
        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {vol.Required(CONF_AUTH_TOKEN, default=self._auth_token or ""): str}
            ),
            errors={"base": "invalid_token"},
        )

    async def _async_mobile_login_complete(self, account: str) -> FlowResult:
        """手机源登录成功/已有档案：取户号列表，进入户号选择或计费配置。"""
        from .mobile import MobileIosApiClient

        errors: dict[str, str] = {}
        client = await self._mobile_client_with_session()
        try:
            profile = await client.async_get_profile()
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("[手机源登录] 获取档案失败: %s", err)
            errors["base"] = "backend_unreachable"
            return await self.async_step_mobile_login_method(errors)

        acc = profile.get("account") or {}
        users = [u for u in (acc.get("powerUsers") or []) if isinstance(u, dict)]
        if not users:
            errors["base"] = "power_user_list_failed"
            return await self.async_step_mobile_login_method(errors)

        power_list = [MobileIosApiClient._map_power_user(u) for u in users]
        entry_data = {
            CONF_AUTH_TOKEN: self._auth_token,
            CONF_LOGIN_METHOD: self._login_method or LOGIN_METHOD_SMS,
            CONF_USER_TOKEN: "",
            CONF_USER_ID: acc.get("userId") or "",
            CONF_ACCESS_TOKEN: "",
            CONF_REFRESH_TOKEN: "",
            CONF_POWER_USER_LIST: power_list,
            CONF_LOGIN_ACCOUNT: account,
            CONF_DATA_SOURCE: DATA_SOURCE_MOBILE_IOS,
            CONF_MACHINE_ID: self._mobile_machine_id(),
        }

        # 重新认证流程：沿用原户号选择与计费配置，更新 entry 后重载
        if self.context.get("source") == SOURCE_REAUTH:
            entry = self.hass.config_entries.async_get_entry(self.context["entry_id"])
            if entry:
                selected_index = entry.data.get(CONF_SELECTED_ACCOUNT_INDEX, 0)
                entry_data[CONF_SELECTED_ACCOUNT_INDEX] = selected_index
                for key in [CONF_BILLING_MODE, CONF_LADDER_LEVEL_1, CONF_LADDER_LEVEL_2,
                            CONF_LADDER_PRICE_1, CONF_LADDER_PRICE_2, CONF_LADDER_PRICE_3,
                            CONF_PRICE_TIP, CONF_PRICE_PEAK, CONF_PRICE_FLAT, CONF_PRICE_VALLEY,
                            CONF_AVERAGE_PRICE, CONF_YEAR_LADDER_START]:
                    if key in entry.data:
                        entry_data[key] = entry.data[key]
                self.hass.config_entries.async_update_entry(entry, data=entry_data)
                await self.hass.config_entries.async_reload(entry.entry_id)
                return self.async_abort(reason="reauth_successful")

        if len(power_list) > 1:
            self._pending_entry_data = {**entry_data, "_title": f"Shaobor_95598 ({account})"}
            return await self.async_step_select_account()
        entry_data[CONF_SELECTED_ACCOUNT_INDEX] = 0
        self._pending_entry_data = {**entry_data, "_title": f"Shaobor_95598 ({account})"}
        return await self.async_step_billing_mode()

    def _get_existing_cons_nos(self) -> set[str]:
        """Return set of cons_nos already configured in existing entries."""
        existing: set[str] = set()
        for entry in self.hass.config_entries.async_entries(DOMAIN):
            cons_no = self._get_cons_no_from_entry_data(entry.data)
            if cons_no:
                existing.add(cons_no)
        return existing

    def _build_account_options(self, power_user_list: list) -> list[dict[str, str]]:
        """Build options for 户号 selector：只显示户号（前面的数字），已添加户号追加标记."""
        existing = self._get_existing_cons_nos()
        options = []
        for i, item in enumerate(power_user_list or []):
            if not isinstance(item, dict):
                continue
            raw = item.get("consNo_dst") or item.get("consNoDst") or item.get("consNo") or ""
            # 只取第一个 “-” 前面的户号部分，后面的加密串不显示
            cons_no = str(raw).split("-")[0].strip() if raw else ""
            label = cons_no if cons_no else f"户号 #{i+1}"
            if cons_no and cons_no in existing:
                label = f"{label}（已添加）"
            options.append({"value": str(i), "label": label})
        if not options:
            options.append({"value": "0", "label": "默认户号"})
        return options

    async def async_step_select_account(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Handle 户号选择 - 登录成功后选择要监控的户号."""
        errors: dict[str, str] = {}
        if self._pending_entry_data is None:
            return self.async_abort(reason="unknown")
        pending = self._pending_entry_data
        power_list = pending.get(CONF_POWER_USER_LIST) or []
        if user_input is not None:
            idx = int(user_input.get(CONF_SELECTED_ACCOUNT_INDEX, "0"))
            idx = max(0, min(idx, len(power_list) - 1)) if power_list else 0
            # 计算当前选择的户号，禁止选择已添加过的户号
            raw = ""
            if power_list and 0 <= idx < len(power_list) and isinstance(power_list[idx], dict):
                raw = (
                    power_list[idx].get("consNo_dst")
                    or power_list[idx].get("consNoDst")
                    or power_list[idx].get("consNo")
                    or ""
                )
            cons_no = str(raw).split("-")[0].strip() if raw else ""
            if cons_no and cons_no in self._get_existing_cons_nos():
                errors["base"] = "already_configured"
            else:
                entry_data = {k: v for k, v in pending.items() if k != "_title"}
                entry_data[CONF_SELECTED_ACCOUNT_INDEX] = idx
                # 选择户号后，进入计费模式配置
                self._pending_entry_data = {**entry_data, "_title": pending.get("_title", "Shaobor_95598")}
                return await self.async_step_billing_mode()
        options = self._build_account_options(power_list)
        return self.async_show_form(
            step_id="select_account",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_SELECTED_ACCOUNT_INDEX,
                        default="0",
                    ): SelectSelector(
                        SelectSelectorConfig(
                            options=options,
                            mode=SelectSelectorMode.LIST,
                            translation_key="select_account",
                        )
                    )
                },
            ),
            errors=errors,
        )

    async def async_step_password(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Handle password login."""
        errors: dict[str, str] = {}
        
        # 在 reauth 流程中，尝试从 Store 预填充账号密码和自动重新登录状态
        default_username = ""
        default_password = ""
        default_auto_relogin = False
        
        if user_input is None and self.context.get("source") == SOURCE_REAUTH:
            try:
                stored_auth = await self._get_stored_auth()
                if stored_auth:
                    default_username = stored_auth.get("username", "")
                    default_password = stored_auth.get("password", "")
                    default_auto_relogin = stored_auth.get("auto_relogin", False)
            except Exception:
                pass
        
        if user_input is not None:
            # 检查是否点击了「返回选择登录方式」
            if user_input.get("back_to_login_method"):
                return await self.async_step_login_method()
            username = user_input.get(CONF_USERNAME)
            password = user_input.get(CONF_PASSWORD)
            if not username or not password:
                if not username: errors[CONF_USERNAME] = "required"
                if not password: errors[CONF_PASSWORD] = "required"
            else:
                auto_relogin = user_input.get(CONF_AUTO_RELOGIN, False)
                try:
                    result = await self._api.login_with_password(username, password)
                    # 确保 result 是字典类型
                    if not isinstance(result, dict):
                        _LOGGER.error("[配置流程] login_with_password 返回了非字典类型: %s (类型: %s)", result, type(result))
                        errors["base"] = "login_error"
                        errors["error"] = f"Unexpected result type: {type(result).__name__}"
                    elif result.get("success"):
                        data = result.get("data", {})
                        power_list = data.get("power_user_list") or []
                        if not power_list:
                            errors["base"] = "no_power_account"
                        else:
                            # 登录成功(bizrt.token已获取)，保存所有关键值到 Store(全局变量方式)
                            await self._save_auth_store(
                                token=self._auth_token,
                                user_token=data.get("user_token", ""),
                                user_id=data.get("user_id"),
                                access_token=data.get("access_token"),
                                refresh_token=data.get("refresh_token"),
                                power_user_list=power_list,
                                login_account=data.get("login_account"),
                                user_info=data.get("user_info"),
                                username=username if auto_relogin else "",
                                password=password if auto_relogin else "",
                                auto_relogin=auto_relogin,
                            )
                            entry_data = {
                                CONF_AUTH_TOKEN: self._auth_token,
                                CONF_LOGIN_METHOD: self._login_method,
                                CONF_USERNAME: username,
                                CONF_PASSWORD: password if auto_relogin else "",  # 只有勾选自动登录才保存密码
                                CONF_AUTO_RELOGIN: auto_relogin,
                                CONF_USER_TOKEN: data.get("user_token"),
                                CONF_USER_ID: data.get("user_id"),
                                CONF_ACCESS_TOKEN: data.get("access_token"),
                                CONF_REFRESH_TOKEN: data.get("refresh_token"),
                                CONF_POWER_USER_LIST: power_list,
                                CONF_LOGIN_ACCOUNT: data.get("login_account"),
                            }
                            
                            # 如果是 reauth 流程,使用原有的户号选择
                            if self.context.get("source") == SOURCE_REAUTH:
                                entry = self.hass.config_entries.async_get_entry(self.context["entry_id"])
                                if entry:
                                    selected_index = entry.data.get(CONF_SELECTED_ACCOUNT_INDEX, 0)
                                    entry_data[CONF_SELECTED_ACCOUNT_INDEX] = selected_index
                                    
                                    # 保留原有的计费配置
                                    for key in [CONF_BILLING_MODE, CONF_LADDER_LEVEL_1, CONF_LADDER_LEVEL_2,
                                               CONF_LADDER_PRICE_1, CONF_LADDER_PRICE_2, CONF_LADDER_PRICE_3,
                                               CONF_PRICE_TIP, CONF_PRICE_PEAK, CONF_PRICE_FLAT, CONF_PRICE_VALLEY,
                                               CONF_AVERAGE_PRICE, CONF_YEAR_LADDER_START]:
                                        if key in entry.data:
                                            entry_data[key] = entry.data[key]
                                    
                                    self.hass.config_entries.async_update_entry(entry, data=entry_data)
                                    
                                    # 重新加载集成以应用新的认证信息
                                    await self.hass.config_entries.async_reload(entry.entry_id)
                                    
                                    return self.async_abort(reason="reauth_successful")
                            
                            # 新配置流程:进入户号选择或计费模式配置
                            if len(power_list) > 1:
                                self._pending_entry_data = {**entry_data, "_title": f"Shaobor_95598 ({username})"}
                                return await self.async_step_select_account()
                            entry_data[CONF_SELECTED_ACCOUNT_INDEX] = 0
                            self._pending_entry_data = {**entry_data, "_title": f"Shaobor_95598 ({username})"}
                            return await self.async_step_billing_mode()
                    else:
                        if "captcha" in str(result.get("message", "")).lower():
                            errors["base"] = "password_not_supported"
                        else:
                            errors["base"] = "invalid_auth"
                            errors["reason"] = result.get("message", "unknown")
                except Exception as err:
                    # 记录完整的异常信息到日志
                    _LOGGER.error("[配置流程] 登录异常: %s", err, exc_info=True)
                    err_str = str(err)
                    if "Slider API" in err_str or "x coordinate" in err_str:
                        errors["base"] = "slider_failed"
                    elif "Captcha missing" in err_str or "canvasSrc" in err_str:
                        errors["base"] = "captcha_parse_failed"
                    elif "c44/f06" in err_str or "c44/f05" in err_str:
                        errors["base"] = "login_verify_failed"
                    else:
                        errors["base"] = "login_error"
                        errors["error"] = err_str

        placeholders = {}
        if errors.get("error"):
            placeholders["error"] = errors["error"]

        return self.async_show_form(
            step_id="password",
            data_schema=vol.Schema(
                {
                    vol.Optional(CONF_USERNAME, default=default_username): str,
                    vol.Optional(CONF_PASSWORD, default=default_password): str,
                    vol.Optional(CONF_AUTO_RELOGIN, default=default_auto_relogin): bool,
                    vol.Optional("back_to_login_method", default=False): bool,
                }
            ),
            errors=errors,
            description_placeholders=placeholders,
        )

    async def async_step_billing_mode(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Handle 计费模式选择."""
        if user_input is not None:
            billing_mode = user_input[CONF_BILLING_MODE]
            if self._pending_entry_data:
                self._pending_entry_data[CONF_BILLING_MODE] = billing_mode
            # 根据计费模式跳转到对应的价格配置页面
            if billing_mode == BILLING_STANDARD_YEAR_LADDER_TOU:
                return await self.async_step_year_ladder_tou_config()
            elif billing_mode in (BILLING_STANDARD_YEAR_LADDER_TOU_SEASONAL, BILLING_STANDARD_MONTH_LADDER_TOU_SEASONAL):
                return await self.async_step_year_ladder_tou_seasonal_config()
            elif billing_mode == BILLING_STANDARD_YEAR_LADDER:
                return await self.async_step_year_ladder_config()
            elif billing_mode == BILLING_STANDARD_MONTH_LADDER_TOU_VARIABLE:
                return await self.async_step_month_ladder_tou_variable_config()
            elif billing_mode == BILLING_STANDARD_MONTH_LADDER_TOU:
                return await self.async_step_month_ladder_tou_config()
            elif billing_mode == BILLING_STANDARD_MONTH_LADDER:
                return await self.async_step_month_ladder_config()
            elif billing_mode == BILLING_STANDARD_CHARGING_PILE:
                return await self.async_step_charging_pile_config()
            elif billing_mode == BILLING_STANDARD_AVERAGE:
                return await self.async_step_average_config()
            elif billing_mode == BILLING_WIDGET_TOKEN:
                return await self.async_step_widget_token()

        billing_options = [
            {"value": BILLING_STANDARD_CHARGING_PILE, "label": "充电桩计费 (无阶梯)"},
            {"value": BILLING_STANDARD_YEAR_LADDER_TOU, "label": "年阶梯峰平谷计费"},
            {"value": BILLING_STANDARD_MONTH_LADDER_TOU_SEASONAL, "label": "月阶梯峰平谷季节电价计费"},
            {"value": BILLING_STANDARD_YEAR_LADDER, "label": "年阶梯计费"},
            {"value": BILLING_STANDARD_MONTH_LADDER_TOU_VARIABLE, "label": "月阶梯峰平谷变动价格计费"},
            {"value": BILLING_STANDARD_MONTH_LADDER_TOU, "label": "月阶梯峰平谷计费"},
            {"value": BILLING_STANDARD_MONTH_LADDER, "label": "月阶梯计费"},
            {"value": BILLING_STANDARD_AVERAGE, "label": "平均单价计费"},
        ]
        
        return self.async_show_form(
            step_id="billing_mode",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_BILLING_MODE, default=BILLING_STANDARD_YEAR_LADDER): SelectSelector(
                        SelectSelectorConfig(
                            options=billing_options,
                            mode=SelectSelectorMode.LIST,
                        )
                    )
                }
            ),
        )

    async def async_step_charging_pile_config(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """配置充电桩计费 (无阶梯)."""
        if user_input is not None:
            if self._pending_entry_data:
                # 强制设置第一档、第二档为 99999，起始日期为 0101
                user_input[CONF_LADDER_LEVEL_1] = 99999
                user_input[CONF_LADDER_LEVEL_2] = 99999
                user_input[CONF_YEAR_LADDER_START] = "0101"
                self._pending_entry_data.update(user_input)
                entry_data = {k: v for k, v in self._pending_entry_data.items() if k != "_title"}
                title = self._pending_entry_data.get("_title", "Shaobor_95598")
                self._pending_entry_data = None
                return await self._finish_entry(title=title, data=entry_data)

        defaults = {}
        if self._pending_entry_data:
            power_list = self._pending_entry_data.get(CONF_POWER_USER_LIST) or []
            index = self._pending_entry_data.get(CONF_SELECTED_ACCOUNT_INDEX, 0)
            if power_list and 0 <= index < len(power_list) and isinstance(power_list[index], dict):
                cons_no = str(power_list[index].get("consNo_dst") or power_list[index].get("consNoDst") or power_list[index].get("consNo") or "").split("-")[0]
                from .helpers.regional_prices import get_region_price_config
                defaults = (get_region_price_config(cons_no) or {}).get("charging_pile", {})

        return self.async_show_form(
            step_id="charging_pile_config",
            data_schema=get_charging_pile_schema(defaults),
        )

    async def async_step_year_ladder_tou_config(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """配置年阶梯峰平谷计费."""
        if user_input is not None:
            if self._pending_entry_data:
                self._pending_entry_data.update(user_input)
                entry_data = {k: v for k, v in self._pending_entry_data.items() if k != "_title"}
                title = self._pending_entry_data.get("_title", "Shaobor_95598")
                self._pending_entry_data = None
                return await self._finish_entry(title=title, data=entry_data)

        # 根据户号自动获取地区电价配置
        from .helpers.regional_prices import get_region_price_config, get_region_name
        
        cons_no = ""
        if self._pending_entry_data:
            power_list = self._pending_entry_data.get(CONF_POWER_USER_LIST) or []
            idx = self._pending_entry_data.get(CONF_SELECTED_ACCOUNT_INDEX, 0)
            if power_list and 0 <= idx < len(power_list) and isinstance(power_list[idx], dict):
                raw = (
                    power_list[idx].get("consNo_dst")
                    or power_list[idx].get("consNoDst")
                    or power_list[idx].get("consNo")
                    or ""
                )
                cons_no = str(raw).split("-")[0].strip() if raw else ""
        
        # 获取地区配置
        regional_config = get_region_price_config(cons_no) if cons_no else None
        region_name = get_region_name(cons_no) if cons_no else "未知地区"
        
        # 设置默认值
        if regional_config:
            default_level_1 = regional_config["ladder_level_1"]
            default_level_2 = regional_config["ladder_level_2"]
            
            # 通用默认电价：使用该地区的第一档基础电价作为默认值，用户在此基础上自行微调
            base_price = regional_config.get("ladder_price_1", 0.51)
            default_price_tip = base_price
            default_price_peak = base_price
            default_price_flat = base_price
            default_price_valley = base_price
            
            description = f"已自动识别地区：{region_name}\n以下为该地区的默认标准，请根据您的实际电费账单微调电价。"
        else:
            default_level_1 = 0
            default_level_2 = 0
            default_price_tip = 0.0
            default_price_peak = 0.0
            default_price_flat = 0.0
            default_price_valley = 0.0
            description = "【注意】无法自动识别您的地区，默认值已重置为 0。请手动输入或联系管理员添加您的地区电价数据。"

        return self.async_show_form(
            step_id="year_ladder_tou_config",
            description_placeholders={"description": description},
            data_schema=get_year_ladder_tou_schema({
                CONF_LADDER_LEVEL_1: default_level_1,
                CONF_LADDER_LEVEL_2: default_level_2,
                CONF_PRICE_TIP: default_price_tip,
                CONF_PRICE_PEAK: default_price_peak,
                CONF_PRICE_FLAT: default_price_flat,
                CONF_PRICE_VALLEY: default_price_valley,
            }),
        )

    async def async_step_year_ladder_tou_seasonal_config(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """配置月阶梯峰平谷季节电价计费。"""
        if user_input is not None:
            if self._pending_entry_data:
                self._pending_entry_data.update(user_input)
                entry_data = {k: v for k, v in self._pending_entry_data.items() if k != "_title"}
                title = self._pending_entry_data.get("_title", "Shaobor_95598")
                self._pending_entry_data = None
                return await self._finish_entry(title=title, data=entry_data)

        return self.async_show_form(
            step_id="year_ladder_tou_seasonal_config",
            data_schema=get_month_ladder_tou_seasonal_schema({}),
        )

    async def async_step_year_ladder_config(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """配置年阶梯计费."""
        if user_input is not None:
            if self._pending_entry_data:
                self._pending_entry_data.update(user_input)
                entry_data = {k: v for k, v in self._pending_entry_data.items() if k != "_title"}
                title = self._pending_entry_data.get("_title", "Shaobor_95598")
                self._pending_entry_data = None
                return await self._finish_entry(title=title, data=entry_data)

        # 根据户号自动获取地区电价配置
        from .helpers.regional_prices import get_region_price_config, get_region_name
        
        cons_no = ""
        if self._pending_entry_data:
            power_list = self._pending_entry_data.get(CONF_POWER_USER_LIST) or []
            idx = self._pending_entry_data.get(CONF_SELECTED_ACCOUNT_INDEX, 0)
            if power_list and 0 <= idx < len(power_list) and isinstance(power_list[idx], dict):
                raw = (
                    power_list[idx].get("consNo_dst")
                    or power_list[idx].get("consNoDst")
                    or power_list[idx].get("consNo")
                    or ""
                )
                cons_no = str(raw).split("-")[0].strip() if raw else ""
        
        # 获取地区配置
        regional_config = get_region_price_config(cons_no) if cons_no else None
        region_name = get_region_name(cons_no) if cons_no else "未知地区"
        
        # 设置默认值
        if regional_config:
            default_level_1 = regional_config["ladder_level_1"]
            default_level_2 = regional_config["ladder_level_2"]
            default_price_1 = regional_config["ladder_price_1"]
            default_price_2 = regional_config["ladder_price_2"]
            default_price_3 = regional_config["ladder_price_3"]
            description = f"已自动识别地区：{region_name}\n以下为该地区的默认电价标准，您可以根据需要修改。"
        else:
            # 默认值清零
            default_level_1 = 0
            default_level_2 = 0
            default_price_1 = 0.0
            default_price_2 = 0.0
            default_price_3 = 0.0
            description = "【注意】无法自动识别您的地区，默认值已重置为 0。请手动输入或联系管理员添加您的地区电费阶梯数据。"

        return self.async_show_form(
            step_id="year_ladder_config",
            description_placeholders={"description": description},
            data_schema=get_year_ladder_schema({
                CONF_LADDER_LEVEL_1: default_level_1,
                CONF_LADDER_LEVEL_2: default_level_2,
                CONF_LADDER_PRICE_1: default_price_1,
                CONF_LADDER_PRICE_2: default_price_2,
                CONF_LADDER_PRICE_3: default_price_3,
            }),
        )

    async def async_step_month_ladder_tou_variable_config(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """配置月阶梯峰平谷变动价格计费."""
        if user_input is not None:
            if self._pending_entry_data:
                self._pending_entry_data.update(user_input)
                entry_data = {k: v for k, v in self._pending_entry_data.items() if k != "_title"}
                title = self._pending_entry_data.get("_title", "Shaobor_95598")
                self._pending_entry_data = None
                return await self._finish_entry(title=title, data=entry_data)

        return self.async_show_form(
            step_id="month_ladder_tou_variable_config",
            data_schema=get_month_ladder_tou_variable_schema({}),
        )

    async def async_step_month_ladder_tou_config(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """配置月阶梯峰平谷计费."""
        if user_input is not None:
            if self._pending_entry_data:
                self._pending_entry_data.update(user_input)
                entry_data = {k: v for k, v in self._pending_entry_data.items() if k != "_title"}
                title = self._pending_entry_data.get("_title", "Shaobor_95598")
                self._pending_entry_data = None
                return await self._finish_entry(title=title, data=entry_data)

        return self.async_show_form(
            step_id="month_ladder_tou_config",
            data_schema=get_month_ladder_tou_schema({}),
        )

    async def async_step_month_ladder_config(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """配置月阶梯计费."""
        if user_input is not None:
            if self._pending_entry_data:
                self._pending_entry_data.update(user_input)
                entry_data = {k: v for k, v in self._pending_entry_data.items() if k != "_title"}
                title = self._pending_entry_data.get("_title", "Shaobor_95598")
                self._pending_entry_data = None
                return await self._finish_entry(title=title, data=entry_data)

        return self.async_show_form(
            step_id="month_ladder_config",
            data_schema=get_month_ladder_schema({}),
        )

    async def async_step_average_config(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """配置平均单价计费."""
        if user_input is not None:
            if self._pending_entry_data:
                self._pending_entry_data.update(user_input)
                entry_data = {k: v for k, v in self._pending_entry_data.items() if k != "_title"}
                title = self._pending_entry_data.get("_title", "Shaobor_95598")
                self._pending_entry_data = None
                return await self._finish_entry(title=title, data=entry_data)

        return self.async_show_form(
            step_id="average_config",
            data_schema=get_average_config_schema({}),
        )

    async def async_step_widget_token(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        """显示小组件所需的 Token 信息."""
        if user_input is not None:
            return await self.async_step_billing_mode()

        token_info = "⚠️ 未能获取到有效的认证信息，请确保已完成登录步骤。"
        
        user_token = ""
        if self._api:
            api = self._api
            user_token = (
                getattr(api, "user_token", None)
                or getattr(api, "_user_token", None)
                or (getattr(api, "_ios_session", {}) or {}).get("token")
                or (self._pending_entry_data.get("user_token") if self._pending_entry_data else None)
                or (self._pending_entry_data.get("access_token") if self._pending_entry_data else None)
                or ""
            )
            access_token = getattr(api, "_access_token", "")
            key_code = getattr(api, "_key_code", "")
            
            # 获取当前选中的户号信息
            idx = int(self._pending_entry_data.get(CONF_SELECTED_ACCOUNT_INDEX, 0)) if self._pending_entry_data else 0
            power_list = getattr(api, "_power_user_list", [])
            active_account = power_list[idx] if power_list and idx < len(power_list) else {}
            
            cons_no = (
                active_account.get("consNo_dst")
                or active_account.get("consNoDst")
                or active_account.get("consNo")
                or (self._pending_entry_data.get("cons_no") if self._pending_entry_data else None)
                or ""
            )
            
            token_info = (
                f"📱 **小组件 Token 获取**\n"
                f"---------------------------------\n"
                f"🔹 **户号**: `{cons_no}`\n\n"
                f"💡 **提示**：下方文本框内为您的长期凭证 `user_token` (rsi)，请全选复制到小组件中使用。"
            )

        from homeassistant.helpers.selector import TextSelector, TextSelectorConfig # type: ignore
        return self.async_show_form(
            step_id="widget_token",
            data_schema=vol.Schema({
                vol.Optional("user_token_copy", default=user_token): TextSelector(
                    TextSelectorConfig(multiline=False)
                )
            }),
            description_placeholders={"token_info": token_info},
        )

    async def async_step_qrcode(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Handle QR code login."""
        errors: dict[str, str] = {}
        if not HAS_PYQRCODE:
            errors["base"] = "qr_dependency_missing"
            return self.async_show_form(
                step_id="qrcode",
                data_schema=vol.Schema({}),
                errors=errors,
                description_placeholders={"qr_code_image": ""},
            )
        if user_input is not None:
            if user_input.get("back_to_login_method"):
                return await self.async_step_login_method()
            if not self._qr_serial:
                errors["base"] = "unknown"
            else:
                try:
                    res = await self._api.check_qrcode_status(self._qr_serial)
                    _LOGGER.warning("[扫码登录] ===== check_qrcode_status 返回: status=%s =====", res.get("status"))
                    
                    if res.get("status") == "SUCCESS":
                        user_token = res.get("user_token")
                        bizrt = res.get("bizrt", {})
                        
                        _LOGGER.warning("[扫码登录] 扫码成功! user_token: %s..., bizrt keys: %s", 
                                     user_token[:20] if user_token else None, 
                                     list(bizrt.keys()) if isinstance(bizrt, dict) else type(bizrt))
                        
                        if not user_token:
                            errors["base"] = "unknown"
                        else:
                            # 步骤1: 从 bizrt 中提取 userInfo，设置 _user_id 和 _login_account
                            if isinstance(bizrt, dict):
                                user_info = bizrt.get("userInfo")
                                _LOGGER.debug("[扫码登录] userInfo type: %s", type(user_info))
                                
                                if isinstance(user_info, list) and user_info and isinstance(user_info[0], dict):
                                    first_ui = user_info[0]
                                    self._api._user_id = str(first_ui.get("userId", ""))
                                    if first_ui.get("loginAccount"):
                                        self._api._login_account = str(first_ui["loginAccount"])
                                    _LOGGER.debug("[扫码登录] 从 list 提取: user_id=%s, login_account=%s", 
                                                 self._api._user_id, self._api._login_account)
                                elif isinstance(user_info, dict):
                                    if user_info.get("loginAccount"):
                                        self._api._login_account = str(user_info["loginAccount"])
                                    if user_info.get("userId"):
                                        self._api._user_id = str(user_info["userId"])
                                    _LOGGER.debug("[扫码登录] 从 dict 提取: user_id=%s, login_account=%s", 
                                                 self._api._user_id, self._api._login_account)
                            
                            # 步骤2: 设置 user_token（c50/f02 返回的 bizrt.token）
                            self._api._user_token = str(user_token)
                            self._api._token = str(user_token)
                            _LOGGER.warning("[扫码登录] 步骤2: 已设置 user_token: %s...", user_token[:20] if user_token else None)
                            
                            # 步骤3: 用 user_token 换取 access_token（调用 authorize + getWebToken）
                            _LOGGER.warning("[扫码登录] 步骤3: 开始换取 access_token")
                            try:
                                tokens = await self._api.exchange_user_token_for_access_token(str(user_token))
                                _LOGGER.warning("[扫码登录] 步骤3: 成功获取 access_token: %s...", 
                                             tokens.get("access_token")[:20] if tokens.get("access_token") else None)
                            except Exception as ex:
                                _LOGGER.error("[扫码登录] 获取 access_token 失败: %s", ex, exc_info=True)
                                errors["base"] = "token_exchange_failed"
                                raise
                            
                            # 验证必要的参数是否已设置
                            if not self._api._access_token:
                                _LOGGER.error("[扫码登录] 步骤3: access_token 未设置")
                                errors["base"] = "token_exchange_failed"
                                raise StateGridAuthError("access_token not set after exchange")
                            
                            _LOGGER.warning("[扫码登录] 步骤3: API 状态检查: user_token=%s..., access_token=%s..., user_id=%s",
                                         self._api._user_token[:20] if self._api._user_token else None,
                                         self._api._access_token[:20] if self._api._access_token else None,
                                         self._api._user_id)
                            
                            # 步骤4: 获取户号列表（需要 access_token）
                            _LOGGER.warning("[扫码登录] 步骤4: 开始获取户号列表")
                            power_user_list = None
                            try:
                                power_user_list = await self._api.fetch_power_user_list()
                            except Exception as ex:
                                _LOGGER.error("[扫码登录] 获取户号列表失败: %s", ex, exc_info=True)
                                errors["base"] = "power_user_list_failed"
                            else:
                                if not power_user_list:
                                    errors["base"] = "no_power_account"
                                else:
                                    _LOGGER.warning("[扫码登录] 成功获取 %d 个户号,跳过电费数据验证", len(power_user_list))
                                    
                                    # 登录成功(bizrt.token已获取)，保存所有关键值到 Store(全局变量方式)
                                    await self._save_auth_store(
                                        token=self._auth_token,
                                        user_token=str(user_token),
                                        user_id=self._api.user_id,
                                        access_token=tokens.get("access_token"),
                                        refresh_token=tokens.get("refresh_token"),
                                        power_user_list=power_user_list,
                                        login_account=getattr(self._api, "_login_account", None),
                                        user_info=getattr(self._api, "_user_info", None),
                                    )
                                    entry_data = {
                                        CONF_AUTH_TOKEN: self._auth_token,
                                        CONF_LOGIN_METHOD: self._login_method,
                                        CONF_USER_TOKEN: str(user_token),
                                        CONF_USER_ID: self._api.user_id,
                                        CONF_ACCESS_TOKEN: tokens.get("access_token"),
                                        CONF_REFRESH_TOKEN: tokens.get("refresh_token"),
                                        CONF_POWER_USER_LIST: power_user_list,
                                        CONF_LOGIN_ACCOUNT: getattr(self._api, "_login_account", None),
                                    }
                                    
                                    # 如果是 reauth 流程,使用原有的户号选择
                                    if self.context.get("source") == SOURCE_REAUTH:
                                        entry = self.hass.config_entries.async_get_entry(self.context["entry_id"])
                                        if entry:
                                            selected_index = entry.data.get(CONF_SELECTED_ACCOUNT_INDEX, 0)
                                            entry_data[CONF_SELECTED_ACCOUNT_INDEX] = selected_index
                                            
                                            # 保留原有的计费配置
                                            for key in [CONF_BILLING_MODE, CONF_LADDER_LEVEL_1, CONF_LADDER_LEVEL_2,
                                                       CONF_LADDER_PRICE_1, CONF_LADDER_PRICE_2, CONF_LADDER_PRICE_3,
                                                       CONF_PRICE_TIP, CONF_PRICE_PEAK, CONF_PRICE_FLAT, CONF_PRICE_VALLEY,
                                                       CONF_AVERAGE_PRICE, CONF_YEAR_LADDER_START]:
                                                if key in entry.data:
                                                    entry_data[key] = entry.data[key]
                                            
                                            self.hass.config_entries.async_update_entry(entry, data=entry_data)
                                            
                                            # 重新加载集成以应用新的认证信息
                                            await self.hass.config_entries.async_reload(entry.entry_id)
                                            
                                            return self.async_abort(reason="reauth_successful")
                                    
                                    # 新配置流程:进入户号选择或计费模式配置
                                    if len(power_user_list) > 1:
                                        self._pending_entry_data = {**entry_data, "_title": "Shaobor_95598 (QR)"}
                                        return await self.async_step_select_account()
                                    entry_data[CONF_SELECTED_ACCOUNT_INDEX] = 0
                                    self._pending_entry_data = {**entry_data, "_title": "Shaobor_95598 (QR)"}
                                    return await self.async_step_billing_mode()
                    elif res.get("status") == "WAITING":
                        errors["base"] = "qr_not_scanned"
                    else:
                        errors["base"] = "unknown"
                except Exception as ex:
                    _LOGGER.error("[扫码登录] 异常: %s", ex, exc_info=True)
                    errors["base"] = "unknown"

        # Get QR data from API if not already present or if we need to refresh
        if not self._qr_image_md or "qr_not_scanned" not in errors.values():
            try:
                qr_result = await self._api.get_login_qrcode()
                qr_data = qr_result.get("qr_code", "")
                self._qr_serial = qr_result.get("serial_no")
                
                if qr_data.startswith("iVBOR"):
                    self._qr_image_md = f"![QR Code](data:image/png;base64,{qr_data})"
                elif HAS_PYQRCODE and pyqrcode:
                    try:
                        qr = pyqrcode.create(qr_data)
                        buffer = io.BytesIO()
                        qr.png(buffer, scale=5)
                        image_base64 = base64.b64encode(buffer.getvalue()).decode()
                        self._qr_image_md = f"![QR Code](data:image/png;base64,{image_base64})"
                    except Exception:
                        self._qr_image_md = "QR Code generation failed"
                else:
                    self._qr_image_md = "QR code display requires PyQRCode package"
                
            except Exception:
                errors["base"] = "unknown"
                return self.async_show_form(
                    step_id="qrcode", 
                    errors=errors,
                    description_placeholders={"qr_code_image": ""}
                )

        return self.async_show_form(
            step_id="qrcode",
            data_schema=vol.Schema({vol.Optional("back_to_login_method", default=False): bool}),
            description_placeholders={
                "qr_code_image": self._qr_image_md
            },
            errors=errors,
        )

    async def async_step_sms(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Handle SMS login - phase 1 (Input Phone Number)."""
        errors: dict[str, str] = {}
        if user_input is not None:
            if user_input.get("back_to_login_method"):
                return await self.async_step_login_method()
            self._phone_number = user_input.get(CONF_PHONE_NUMBER)
            if not self._phone_number:
                errors[CONF_PHONE_NUMBER] = "required"
            else:
                try:
                    _LOGGER.info("[配置流程] 短信登录步骤1: 发送验证码到 %s", self._phone_number)
                    await self._api.login_with_sms_step1(self._phone_number)
                    _LOGGER.info("[配置流程] 短信登录步骤1: 验证码发送成功")
                    return await self.async_step_sms_verify()
                except StateGridAuthError as err:
                    _LOGGER.error("[配置流程] 短信登录失败: %s", err)
                    errors["base"] = "login_error"
                except Exception as err:
                    _LOGGER.error("[配置流程] 短信登录异常: %s", err, exc_info=True)
                    errors["base"] = "unknown"

        return self.async_show_form(
            step_id="sms",
            data_schema=vol.Schema(
                {
                    vol.Optional(CONF_PHONE_NUMBER): str,
                    vol.Optional("back_to_login_method", default=False): bool,
                }
            ),
            errors=errors,
        )

    async def async_step_sms_verify(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Handle SMS login - phase 2 (Input Code)."""
        errors: dict[str, str] = {}
        if user_input is not None:
            if user_input.get("back_to_sms"):
                return await self.async_step_sms()
            code = user_input.get(CONF_SMS_CODE)
            if not code:
                errors[CONF_SMS_CODE] = "required"
            else:
                try:
                    result = await self._api.login_with_sms_step2(self._phone_number, code)
                    if result and result.get("success"):
                        tokens = result.get("tokens", {})
                        power_user_list = None
                        try:
                            power_user_list = await self._api.fetch_power_user_list()
                        except Exception:
                            errors["base"] = "power_user_list_failed"
                        else:
                            if not power_user_list:
                                errors["base"] = "no_power_account"
                            else:
                                # 登录成功(bizrt.token已获取)，保存所有关键值到 Store(全局变量方式)
                                await self._save_auth_store(
                                    token=self._auth_token,
                                    user_token=tokens.get("user_token", ""),
                                    user_id=self._api.user_id,
                                    access_token=tokens.get("access_token"),
                                    refresh_token=tokens.get("refresh_token"),
                                    power_user_list=power_user_list,
                                    login_account=getattr(self._api, "_login_account", None),
                                    user_info=getattr(self._api, "_user_info", None),
                                )
                                entry_data = {
                                    CONF_AUTH_TOKEN: self._auth_token,
                                    CONF_LOGIN_METHOD: self._login_method,
                                    CONF_USER_TOKEN: tokens.get("user_token"),
                                    CONF_USER_ID: self._api.user_id,
                                    CONF_ACCESS_TOKEN: tokens.get("access_token"),
                                    CONF_REFRESH_TOKEN: tokens.get("refresh_token"),
                                    CONF_POWER_USER_LIST: power_user_list,
                                    CONF_LOGIN_ACCOUNT: getattr(self._api, "_login_account", None),
                                }
                                
                                # 如果是 reauth 流程,使用原有的户号选择
                                if self.context.get("source") == SOURCE_REAUTH:
                                    entry = self.hass.config_entries.async_get_entry(self.context["entry_id"])
                                    if entry:
                                        selected_index = entry.data.get(CONF_SELECTED_ACCOUNT_INDEX, 0)
                                        entry_data[CONF_SELECTED_ACCOUNT_INDEX] = selected_index
                                        
                                        # 保留原有的计费配置
                                        for key in [CONF_BILLING_MODE, CONF_LADDER_LEVEL_1, CONF_LADDER_LEVEL_2,
                                                   CONF_LADDER_PRICE_1, CONF_LADDER_PRICE_2, CONF_LADDER_PRICE_3,
                                                   CONF_PRICE_TIP, CONF_PRICE_PEAK, CONF_PRICE_FLAT, CONF_PRICE_VALLEY,
                                                   CONF_AVERAGE_PRICE, CONF_YEAR_LADDER_START]:
                                            if key in entry.data:
                                                entry_data[key] = entry.data[key]
                                        
                                        self.hass.config_entries.async_update_entry(entry, data=entry_data)
                                        
                                        # 重新加载集成以应用新的认证信息
                                        await self.hass.config_entries.async_reload(entry.entry_id)
                                        
                                        return self.async_abort(reason="reauth_successful")
                                
                                # 新配置流程:进入户号选择或计费模式配置
                                if len(power_user_list) > 1:
                                    self._pending_entry_data = {**entry_data, "_title": f"Shaobor_95598 ({self._phone_number})"}
                                    return await self.async_step_select_account()
                                entry_data[CONF_SELECTED_ACCOUNT_INDEX] = 0
                                self._pending_entry_data = {**entry_data, "_title": f"Shaobor_95598 ({self._phone_number})"}
                                return await self.async_step_billing_mode()
                except StateGridAuthError as err:
                    _LOGGER.error("[配置流程] 短信验证失败: %s", err)
                    errors["base"] = "invalid_code"
                except Exception as err:
                    _LOGGER.error("[配置流程] 短信验证异常: %s", err, exc_info=True)
                    errors["base"] = "unknown"
                if not errors:
                    errors["base"] = "invalid_code"

        return self.async_show_form(
            step_id="sms_verify",
            data_schema=vol.Schema(
                {
                    vol.Optional(CONF_SMS_CODE): str,
                    vol.Optional("back_to_sms", default=False): bool,
                }
            ),
            errors=errors,
            description_placeholders={"phone_number": self._phone_number},
        )
