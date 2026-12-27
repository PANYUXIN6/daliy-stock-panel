"""策略源码 AST 安全校验。"""
from __future__ import annotations

import ast
import importlib
import re
import sys
import types

# ================================================================
# 策略安全校验辅助 (GH #475: 静态黑名单可被别名/拼接/模块命名空间绕过)
# ================================================================
_DUNDER_RE = re.compile(r"__[A-Za-z0-9_]*__")
# dunder 名字/字符串白名单: `if __name__ == "__main__"` 常见且无害
_BENIGN_DUNDER_NAMES = frozenset({"__name__"})
_BENIGN_DUNDER_TEXTS = frozenset({"__name__", "__main__"})

# 危险内建: 任何引用 (Load) 都拒绝, 不只直接调用 —
# `g = getattr` 是纯赋值 (无 Call 节点), 调用 g(...) 时 func.id 也不是 getattr。
_FORBIDDEN_REF_NAMES = frozenset({
    "open", "exec", "eval", "compile", "__import__",
    "globals", "locals", "vars", "dir", "getattr",
    "setattr", "delattr", "type", "input", "breakpoint",
    "memoryview", "exit", "quit",
})

# 危险属性名: 按属性名匹配任意接收者 (x.system() 也拦)。收录进程/命令执行、
# 文件读写原语与常见模块命名空间句柄;
# 不能收录 open/type/dir 等 — market.open 是合法行情列名。
_FORBIDDEN_ATTR_NAMES = frozenset({
    # 进程与命令执行
    "system", "popen", "Popen", "spawn", "spawnl", "spawnle", "spawnlp",
    "spawnlpe", "spawnv", "spawnve", "spawnvp", "spawnvpe", "posix_spawn",
    "posix_spawnp", "fork", "forkpty", "execv", "execve", "execvp", "execvpe",
    "execl", "execle", "execlp", "execlpe", "check_call", "check_output",
    "getoutput", "getstatusoutput", "startfile", "kill", "killpg",
    # 模块命名空间句柄 (点进去即拿到 os/sys/subprocess 等)
    "os", "sys", "io", "importlib", "builtins", "subprocess", "ctypes",
    "ctypeslib", "pickle", "marshal", "shutil", "socket", "runpy", "pathlib",
    "posix", "nt", "ntpath", "posixpath", "genericpath", "platform",
    "sysconfig", "types", "typing", "dataclasses", "contextlib", "contextvars",
    "weakref", "multiprocessing", "asyncio", "threading", "webbrowser",
    "inspect", "faulthandler", "atexit", "distutils", "setuptools",
    "pkg_resources", "pip",
    # 文件读写原语 (polars / numpy 命名空间可直接调用)
    "write_csv", "write_parquet", "write_json", "write_ndjson", "write_ipc",
    "write_database", "write_excel", "sink_parquet", "sink_csv", "sink_ndjson",
    "sink_ipc", "savetxt", "savez", "savez_compressed", "tofile", "fromfile",
    "read_csv", "read_parquet", "read_json", "read_ndjson", "read_ipc",
    "read_excel", "read_database", "scan_csv", "scan_parquet", "scan_ndjson",
    "scan_ipc", "loadtxt", "genfromtxt", "memmap", "load_module", "save",
    "load", "loads",
    # 类型对象句柄 (构造任意可调用/代码对象的原料)
    "Path", "PurePath", "ModuleType", "CodeType", "FunctionType", "MethodType",
    "BuiltinFunctionType", "LambdaType", "MappingProxyType",
})

_MODULE_ATTR_CACHE: dict[str, frozenset[str]] = {}
# 允许探测的模块根: 已加载的直接探测; 未加载时只对框架/科学计算库 import,
# 不对策略代码点名的任意模块名做 import (避免校验本身成为执行路径)。
_INTROSPECTABLE_ROOTS = frozenset({"polars", "numpy", "app", "datetime", "__future__"})


def _module_attr_names(module_path: str) -> frozenset[str]:
    """模块命名空间里的「模块对象」属性名 (os / shutil / json 等句柄)。

    策略拿到任意模块对象即可绕道任意代码执行 (pl.os.system / np.lib /
    np.ctypeslib...), 因此白名单模块的模块类型属性一律不可访问、不可 from
    导入。按模块动态探测 (跟随库版本自更新), 探测失败返回空集合 — 常见危险
    名仍由 _FORBIDDEN_ATTR_NAMES 兜住, 不因探测失败放行已知逃逸。
    """
    cached = _MODULE_ATTR_CACHE.get(module_path)
    if cached is not None:
        return cached
    try:
        module = sys.modules.get(module_path)
        if module is None:
            if module_path.split(".", 1)[0] not in _INTROSPECTABLE_ROOTS:
                raise ImportError(module_path)
            module = importlib.import_module(module_path)
        names = frozenset(
            name
            for name, value in vars(module).items()
            if isinstance(value, types.ModuleType)
        )
    except Exception:  # noqa: BLE001 — 探测失败不阻断校验, 走静态兜底
        names = frozenset()
    _MODULE_ATTR_CACHE[module_path] = names
    return names


def _is_dunder(name: str) -> bool:
    return bool(_DUNDER_RE.fullmatch(name))


def _fold_string(node: ast.AST) -> str | None:
    """尽量折叠字符串常量拼接 (`"__imp" + "ort__"`), 供 dunder 检查使用。

    非全常量表达式 (含 f-string 插值、变量) 返回 None, 不误判。
    """
    if isinstance(node, ast.Constant):
        return node.value if isinstance(node.value, str) else None
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left = _fold_string(node.left)
        right = _fold_string(node.right) if left is not None else None
        if left is None or right is None:
            return None
        return left + right
    return None


def _dotted_name(node: ast.AST) -> str | None:
    """把 `a.b.c` 形式的属性链还原成点分字符串; 非纯名字链返回 None。"""
    parts: list[str] = []
    current = node
    while isinstance(current, ast.Attribute):
        parts.append(current.attr)
        current = current.value
    if not isinstance(current, ast.Name):
        return None
    parts.append(current.id)
    return ".".join(reversed(parts))


# import 白名单: Polars 与矩阵策略只开放执行协议所需模块。
# 白名单而非黑名单 — 黑名单挡不住 ctypes/importlib/builtins/pickle 等未列出的危险模块。
_ALLOWED_IMPORT_MODULES = frozenset({
    "polars",
    "numpy",
    "app.strategy.matrix",
    "app.strategy.market_data",   # 新增: 策略可读取指数/ETF 日K
    "datetime",
    "__future__",
})


def validate_safety(
    code: str,
    *,
    extra_allowed_import_modules: frozenset[str] = frozenset(),
    extra_allowed_calls: frozenset[str] = frozenset(),
) -> None:
    """AST 级安全检查: import 白名单 + 危险引用/属性/字符串拦截。

    注意: AST 名单不是真正的沙箱, 只能拦截已知攻击模式。真正的隔离需要
    在受限子进程里执行策略 (后续 P0)。此处按逃逸手法逐类封堵 (GH #475):
    - 危险内建 (getattr/eval/__import__...) 的任何引用, 含别名赋值右值
    - 任意 dunder 名字 / dunder 属性 / 含 dunder 的字符串 (含拼接折叠)
    - 白名单模块的模块类型属性 (pl.os / np.ctypeslib / np.lib ...) 与 from 导入
    - 进程执行与文件读写原语属性名 (x.system / x.write_csv ...)
    """
    tree = ast.parse(code)

    allowed_import_modules = _ALLOWED_IMPORT_MODULES | extra_allowed_import_modules
    forbidden_names = _FORBIDDEN_REF_NAMES - extra_allowed_calls

    def _module_allowed(module: str) -> bool:
        return (
            module in allowed_import_modules
            or module.split(".", 1)[0] in allowed_import_modules
        )

    def _path_allowed(path: str) -> bool:
        """点分路径是否指向白名单模块本体或它的祖先包。"""
        return path in allowed_import_modules or any(
            allowed.startswith(f"{path}.") for allowed in allowed_import_modules
        )

    # `import X as Y` 的绑定: 用于识别「模块对象的属性访问」。
    module_aliases: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.asname:
                    module_aliases[alias.asname] = alias.name
                else:
                    root = alias.name.split(".", 1)[0]
                    module_aliases[root] = root

    def _reject_dunder_text(text: str, where: str) -> None:
        matches = _DUNDER_RE.findall(text)
        if matches and any(m not in _BENIGN_DUNDER_TEXTS for m in matches):
            raise ValueError(
                f"禁止{where} {text[:40]!r} (策略不允许 dunder 遍历逃逸)"
            )

    # 模块/函数文档字符串不参与执行, 说明性文字里的 dunder 提法不拦。
    docstrings: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            body = getattr(node, "body", None) or []
            if body and isinstance(body[0], ast.Expr) \
                    and isinstance(body[0].value, ast.Constant) \
                    and isinstance(body[0].value.value, str):
                docstrings.add(id(body[0].value))

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if not _module_allowed(alias.name):
                    raise ValueError(f"禁止 import {alias.name} (不在策略安全白名单)")
        if isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if not _module_allowed(mod):
                raise ValueError(f"禁止 from {node.module} import (不在策略安全白名单)")
            module_attrs = _module_attr_names(mod)
            for alias in node.names:
                if alias.name == "*":
                    raise ValueError(f"禁止 from {mod} import * (通配导入绕过白名单)")
                if alias.name in forbidden_names or alias.name in _FORBIDDEN_ATTR_NAMES:
                    raise ValueError(f"禁止导入 {mod}.{alias.name} (策略不允许的危险符号)")
                if alias.name in module_attrs:
                    raise ValueError(
                        f"禁止导入 {mod}.{alias.name} (模块对象可绕道执行任意命令)"
                    )
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            if node.id in forbidden_names:
                raise ValueError(f"禁止引用 {node.id} (策略不允许的执行/内省入口)")
            if _is_dunder(node.id) and node.id not in _BENIGN_DUNDER_NAMES:
                raise ValueError(f"禁止引用 {node.id} (策略不允许 dunder 逃逸入口)")
        if isinstance(node, ast.Attribute):
            if _is_dunder(node.attr):
                raise ValueError(f"禁止访问属性 {node.attr} (策略不允许 dunder 遍历逃逸)")
            dotted = _dotted_name(node)
            root = dotted.split(".", 1)[0] if dotted else None
            if dotted is not None and root in module_aliases:
                # 模块链上的属性: 拦截模块命名空间逃逸 (pl.os / np.lib ...)
                resolved = module_aliases[root] + dotted[len(root):]
                if _path_allowed(resolved):
                    continue
                if node.attr in _FORBIDDEN_ATTR_NAMES:
                    raise ValueError(
                        f"禁止访问 {resolved} (模块/进程/文件句柄, 可绕道执行任意命令)"
                    )
                parent = resolved.rsplit(".", 1)[0]
                if _path_allowed(parent) and node.attr in _module_attr_names(parent):
                    raise ValueError(
                        f"禁止访问 {resolved} (模块对象可绕道执行任意命令)"
                    )
                continue
            if node.attr in _FORBIDDEN_ATTR_NAMES:
                raise ValueError(f"禁止访问属性 {node.attr} (策略不允许的进程/文件原语)")
        if isinstance(node, ast.Constant) and isinstance(node.value, str) \
                and id(node) not in docstrings:
            _reject_dunder_text(node.value, "字符串常量")
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            folded = _fold_string(node)
            if folded is not None:
                _reject_dunder_text(folded, "拼接字符串")
        if isinstance(node, ast.Subscript):
            folded = _fold_string(node.slice)
            if folded is not None:
                _reject_dunder_text(folded, "下标访问")
