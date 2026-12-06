#ifndef UNICODE
#define UNICODE
#endif
#ifndef _UNICODE
#define _UNICODE
#endif
#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#include <wchar.h>

static int file_exists_w(const wchar_t *path) {
    DWORD attrs = GetFileAttributesW(path);
    return (attrs != INVALID_FILE_ATTRIBUTES) && ((attrs & FILE_ATTRIBUTE_DIRECTORY) == 0);
}

static void strip_motw_w(const wchar_t *path) {
    if (!path || !path[0]) {
        return;
    }
    size_t len = wcslen(path);
    size_t needed = len + 17; /* ":Zone.Identifier" + NUL */
    wchar_t *ads = (wchar_t *)HeapAlloc(GetProcessHeap(), 0, needed * sizeof(wchar_t));
    if (!ads) {
        return;
    }
    wcscpy(ads, path);
    wcscat(ads, L":Zone.Identifier");
    DeleteFileW(ads);
    HeapFree(GetProcessHeap(), 0, ads);
}

static const wchar_t *skip_argv0(const wchar_t *cmd) {
    if (!cmd) {
        return L"";
    }
    const wchar_t *p = cmd;
    while (*p == L' ' || *p == L'\t') {
        p++;
    }
    if (*p == L'"') {
        p++;
        while (*p && *p != L'"') {
            p++;
        }
        if (*p == L'"') {
            p++;
        }
    } else {
        while (*p && *p != L' ' && *p != L'\t') {
            p++;
        }
    }
    while (*p == L' ' || *p == L'\t') {
        p++;
    }
    return p;
}

static void show_error_w(const wchar_t *msg) {
    MessageBoxW(NULL, msg, L"yt-dlp-wrapper", MB_OK | MB_ICONERROR);
}

static void show_win32_error_w(const wchar_t *prefix, DWORD err) {
    wchar_t *sys_msg = NULL;
    FormatMessageW(
        FORMAT_MESSAGE_ALLOCATE_BUFFER | FORMAT_MESSAGE_FROM_SYSTEM | FORMAT_MESSAGE_IGNORE_INSERTS,
        NULL,
        err,
        0,
        (LPWSTR)&sys_msg,
        0,
        NULL
    );

    wchar_t buf[1024];
    if (sys_msg) {
        size_t n = wcslen(sys_msg);
        while (n > 0 && (sys_msg[n - 1] == L'\r' || sys_msg[n - 1] == L'\n' || sys_msg[n - 1] == L' ')) {
            sys_msg[--n] = L'\0';
        }
        _snwprintf(buf, 1024, L"%ls\n\nКод ошибки Windows: %lu\n%ls", prefix, (unsigned long)err, sys_msg);
        LocalFree(sys_msg);
    } else {
        _snwprintf(buf, 1024, L"%ls\n\nКод ошибки Windows: %lu", prefix, (unsigned long)err);
    }
    buf[1023] = L'\0';
    show_error_w(buf);
}

static wchar_t *get_self_path_w(void) {
    DWORD cap = 512;
    for (;;) {
        wchar_t *buf = (wchar_t *)HeapAlloc(GetProcessHeap(), 0, cap * sizeof(wchar_t));
        if (!buf) {
            return NULL;
        }
        DWORD n = GetModuleFileNameW(NULL, buf, cap);
        if (n == 0) {
            HeapFree(GetProcessHeap(), 0, buf);
            return NULL;
        }
        if (n < cap - 1) {
            return buf;
        }
        HeapFree(GetProcessHeap(), 0, buf);
        if (cap >= 32768) {
            return NULL;
        }
        cap *= 2;
    }
}

static wchar_t *join_path_w(const wchar_t *dir, const wchar_t *rel) {
    size_t len = wcslen(dir) + 1 + wcslen(rel) + 1;
    wchar_t *out = (wchar_t *)HeapAlloc(GetProcessHeap(), 0, len * sizeof(wchar_t));
    if (!out) {
        return NULL;
    }
    wcscpy(out, dir);
    wcscat(out, L"\\");
    wcscat(out, rel);
    return out;
}

int WINAPI wWinMain(HINSTANCE hInstance, HINSTANCE hPrevInstance, LPWSTR lpCmdLine, int nCmdShow) {
    (void)hInstance;
    (void)hPrevInstance;
    (void)lpCmdLine;
    (void)nCmdShow;

    wchar_t *exe_path = get_self_path_w();
    if (!exe_path) {
        show_error_w(L"Не удалось определить путь к yt-dlp-wrapper.exe.");
        return 1;
    }

    strip_motw_w(exe_path);

    size_t dir_len = wcslen(exe_path);
    wchar_t *dir = (wchar_t *)HeapAlloc(GetProcessHeap(), 0, (dir_len + 1) * sizeof(wchar_t));
    if (!dir) {
        HeapFree(GetProcessHeap(), 0, exe_path);
        return 1;
    }
    wcscpy(dir, exe_path);
    wchar_t *last_sep = wcsrchr(dir, L'\\');
    if (last_sep) {
        *last_sep = L'\0';
    }

    wchar_t *py_exe = join_path_w(dir, L"runtime\\pythonw.exe");
    wchar_t *main_py = join_path_w(dir, L"main.py");
    if (!py_exe || !main_py) {
        HeapFree(GetProcessHeap(), 0, py_exe);
        HeapFree(GetProcessHeap(), 0, main_py);
        HeapFree(GetProcessHeap(), 0, dir);
        HeapFree(GetProcessHeap(), 0, exe_path);
        return 1;
    }

    if (!file_exists_w(py_exe)) {
        HeapFree(GetProcessHeap(), 0, py_exe);
        py_exe = join_path_w(dir, L"runtime\\python.exe");
    }

    if (!py_exe || !file_exists_w(py_exe) || !file_exists_w(main_py)) {
        show_error_w(
            L"Не найдены файлы runtime\\pythonw.exe или main.py.\n\n"
            L"Похоже, программа запущена прямо из ZIP-архива или распакована не полностью.\n"
            L"Распакуй весь архив в отдельную папку и запусти yt-dlp-wrapper.exe снова."
        );
        HeapFree(GetProcessHeap(), 0, py_exe);
        HeapFree(GetProcessHeap(), 0, main_py);
        HeapFree(GetProcessHeap(), 0, dir);
        HeapFree(GetProcessHeap(), 0, exe_path);
        return 1;
    }

    strip_motw_w(py_exe);
    strip_motw_w(main_py);

    const wchar_t *extra_args = skip_argv0(GetCommandLineW());
    size_t cmd_len = 1 + wcslen(py_exe) + 3 + wcslen(main_py) + 1 + (extra_args[0] ? (1 + wcslen(extra_args)) : 0) + 1;
    wchar_t *cmdline = (wchar_t *)HeapAlloc(GetProcessHeap(), 0, cmd_len * sizeof(wchar_t));
    if (!cmdline) {
        HeapFree(GetProcessHeap(), 0, py_exe);
        HeapFree(GetProcessHeap(), 0, main_py);
        HeapFree(GetProcessHeap(), 0, dir);
        HeapFree(GetProcessHeap(), 0, exe_path);
        return 1;
    }

    wcscpy(cmdline, L"\"");
    wcscat(cmdline, py_exe);
    wcscat(cmdline, L"\" \"");
    wcscat(cmdline, main_py);
    wcscat(cmdline, L"\"");
    if (extra_args[0]) {
        wcscat(cmdline, L" ");
        wcscat(cmdline, extra_args);
    }

    STARTUPINFOW si;
    PROCESS_INFORMATION pi;
    ZeroMemory(&si, sizeof(si));
    ZeroMemory(&pi, sizeof(pi));
    si.cb = sizeof(si);

    BOOL ok = CreateProcessW(
        py_exe,
        cmdline,
        NULL,
        NULL,
        FALSE,
        0,
        NULL,
        dir,
        &si,
        &pi
    );

    if (!ok) {
        DWORD err = GetLastError();
        show_win32_error_w(
            L"Не удалось запустить yt-dlp-wrapper (runtime\\pythonw.exe).\n"
            L"Возможно, файл заблокирован антивирусом или повреждён при распаковке.",
            err
        );
        HeapFree(GetProcessHeap(), 0, cmdline);
        HeapFree(GetProcessHeap(), 0, py_exe);
        HeapFree(GetProcessHeap(), 0, main_py);
        HeapFree(GetProcessHeap(), 0, dir);
        HeapFree(GetProcessHeap(), 0, exe_path);
        return 1;
    }

    CloseHandle(pi.hThread);
    CloseHandle(pi.hProcess);

    HeapFree(GetProcessHeap(), 0, cmdline);
    HeapFree(GetProcessHeap(), 0, py_exe);
    HeapFree(GetProcessHeap(), 0, main_py);
    HeapFree(GetProcessHeap(), 0, dir);
    HeapFree(GetProcessHeap(), 0, exe_path);
    return 0;
}
