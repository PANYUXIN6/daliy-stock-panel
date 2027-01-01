"""扩展数据服务 — 配置管理 + 文件解析 + Parquet 存储。"""
from __future__ import annotations

import codecs
import copy
import json
import logging
import re
from contextlib import suppress
from datetime import date, datetime
from pathlib import Path
from typing import Literal

import polars as pl

from app.market_time import CN_TZ, cn_today
from app.services.fs_utils import atomic_write_parquet, atomic_write_text

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# 配置模型
# ---------------------------------------------------------------------------

class ExtField:
    """扩展字段定义。"""
    __slots__ = ("dtype", "label", "name")

    def __init__(self, name: str, dtype: str = "string", label: str = "") -> None:
        self.name = name
        self.dtype = dtype      # string | int | float | bool
        self.label = label or name

    def to_dict(self) -> dict:
        return {"name": self.name, "dtype": self.dtype, "label": self.label}

    @classmethod
    def from_dict(cls, d: dict) -> ExtField:
        return cls(d["name"], d.get("dtype", "string"), d.get("label", ""))


# 日期参数值的序列化格式 (date_format):
#   iso=YYYY-MM-DD (默认) / compact=YYYYMMDD / ts_s=unix秒 / ts_ms=unix毫秒
# 时间戳约定为该交易日北京时间 00:00:00
PULL_DATE_FORMATS = ("iso", "compact", "ts_s", "ts_ms")


class PullConfig:
    """定时拉取配置。"""
    __slots__ = (
        "auth",
        "body",
        "date_format",
        "date_param",
        "enabled",
        "field_map",
        "granularity",
        "headers",
        "last_message",
        "last_rows",
        "last_run",
        "last_status",
        "max_pages",
        "method",
        "next_run",
        "page_param",
        "page_size",
        "page_size_param",
        "page_start",
        "response_path",
        "schedule_day",
        "schedule_minutes",
        "schedule_period",
        "schedule_time",
        "schedule_trading_only",
        "since_param",
        "time_field",
        "time_window_end",
        "time_window_start",
        "timeout_seconds",
        "url",
    )

    def __init__(
        self,
        url: str = "",
        method: str = "GET",
        headers: dict[str, str] | None = None,
        body: str | None = None,
        response_path: str = "",
        field_map: dict[str, str] | None = None,
        schedule_minutes: int = 1440,
        enabled: bool = False,
        last_run: str | None = None,
        last_status: str | None = None,
        last_message: str | None = None,
        last_rows: int | None = None,
        next_run: str | None = None,
        time_window_start: str | None = None,
        time_window_end: str | None = None,
        date_param: str | None = None,
        date_format: str = "iso",
        time_field: str | None = None,
        auth: dict | None = None,
        timeout_seconds: int = 30,
        page_param: str | None = None,
        page_size_param: str | None = None,
        page_size: int = 0,
        page_start: int = 1,
        max_pages: int = 20,
        granularity: str = "auto",
        schedule_time: str | None = None,
        schedule_period: str = "daily",
        schedule_day: int = 1,
        schedule_trading_only: bool = False,
        since_param: str | None = None,
    ) -> None:
        self.url = url
        self.method = method              # GET | POST
        self.headers = headers or {}
        self.body = body                  # JSON string (POST body template)
        self.response_path = response_path  # dot-path to rows array, e.g. "data.list"
        self.field_map = field_map or {}    # external_name → config_field_name
        self.schedule_minutes = schedule_minutes
        self.schedule_time = schedule_time if isinstance(schedule_time, str) and re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", schedule_time) else None
        self.schedule_period = schedule_period if schedule_period in ("daily", "weekly", "monthly") else "daily"
        day_limit = 7 if self.schedule_period == "weekly" else 31
        self.schedule_day = schedule_day if isinstance(schedule_day, int) and 1 <= schedule_day <= day_limit else 1
        self.schedule_trading_only = bool(schedule_trading_only)
        self.enabled = enabled
        self.last_run = last_run
        self.last_status = last_status      # "success" | "error"
        self.last_message = last_message
        self.last_rows = last_rows
        self.next_run = next_run            # 下次预计运行 (ISO, 调度器写入)
        self.time_window_start = time_window_start  # 每日拉取窗口起始 "HH:MM", None=不限
        self.time_window_end = time_window_end      # 每日拉取窗口结束 "HH:MM", None=不限
        # 接口按日期查询的参数名 (如 "date"): 非 None 时请求
        # 带 ?{date_param}={按 date_format 序列化的日期}, 支持历史回补; None = 接口只有当日快照
        self.date_param = date_param
        # 日期参数值的格式; config.json 被手改写入非法值时归一为 iso (fail-closed)
        self.date_format = date_format if date_format in PULL_DATE_FORMATS else "iso"
        # 日内序列表: 响应行里的时间列名 (字段映射后的列名, 如 "ts")。配置后同一
        # symbol 允许多行 (按 [symbol, time_field] 去重), 用于集合竞价等日内多盘
        # 数据; None = 每日快照表 (按 symbol 去重, 默认)
        self.time_field = (time_field or "").strip() or None
        self.since_param = (since_param or "").strip() or None if self.time_field else None
        self.granularity = granularity if granularity in ("auto", "intraday", "daily") else "auto"
        # 拉取接口鉴权方式 {"type": "none|bearer|header|query", "header": ..., "param": ...},
        # 与自定义行情源 AuthConfig 同口径; Key 本体存 secrets_store, 不落 config.json
        self.auth = auth
        # 单次拉取请求超时 (秒)。默认 30 与历史硬编码一致; 大响应接口 (如全量
        # 集合竞价 /day ~77s) 可调高。config.json 手改写入非法值时归一 30 (fail-closed)
        self.timeout_seconds = (
            int(timeout_seconds) if isinstance(timeout_seconds, (int, float))
            and 5 <= timeout_seconds <= 300 else 30
        )
        # ── 分页协议 (仅 GET; 页码经 query 参数传递) ──
        # page_param: 页码参数名 (如 "page"), 配置后按页循环拉取直到空页/短页/上限;
        #             None = 单次请求 (默认, 历史行为)。POST body 分页不支持 (body 是固定模板)
        self.page_param = (page_param or "").strip() or None
        # page_size_param: 每页条数参数名 (如 "pageSize"/"per_page"); 配合 page_size 一起发送
        self.page_size_param = (page_size_param or "").strip() or None
        # page_size: 每页条数值 (>0 且 page_size_param 已配置才发送); 也用于短页判停
        self.page_size = (
            int(page_size) if isinstance(page_size, (int, float)) and page_size > 0 else 0
        )
        # page_start: 起始页码 (有的接口从 0 计数)
        self.page_start = (
            int(page_start) if isinstance(page_start, (int, float)) and page_start >= 0 else 1
        )
        # max_pages: 安全上限, 防止接口永远返回数据把拉取循环拖死; 手改非法值归一 20
        self.max_pages = (
            int(max_pages) if isinstance(max_pages, (int, float))
            and 1 <= max_pages <= 200 else 20
        )

    def to_dict(self) -> dict:
        return {
            "url": self.url,
            "method": self.method,
            "headers": self.headers,
            "body": self.body,
            "response_path": self.response_path,
            "field_map": self.field_map,
            "schedule_minutes": self.schedule_minutes,
            "schedule_time": self.schedule_time,
            "schedule_period": self.schedule_period,
            "schedule_day": self.schedule_day,
            "schedule_trading_only": self.schedule_trading_only,
            "enabled": self.enabled,
            "last_run": self.last_run,
            "last_status": self.last_status,
            "last_message": self.last_message,
            "last_rows": self.last_rows,
            "next_run": self.next_run,
            "time_window_start": self.time_window_start,
            "time_window_end": self.time_window_end,
            "date_param": self.date_param,
            "date_format": self.date_format,
            "time_field": self.time_field,
            "since_param": self.since_param,
            "granularity": self.granularity,
            "auth": self.auth,
            "timeout_seconds": self.timeout_seconds,
            "page_param": self.page_param,
            "page_size_param": self.page_size_param,
            "page_size": self.page_size,
            "page_start": self.page_start,
            "max_pages": self.max_pages,
        }

    @classmethod
    def from_dict(cls, d: dict) -> PullConfig:
        if not d:
            return cls()
        return cls(
            url=d.get("url", ""),
            method=d.get("method", "GET"),
            headers=d.get("headers"),
            body=d.get("body"),
            response_path=d.get("response_path", ""),
            field_map=d.get("field_map"),
            schedule_minutes=d.get("schedule_minutes", 1440),
            schedule_time=d.get("schedule_time"),
            schedule_period=d.get("schedule_period", "daily"),
            schedule_day=d.get("schedule_day", 1),
            schedule_trading_only=d.get("schedule_trading_only", False),
            enabled=d.get("enabled", False),
            last_run=d.get("last_run"),
            last_status=d.get("last_status"),
            last_message=d.get("last_message"),
            last_rows=d.get("last_rows"),
            next_run=d.get("next_run"),
            time_window_start=d.get("time_window_start"),
            time_window_end=d.get("time_window_end"),
            date_param=d.get("date_param"),
            date_format=d.get("date_format", "iso"),
            time_field=d.get("time_field"),
            since_param=d.get("since_param"),
            granularity=d.get("granularity", "auto"),
            auth=d.get("auth"),
            timeout_seconds=d.get("timeout_seconds", 30),
            page_param=d.get("page_param"),
            page_size_param=d.get("page_size_param"),
            page_size=d.get("page_size", 0),
            page_start=d.get("page_start", 1),
            max_pages=d.get("max_pages", 20),
        )


def ext_api_key_field(config_id: str) -> str:
    """扩展数据拉取 API Key 在 secrets.json 中的字段名。"""
    return f"ext_{config_id}_api_key"


def get_ext_api_key(config_id: str) -> str:
    """取扩展数据拉取接口的 API Key: secrets.json 优先, 环境变量 EXT_{ID}_API_KEY 兜底。"""
    from app import secrets_store

    return secrets_store.get_env_backed_secret(
        ext_api_key_field(config_id), f"EXT_{config_id.upper()}_API_KEY"
    )


class ExtConfig:
    """一个扩展数据源的完整配置。"""
    __slots__ = (
        "code_map", "created_at", "description", "fields", "id", "label",
        "market_level", "mode", "pull", "symbol_map", "updated_at",
    )

    def __init__(
        self,
        id: str,
        label: str,
        mode: Literal["snapshot", "timeseries"],
        fields: list[ExtField],
        description: str = "",
        symbol_map: dict | None = None,
        code_map: dict | None = None,
        created_at: str | None = None,
        updated_at: str | None = None,
        pull: PullConfig | None = None,
        market_level: bool = False,
    ) -> None:
        self.id = id
        self.label = label
        self.mode = mode
        self.fields = fields
        self.description = description
        # 映射关系: {"type": "mapped", "col": "原始列名"} 或 {"type": "computed", "from": "symbol|code", "method": "strip_exchange|append_exchange"}
        self.symbol_map = symbol_map or {}
        self.code_map = code_map or {}
        # 市场级表: 行 = 全市场每日一条 (无 symbol 列), 如市场环境/情绪指数/择时
        # 状态序列。上传/写入/拉取跳过标的关联强制; 供 /rows API 与未来的
        # "市场级过滤数据集" 契约消费 (策略 JOIN 面向 symbol, 不适用此类表)。
        self.market_level = bool(market_level)
        self.created_at = created_at or datetime.now().isoformat()
        self.updated_at = updated_at or datetime.now().isoformat()
        self.pull = pull

    def to_dict(self) -> dict:
        d = {
            "id": self.id,
            "label": self.label,
            "mode": self.mode,
            "fields": [f.to_dict() for f in self.fields],
            "description": self.description,
            "symbol_map": self.symbol_map,
            "code_map": self.code_map,
            "market_level": self.market_level,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }
        if self.pull:
            d["pull"] = self.pull.to_dict()
        return d

    @classmethod
    def from_dict(cls, d: dict) -> ExtConfig:
        return cls(
            id=d["id"],
            label=d["label"],
            mode=d["mode"],
            fields=[ExtField.from_dict(f) for f in d.get("fields", [])],
            description=d.get("description", ""),
            symbol_map=d.get("symbol_map"),
            code_map=d.get("code_map"),
            created_at=d.get("created_at"),
            updated_at=d.get("updated_at"),
            pull=PullConfig.from_dict(d["pull"]) if d.get("pull") else None,
            market_level=bool(d.get("market_level", False)),
        )

    def clone(self, *, mode: Literal["snapshot", "timeseries"] | None = None) -> ExtConfig:
        """显式克隆 __slots__ 配置对象，支持安全切换读取模式（禁用 dataclasses.replace）。"""
        return ExtConfig(
            id=self.id,
            label=self.label,
            mode=mode or self.mode,
            fields=[ExtField(f.name, f.dtype, f.label) for f in self.fields],
            description=self.description,
            symbol_map=copy.deepcopy(self.symbol_map),
            code_map=copy.deepcopy(self.code_map),
            created_at=self.created_at,
            updated_at=self.updated_at,
            pull=PullConfig.from_dict(copy.deepcopy(self.pull.to_dict())) if self.pull else None,
            market_level=self.market_level,
        )


def clone_ext_config(
    config: ExtConfig,
    *,
    mode: Literal["snapshot", "timeseries"] | None = None,
) -> ExtConfig:
    """克隆 ExtConfig 实例并可选覆盖 mode。"""
    return config.clone(mode=mode)


# ---------------------------------------------------------------------------
# 配置持久化
# ---------------------------------------------------------------------------

# load_all 进程内缓存: kline/screener/watchlist 等热路径每请求调用, 每次都
# iterdir + 逐 config.json read_text+parse 纯重复; 以配置目录的
# (目录名, mtime_ns, size) 签名失效 (新增/编辑/删除配置都会改变签名)。
_load_all_cache: dict[str, tuple[tuple, list[ExtConfig]]] = {}


def _ext_config_dir_signature(base: Path) -> tuple | None:
    """配置目录下所有 config.json 的 (目录名, mtime_ns, size) 签名; 出错返回 None (禁用缓存)。"""
    try:
        sig = []
        for d in sorted(base.iterdir()):
            cp = d / "config.json"
            if d.is_dir() and cp.exists():
                st = cp.stat()
                sig.append((d.name, st.st_mtime_ns, st.st_size))
        return tuple(sig)
    except Exception:  # noqa: BLE001
        return None


class ExtConfigStore:
    """扩展数据配置文件读写 — 每个表独立目录 data/ext/{config_id}/config.json。"""

    # 与创建端点 CreateExtReq.id 的 pattern 一致; load_all 之外的 config_id
    # 来自 URL path 参数, 必须先过白名单再拼路径, 防止 ../ 穿越删除。
    _VALID_ID = re.compile(r"^[a-zA-Z0-9_]+$")

    def __init__(self, data_dir: Path) -> None:
        self._base = data_dir / "ext_data"

    def _config_path(self, config_id: str) -> Path:
        if not self._VALID_ID.match(config_id):
            raise ValueError(f"非法 config_id: {config_id!r}")
        return self._base / config_id / "config.json"

    def load_all_readonly(self) -> list[ExtConfig]:
        """历史只读查询使用；不运行旧配置迁移，也不复用可能跨版本的缓存。"""
        paths = sorted(self._base.glob("*/config.json"))
        configs = []
        for path in paths:
            if not self._VALID_ID.fullmatch(path.parent.name):
                continue
            try:
                config = ExtConfig.from_dict(json.loads(path.read_text(encoding="utf-8")))
                if config.id == path.parent.name:
                    configs.append(config)
            except (OSError, UnicodeError, ValueError, TypeError, KeyError, AttributeError):
                logger.warning("只读扩展配置不可用: %s", path.parent.name)
        return configs

    def load_all(self) -> list[ExtConfig]:
        from app.tickflow.read_scope import cached_market_only

        if cached_market_only.get():
            return self.load_all_readonly()
        # 兼容旧版: 如果目录为空且旧配置文件存在则迁移
        sig = _ext_config_dir_signature(self._base)
        if sig is not None:
            cached = _load_all_cache.get(str(self._base))
            if cached is not None and cached[0] == sig:
                return copy.deepcopy(cached[1])
        if not self._base.exists() or not any(self._base.iterdir()):
            old = self._base.parent / "ext_configs.json"
            if not old.exists():
                old = self._base.parent / "ext_configs.json.bak"
            if old.exists():
                self._migrate_legacy(old)
        if not self._base.exists():
            return []
        configs = []
        for d in sorted(self._base.iterdir()):
            cp = d / "config.json"
            if d.is_dir() and cp.exists():
                try:
                    raw = json.loads(cp.read_text(encoding="utf-8"))
                    configs.append(ExtConfig.from_dict(raw))
                except (OSError, UnicodeError, ValueError, TypeError, KeyError, AttributeError) as e:
                    logger.warning("扩展表配置解析失败 %s: %s", cp, e, exc_info=True)
        if sig is not None and configs:
            # 缓存存私有副本, 命中时返回深拷贝, 调用方改配置对象不会污染缓存。
            _load_all_cache[str(self._base)] = (sig, copy.deepcopy(configs))
        return configs

    def get(self, config_id: str) -> ExtConfig | None:
        try:
            cp = self._config_path(config_id)
        except ValueError:
            return None
        if not cp.exists():
            return None
        try:
            raw = json.loads(cp.read_text(encoding="utf-8"))
            return ExtConfig.from_dict(raw)
        except (OSError, UnicodeError, ValueError, TypeError, KeyError, AttributeError):
            logger.debug("扩展表配置读取失败: %s", config_id, exc_info=True)
            return None

    def create(self, config: ExtConfig) -> None:
        """Reserve a new table directory before publication; never replace data."""
        directory = self._config_path(config.id).parent
        if directory.parent.is_symlink():
            raise ValueError("扩展数据目录不能使用符号链接")
        directory.parent.mkdir(parents=True, exist_ok=True)
        directory.mkdir(exist_ok=False)
        try:
            self.upsert(config)
        except BaseException:
            # Clean up our unpublished temporary file so a failed import can be
            # retried, while retaining any committed configuration or data.
            path = self._config_path(config.id)
            if not path.exists():
                with suppress(OSError):
                    path.with_suffix(path.suffix + ".tmp").unlink(missing_ok=True)
                with suppress(OSError):
                    directory.rmdir()
            raise

    def upsert(self, config: ExtConfig, *, keep_strategy_cache: bool = False) -> None:
        config.updated_at = datetime.now().isoformat()
        cp = self._config_path(config.id)
        cp.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(
            cp, json.dumps(config.to_dict(), ensure_ascii=False, indent=2),
        )
        # 字段集/模式变化会改变扩展列集合: 失效扩展帧缓存与策略结果缓存。
        # 定时拉取循环的 last_run/next_run 例行回写传 keep_strategy_cache=True,
        # 否则每轮拉取后策略页缓存被状态回写清空 (数据写入链路已另行放行)。
        _invalidate_ext_derived(self._base.parent, keep_strategy_cache=keep_strategy_cache)

    def delete(self, config_id: str) -> bool:
        import shutil
        try:
            cp = self._config_path(config_id)
        except ValueError:
            return False
        if not cp.exists():
            return False
        shutil.rmtree(cp.parent, ignore_errors=True)
        _invalidate_ext_derived(self._base.parent)
        return True

    def _migrate_legacy(self, old_path: Path) -> None:
        """一次性迁移旧版 ext_configs.json 到独立目录结构。"""
        try:
            raw = json.loads(old_path.read_text(encoding="utf-8"))
            configs = [ExtConfig.from_dict(d) for d in raw]
            for c in configs:
                cp = self._config_path(c.id)
                cp.parent.mkdir(parents=True, exist_ok=True)
                atomic_write_text(
                    cp, json.dumps(c.to_dict(), ensure_ascii=False, indent=2),
                )
            # 迁移完成后重命名旧文件作为备份
            backup = old_path.with_suffix(".json.bak")
            old_path.rename(backup)
            logger.info("ext_configs.json 已迁移至 ext/ (备份: %s)", backup.name)
        except (OSError, UnicodeError, ValueError, TypeError, KeyError, AttributeError) as e:
            logger.warning("ext_configs 迁移失败: %s", e, exc_info=True)


# ---------------------------------------------------------------------------
# CSV / Excel 解析 → Parquet 写入
# ---------------------------------------------------------------------------

_POLARS_DTYPE_MAP = {
    "string": pl.Utf8,
    "int": pl.Int64,
    "float": pl.Float64,
    "bool": pl.Boolean,
}

_POLARS_TYPE_MAP = {
    "Int64": "int", "Int32": "int", "Int16": "int", "Int8": "int",
    "UInt64": "int", "UInt32": "int", "UInt16": "int", "UInt8": "int",
    "Float64": "float", "Float32": "float",
    "Boolean": "bool",
    "Utf8": "string", "String": "string",
    "Date": "string", "Datetime": "string", "Duration": "string",
    "Categorical": "string",
}

_CODE_PAT = re.compile(r"^\d{6}$")
_SYMBOL_PAT = re.compile(r"^\d{6}\.[A-Z]{2}$")


def infer_fields_from_df(df: pl.DataFrame) -> list[dict]:
    """从 DataFrame 推断扩展字段定义。"""
    fields = []
    for col_name in df.columns:
        pl_type = df[col_name].dtype
        dtype = _POLARS_TYPE_MAP.get(str(pl_type.base_type()), "string")
        fields.append({"name": col_name, "dtype": dtype, "label": col_name})
    return fields


def detect_symbol_candidates(df: pl.DataFrame) -> tuple[list[str], list[str]]:
    """识别 symbol/code 候选列。"""
    symbol_candidates: list[str] = []
    code_candidates: list[str] = []

    for col in df.columns:
        try:
            col_data = df[col].cast(pl.Utf8).drop_nulls()
        except pl.exceptions.PolarsError:
            continue
        if len(col_data) == 0:
            continue
        sample = col_data.head(200).to_list()
        sym_hits = sum(1 for v in sample if _SYMBOL_PAT.match(str(v).strip()))
        code_hits = sum(1 for v in sample if _CODE_PAT.match(str(v).strip()))
        total = len(sample)
        if total > 0:
            if sym_hits / total > 0.5:
                symbol_candidates.append(col)
            elif code_hits / total > 0.5:
                code_candidates.append(col)

    return symbol_candidates, code_candidates


def build_code_lookup(data_dir: Path) -> dict[str, str]:
    """从 instruments 维表构建 code → symbol 映射。"""
    path = data_dir / "instruments" / "instruments.parquet"
    if not path.exists():
        return {}
    try:
        df = pl.read_parquet(path, columns=["code", "symbol"])
        return dict(zip(df["code"].to_list(), df["symbol"].to_list(), strict=True))
    except (OSError, pl.exceptions.PolarsError):
        return {}


def normalize_symbol(series: pl.Series, lookup: dict[str, str] | None = None) -> pl.Series:
    """将 symbol 列标准化为 代码.交易所 格式。

    优先使用 instruments 维表查找 code → symbol，确保 100% 准确。
    查不到时按交易所号段兜底：
    - 6/5/900 开头（沪市 A/科创/ETF/沪B）→ .SH
    - 4/8/92 开头（北交所）→ .BJ
    - 其余 6 位纯数字（深市 A/创业板/ETF/深B）→ .SZ
    """
    if series.is_empty():
        return series.cast(pl.Utf8)
    _lookup = lookup or {}
    col_name = series.name or "symbol"
    df = pl.DataFrame({col_name: series.cast(pl.Utf8)})
    stripped = pl.col(col_name).str.strip_chars()
    is_bare6 = stripped.str.contains(r"^\d{6}$").fill_null(False)
    fallback = (
        pl.when(stripped.str.contains(r"^(?:6|5|900)"))
        .then(stripped + pl.lit(".SH"))
        .when(stripped.str.contains(r"^(?:4|8|92)"))
        .then(stripped + pl.lit(".BJ"))
        .otherwise(stripped + pl.lit(".SZ"))
    )
    if _lookup:
        mapped = stripped.replace_strict(_lookup, default=None, return_dtype=pl.Utf8)
        resolved = pl.coalesce([mapped, fallback])
    else:
        resolved = fallback
    expr = pl.when(is_bare6).then(resolved).otherwise(stripped).alias(col_name)
    return df.select(expr).to_series()


def apply_config_mapping(
    df: pl.DataFrame,
    config: ExtConfig,
    data_dir: Path,
    *,
    lookup: dict[str, str] | None = None,
) -> pl.DataFrame:
    """根据 config 的 symbol_map / code_map 自动生成 symbol 和 code 列。"""
    sm = config.symbol_map or {}
    cm = config.code_map or {}
    _lookup_cache: dict[str, str] | None = lookup

    def _get_lookup() -> dict[str, str]:
        nonlocal _lookup_cache
        if _lookup_cache is None:
            _lookup_cache = build_code_lookup(data_dir)
        return _lookup_cache

    symbol_normalized = False

    if sm.get("type") == "mapped" and sm["col"] in df.columns:
        df = df.with_columns(df[sm["col"]].cast(pl.Utf8).alias("symbol"))

    if cm.get("type") == "mapped" and cm["col"] in df.columns:
        df = df.with_columns(df[cm["col"]].cast(pl.Utf8).alias("code"))

    if (
        "symbol" not in df.columns and sm.get("type") == "computed"
        and sm.get("from") == "code" and "code" in df.columns
    ):
        df = df.with_columns(normalize_symbol(df["code"].cast(pl.Utf8), _get_lookup()).alias("symbol"))
        symbol_normalized = True

    if (
        "code" not in df.columns and cm.get("type") == "computed"
        and cm.get("from") == "symbol" and "symbol" in df.columns
    ):
        df = df.with_columns(
            df["symbol"].cast(pl.Utf8).str.split(".").list.first().alias("code")
        )

    if "symbol" in df.columns and "code" not in df.columns:
        df = df.with_columns(
            df["symbol"].cast(pl.Utf8).str.split(".").list.first().alias("code")
        )
    elif "code" in df.columns and "symbol" not in df.columns:
        df = df.with_columns(normalize_symbol(df["code"].cast(pl.Utf8), _get_lookup()).alias("symbol"))
        symbol_normalized = True

    if "symbol" in df.columns and not symbol_normalized:
        df = df.with_columns(normalize_symbol(df["symbol"].cast(pl.Utf8), _get_lookup()))

    return df


# 编码识别与转换的分块大小，与 ext_data 上传写入用的块大小一致。
_TRANSCODE_CHUNK_BYTES = 1024 * 1024


def _decodes_as(file_path: Path, encoding: str) -> bool:
    """整个文件能否按 encoding 完整解码，逐块判断，不把文件读进内存。"""
    decoder = codecs.getincrementaldecoder(encoding)()
    try:
        with file_path.open("rb") as src:
            while chunk := src.read(_TRANSCODE_CHUNK_BYTES):
                decoder.decode(chunk)
            decoder.decode(b"", True)  # 结尾处的半个字符也算解码失败
    except UnicodeDecodeError:
        return False
    return True


def _transcode_to_utf8(file_path: Path, out_path: Path, encoding: str) -> bool:
    """按 encoding 逐块转成 UTF-8 写入 out_path；解码失败则删除半成品返回 False。

    增量解码器负责跨块边界的多字节字符：GBK 一个汉字两字节，正好落在块边界
    上时前半截会被留到下一块，不会被误判成解码失败。
    """
    decoder = codecs.getincrementaldecoder(encoding)()
    try:
        with (
            file_path.open("rb") as src,
            out_path.open("w", encoding="utf-8", newline="") as dst,
        ):
            while chunk := src.read(_TRANSCODE_CHUNK_BYTES):
                dst.write(decoder.decode(chunk))
            dst.write(decoder.decode(b"", True))
    except UnicodeDecodeError:
        out_path.unlink(missing_ok=True)
        return False
    return True


def ensure_utf8_csv(file_path: Path) -> Path:
    """确保 CSV 文件以 UTF-8 编码可读，非 UTF-8（如 GBK/GB18030）则转换。

    国内行情软件（同花顺/东财/通达信）和 Windows 中文 Excel 导出的 CSV 多为
    GBK 系编码，Polars 的 read_csv 默认按 UTF-8 解析会抛 "invalid utf-8 sequence"。
    这里在交给 Polars 前做一次编码规范化。

    返回值：若已是 UTF-8 则返回原路径；否则在同目录写一个 *.utf8 文件并返回它
    （调用方用临时目录，随目录一起清理）。
    """
    # BOM 处理：UTF-8-SIG 等带 BOM 文件直接交给 Polars（它认识 BOM）
    if _decodes_as(file_path, "utf-8"):
        return file_path  # 已是合法 UTF-8
    # 依次尝试常见中文编码，第一个能完整解码的即为命中
    for enc in ("gb18030", "gbk", "gb2312", "big5"):
        out_path = file_path.with_suffix(file_path.suffix + ".utf8")
        if not _transcode_to_utf8(file_path, out_path, enc):
            continue
        logger.info("CSV 编码转换 %s → %s (%s)", file_path.name, out_path.name, enc)
        return out_path
    # 都无法解码：返回原路径，让 Polars 抛出更精确的原始错误
    return file_path


def cast_df_to_schema(df: pl.DataFrame, fields: list[ExtField]) -> pl.DataFrame:
    """按配置的字段类型转换 DataFrame 列类型。

    List → string 的处理: 上游接口常返回数组字段 (如 concepts: ["AI", "芯片"]),
    若声明为 string, 直接 cast 会抛 `cannot cast List type`。
    这里把列表元素先转字符串再以分号拼接, 与 _flatten_concept_rows 保持一致。
    """
    schema = df.schema
    for f in fields:
        if f.name not in df.columns:
            continue
        target = _POLARS_DTYPE_MAP.get(f.dtype, pl.Utf8)
        src = schema[f.name]
        if isinstance(src, pl.List) and target == pl.Utf8:
            df = df.with_columns(
                pl.col(f.name).cast(pl.List(pl.Utf8)).list.join(";").cast(target)
            )
        else:
            df = df.with_columns(pl.col(f.name).cast(target))
    return df


def _config_dir(config_id: str, data_dir: Path) -> Path:
    """返回扩展配置的根目录 data/ext_data/{config_id}/。"""
    return data_dir / "ext_data" / config_id


def write_ext_parquet(
    df: pl.DataFrame,
    config: ExtConfig,
    data_dir: Path,
    snapshot_date: date | None = None,
    *,
    keep_strategy_cache: bool = False,
    replace_snapshot: bool = False,
    lookup: dict[str, str] | None = None,
    _symbol_normalized: bool = False,
) -> int:
    """将 DataFrame 写入扩展数据 Parquet。

    目录结构:
      - snapshot:  data/ext_data/{id}/part.parquet（与 config.json 同级，覆盖写）
      - timeseries: data/ext_data/{id}/timeseries/date=xxx/part.parquet（按日分区）

    snapshot 默认合并已有证券；完整分类快照显式 replace_snapshot=True，
    使本轮已退出的证券和关系不会因合并旧行而残留。

    Returns:
        写入行数。
    """
    # 缺省分区日期按北京日期, 与定时拉取 (ext_pull.fetch_and_ingest) 同口径
    snap = snapshot_date or cn_today()
    cfg_dir = _config_dir(config.id, data_dir)

    # 标准化 symbol 列: 用维表查找 → 准确匹配交易所
    if "symbol" in df.columns and not _symbol_normalized:
        resolved_lookup = lookup if lookup is not None else build_code_lookup(data_dir)
        df = df.with_columns(normalize_symbol(df["symbol"], resolved_lookup))

    # 先按声明 schema 转换新批次，再与旧文件 diagonal_relaxed 合并，避免 Int64/Null/List
    # 等新批次推断差异导致 concat 抛 PolarsError 并覆写丢失历史。
    df = cast_df_to_schema(df, config.fields)

    if config.mode == "snapshot":
        cfg_dir.mkdir(parents=True, exist_ok=True)
        out_path = cfg_dir / "part.parquet"

        if out_path.exists() and not replace_snapshot:
            existing = cast_df_to_schema(pl.read_parquet(out_path), config.fields)
            if df.is_empty():
                df = existing
            else:
                key = "symbol" if "symbol" in df.columns else df.columns[0]
                df = pl.concat([existing, df], how="diagonal_relaxed").unique(subset=[key], keep="last")
                df = cast_df_to_schema(df, config.fields)
    else:
        out_dir = cfg_dir / "timeseries" / f"date={snap}"
        out_dir.mkdir(parents=True, exist_ok=True)
        out_path = out_dir / "part.parquet"

        if out_path.exists():
            existing = cast_df_to_schema(pl.read_parquet(out_path), config.fields)
            if df.is_empty():
                df = existing
            else:
                key: str | list[str] = "symbol" if "symbol" in df.columns else df.columns[0]
                # 日内序列表 (配置 time_field): 同 symbol 同时刻去重, 不同盘并存
                tf = config.pull.time_field if config.pull else None
                if tf and tf in df.columns:
                    key = [key, tf]
                subset = [key] if isinstance(key, str) else key
                df = pl.concat([existing, df], how="diagonal_relaxed").unique(subset=subset, keep="last")
                df = cast_df_to_schema(df, config.fields)

    if config.mode != "snapshot":
        # 日内序列表: 分区内按 [symbol, 时间列] 升序落盘。读侧 (screener._load_ext_value_maps、
        # ext_factors 因子帧、板块资金流) 按 symbol unique(keep="last") 收敛到一行, 只认行序;
        # 上面的合并去重不保序, 上游返回顺序也不保证时间序, 不排序时取到的是随机一盘
        tf = config.pull.time_field if config.pull else None
        if tf and tf in df.columns:
            df = df.sort(["symbol", tf] if "symbol" in df.columns else [tf], maintain_order=True)
    # 原子写: 防止中断留下半截文件
    atomic_write_parquet(df, out_path)
    logger.info("扩展表写入: %s → %s (%d 行)", config.id, out_path, len(df))
    # 扩展列已接入 enriched 帧/因子注册表: 写入后必须失效相关缓存
    _invalidate_ext_derived(data_dir, keep_strategy_cache=keep_strategy_cache)
    return len(df)


def _invalidate_ext_derived(data_dir: Path, *, keep_strategy_cache: bool = False) -> None:
    """扩展数据/配置变更 → 扩展帧缓存 + 因子同步状态 + 策略结果缓存。

    惰性导入避免与 ext_factors (反向惰性引用本模块) 构成模块级环。
    repo 内存 enriched 缓存由 API 层 repo.clear_cache() 补充清理。
    keep_strategy_cache 语义见 ext_factors.invalidate_ext_caches。
    """
    try:
        from app.factors.ext_factors import invalidate_ext_caches

        invalidate_ext_caches(data_dir, keep_strategy_cache=keep_strategy_cache)
    except Exception as e:  # noqa: BLE001 — 可选派生缓存刷新失败留痕，沿用数据写入后的隔离契约
        logger.warning("扩展数据缓存失效失败: %s", e, exc_info=True)


def fix_symbol_format(config: ExtConfig, data_dir: Path) -> int:
    """扫描该扩展配置的所有 Parquet 文件，将 symbol 列标准化为 代码.交易所 格式。

    - snapshot: 扫描 ext_data/{id}/part.parquet
    - timeseries: 扫描 ext_data/{id}/timeseries/date=xxx/part.parquet

    Returns:
        修复的文件数。
    """
    cfg_dir = _config_dir(config.id, data_dir)
    if not cfg_dir.exists():
        return 0

    # 收集需要扫描的 parquet 文件列表
    parquet_files: list[Path] = []
    if config.mode == "snapshot":
        p = cfg_dir / "part.parquet"
        if p.exists():
            parquet_files.append(p)
    else:
        ts_dir = cfg_dir / "timeseries"
        if ts_dir.exists():
            for part_dir in sorted(ts_dir.iterdir()):
                if not part_dir.is_dir() or not part_dir.name.startswith("date="):
                    continue
                p = part_dir / "part.parquet"
                if p.exists():
                    parquet_files.append(p)

    fixed = 0
    lookup = build_code_lookup(data_dir)
    for parquet_path in parquet_files:
        try:
            df = pl.read_parquet(parquet_path)
            if "symbol" not in df.columns:
                continue
            old = df["symbol"].to_list()
            df = df.with_columns(normalize_symbol(df["symbol"], lookup))
            new = df["symbol"].to_list()
            if old != new:
                atomic_write_parquet(df, parquet_path)
                fixed += 1
                logger.info("代码格式修复: %s/%s (%d 行)", config.id, parquet_path.parent.name, len(df))
        except (OSError, pl.exceptions.PolarsError) as e:
            logger.warning("代码格式修复跳过 %s: %s", parquet_path, e, exc_info=True)

    return fixed


def rows_to_parquet(
    rows: list[dict],
    config: ExtConfig,
    data_dir: Path,
    snapshot_date: date | None = None,
    *,
    keep_strategy_cache: bool = False,
    replace_snapshot: bool = False,
) -> int:
    """将 JSON 行列表转为 DataFrame 写入 Parquet，复用 write_ext_parquet 的存储逻辑。

    Returns:
        写入行数。
    """
    df = pl.DataFrame(rows, infer_schema_length=None)
    lookup = build_code_lookup(data_dir)
    df = apply_config_mapping(df, config, data_dir, lookup=lookup)
    if "symbol" in df.columns:
        df = df.with_columns(pl.col("symbol").cast(pl.Utf8))
    return write_ext_parquet(
        df, config, data_dir, snapshot_date=snapshot_date,
        keep_strategy_cache=keep_strategy_cache,
        replace_snapshot=replace_snapshot,
        lookup=lookup,
        _symbol_normalized="symbol" in df.columns,
    )


# ---------------------------------------------------------------------------
# 扩展表读取、过滤与排序（纯服务层逻辑，不依赖 HTTP）
# ---------------------------------------------------------------------------


def ext_data_dir(config: ExtConfig, data_dir: Path) -> Path:
    """返回扩展数据的数据目录（snapshot=根目录, timeseries=timeseries 子目录）。"""
    cfg_dir = data_dir / "ext_data" / config.id
    return cfg_dir / "timeseries" if config.mode == "timeseries" else cfg_dir


def parse_partition_date(raw: str) -> str:
    """把 `date` 入参规范成 `YYYY-MM-DD` 分区名，防止路径穿越。"""
    try:
        return date.fromisoformat(raw).isoformat()
    except ValueError as exc:
        raise ValueError(f"日期格式错误: {raw}") from exc


def _latest_sync_from_partitions(base: Path) -> str | None:
    """从 date=xxx 分区目录中找到最新分区的修改时间（北京墙钟）。"""
    latest_ts: float = 0
    latest_date: str | None = None
    for d in base.iterdir():
        if d.is_dir() and d.name.startswith("date="):
            for f in d.glob("*.parquet"):
                mtime = f.stat().st_mtime
                if mtime > latest_ts:
                    latest_ts = mtime
                    latest_date = d.name[5:]
    if latest_date and latest_ts > 0:
        ts = datetime.fromtimestamp(latest_ts, tz=CN_TZ).strftime("%H:%M:%S")
        return f"{latest_date} {ts}"
    return latest_date


def latest_sync_date(config: ExtConfig, data_dir: Path) -> str | None:
    """扫描数据文件，返回该扩展配置的最新同步时间（北京墙钟，含时分秒）。"""
    if config.mode == "snapshot":
        p = data_dir / "ext_data" / config.id / "part.parquet"
        if p.exists():
            return datetime.fromtimestamp(p.stat().st_mtime, tz=CN_TZ).strftime("%Y-%m-%d %H:%M:%S")
        old = data_dir / "instruments_ext"
        if old.exists():
            return _latest_sync_from_partitions(old)
        return None

    base = ext_data_dir(config, data_dir)
    if not base.exists():
        base = data_dir / "kline_ext"
    if not base.exists():
        return None
    return _latest_sync_from_partitions(base)


def ext_date_range(config: ExtConfig, data_dir: Path) -> list[str] | None:
    """返回时序型扩展数据的日期范围 [最早, 最新]。"""
    if config.mode != "timeseries":
        return None
    base = ext_data_dir(config, data_dir)
    if not base.exists():
        base = data_dir / "kline_ext"
    if not base.exists():
        return None
    dates = [d.name[5:] for d in base.iterdir() if d.is_dir() and d.name.startswith("date=")]
    if not dates:
        return None
    dates.sort()
    return [dates[0], dates[-1]]


def read_ext_dataframe(
    config: ExtConfig,
    data_dir: Path,
    snapshot_date: str | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
) -> tuple[pl.DataFrame, str | None]:
    """读取扩展表数据（非法日期或不支持的范围抛 ValueError）。

    - snapshot: 当前快照（不支持日期范围）。
    - timeseries + snapshot_date: 单日分区。
    - timeseries + start_date/end_date: 范围内全部分区 diagonal concat，active_date 返回 "首..末"。
    """
    cfg_dir = data_dir / "ext_data" / config.id

    if config.mode == "snapshot":
        if start_date or end_date:
            raise ValueError("快照模式无历史分区, 不支持日期范围查询")
        path = cfg_dir / "part.parquet"
        if not path.exists():
            return pl.DataFrame(), None
        return pl.read_parquet(path), latest_sync_date(config, data_dir)

    base = cfg_dir / "timeseries"
    if not base.exists():
        return pl.DataFrame(), None

    if snapshot_date:
        day = parse_partition_date(snapshot_date)
        path = base / f"date={day}" / "part.parquet"
        if not path.exists():
            return pl.DataFrame(), day
        return pl.read_parquet(path), day

    partitions = sorted(
        d for d in base.iterdir()
        if d.is_dir() and d.name.startswith("date=") and (d / "part.parquet").exists()
    )
    if not partitions:
        return pl.DataFrame(), None

    if start_date or end_date:
        lo = parse_partition_date(start_date) if start_date else None
        hi = parse_partition_date(end_date) if end_date else None
        if lo and hi and lo > hi:
            raise ValueError(f"start_date {lo} 晚于 end_date {hi}")
        selected = [
            d for d in partitions
            if (not lo or d.name[5:] >= lo) and (not hi or d.name[5:] <= hi)
        ]
        if not selected:
            return pl.DataFrame(), None
        frames = []
        for d in selected:
            f = pl.read_parquet(d / "part.parquet")
            day = d.name[5:]
            if "date" not in f.columns:
                f = f.with_columns(pl.lit(day).alias("date"))
            elif "data_date" not in f.columns:
                f = f.with_columns(pl.lit(day).alias("data_date"))
            frames.append(f)
        df = pl.concat(frames, how="diagonal") if len(frames) > 1 else frames[0]
        return df, f"{selected[0].name[5:]}..{selected[-1].name[5:]}"

    latest = partitions[-1]
    return pl.read_parquet(latest / "part.parquet"), latest.name[5:]


def apply_row_filters(df: pl.DataFrame, filters: list[str] | None) -> pl.DataFrame:
    """等值过滤: 每个条目 `field:v1|v2` (值间 OR); 多条目间 AND; 按字符串比较。"""
    if not filters:
        return df
    for entry in filters:
        field, sep, raw_values = entry.partition(":")
        field = field.strip()
        values = [v for v in (raw_values.split("|") if sep else []) if v != ""]
        if not field or not values:
            raise ValueError(f"过滤条件格式错误 (应为 字段:值1|值2): {entry}")
        if field not in df.columns:
            raise ValueError(f"过滤字段不存在: {field} (可用: {df.columns})")
        df = df.filter(pl.col(field).cast(pl.Utf8).is_in(values))
    return df


def apply_row_sort(df: pl.DataFrame, sort: str | None) -> pl.DataFrame:
    """排序: `field` 升序 / `field:desc` 降序; 未知字段抛 ValueError。"""
    if not sort:
        return df
    field, _, direction = sort.partition(":")
    field = field.strip()
    descending = direction.strip().lower() == "desc"
    if field not in df.columns:
        raise ValueError(f"排序字段不存在: {field} (可用: {df.columns})")
    return df.sort(field, descending=descending, nulls_last=True)
