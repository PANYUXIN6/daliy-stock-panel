"""文件系统小工具 — 原子写等。

历史遗留: json_report_store / strategy_cache / kline_sync 等模块里各有一份内联的
同款原子写。新代码统一用本模块的 atomic_write_text, 一处实现一处维护。
"""
from __future__ import annotations

import math
import os
import secrets
from collections.abc import Collection, Iterable
from contextlib import suppress
from datetime import date, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # 只做类型标注; JSON 原子写的调用方 (preferences/secrets) 不必加载 polars
    import polars as pl


def _unique_tmp(path: Path) -> Path:
    return path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(8)}.tmp")


def atomic_write_text(path: Path, text: str, *, mode: int | None = None) -> None:
    """独立临时文件 + os.replace 原子替换, 避免并发写盘冲突或读侧读到半截 JSON。

    `mode` 在替换*之前*打到临时文件上。凭证类文件如果先落盘再 chmod, 中间有一段
    以默认权限存在的窗口; 先改临时文件就没有这个窗口。Windows 上 chmod 只影响
    只读位, 失败不该让写入失败, 所以吞掉 OSError, 与原调用处的处理一致。
    """
    tmp = _unique_tmp(path)
    try:
        tmp.write_text(text, encoding="utf-8")
        if mode is not None:
            with suppress(OSError):
                os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        with suppress(OSError):
            tmp.unlink()
        raise


def atomic_write_parquet(df: pl.DataFrame, path: Path) -> None:
    """parquet 版原子写: 先写独立临时文件再替换, 异常时清理残留。

    直接 `df.write_parquet(path)` 在进程被 kill (dev.sh 清端口用 kill -9)、断电或
    磁盘写满时会留下半截文件, 之后读侧 `read_parquet` / `scan_parquet` 整条报错。
    `.tmp` 后缀不匹配 `*.parquet` glob, 不会被视图误读。Windows 下目标正被并发读取时
    由 `replace_with_retry` 短退避穿过。
    """
    from app.tickflow.repository import replace_with_retry  # 惰性导入, 避免模块级环

    tmp = _unique_tmp(path)
    try:
        df.write_parquet(tmp)
        replace_with_retry(tmp, path)
    except BaseException:
        with suppress(OSError):
            tmp.unlink()
        raise


def sanitize_json_value(value: Any, *, isoformat_dates: bool = False) -> Any:
    """递归清洗 JSON 值中的 NaN/Inf 为 None，可选将 date/datetime 转为 ISO 字符串。"""
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isoformat_dates and isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, dict):
        return {
            k: sanitize_json_value(v, isoformat_dates=isoformat_dates)
            for k, v in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [sanitize_json_value(v, isoformat_dates=isoformat_dates) for v in value]
    return value


def sanitize_records(
    records: Iterable[dict[str, Any]],
    *,
    exclude_keys: Collection[str] = (),
    isoformat_dates: bool = False,
) -> list[dict[str, Any]]:
    """批量清洗记录列表中的 NaN/Inf，并可排除指定键。"""
    excluded = set(exclude_keys) if exclude_keys else None
    out: list[dict[str, Any]] = []
    for rec in records:
        if excluded:
            out.append({
                k: sanitize_json_value(v, isoformat_dates=isoformat_dates)
                for k, v in rec.items()
                if k not in excluded
            })
        else:
            out.append({
                k: sanitize_json_value(v, isoformat_dates=isoformat_dates)
                for k, v in rec.items()
            })
    return out
