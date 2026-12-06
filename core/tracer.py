# -*- coding: utf-8 -*-
"""
core/tracer.py
Модуль расширенного verbose-логирования и трассировки вызовов функций:
1. Перехват всех вызовов функций и методов во всех скриптах проекта через sys.settrace и threading.settrace.
2. Форматирование аргументов, относительных путей файлов, номеров строк и классов.
3. Отслеживание времени выполнения функций и возвращаемых значений на событии return.
4. Иерархическое дерево вызовов с отступами (depth indentation) и именами потоков.
5. Маскирование конфиденциальных данных (токены, пароли, куки).
6. Автоматическая запись в консоль и опциональный лог-файл (%TEMP%/ytdlp_verbose.log).
7. Активация через CLI флаги (--verbose / -v), переменную окружения VERBOSE=1 или enable_verbose_logging().
"""

import os
import sys
import time
import logging
import tempfile
import threading
from pathlib import Path
from typing import Optional, Any, Set, List

logger = logging.getLogger("tracer")

_VERBOSE_ENABLED: bool = False
_ACTIVE_TRACER: Optional["FunctionTracer"] = None

# Каталог проекта по умолчанию (корень репозитория yt-dlp-wrapper)
PROJECT_ROOT: Path = Path(__file__).resolve().parent.parent

# Дефолтный путь к файлу подробного лога
DEFAULT_VERBOSE_LOG: Path = Path(os.environ.get("TEMP", tempfile.gettempdir())) / "ytdlp_verbose.log"

# Специальные методы, вызовы которых пропускаются для исключения шума
IGNORED_METHODS: Set[str] = {
    "__repr__", "__str__", "__hash__", "__eq__", "__ne__",
    "__lt__", "__le__", "__gt__", "__ge__",
    "__len__", "__getitem__", "__setitem__", "__delitem__",
    "__iter__", "__next__", "__contains__",
    "__enter__", "__exit__", "__bool__", "__dir__",
    "__getattribute__", "__getattr__", "__setattr__",
}

# Ключевые слова аргументов, содержащих конфиденциальные данные
SENSITIVE_KEYWORDS: Set[str] = {
    "cookie", "cookies", "token", "auth", "authorization",
    "password", "passwd", "secret", "api_key", "credentials", "session_key",
}

# ANSI цветовые коды для терминала
CLR_RESET = "\033[0m"
CLR_CALL = "\033[36m"       # Cyan
CLR_RETURN = "\033[32m"     # Green
CLR_EXC = "\033[31;1m"      # Bright Red
CLR_ARG = "\033[33m"        # Yellow
CLR_LOC = "\033[90m"        # Gray / Dim
CLR_THREAD = "\033[35m"     # Magenta


def is_ansi_supported() -> bool:
    """Проверяет, поддерживает ли текущая консоль цветной ANSI вывод."""
    if not sys.stdout.isatty():
        return False
    if sys.platform == "win32":
        return os.environ.get("WT_SESSION") is not None or os.environ.get("ANSICON") is not None or "TERM" in os.environ
    return True


def safe_repr(val: Any, max_len: int = 60) -> str:
    """Безопасное строковое представление объекта с ограничением длины."""
    try:
        if isinstance(val, (str, bytes)):
            r = repr(val)
            if len(r) > max_len:
                return r[:max_len - 3] + "...'" if r.endswith("'") else r[:max_len - 3] + "..."
            return r
        elif isinstance(val, (list, tuple, set)):
            count = len(val)
            if count > 4:
                return f"[{type(val).__name__} len={count}]"
            return repr(val)
        elif isinstance(val, dict):
            count = len(val)
            if count > 4:
                return f"{{dict keys={count}}}"
            return repr(val)
        elif hasattr(val, "__class__") and val.__class__.__module__ not in ("builtins",):
            cls_name = val.__class__.__name__
            return f"<{cls_name}>"
        return repr(val)
    except Exception:
        return "<repr-err>"


def mask_sensitive(param_name: str, val: Any) -> str:
    """Маскирует конфиденциальные данные параметров (куки, пароли, токены)."""
    p_lower = param_name.lower()
    for s_key in SENSITIVE_KEYWORDS:
        if s_key in p_lower:
            return "'***'"
    return safe_repr(val)


class FunctionTracer:
    """
    Высокопроизводительный трассировщик вызовов функций с фильтрацией по корню проекта.
    Перехватывает call, return и exception через sys.settrace и threading.settrace.
    """

    def __init__(
        self,
        project_root: Optional[Path] = None,
        log_file: Optional[Path] = None,
        show_returns: bool = True,
        show_exceptions: bool = True,
        use_colors: Optional[bool] = None,
    ):
        self.root = str((project_root or PROJECT_ROOT).resolve()).lower()
        self.log_file = log_file or DEFAULT_VERBOSE_LOG
        self.show_returns = show_returns
        self.show_exceptions = show_exceptions
        self.use_colors = is_ansi_supported() if use_colors is None else use_colors

        # Thread-local хранилище глубины стека и времени вызовов
        self.tls = threading.local()
        self._file_handle = None
        self._lock = threading.Lock()

        # Открываем файл трассировки для записи
        if self.log_file:
            try:
                self.log_file.parent.mkdir(parents=True, exist_ok=True)
                self._file_handle = open(self.log_file, "a", encoding="utf-8", buffering=1)
                self._write_raw(f"\n--- Новая сессия трассировки (PID: {os.getpid()}, время: {time.strftime('%Y-%m-%d %H:%M:%S')}) ---\n")
            except Exception as e:
                logger.warning("Не удалось открыть файл лога трассировки %s: %s", self.log_file, e)

    def _write_raw(self, msg: str) -> None:
        """Атомарная запись строки в лог-файл."""
        if self._file_handle:
            try:
                with self._lock:
                    self._file_handle.write(msg + "\n")
            except Exception:
                pass

    def close(self) -> None:
        """Закрывает дескриптор файла."""
        if self._file_handle:
            try:
                with self._lock:
                    self._file_handle.close()
                    self._file_handle = None
            except Exception:
                pass

    def __call__(self, frame, event: str, arg: Any):
        # Предотвращение рекурсии внутри самого трассировщика
        if getattr(self.tls, "in_trace", False):
            return None

        code = frame.f_code
        filename = code.co_filename

        # 1. Быстрая фильтрация: трассируем ТОЛЬКО файлы нашего проекта
        if not filename or filename.startswith("<"):
            return None

        abs_path = os.path.abspath(filename).lower()
        if not abs_path.startswith(self.root):
            return None

        # Исключаем сторонние библиотеки и сам модуль tracer
        if "site-packages" in abs_path or "core" + os.sep + "tracer.py" in abs_path:
            return None

        func_name = code.co_name
        if func_name == "<module>":
            return self
        if func_name.startswith("__") and func_name.endswith("__") and func_name != "__init__":
            return self
        if func_name in IGNORED_METHODS:
            return None

        # Инициализация стека для текущего потока
        if not hasattr(self.tls, "depth"):
            self.tls.depth = 0
            self.tls.time_stack = []

        now_str = time.strftime("%H:%M:%S")
        msecs = int((time.time() % 1) * 1000)
        time_tag = f"{now_str}.{msecs:03d}"
        th_name = threading.current_thread().name

        # 2. Обработка события входа в функцию (CALL)
        if event == "call":
            indent = "  " * self.tls.depth
            self.tls.depth += 1
            self.tls.time_stack.append(time.perf_counter())

            self.tls.in_trace = True
            try:
                rel_file = os.path.relpath(filename, self.root)
                line_no = frame.f_lineno

                # Определение префикса класса для методов
                f_locals = frame.f_locals
                cls_prefix = ""
                if "self" in f_locals:
                    cls_prefix = type(f_locals["self"]).__name__ + "."
                elif "cls" in f_locals:
                    cls_name = getattr(f_locals["cls"], "__name__", "")
                    if cls_name:
                        cls_prefix = cls_name + "."

                # Извлечение и форматирование переданных аргументов
                args_parts = []
                arg_count = code.co_argcount + code.co_kwonlyargcount
                for var_name in code.co_varnames[:arg_count]:
                    if var_name in ("self", "cls"):
                        continue
                    if var_name in f_locals:
                        masked_val = mask_sensitive(var_name, f_locals[var_name])
                        args_parts.append(f"{var_name}={masked_val}")

                # Учет *args и **kwargs
                if code.co_flags & 0x04:  # CO_VARARGS
                    varargs_name = code.co_varnames[arg_count]
                    if varargs_name in f_locals and f_locals[varargs_name]:
                        args_parts.append(f"*{varargs_name}={safe_repr(f_locals[varargs_name])}")
                if code.co_flags & 0x08:  # CO_VARKEYWORDS
                    varkw_idx = arg_count + (1 if code.co_flags & 0x04 else 0)
                    varkw_name = code.co_varnames[varkw_idx]
                    if varkw_name in f_locals and f_locals[varkw_name]:
                        kw_dict = f_locals[varkw_name]
                        kw_formatted = {k: mask_sensitive(k, v) for k, v in list(kw_dict.items())[:3]}
                        args_parts.append(f"**{varkw_name}={kw_formatted}")

                args_repr = ", ".join(args_parts)

                # Формирование цветного и текстового вывода
                plain_msg = f"{time_tag} [VERBOSE][{th_name}] {indent}-> {cls_prefix}{func_name}({args_repr}) at {rel_file}:{line_no}"

                if self.use_colors:
                    colored_msg = (
                        f"{CLR_LOC}{time_tag}{CLR_RESET} "
                        f"{CLR_THREAD}[{th_name}]{CLR_RESET} "
                        f"{indent}{CLR_CALL}-> {cls_prefix}{func_name}{CLR_RESET}"
                        f"({CLR_ARG}{args_repr}{CLR_RESET}) "
                        f"{CLR_LOC}at {rel_file}:{line_no}{CLR_RESET}"
                    )
                    sys.stderr.write(colored_msg + "\n")
                else:
                    sys.stderr.write(plain_msg + "\n")

                self._write_raw(plain_msg)

            finally:
                self.tls.in_trace = False

            return self

        # 3. Обработка возврата из функции (RETURN)
        elif event == "return" and self.show_returns:
            self.tls.depth = max(0, self.tls.depth - 1)
            indent = "  " * self.tls.depth

            t0 = self.tls.time_stack.pop() if self.tls.time_stack else time.perf_counter()
            elapsed_ms = (time.perf_counter() - t0) * 1000.0

            self.tls.in_trace = True
            try:
                ret_val_repr = safe_repr(arg, max_len=40)
                plain_msg = f"{time_tag} [VERBOSE][{th_name}] {indent}<- {func_name}() => {ret_val_repr} ({elapsed_ms:.1f}ms)"

                if self.use_colors:
                    colored_msg = (
                        f"{CLR_LOC}{time_tag}{CLR_RESET} "
                        f"{CLR_THREAD}[{th_name}]{CLR_RESET} "
                        f"{indent}{CLR_RETURN}<- {func_name}(){CLR_RESET} "
                        f"=> {CLR_ARG}{ret_val_repr}{CLR_RESET} "
                        f"{CLR_LOC}({elapsed_ms:.1f}ms){CLR_RESET}"
                    )
                    sys.stderr.write(colored_msg + "\n")
                else:
                    sys.stderr.write(plain_msg + "\n")

                self._write_raw(plain_msg)

            finally:
                self.tls.in_trace = False

            return self

        # 4. Обработка исключений внутри функций (EXCEPTION)
        elif event == "exception" and self.show_exceptions:
            indent = "  " * max(0, self.tls.depth - 1)
            exc_type, exc_val, _ = arg
            exc_name = exc_type.__name__ if hasattr(exc_type, "__name__") else str(exc_type)

            self.tls.in_trace = True
            try:
                plain_msg = f"{time_tag} [VERBOSE][{th_name}] {indent}!! {func_name}() EXCEPTION: {exc_name}: {exc_val}"
                if self.use_colors:
                    colored_msg = (
                        f"{CLR_LOC}{time_tag}{CLR_RESET} "
                        f"{CLR_THREAD}[{th_name}]{CLR_RESET} "
                        f"{indent}{CLR_EXC}!! {func_name}() EXCEPTION: {exc_name}: {exc_val}{CLR_RESET}"
                    )
                    sys.stderr.write(colored_msg + "\n")
                else:
                    sys.stderr.write(plain_msg + "\n")

                self._write_raw(plain_msg)

            finally:
                self.tls.in_trace = False

            return self

        return None


def enable_verbose_logging(
    log_file: Optional[Path] = None,
    trace_calls: bool = True,
    project_root: Optional[Path] = None,
    show_returns: bool = True,
    show_exceptions: bool = True,
) -> None:
    """
    Активирует verbose-режим логирования:
    1. Устанавливает корневой логгер Python на уровень DEBUG.
    2. Включает трассировку вызовов всех функций проекта через sys.settrace и threading.settrace.
    3. Выводит лог в консоль и дублирует в log_file (%TEMP%/ytdlp_verbose.log).
    """
    global _VERBOSE_ENABLED, _ACTIVE_TRACER

    if _VERBOSE_ENABLED:
        return

    _VERBOSE_ENABLED = True

    # 1. Повышение уровня стандартного логирования до DEBUG
    root_logger = logging.getLogger()
    root_logger.setLevel(logging.DEBUG)

    for h in root_logger.handlers:
        h.setLevel(logging.DEBUG)

    # 2. Инициализация и подключение системного трассировщика
    if trace_calls:
        target_log_file = log_file or DEFAULT_VERBOSE_LOG
        _ACTIVE_TRACER = FunctionTracer(
            project_root=project_root or PROJECT_ROOT,
            log_file=target_log_file,
            show_returns=show_returns,
            show_exceptions=show_exceptions,
        )
        sys.settrace(_ACTIVE_TRACER)
        threading.settrace(_ACTIVE_TRACER)
        logging.info("[VERBOSE] Режим детального логирования активирован. Все вызовы функций логируются в консоль и %s", target_log_file)


def disable_verbose_logging() -> None:
    """Отключает verbose-режим логирования и трассировщик вызовов."""
    global _VERBOSE_ENABLED, _ACTIVE_TRACER

    if not _VERBOSE_ENABLED:
        return

    _VERBOSE_ENABLED = False
    sys.settrace(None)
    threading.settrace(None)

    if _ACTIVE_TRACER:
        _ACTIVE_TRACER.close()
        _ACTIVE_TRACER = None

    root_logger = logging.getLogger()
    root_logger.setLevel(logging.INFO)
    for h in root_logger.handlers:
        h.setLevel(logging.INFO)

    logging.info("[VERBOSE] Режим детального логирования деактивирован.")


def is_verbose() -> bool:
    """Возвращает True, если verbose-режим в данный момент активен."""
    return _VERBOSE_ENABLED


def check_and_apply_verbose_args(args: Optional[List[str]] = None) -> bool:
    """
    Проверяет наличие флагов --verbose или -v в CLI аргументах или переменных окружения.
    При обнаружении автоматически включает verbose логирование.
    """
    cli_args = args if args is not None else sys.argv[1:]

    # 1. Проверка CLI аргументов
    if "--verbose" in cli_args or "-v" in cli_args:
        enable_verbose_logging()
        return True

    # 2. Проверка переменной окружения
    env_verbose = os.environ.get("VERBOSE", "").strip().lower() or os.environ.get("YTDLP_VERBOSE", "").strip().lower()
    if env_verbose in ("1", "true", "yes", "on"):
        enable_verbose_logging()
        return True

    # 3. Проверка конфигурации
    try:
        from core.config import load_app_config
        cfg = load_app_config()
        if cfg and cfg.get("verbose"):
            enable_verbose_logging()
            return True
    except Exception:
        pass

    return False
