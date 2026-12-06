# -*- coding: utf-8 -*-
"""Встроенный движок QuickJS-ng для решения EJS-челленджей YouTube.

Движок quickjs-ng линкуется прямо в процесс Python через нативный пакет
`quickjs` (abi3-колесо, `vendor/py/quickjs/_quickjs.pyd`, ~1 МБ), поэтому:

- не создаётся дочерних процессов и временных `.js`-файлов;
- полностью исключён вызов любых внешних JS-рантаймов в системе;
- решение n-sig/sig идёт внутри процесса Python.
"""
from __future__ import annotations

import threading

_engine = None
_engine_error = None
_version = '0.17.0'

#: Размер стека потока-исполнителя: QuickJS по умолчанию использует ~1 МБ
#: внутреннего лимита, а стек потока Windows по умолчанию меньше — поднимаем.
_STACK_SIZE = 8 * 1024 * 1024
_MEMORY_LIMIT = 256 * 1024 * 1024
_TIME_LIMIT = 20

#: Эмуляция stdout интерпретатора: console.log дописывает перевод строки
#: для формирования итогового JSON-ответа солвера.
_PRELUDE = (
    'var __ejs_out=[];'
    'var console={log:function(x){__ejs_out.push(String(x)+"\\n");}};\n'
)
_EPILOGUE = '\n;__ejs_out.join("");'


def _load_engine():
    """Ленивая загрузка нативного модуля quickjs (с фолбэком на vendor/py)."""
    global _engine, _engine_error, _version
    if _engine is not None or _engine_error is not None:
        return _engine

    try:
        import quickjs
    except Exception as primary_exc:
        try:
            import pathlib
            import sys

            root = pathlib.Path(__file__).resolve().parents[3]
            vendor = root / 'vendor' / 'py'
            if not (vendor / 'quickjs').is_dir():
                raise primary_exc
            if str(vendor) not in sys.path:
                sys.path.insert(0, str(vendor))
            import quickjs
        except Exception as secondary_exc:
            _engine_error = f'{primary_exc}; {secondary_exc}'
            return None

    _engine = quickjs
    try:
        from importlib.metadata import version as _pkg_version

        # версия пакета 0.17.0.2 соответствует тегу движка 0.17.0
        _version = '.'.join(_pkg_version('quickjs-ng').split('.')[:3])
    except Exception:
        _version = '0.17.0'
    return _engine


def is_available() -> bool:
    """True, если нативный движок доступен в текущем процессе."""
    return _load_engine() is not None


def embedded_runtime_info():
    """Возвращает ``JsRuntimeInfo`` для встроенного движка (или None)."""
    if _load_engine() is None:
        return None
    try:
        from ._jsruntime import JsRuntimeInfo, version_tuple

        return JsRuntimeInfo(
            name='quickjs-ng',
            path='<embedded>',
            version=_version,
            version_tuple=version_tuple(_version, lenient=True),
            supported=True,
        )
    except Exception:
        return None


def _eval(engine, code):
    result = {}

    def worker():
        try:
            ctx = engine.Context()
            ctx.set_memory_limit(_MEMORY_LIMIT)
            ctx.set_time_limit(_TIME_LIMIT)
            try:
                ctx.set_max_stack_size(1024 * 1024)
            except Exception:
                pass
            result['value'] = ctx.eval(code)
        except BaseException as exc:  # noqa: BLE001 - пробрасываем в вызывающий поток
            result['error'] = exc

    old_stack = threading.stack_size()
    try:
        threading.stack_size(_STACK_SIZE)
    except Exception:
        pass
    try:
        thread = threading.Thread(target=worker, name='quickjs-ejs', daemon=True)
        thread.start()
    finally:
        try:
            threading.stack_size(old_stack)
        except Exception:
            pass

    thread.join()
    if 'error' in result:
        raise result['error']
    value = result.get('value')
    return value if isinstance(value, str) else ''


def run_js_script(source: str) -> str:
    """Выполняет собранный EJS-скрипт и возвращает его stdout-подобный вывод.

    Выбрасывает RuntimeError, если нативный движок недоступен.
    """
    engine = _load_engine()
    if engine is None:
        raise RuntimeError(
            f'Нативный модуль quickjs-ng недоступен ({_engine_error}). '
            'Использование внешних JS-рантаймов запрещено.'
        )
    return _eval(engine, _PRELUDE + source + _EPILOGUE)
