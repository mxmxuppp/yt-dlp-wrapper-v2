/*
 * ui/wv2host/wv2host.c
 * Minimal zero-.NET native Win32 + Edge WebView2 COM host DLL for yt-dlp-wrapper v2.
 * - Eliminates pywebview / pythonnet / .NET CLR / WinForms / bottle (~750-1200ms & ~30-45MB RAM).
 * - Dynamically loads WebView2Loader.dll (161 KB) and talks directly to WebView2 COM vtables.
 * - Supports virtual host folder mapping (SetVirtualHostNameToFolderMapping), JS bridge via
 *   WebMessageReceived + ExecuteScript, TrySuspend / Resume / MemoryUsageTargetLevel,
 *   stealth offscreen mode + cookie snapshot (for auth/webview_session.py), and modern
 *   IFileOpenDialog / IFileSaveDialog file & folder pickers.
 */

#ifndef UNICODE
#define UNICODE
#endif
#ifndef _UNICODE
#define _UNICODE
#endif
#ifndef COBJMACROS
#define COBJMACROS
#endif
#define WIN32_LEAN_AND_MEAN

#include <windows.h>
#include <objbase.h>
#include <ole2.h>
#include <dwmapi.h>
#include <shobjidl.h>
#include <wchar.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <stdio.h>

#ifdef _MSC_VER
#define WV2_EXPORT __declspec(dllexport)
#else
#define WV2_EXPORT __declspec(dllexport)
#endif

/* Custom messages for thread-safe marshaling to the STA UI thread */
#define WM_WV2_EVAL_JS      (WM_APP + 101)
#define WM_WV2_NAVIGATE     (WM_APP + 102)
#define WM_WV2_SUSPEND      (WM_APP + 103)
#define WM_WV2_RESUME       (WM_APP + 104)
#define WM_WV2_GET_COOKIES  (WM_APP + 105)
#define WM_WV2_DESTROY      (WM_APP + 106)
#define WM_WV2_SHOW         (WM_APP + 107)
#define WM_WV2_HIDE         (WM_APP + 108)
#define WM_WV2_GET_SOURCE   (WM_APP + 109)

#define BANNER_CTRL_ID 4001

/* --- Verified Microsoft WebView2 COM IIDs --- */
static const GUID IID_ICoreWebView2EnvOpts =
    {0x2fde08a8, 0x1e9a, 0x4766, {0x8c, 0x05, 0x95, 0xa9, 0xce, 0xb9, 0xd1, 0xc5}};
static const GUID IID_ICoreWebView2EnvCompleted =
    {0x4e8a3389, 0xc9d8, 0x4bd2, {0xb6, 0xb5, 0x12, 0x4f, 0xee, 0x6c, 0xc1, 0x4d}};
static const GUID IID_ICoreWebView2CtrlCompleted =
    {0x6c4819f3, 0xc9b7, 0x4260, {0x81, 0x27, 0xc9, 0xf5, 0xbd, 0xe7, 0xf6, 0x8c}};
static const GUID IID_ICoreWebView2Controller2_Local =
    {0xc979903e, 0xd4ca, 0x4228, {0x92, 0xeb, 0x47, 0xee, 0x3f, 0xa9, 0x6e, 0xab}};
static const GUID IID_ICoreWebView2_2_Local =
    {0x9e8f0cf8, 0xe670, 0x4b5e, {0xb2, 0xbc, 0x73, 0xe0, 0x61, 0xe3, 0x18, 0x4c}};
static const GUID IID_ICoreWebView2_3_Local =
    {0xa0d6df20, 0x3b92, 0x416d, {0xaa, 0x0c, 0x43, 0x7a, 0x9c, 0x72, 0x78, 0x57}};
static const GUID IID_ICoreWebView2_19_Local =
    {0x6921f954, 0x79b0, 0x437f, {0xa9, 0x97, 0xc8, 0x58, 0x11, 0x89, 0x7c, 0x68}};
static const GUID IID_ICoreWebView2WebMsgHandler =
    {0x57213f19, 0x00e6, 0x49fa, {0x8e, 0x07, 0x89, 0x8e, 0xa0, 0x1e, 0xcb, 0xd2}};
static const GUID IID_ICoreWebView2NavCompletedHandler =
    {0xd33a35bf, 0x1c49, 0x4f98, {0x93, 0xab, 0x00, 0x6e, 0x05, 0x33, 0xfe, 0x1c}};
static const GUID IID_ICoreWebView2TrySuspendHandler =
    {0x00f206a7, 0x9d17, 0x4605, {0x91, 0xf6, 0x4e, 0x8e, 0x4d, 0xe1, 0x92, 0xe3}};
static const GUID IID_ICoreWebView2GetCookiesHandler =
    {0x5a4f5069, 0x5c15, 0x47c3, {0x86, 0x46, 0xf4, 0xde, 0x1c, 0x11, 0x66, 0x70}};

typedef struct {
    BYTE A;
    BYTE R;
    BYTE G;
    BYTE B;
} COREWEBVIEW2_COLOR;

typedef struct {
    INT64 value;
} EventRegistrationToken;

typedef HRESULT (STDAPICALLTYPE *PFN_CreateCoreWebView2EnvironmentWithOptions)(
    LPCWSTR browserExecutableFolder,
    LPCWSTR userDataFolder,
    void *environmentOptions,
    void *environmentCreatedHandler
);

typedef UINT (WINAPI *PFN_GetDpiForWindow)(HWND);
typedef UINT (WINAPI *PFN_GetDpiForSystem)(void);
typedef BOOL (WINAPI *PFN_AdjustWindowRectExForDpi)(LPRECT, DWORD, BOOL, DWORD, UINT);

/* --- Python callback signatures --- */
typedef void (*PFN_OnShown)(intptr_t hwnd, void *userdata);
typedef void (*PFN_OnReady)(uint32_t browser_pid, HRESULT hr, void *userdata);
typedef int  (*PFN_OnClosing)(void *userdata); /* return 1 to allow destroy, 0 to cancel */
typedef void (*PFN_OnWebMessage)(const char *utf8_msg, void *userdata);
typedef void (*PFN_OnNavCompleted)(int is_success, const char *utf8_url, void *userdata);
typedef void (*PFN_OnCookies)(const char *utf8_json, void *userdata);

typedef struct Wv2Config {
    const wchar_t *title;
    const wchar_t *initial_url;
    const wchar_t *virtual_host;
    const wchar_t *virtual_folder;
    const wchar_t *user_data_dir;
    const wchar_t *browser_args;
    const wchar_t *init_script;
    const wchar_t *icon_path;
    const wchar_t *loader_dll_path;
    const wchar_t *banner_text;
    int width;
    int height;
    int min_width;
    int min_height;
    int bg_r;
    int bg_g;
    int bg_b;
    int debug;
    int hidden;
    int stealth;
    int resizable;
    PFN_OnShown on_shown;
    PFN_OnReady on_ready;
    PFN_OnClosing on_closing;
    PFN_OnWebMessage on_web_message;
    PFN_OnNavCompleted on_nav_completed;
    PFN_OnCookies on_cookies;
    void *userdata;
} Wv2Config;

typedef struct PendingScript {
    wchar_t *code;
    struct PendingScript *next;
} PendingScript;

typedef struct Wv2Host {
    HWND hwnd;
    HWND banner_hwnd;
    HBRUSH bg_brush;
    HBRUSH banner_brush;
    HFONT banner_font;
    HICON icon_small;
    HICON icon_big;
    HMODULE loader_mod;
    DWORD ui_thread_id;

    int min_width_dip;
    int min_height_dip;
    int banner_height_px;
    int bg_r;
    int bg_g;
    int bg_b;
    int debug;
    int hidden;
    int stealth;

    wchar_t *initial_url;
    wchar_t *virtual_host;
    wchar_t *virtual_folder;
    wchar_t *user_data_dir;
    wchar_t *browser_args;
    wchar_t *init_script;

    PFN_OnShown on_shown;
    PFN_OnReady on_ready;
    PFN_OnClosing on_closing;
    PFN_OnWebMessage on_web_message;
    PFN_OnNavCompleted on_nav_completed;
    PFN_OnCookies on_cookies;
    void *userdata;

    void *env;          /* ICoreWebView2Environment* */
    void *controller;   /* ICoreWebView2Controller* */
    void *webview;      /* ICoreWebView2* */
    void *webview2;     /* ICoreWebView2_2* */
    void *webview3;     /* ICoreWebView2_3* */
    void *webview19;    /* ICoreWebView2_19* */

    int destroyed;
    int ready;
    PendingScript *pending_head;
    PendingScript *pending_tail;
} Wv2Host;

/* --- Helpers --- */

static wchar_t *dup_wstr(const wchar_t *s) {
    if (!s || !s[0]) return NULL;
    size_t n = wcslen(s) + 1;
    wchar_t *p = (wchar_t *)malloc(n * sizeof(wchar_t));
    if (p) memcpy(p, s, n * sizeof(wchar_t));
    return p;
}

static LPWSTR dup_co_wstr(const wchar_t *s) {
    if (!s) return NULL;
    size_t n = wcslen(s) + 1;
    LPWSTR p = (LPWSTR)CoTaskMemAlloc(n * sizeof(wchar_t));
    if (p) memcpy(p, s, n * sizeof(wchar_t));
    return p;
}

static char *wstr_to_utf8(const wchar_t *ws) {
    if (!ws) {
        char *empty = (char *)malloc(1);
        if (empty) empty[0] = '\0';
        return empty;
    }
    int needed = WideCharToMultiByte(CP_UTF8, 0, ws, -1, NULL, 0, NULL, NULL);
    if (needed <= 0) {
        char *empty = (char *)malloc(1);
        if (empty) empty[0] = '\0';
        return empty;
    }
    char *buf = (char *)malloc((size_t)needed);
    if (buf) {
        WideCharToMultiByte(CP_UTF8, 0, ws, -1, buf, needed, NULL, NULL);
    }
    return buf;
}

static UINT get_window_dpi(HWND hwnd) {
    HMODULE u32 = GetModuleHandleW(L"user32.dll");
    if (u32) {
        if (hwnd) {
            PFN_GetDpiForWindow fn = (PFN_GetDpiForWindow)(void *)GetProcAddress(u32, "GetDpiForWindow");
            if (fn) {
                UINT d = fn(hwnd);
                if (d >= 96) return d;
            }
        }
        PFN_GetDpiForSystem fns = (PFN_GetDpiForSystem)(void *)GetProcAddress(u32, "GetDpiForSystem");
        if (fns) {
            UINT d = fns();
            if (d >= 96) return d;
        }
    }
    return 96;
}

static int scale_dip(int dip, UINT dpi) {
    return (int)((dip * (int)dpi + 48) / 96);
}

static void com_release(void **pp) {
    if (pp && *pp) {
        IUnknown *u = (IUnknown *)(*pp);
        *pp = NULL;
        u->lpVtbl->Release(u);
    }
}

/* --- COM vtable call helpers (verified slot indices) --- */

static HRESULT wv_qi(void *obj, const GUID *iid, void **out) {
    IUnknown *u = (IUnknown *)obj;
    return u->lpVtbl->QueryInterface(u, iid, out);
}

/* ICoreWebView2Environment */
static HRESULT env_create_controller(void *env, HWND hwnd, void *handler) {
    void **vt = *(void ***)env;
    typedef HRESULT (STDMETHODCALLTYPE *Fn)(void *, HWND, void *);
    return ((Fn)vt[3])(env, hwnd, handler);
}

/* ICoreWebView2Controller */
static HRESULT ctrl_put_is_visible(void *ctrl, BOOL vis) {
    void **vt = *(void ***)ctrl;
    typedef HRESULT (STDMETHODCALLTYPE *Fn)(void *, BOOL);
    return ((Fn)vt[4])(ctrl, vis);
}
static HRESULT ctrl_put_bounds(void *ctrl, RECT rc) {
    void **vt = *(void ***)ctrl;
    typedef HRESULT (STDMETHODCALLTYPE *Fn)(void *, RECT);
    return ((Fn)vt[6])(ctrl, rc);
}
static HRESULT ctrl_move_focus(void *ctrl, int reason) {
    void **vt = *(void ***)ctrl;
    typedef HRESULT (STDMETHODCALLTYPE *Fn)(void *, int);
    return ((Fn)vt[12])(ctrl, reason);
}
static HRESULT ctrl_notify_pos_changed(void *ctrl) {
    void **vt = *(void ***)ctrl;
    typedef HRESULT (STDMETHODCALLTYPE *Fn)(void *);
    return ((Fn)vt[23])(ctrl);
}
static HRESULT ctrl_close(void *ctrl) {
    void **vt = *(void ***)ctrl;
    typedef HRESULT (STDMETHODCALLTYPE *Fn)(void *);
    return ((Fn)vt[24])(ctrl);
}
static HRESULT ctrl_get_core(void *ctrl, void **out_wv) {
    void **vt = *(void ***)ctrl;
    typedef HRESULT (STDMETHODCALLTYPE *Fn)(void *, void **);
    return ((Fn)vt[25])(ctrl, out_wv);
}
/* ICoreWebView2Controller2 */
static HRESULT ctrl2_put_default_bg(void *ctrl2, COREWEBVIEW2_COLOR color) {
    void **vt = *(void ***)ctrl2;
    typedef HRESULT (STDMETHODCALLTYPE *Fn)(void *, COREWEBVIEW2_COLOR);
    return ((Fn)vt[27])(ctrl2, color);
}

/* ICoreWebView2 */
static HRESULT wv_get_settings(void *wv, void **out_settings) {
    void **vt = *(void ***)wv;
    typedef HRESULT (STDMETHODCALLTYPE *Fn)(void *, void **);
    return ((Fn)vt[3])(wv, out_settings);
}
static HRESULT wv_get_source(void *wv, LPWSTR *out_uri) {
    void **vt = *(void ***)wv;
    typedef HRESULT (STDMETHODCALLTYPE *Fn)(void *, LPWSTR *);
    return ((Fn)vt[4])(wv, out_uri);
}
static HRESULT wv_navigate(void *wv, LPCWSTR uri) {
    void **vt = *(void ***)wv;
    typedef HRESULT (STDMETHODCALLTYPE *Fn)(void *, LPCWSTR);
    return ((Fn)vt[5])(wv, uri);
}
static HRESULT wv_add_nav_completed(void *wv, void *handler, EventRegistrationToken *tok) {
    void **vt = *(void ***)wv;
    typedef HRESULT (STDMETHODCALLTYPE *Fn)(void *, void *, EventRegistrationToken *);
    return ((Fn)vt[15])(wv, handler, tok);
}
static HRESULT wv_add_init_script(void *wv, LPCWSTR js, void *handler) {
    void **vt = *(void ***)wv;
    typedef HRESULT (STDMETHODCALLTYPE *Fn)(void *, LPCWSTR, void *);
    return ((Fn)vt[27])(wv, js, handler);
}
static HRESULT wv_execute_script(void *wv, LPCWSTR js, void *handler) {
    void **vt = *(void ***)wv;
    typedef HRESULT (STDMETHODCALLTYPE *Fn)(void *, LPCWSTR, void *);
    return ((Fn)vt[29])(wv, js, handler);
}
static HRESULT wv_add_web_msg(void *wv, void *handler, EventRegistrationToken *tok) {
    void **vt = *(void ***)wv;
    typedef HRESULT (STDMETHODCALLTYPE *Fn)(void *, void *, EventRegistrationToken *);
    return ((Fn)vt[34])(wv, handler, tok);
}
static HRESULT wv_get_browser_pid(void *wv, UINT32 *pid) {
    void **vt = *(void ***)wv;
    typedef HRESULT (STDMETHODCALLTYPE *Fn)(void *, UINT32 *);
    return ((Fn)vt[37])(wv, pid);
}

/* ICoreWebView2_2 */
static HRESULT wv2_get_cookie_manager(void *wv2, void **out_cm) {
    void **vt = *(void ***)wv2;
    typedef HRESULT (STDMETHODCALLTYPE *Fn)(void *, void **);
    return ((Fn)vt[66])(wv2, out_cm);
}

/* ICoreWebView2_3 */
static HRESULT wv3_try_suspend(void *wv3, void *handler) {
    void **vt = *(void ***)wv3;
    typedef HRESULT (STDMETHODCALLTYPE *Fn)(void *, void *);
    return ((Fn)vt[68])(wv3, handler);
}
static HRESULT wv3_resume(void *wv3) {
    void **vt = *(void ***)wv3;
    typedef HRESULT (STDMETHODCALLTYPE *Fn)(void *);
    return ((Fn)vt[69])(wv3);
}
static HRESULT wv3_get_is_suspended(void *wv3, BOOL *out_susp) {
    void **vt = *(void ***)wv3;
    typedef HRESULT (STDMETHODCALLTYPE *Fn)(void *, BOOL *);
    return ((Fn)vt[70])(wv3, out_susp);
}
static HRESULT wv3_set_virtual_host(void *wv3, LPCWSTR host, LPCWSTR folder, int access_kind) {
    void **vt = *(void ***)wv3;
    typedef HRESULT (STDMETHODCALLTYPE *Fn)(void *, LPCWSTR, LPCWSTR, int);
    return ((Fn)vt[71])(wv3, host, folder, access_kind);
}

/* ICoreWebView2_19 */
static HRESULT wv19_put_memory_target(void *wv19, int level) {
    void **vt = *(void ***)wv19;
    typedef HRESULT (STDMETHODCALLTYPE *Fn)(void *, int);
    return ((Fn)vt[120])(wv19, level);
}

/* ICoreWebView2Settings */
static void settings_put_bool(void *settings, int slot, BOOL val) {
    void **vt = *(void ***)settings;
    typedef HRESULT (STDMETHODCALLTYPE *Fn)(void *, BOOL);
    ((Fn)vt[slot])(settings, val);
}

/* ICoreWebView2WebMessageReceivedEventArgs */
static HRESULT msg_try_get_string(void *args, LPWSTR *out_str) {
    void **vt = *(void ***)args;
    typedef HRESULT (STDMETHODCALLTYPE *Fn)(void *, LPWSTR *);
    return ((Fn)vt[5])(args, out_str);
}
static HRESULT msg_get_json(void *args, LPWSTR *out_json) {
    void **vt = *(void ***)args;
    typedef HRESULT (STDMETHODCALLTYPE *Fn)(void *, LPWSTR *);
    return ((Fn)vt[4])(args, out_json);
}

/* ICoreWebView2NavigationCompletedEventArgs */
static HRESULT nav_get_is_success(void *args, BOOL *out_ok) {
    void **vt = *(void ***)args;
    typedef HRESULT (STDMETHODCALLTYPE *Fn)(void *, BOOL *);
    return ((Fn)vt[3])(args, out_ok);
}

/* ICoreWebView2CookieManager / CookieList / Cookie */
static HRESULT cm_get_cookies(void *cm, LPCWSTR uri, void *handler) {
    void **vt = *(void ***)cm;
    typedef HRESULT (STDMETHODCALLTYPE *Fn)(void *, LPCWSTR, void *);
    return ((Fn)vt[5])(cm, uri, handler);
}
static HRESULT cl_get_count(void *cl, UINT *out_cnt) {
    void **vt = *(void ***)cl;
    typedef HRESULT (STDMETHODCALLTYPE *Fn)(void *, UINT *);
    return ((Fn)vt[3])(cl, out_cnt);
}
static HRESULT cl_get_at(void *cl, UINT idx, void **out_cookie) {
    void **vt = *(void ***)cl;
    typedef HRESULT (STDMETHODCALLTYPE *Fn)(void *, UINT, void **);
    return ((Fn)vt[4])(cl, idx, out_cookie);
}
static HRESULT cookie_get_str(void *ck, int slot, LPWSTR *out_s) {
    void **vt = *(void ***)ck;
    typedef HRESULT (STDMETHODCALLTYPE *Fn)(void *, LPWSTR *);
    return ((Fn)vt[slot])(ck, out_s);
}
static HRESULT cookie_get_double(void *ck, int slot, double *out_v) {
    void **vt = *(void ***)ck;
    typedef HRESULT (STDMETHODCALLTYPE *Fn)(void *, double *);
    return ((Fn)vt[slot])(ck, out_v);
}
static HRESULT cookie_get_bool(void *ck, int slot, BOOL *out_v) {
    void **vt = *(void ***)ck;
    typedef HRESULT (STDMETHODCALLTYPE *Fn)(void *, BOOL *);
    return ((Fn)vt[slot])(ck, out_v);
}

/* --- Dynamic UTF-8 JSON builder for cookies --- */
typedef struct StrBuf {
    char *data;
    size_t len;
    size_t cap;
} StrBuf;

static void sb_reserve(StrBuf *sb, size_t extra) {
    if (sb->len + extra + 1 <= sb->cap) return;
    size_t ncap = sb->cap ? sb->cap * 2 : 1024;
    while (ncap < sb->len + extra + 1) ncap *= 2;
    char *nd = (char *)realloc(sb->data, ncap);
    if (!nd) return;
    sb->data = nd;
    sb->cap = ncap;
}

static void sb_append(StrBuf *sb, const char *s) {
    size_t n = strlen(s);
    sb_reserve(sb, n);
    if (!sb->data) return;
    memcpy(sb->data + sb->len, s, n);
    sb->len += n;
    sb->data[sb->len] = '\0';
}

static void sb_append_json_str(StrBuf *sb, const char *s) {
    sb_append(sb, "\"");
    if (s) {
        for (const unsigned char *p = (const unsigned char *)s; *p; ++p) {
            unsigned char c = *p;
            if (c == '"') sb_append(sb, "\\\"");
            else if (c == '\\') sb_append(sb, "\\\\");
            else if (c == '\b') sb_append(sb, "\\b");
            else if (c == '\f') sb_append(sb, "\\f");
            else if (c == '\n') sb_append(sb, "\\n");
            else if (c == '\r') sb_append(sb, "\\r");
            else if (c == '\t') sb_append(sb, "\\t");
            else if (c < 0x20) {
                char esc[8];
                snprintf(esc, sizeof(esc), "\\u%04x", (unsigned int)c);
                sb_append(sb, esc);
            } else {
                sb_reserve(sb, 1);
                if (sb->data) {
                    sb->data[sb->len++] = (char)c;
                    sb->data[sb->len] = '\0';
                }
            }
        }
    }
    sb_append(sb, "\"");
}

/* --- COM ICoreWebView2EnvironmentOptions implementation --- */
typedef struct EnvOptionsObj {
    void **lpVtbl;
    LONG ref_count;
    wchar_t *browser_args;
} EnvOptionsObj;

static HRESULT STDMETHODCALLTYPE envopts_qi(void *self_p, REFIID riid, void **ppv) {
    if (!ppv) return E_POINTER;
    if (IsEqualIID(riid, &IID_IUnknown) || IsEqualIID(riid, &IID_ICoreWebView2EnvOpts)) {
        *ppv = self_p;
        EnvOptionsObj *self = (EnvOptionsObj *)self_p;
        InterlockedIncrement(&self->ref_count);
        return S_OK;
    }
    *ppv = NULL;
    return E_NOINTERFACE;
}
static ULONG STDMETHODCALLTYPE envopts_addref(void *self_p) {
    EnvOptionsObj *self = (EnvOptionsObj *)self_p;
    return (ULONG)InterlockedIncrement(&self->ref_count);
}
static ULONG STDMETHODCALLTYPE envopts_release(void *self_p) {
    EnvOptionsObj *self = (EnvOptionsObj *)self_p;
    ULONG c = (ULONG)InterlockedDecrement(&self->ref_count);
    if (c == 0) {
        free(self->browser_args);
        free(self);
    }
    return c;
}
static HRESULT STDMETHODCALLTYPE envopts_get_args(void *self_p, LPWSTR *val) {
    EnvOptionsObj *self = (EnvOptionsObj *)self_p;
    if (!val) return E_POINTER;
    *val = self->browser_args ? dup_co_wstr(self->browser_args) : NULL;
    return S_OK;
}
static HRESULT STDMETHODCALLTYPE envopts_put_args(void *self_p, LPCWSTR val) {
    EnvOptionsObj *self = (EnvOptionsObj *)self_p;
    free(self->browser_args);
    self->browser_args = dup_wstr(val);
    return S_OK;
}
static HRESULT STDMETHODCALLTYPE envopts_get_lang(void *self_p, LPWSTR *val) {
    (void)self_p;
    if (!val) return E_POINTER;
    *val = NULL;
    return S_OK;
}
static HRESULT STDMETHODCALLTYPE envopts_put_lang(void *self_p, LPCWSTR val) {
    (void)self_p; (void)val;
    return S_OK;
}
static HRESULT STDMETHODCALLTYPE envopts_get_ver(void *self_p, LPWSTR *val) {
    (void)self_p;
    if (!val) return E_POINTER;
    *val = dup_co_wstr(L"100.0.1185.39");
    return S_OK;
}
static HRESULT STDMETHODCALLTYPE envopts_put_ver(void *self_p, LPCWSTR val) {
    (void)self_p; (void)val;
    return S_OK;
}
static HRESULT STDMETHODCALLTYPE envopts_get_sso(void *self_p, BOOL *allow) {
    (void)self_p;
    if (!allow) return E_POINTER;
    *allow = FALSE;
    return S_OK;
}
static HRESULT STDMETHODCALLTYPE envopts_put_sso(void *self_p, BOOL allow) {
    (void)self_p; (void)allow;
    return S_OK;
}

static void *g_envopts_vtbl[] = {
    (void *)envopts_qi,
    (void *)envopts_addref,
    (void *)envopts_release,
    (void *)envopts_get_args,
    (void *)envopts_put_args,
    (void *)envopts_get_lang,
    (void *)envopts_put_lang,
    (void *)envopts_get_ver,
    (void *)envopts_put_ver,
    (void *)envopts_get_sso,
    (void *)envopts_put_sso,
};

static EnvOptionsObj *create_env_options(const wchar_t *args) {
    EnvOptionsObj *o = (EnvOptionsObj *)calloc(1, sizeof(EnvOptionsObj));
    if (!o) return NULL;
    o->lpVtbl = g_envopts_vtbl;
    o->ref_count = 1;
    o->browser_args = dup_wstr(args);
    return o;
}

/* --- Generic single-Invoke COM callback object --- */
typedef struct ComHandler {
    void **lpVtbl;
    LONG ref_count;
    const GUID *iid;
    Wv2Host *host;
} ComHandler;

static HRESULT STDMETHODCALLTYPE handler_qi(void *self_p, REFIID riid, void **ppv) {
    ComHandler *self = (ComHandler *)self_p;
    if (!ppv) return E_POINTER;
    if (IsEqualIID(riid, &IID_IUnknown) || IsEqualIID(riid, self->iid)) {
        *ppv = self_p;
        InterlockedIncrement(&self->ref_count);
        return S_OK;
    }
    *ppv = NULL;
    return E_NOINTERFACE;
}
static ULONG STDMETHODCALLTYPE handler_addref(void *self_p) {
    ComHandler *self = (ComHandler *)self_p;
    return (ULONG)InterlockedIncrement(&self->ref_count);
}
static ULONG STDMETHODCALLTYPE handler_release(void *self_p) {
    ComHandler *self = (ComHandler *)self_p;
    ULONG c = (ULONG)InterlockedDecrement(&self->ref_count);
    if (c == 0) {
        free(self);
    }
    return c;
}

static ComHandler *create_handler(void **vtbl, const GUID *iid, Wv2Host *host) {
    ComHandler *h = (ComHandler *)calloc(1, sizeof(ComHandler));
    if (!h) return NULL;
    h->lpVtbl = vtbl;
    h->ref_count = 1;
    h->iid = iid;
    h->host = host;
    return h;
}

/* --- Forward declarations --- */
static void update_webview_bounds(Wv2Host *host);
static void flush_pending_scripts(Wv2Host *host);

/* --- WebMessageReceived Handler --- */
static HRESULT STDMETHODCALLTYPE on_web_message_invoke(void *self_p, void *sender, void *args) {
    (void)sender;
    ComHandler *self = (ComHandler *)self_p;
    Wv2Host *host = self->host;
    if (!host || host->destroyed || !host->on_web_message) return S_OK;

    LPWSTR wmsg = NULL;
    HRESULT hr = msg_try_get_string(args, &wmsg);
    if (FAILED(hr) || !wmsg) {
        if (wmsg) CoTaskMemFree(wmsg);
        wmsg = NULL;
        hr = msg_get_json(args, &wmsg);
    }
    if (SUCCEEDED(hr) && wmsg) {
        char *utf8 = wstr_to_utf8(wmsg);
        CoTaskMemFree(wmsg);
        if (utf8) {
            host->on_web_message(utf8, host->userdata);
            free(utf8);
        }
    }
    return S_OK;
}
static void *g_webmsg_vtbl[] = {
    (void *)handler_qi, (void *)handler_addref, (void *)handler_release, (void *)on_web_message_invoke
};

/* --- NavigationCompleted Handler --- */
static HRESULT STDMETHODCALLTYPE on_nav_completed_invoke(void *self_p, void *sender, void *args) {
    ComHandler *self = (ComHandler *)self_p;
    Wv2Host *host = self->host;
    if (!host || host->destroyed || !host->on_nav_completed) return S_OK;

    BOOL is_ok = FALSE;
    nav_get_is_success(args, &is_ok);
    LPWSTR wurl = NULL;
    if (sender) {
        wv_get_source(sender, &wurl);
    }
    char *utf8 = wstr_to_utf8(wurl);
    if (wurl) CoTaskMemFree(wurl);
    if (utf8) {
        host->on_nav_completed(is_ok ? 1 : 0, utf8, host->userdata);
        free(utf8);
    }
    return S_OK;
}
static void *g_navcomp_vtbl[] = {
    (void *)handler_qi, (void *)handler_addref, (void *)handler_release, (void *)on_nav_completed_invoke
};

/* --- TrySuspend Handler --- */
static HRESULT STDMETHODCALLTYPE on_try_suspend_invoke(void *self_p, HRESULT hr, BOOL is_ok) {
    (void)self_p; (void)hr; (void)is_ok;
    return S_OK;
}
static void *g_suspend_vtbl[] = {
    (void *)handler_qi, (void *)handler_addref, (void *)handler_release, (void *)on_try_suspend_invoke
};

/* --- GetCookies Handler --- */
static HRESULT STDMETHODCALLTYPE on_get_cookies_invoke(void *self_p, HRESULT hr, void *cookie_list) {
    ComHandler *self = (ComHandler *)self_p;
    Wv2Host *host = self->host;
    if (!host || host->destroyed || !host->on_cookies) return S_OK;

    StrBuf sb = {0};
    sb_append(&sb, "[");
    if (SUCCEEDED(hr) && cookie_list) {
        UINT count = 0;
        if (SUCCEEDED(cl_get_count(cookie_list, &count))) {
            for (UINT i = 0; i < count; ++i) {
                void *ck = NULL;
                if (FAILED(cl_get_at(cookie_list, i, &ck)) || !ck) continue;
                if (i > 0) sb_append(&sb, ",");

                LPWSTR w_name = NULL, w_val = NULL, w_dom = NULL, w_path = NULL;
                double expires = -1.0;
                BOOL is_secure = FALSE;
                BOOL is_session = TRUE;

                cookie_get_str(ck, 3, &w_name);
                cookie_get_str(ck, 4, &w_val);
                cookie_get_str(ck, 6, &w_dom);
                cookie_get_str(ck, 7, &w_path);
                cookie_get_double(ck, 8, &expires);
                cookie_get_bool(ck, 14, &is_secure);
                cookie_get_bool(ck, 16, &is_session);

                char *s_name = wstr_to_utf8(w_name);
                char *s_val = wstr_to_utf8(w_val);
                char *s_dom = wstr_to_utf8(w_dom);
                char *s_path = wstr_to_utf8(w_path ? w_path : L"/");

                if (w_name) CoTaskMemFree(w_name);
                if (w_val) CoTaskMemFree(w_val);
                if (w_dom) CoTaskMemFree(w_dom);
                if (w_path) CoTaskMemFree(w_path);

                long long exp_i = (!is_session && expires > 0.0) ? (long long)expires : -1LL;
                char tail[96];
                snprintf(tail, sizeof(tail), ",\"expires\":%lld,\"secure\":%s}",
                         exp_i, is_secure ? "true" : "false");

                sb_append(&sb, "{\"domain\":");
                sb_append_json_str(&sb, s_dom);
                sb_append(&sb, ",\"name\":");
                sb_append_json_str(&sb, s_name);
                sb_append(&sb, ",\"value\":");
                sb_append_json_str(&sb, s_val);
                sb_append(&sb, ",\"path\":");
                sb_append_json_str(&sb, s_path);
                sb_append(&sb, tail);

                free(s_name);
                free(s_val);
                free(s_dom);
                free(s_path);
                com_release(&ck);
            }
        }
    }
    sb_append(&sb, "]");
    host->on_cookies(sb.data ? sb.data : "[]", host->userdata);
    free(sb.data);
    return S_OK;
}
static void *g_cookies_vtbl[] = {
    (void *)handler_qi, (void *)handler_addref, (void *)handler_release, (void *)on_get_cookies_invoke
};

/* --- ControllerCompleted Handler --- */
static HRESULT STDMETHODCALLTYPE on_ctrl_completed_invoke(void *self_p, HRESULT hr, void *controller) {
    ComHandler *self = (ComHandler *)self_p;
    Wv2Host *host = self->host;
    if (!host || host->destroyed) return S_OK;

    if (FAILED(hr) || !controller) {
        if (host->on_ready) host->on_ready(0, FAILED(hr) ? hr : E_FAIL, host->userdata);
        return S_OK;
    }

    ((IUnknown *)controller)->lpVtbl->AddRef((IUnknown *)controller);
    host->controller = controller;

    /* Set solid dark background on controller BEFORE first paint */
    void *ctrl2 = NULL;
    if (SUCCEEDED(wv_qi(controller, &IID_ICoreWebView2Controller2_Local, &ctrl2)) && ctrl2) {
        COREWEBVIEW2_COLOR bg = {255, (BYTE)host->bg_r, (BYTE)host->bg_g, (BYTE)host->bg_b};
        ctrl2_put_default_bg(ctrl2, bg);
        com_release(&ctrl2);
    }

    void *wv = NULL;
    if (FAILED(ctrl_get_core(controller, &wv)) || !wv) {
        if (host->on_ready) host->on_ready(0, E_FAIL, host->userdata);
        return S_OK;
    }
    host->webview = wv;

    wv_qi(wv, &IID_ICoreWebView2_2_Local, &host->webview2);
    wv_qi(wv, &IID_ICoreWebView2_3_Local, &host->webview3);
    wv_qi(wv, &IID_ICoreWebView2_19_Local, &host->webview19);

    /* Configure settings */
    void *settings = NULL;
    if (SUCCEEDED(wv_get_settings(wv, &settings)) && settings) {
        settings_put_bool(settings, 4, TRUE);                           /* IsScriptEnabled */
        settings_put_bool(settings, 6, TRUE);                           /* IsWebMessageEnabled */
        settings_put_bool(settings, 8, TRUE);                           /* AreDefaultScriptDialogsEnabled */
        settings_put_bool(settings, 10, FALSE);                         /* IsStatusBarEnabled */
        settings_put_bool(settings, 12, host->debug ? TRUE : FALSE);    /* AreDevToolsEnabled */
        settings_put_bool(settings, 14, host->debug ? TRUE : FALSE);    /* AreDefaultContextMenusEnabled */
        settings_put_bool(settings, 18, FALSE);                         /* IsZoomControlEnabled */
        com_release(&settings);
    }

    update_webview_bounds(host);
    ctrl_put_is_visible(controller, host->stealth ? FALSE : TRUE);

    /* Register WebMessageReceived */
    if (host->on_web_message) {
        ComHandler *mh = create_handler(g_webmsg_vtbl, &IID_ICoreWebView2WebMsgHandler, host);
        if (mh) {
            EventRegistrationToken tok = {0};
            wv_add_web_msg(wv, mh, &tok);
            handler_release(mh);
        }
    }

    /* Register NavigationCompleted */
    if (host->on_nav_completed) {
        ComHandler *nh = create_handler(g_navcomp_vtbl, &IID_ICoreWebView2NavCompletedHandler, host);
        if (nh) {
            EventRegistrationToken tok = {0};
            wv_add_nav_completed(wv, nh, &tok);
            handler_release(nh);
        }
    }

    /* Map virtual host to local assets folder (zero HTTP server!) */
    if (host->webview3 && host->virtual_host && host->virtual_folder) {
        wv3_set_virtual_host(host->webview3, host->virtual_host, host->virtual_folder, 1 /* ALLOW */);
    }

    /* Inject init script before navigation */
    if (host->init_script && host->init_script[0]) {
        wv_add_init_script(wv, host->init_script, NULL);
    }

    /* Navigate to initial URL */
    if (host->initial_url && host->initial_url[0]) {
        wv_navigate(wv, host->initial_url);
    }

    host->ready = 1;
    flush_pending_scripts(host);

    if (!host->stealth && !host->hidden && GetForegroundWindow() == host->hwnd) {
        ctrl_move_focus(controller, 0 /* PROGRAMMATIC */);
    }

    UINT32 bpid = 0;
    wv_get_browser_pid(wv, &bpid);
    if (host->on_ready) {
        host->on_ready(bpid, S_OK, host->userdata);
    }
    return S_OK;
}
static void *g_ctrlcomp_vtbl[] = {
    (void *)handler_qi, (void *)handler_addref, (void *)handler_release, (void *)on_ctrl_completed_invoke
};

/* --- EnvironmentCompleted Handler --- */
static HRESULT STDMETHODCALLTYPE on_env_completed_invoke(void *self_p, HRESULT hr, void *env) {
    ComHandler *self = (ComHandler *)self_p;
    Wv2Host *host = self->host;
    if (!host || host->destroyed) return S_OK;

    if (FAILED(hr) || !env) {
        if (host->on_ready) host->on_ready(0, FAILED(hr) ? hr : E_FAIL, host->userdata);
        return S_OK;
    }

    ((IUnknown *)env)->lpVtbl->AddRef((IUnknown *)env);
    host->env = env;

    ComHandler *ch = create_handler(g_ctrlcomp_vtbl, &IID_ICoreWebView2CtrlCompleted, host);
    if (!ch) return S_OK;
    HRESULT chr = env_create_controller(env, host->hwnd, ch);
    handler_release(ch);
    if (FAILED(chr) && host->on_ready) {
        host->on_ready(0, chr, host->userdata);
    }
    return S_OK;
}
static void *g_envcomp_vtbl[] = {
    (void *)handler_qi, (void *)handler_addref, (void *)handler_release, (void *)on_env_completed_invoke
};

/* --- Layout & script queue --- */
static void update_webview_bounds(Wv2Host *host) {
    if (!host || !host->hwnd) return;
    RECT rc;
    GetClientRect(host->hwnd, &rc);
    if (host->banner_hwnd) {
        MoveWindow(host->banner_hwnd, 0, 0, rc.right - rc.left, host->banner_height_px, TRUE);
        rc.top += host->banner_height_px;
        if (rc.top > rc.bottom) rc.top = rc.bottom;
    }
    if (host->controller) {
        ctrl_put_bounds(host->controller, rc);
    }
}

static void flush_pending_scripts(Wv2Host *host) {
    PendingScript *cur = host->pending_head;
    host->pending_head = NULL;
    host->pending_tail = NULL;
    while (cur) {
        PendingScript *next = cur->next;
        if (host->webview && !host->destroyed && cur->code) {
            wv_execute_script(host->webview, cur->code, NULL);
        }
        free(cur->code);
        free(cur);
        cur = next;
    }
}

static void apply_dark_chrome(HWND hwnd, int r, int g, int b) {
    BOOL dark = TRUE;
    DwmSetWindowAttribute(hwnd, 20 /* DWMWA_USE_IMMERSIVE_DARK_MODE */, &dark, sizeof(dark));
    COLORREF cap = RGB(r, g, b);
    DwmSetWindowAttribute(hwnd, 35 /* DWMWA_CAPTION_COLOR */, &cap, sizeof(cap));
    COLORREF txt = RGB(255, 255, 255);
    DwmSetWindowAttribute(hwnd, 36 /* DWMWA_TEXT_COLOR */, &txt, sizeof(txt));
    COLORREF brd = RGB(43, 43, 43);
    DwmSetWindowAttribute(hwnd, 34 /* DWMWA_BORDER_COLOR */, &brd, sizeof(brd));
}

/* --- Win32 Window Procedure --- */
static LRESULT CALLBACK wv2_wndproc(HWND hwnd, UINT msg, WPARAM wp, LPARAM lp) {
    Wv2Host *host = (Wv2Host *)GetWindowLongPtrW(hwnd, GWLP_USERDATA);

    if (msg == WM_NCCREATE) {
        CREATESTRUCTW *cs = (CREATESTRUCTW *)lp;
        SetWindowLongPtrW(hwnd, GWLP_USERDATA, (LONG_PTR)cs->lpCreateParams);
        return DefWindowProcW(hwnd, msg, wp, lp);
    }

    if (!host) {
        return DefWindowProcW(hwnd, msg, wp, lp);
    }

    switch (msg) {
    case WM_ERASEBKGND: {
        HDC hdc = (HDC)wp;
        RECT rc;
        GetClientRect(hwnd, &rc);
        FillRect(hdc, &rc, host->bg_brush);
        return 1;
    }
    case WM_CTLCOLORSTATIC: {
        if (host->banner_hwnd && (HWND)lp == host->banner_hwnd) {
            HDC hdc = (HDC)wp;
            SetTextColor(hdc, RGB(175, 215, 225));
            SetBkColor(hdc, RGB(18, 22, 26));
            return (LRESULT)host->banner_brush;
        }
        break;
    }
    case WM_GETMINMAXINFO: {
        if (!host->stealth && (host->min_width_dip > 0 || host->min_height_dip > 0)) {
            MINMAXINFO *mmi = (MINMAXINFO *)lp;
            UINT dpi = get_window_dpi(hwnd);
            DWORD style = (DWORD)GetWindowLongW(hwnd, GWL_STYLE);
            DWORD exstyle = (DWORD)GetWindowLongW(hwnd, GWL_EXSTYLE);
            RECT r = {0, 0, scale_dip(host->min_width_dip, dpi), scale_dip(host->min_height_dip, dpi)};
            HMODULE u32 = GetModuleHandleW(L"user32.dll");
            PFN_AdjustWindowRectExForDpi adj_dpi = u32
                ? (PFN_AdjustWindowRectExForDpi)(void *)GetProcAddress(u32, "AdjustWindowRectExForDpi")
                : NULL;
            if (adj_dpi) adj_dpi(&r, style, FALSE, exstyle, dpi);
            else AdjustWindowRectEx(&r, style, FALSE, exstyle);
            mmi->ptMinTrackSize.x = r.right - r.left;
            mmi->ptMinTrackSize.y = r.bottom - r.top;
            return 0;
        }
        break;
    }
    case WM_SIZE: {
        update_webview_bounds(host);
        return 0;
    }
    case WM_MOVE:
    case WM_MOVING: {
        if (host->controller) {
            ctrl_notify_pos_changed(host->controller);
        }
        break;
    }
    case WM_ACTIVATE: {
        if (LOWORD(wp) != WA_INACTIVE && host->controller && !host->stealth) {
            ctrl_move_focus(host->controller, 0);
        }
        break;
    }
    case WM_CLOSE: {
        if (host->on_closing) {
            int allow = host->on_closing(host->userdata);
            if (!allow) {
                return 0;
            }
        }
        DestroyWindow(hwnd);
        return 0;
    }
    case WM_DESTROY: {
        host->destroyed = 1;
        flush_pending_scripts(host);
        if (host->controller) {
            ctrl_close(host->controller);
        }
        com_release(&host->webview19);
        com_release(&host->webview3);
        com_release(&host->webview2);
        com_release(&host->webview);
        com_release(&host->controller);
        com_release(&host->env);
        PostQuitMessage(0);
        return 0;
    }
    case WM_WV2_EVAL_JS: {
        wchar_t *code = (wchar_t *)lp;
        if (code) {
            if (host->ready && host->webview && !host->destroyed) {
                wv_execute_script(host->webview, code, NULL);
                free(code);
            } else if (!host->destroyed) {
                PendingScript *node = (PendingScript *)calloc(1, sizeof(PendingScript));
                if (node) {
                    node->code = code;
                    if (host->pending_tail) host->pending_tail->next = node;
                    else host->pending_head = node;
                    host->pending_tail = node;
                } else {
                    free(code);
                }
            } else {
                free(code);
            }
        }
        return 0;
    }
    case WM_WV2_NAVIGATE: {
        wchar_t *url = (wchar_t *)lp;
        if (url) {
            if (host->webview && !host->destroyed) {
                wv_navigate(host->webview, url);
            }
            free(url);
        }
        return 0;
    }
    case WM_WV2_SUSPEND: {
        if (!host->destroyed) {
            if (host->webview19) {
                wv19_put_memory_target(host->webview19, 1 /* LOW */);
            }
            if (host->webview3) {
                BOOL is_susp = FALSE;
                wv3_get_is_suspended(host->webview3, &is_susp);
                if (!is_susp) {
                    ComHandler *sh = create_handler(g_suspend_vtbl, &IID_ICoreWebView2TrySuspendHandler, host);
                    if (sh) {
                        wv3_try_suspend(host->webview3, sh);
                        handler_release(sh);
                    }
                }
            }
        }
        return 1;
    }
    case WM_WV2_RESUME: {
        if (!host->destroyed) {
            if (host->webview3) {
                BOOL is_susp = FALSE;
                wv3_get_is_suspended(host->webview3, &is_susp);
                if (is_susp) {
                    wv3_resume(host->webview3);
                }
            }
            if (host->webview19) {
                wv19_put_memory_target(host->webview19, 0 /* NORMAL */);
            }
        }
        return 1;
    }
    case WM_WV2_GET_COOKIES: {
        wchar_t *uri = (wchar_t *)lp;
        if (!host->destroyed && host->webview2) {
            void *cm = NULL;
            if (SUCCEEDED(wv2_get_cookie_manager(host->webview2, &cm)) && cm) {
                ComHandler *ch = create_handler(g_cookies_vtbl, &IID_ICoreWebView2GetCookiesHandler, host);
                if (ch) {
                    cm_get_cookies(cm, uri ? uri : L"", ch);
                    handler_release(ch);
                }
                com_release(&cm);
            }
        }
        free(uri);
        return 0;
    }
    case WM_WV2_GET_SOURCE: {
        if (!host->destroyed && host->webview && lp) {
            LPWSTR wurl = NULL;
            if (SUCCEEDED(wv_get_source(host->webview, &wurl)) && wurl) {
                char *u8 = wstr_to_utf8(wurl);
                CoTaskMemFree(wurl);
                if (u8) {
                    char **out_p = (char **)lp;
                    *out_p = u8;
                    return 1;
                }
            }
        }
        return 0;
    }
    case WM_WV2_SHOW: {
        if (!host->destroyed) {
            ShowWindow(hwnd, SW_RESTORE);
            SetForegroundWindow(hwnd);
            if (host->controller) {
                ctrl_put_is_visible(host->controller, TRUE);
                ctrl_move_focus(host->controller, 0);
            }
        }
        return 0;
    }
    case WM_WV2_HIDE: {
        if (!host->destroyed) {
            ShowWindow(hwnd, SW_HIDE);
        }
        return 0;
    }
    case WM_WV2_DESTROY: {
        if (!host->destroyed) {
            DestroyWindow(hwnd);
        }
        return 0;
    }
    default:
        break;
    }

    return DefWindowProcW(hwnd, msg, wp, lp);
}

/* --- Resolve sibling WebView2Loader.dll --- */
static HMODULE load_wv2_loader(const wchar_t *explicit_path) {
    if (explicit_path && explicit_path[0]) {
        HMODULE m = LoadLibraryW(explicit_path);
        if (m) return m;
    }
    HMODULE self_mod = NULL;
    if (GetModuleHandleExW(
            GET_MODULE_HANDLE_EX_FLAG_FROM_ADDRESS | GET_MODULE_HANDLE_EX_FLAG_UNCHANGED_REFCOUNT,
            (LPCWSTR)(void *)&load_wv2_loader,
            &self_mod) && self_mod) {
        wchar_t path[MAX_PATH];
        DWORD n = GetModuleFileNameW(self_mod, path, MAX_PATH);
        if (n > 0 && n < MAX_PATH - 32) {
            wchar_t *sep = wcsrchr(path, L'\\');
            if (sep) {
                wcscpy(sep + 1, L"WebView2Loader.dll");
                HMODULE m = LoadLibraryW(path);
                if (m) return m;
            }
        }
    }
    return LoadLibraryW(L"WebView2Loader.dll");
}

/* --- Exported Host API --- */

WV2_EXPORT void *wv2_create(const Wv2Config *cfg) {
    if (!cfg) return NULL;
    Wv2Host *host = (Wv2Host *)calloc(1, sizeof(Wv2Host));
    if (!host) return NULL;

    host->min_width_dip = cfg->min_width;
    host->min_height_dip = cfg->min_height;
    host->bg_r = cfg->bg_r;
    host->bg_g = cfg->bg_g;
    host->bg_b = cfg->bg_b;
    host->debug = cfg->debug;
    host->hidden = cfg->hidden;
    host->stealth = cfg->stealth;

    host->initial_url = dup_wstr(cfg->initial_url);
    host->virtual_host = dup_wstr(cfg->virtual_host);
    host->virtual_folder = dup_wstr(cfg->virtual_folder);
    host->user_data_dir = dup_wstr(cfg->user_data_dir);
    host->browser_args = dup_wstr(cfg->browser_args);
    host->init_script = dup_wstr(cfg->init_script);

    host->on_shown = cfg->on_shown;
    host->on_ready = cfg->on_ready;
    host->on_closing = cfg->on_closing;
    host->on_web_message = cfg->on_web_message;
    host->on_nav_completed = cfg->on_nav_completed;
    host->on_cookies = cfg->on_cookies;
    host->userdata = cfg->userdata;

    host->loader_mod = load_wv2_loader(cfg->loader_dll_path);
    if (!host->loader_mod) {
        free(host->initial_url);
        free(host->virtual_host);
        free(host->virtual_folder);
        free(host->user_data_dir);
        free(host->browser_args);
        free(host->init_script);
        free(host);
        return NULL;
    }

    host->bg_brush = CreateSolidBrush(RGB(cfg->bg_r, cfg->bg_g, cfg->bg_b));
    if (cfg->banner_text && cfg->banner_text[0]) {
        host->banner_brush = CreateSolidBrush(RGB(18, 22, 26));
    }

    HINSTANCE hinst = GetModuleHandleW(NULL);
    static const wchar_t *kClassName = L"YtDlpWrapperWv2HostClass";
    WNDCLASSEXW wc;
    ZeroMemory(&wc, sizeof(wc));
    wc.cbSize = sizeof(wc);
    wc.style = CS_HREDRAW | CS_VREDRAW;
    wc.lpfnWndProc = wv2_wndproc;
    wc.hInstance = hinst;
    wc.hCursor = LoadCursorW(NULL, IDC_ARROW);
    wc.hbrBackground = host->bg_brush;
    wc.lpszClassName = kClassName;
    RegisterClassExW(&wc);

    UINT dpi = get_window_dpi(NULL);
    DWORD style = 0;
    DWORD exstyle = 0;
    int x = CW_USEDEFAULT, y = CW_USEDEFAULT, w = 840, h = 240;

    if (cfg->stealth) {
        style = WS_POPUP;
        exstyle = WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE | WS_EX_LAYERED;
        x = -32000;
        y = -32000;
        w = 1;
        h = 1;
    } else {
        style = WS_OVERLAPPEDWINDOW;
        if (!cfg->resizable) {
            style &= ~(WS_THICKFRAME | WS_MAXIMIZEBOX);
        }
        exstyle = WS_EX_APPWINDOW;
        int cw = scale_dip(cfg->width > 0 ? cfg->width : 840, dpi);
        int ch = scale_dip(cfg->height > 0 ? cfg->height : 240, dpi);
        RECT r = {0, 0, cw, ch};
        HMODULE u32 = GetModuleHandleW(L"user32.dll");
        PFN_AdjustWindowRectExForDpi adj_dpi = u32
            ? (PFN_AdjustWindowRectExForDpi)(void *)GetProcAddress(u32, "AdjustWindowRectExForDpi")
            : NULL;
        if (adj_dpi) adj_dpi(&r, style, FALSE, exstyle, dpi);
        else AdjustWindowRectEx(&r, style, FALSE, exstyle);
        w = r.right - r.left;
        h = r.bottom - r.top;

        RECT wa = {0, 0, 1920, 1080};
        SystemParametersInfoW(SPI_GETWORKAREA, 0, &wa, 0);
        x = wa.left + ((wa.right - wa.left) - w) / 2;
        y = wa.top + ((wa.bottom - wa.top) - h) / 2;
        if (x < wa.left) x = wa.left;
        if (y < wa.top) y = wa.top;
    }

    host->ui_thread_id = GetCurrentThreadId();
    host->hwnd = CreateWindowExW(
        exstyle,
        kClassName,
        cfg->title ? cfg->title : L"yt-dlp-wrapper",
        style,
        x, y, w, h,
        NULL, NULL, hinst, host
    );
    if (!host->hwnd) {
        DeleteObject(host->bg_brush);
        if (host->banner_brush) DeleteObject(host->banner_brush);
        FreeLibrary(host->loader_mod);
        free(host);
        return NULL;
    }

    if (cfg->stealth) {
        SetLayeredWindowAttributes(host->hwnd, 0, 0, LWA_ALPHA);
    } else {
        apply_dark_chrome(host->hwnd, cfg->bg_r, cfg->bg_g, cfg->bg_b);
        if (cfg->icon_path && cfg->icon_path[0]) {
            host->icon_small = (HICON)LoadImageW(NULL, cfg->icon_path, IMAGE_ICON, 16, 16, LR_LOADFROMFILE);
            host->icon_big = (HICON)LoadImageW(NULL, cfg->icon_path, IMAGE_ICON, 32, 32, LR_LOADFROMFILE | LR_DEFAULTSIZE);
            if (host->icon_small) SendMessageW(host->hwnd, WM_SETICON, ICON_SMALL, (LPARAM)host->icon_small);
            if (host->icon_big) SendMessageW(host->hwnd, WM_SETICON, ICON_BIG, (LPARAM)host->icon_big);
        }
        if (cfg->banner_text && cfg->banner_text[0]) {
            UINT wdpi = get_window_dpi(host->hwnd);
            host->banner_height_px = scale_dip(30, wdpi);
            host->banner_hwnd = CreateWindowExW(
                0, L"STATIC", cfg->banner_text,
                WS_CHILD | WS_VISIBLE | SS_LEFT | SS_CENTERIMAGE,
                0, 0, 100, host->banner_height_px,
                host->hwnd, (HMENU)(intptr_t)BANNER_CTRL_ID, hinst, NULL
            );
            if (host->banner_hwnd) {
                host->banner_font = CreateFontW(
                    -MulDiv(9, (int)wdpi, 72), 0, 0, 0, FW_NORMAL,
                    FALSE, FALSE, FALSE, DEFAULT_CHARSET,
                    OUT_DEFAULT_PRECIS, CLIP_DEFAULT_PRECIS, CLEARTYPE_QUALITY,
                    DEFAULT_PITCH | FF_SWISS, L"Segoe UI"
                );
                if (host->banner_font) {
                    SendMessageW(host->banner_hwnd, WM_SETFONT, (WPARAM)host->banner_font, TRUE);
                }
            }
        }
    }

    return host;
}

WV2_EXPORT int wv2_run(void *handle) {
    Wv2Host *host = (Wv2Host *)handle;
    if (!host || !host->hwnd || !host->loader_mod) return -1;

    OleInitialize(NULL);
    host->ui_thread_id = GetCurrentThreadId();

    /* Show native dark window immediately so user sees the frame without waiting for Edge cold boot */
    if (host->stealth) {
        ShowWindow(host->hwnd, SW_SHOWNOACTIVATE);
    } else if (!host->hidden) {
        ShowWindow(host->hwnd, SW_SHOW);
        UpdateWindow(host->hwnd);
    }

    if (host->on_shown) {
        host->on_shown((intptr_t)host->hwnd, host->userdata);
    }

    /* Kick off asynchronous WebView2 environment creation */
    PFN_CreateCoreWebView2EnvironmentWithOptions pfn_create =
        (PFN_CreateCoreWebView2EnvironmentWithOptions)(void *)GetProcAddress(
            host->loader_mod, "CreateCoreWebView2EnvironmentWithOptions"
        );
    if (!pfn_create) {
        if (host->on_ready) host->on_ready(0, E_NOTIMPL, host->userdata);
        OleUninitialize();
        return -2;
    }

    EnvOptionsObj *opts = create_env_options(host->browser_args);
    ComHandler *eh = create_handler(g_envcomp_vtbl, &IID_ICoreWebView2EnvCompleted, host);
    HRESULT hr = pfn_create(NULL, host->user_data_dir, opts, eh);
    if (opts) envopts_release(opts);
    if (eh) handler_release(eh);
    if (FAILED(hr) && host->on_ready) {
        host->on_ready(0, hr, host->userdata);
    }

    MSG msg;
    while (GetMessageW(&msg, NULL, 0, 0) > 0) {
        TranslateMessage(&msg);
        DispatchMessageW(&msg);
    }

    OleUninitialize();
    return 0;
}

WV2_EXPORT intptr_t wv2_get_hwnd(void *handle) {
    Wv2Host *host = (Wv2Host *)handle;
    return host ? (intptr_t)host->hwnd : 0;
}

WV2_EXPORT void wv2_eval_js(void *handle, const wchar_t *script) {
    Wv2Host *host = (Wv2Host *)handle;
    if (!host || !host->hwnd || host->destroyed || !script) return;
    wchar_t *copy = dup_wstr(script);
    if (!copy) return;
    if (!PostMessageW(host->hwnd, WM_WV2_EVAL_JS, 0, (LPARAM)copy)) {
        free(copy);
    }
}

WV2_EXPORT void wv2_navigate(void *handle, const wchar_t *url) {
    Wv2Host *host = (Wv2Host *)handle;
    if (!host || !host->hwnd || host->destroyed || !url) return;
    wchar_t *copy = dup_wstr(url);
    if (!copy) return;
    if (!PostMessageW(host->hwnd, WM_WV2_NAVIGATE, 0, (LPARAM)copy)) {
        free(copy);
    }
}

WV2_EXPORT int wv2_suspend(void *handle) {
    Wv2Host *host = (Wv2Host *)handle;
    if (!host || !host->hwnd || host->destroyed) return 0;
    return PostMessageW(host->hwnd, WM_WV2_SUSPEND, 0, 0) ? 1 : 0;
}

WV2_EXPORT int wv2_resume(void *handle) {
    Wv2Host *host = (Wv2Host *)handle;
    if (!host || !host->hwnd || host->destroyed) return 0;
    if (GetCurrentThreadId() == host->ui_thread_id) {
        return (int)SendMessageW(host->hwnd, WM_WV2_RESUME, 0, 0);
    }
    DWORD_PTR res = 0;
    if (SendMessageTimeoutW(host->hwnd, WM_WV2_RESUME, 0, 0, SMTO_ABORTIFHUNG, 2000, &res)) {
        return (int)res;
    }
    return 0;
}

WV2_EXPORT void wv2_get_cookies(void *handle, const wchar_t *uri) {
    Wv2Host *host = (Wv2Host *)handle;
    if (!host || !host->hwnd || host->destroyed) return;
    wchar_t *copy = dup_wstr(uri);
    if (!PostMessageW(host->hwnd, WM_WV2_GET_COOKIES, 0, (LPARAM)copy)) {
        free(copy);
    }
}

WV2_EXPORT int wv2_get_source_url(void *handle, char *out_utf8, int out_cap) {
    Wv2Host *host = (Wv2Host *)handle;
    if (!host || !host->hwnd || host->destroyed || !out_utf8 || out_cap <= 0) return 0;
    out_utf8[0] = '\0';
    char *u8 = NULL;
    DWORD_PTR res = 0;
    if (GetCurrentThreadId() == host->ui_thread_id) {
        res = (DWORD_PTR)SendMessageW(host->hwnd, WM_WV2_GET_SOURCE, 0, (LPARAM)&u8);
    } else {
        SendMessageTimeoutW(host->hwnd, WM_WV2_GET_SOURCE, 0, (LPARAM)&u8, SMTO_ABORTIFHUNG, 1000, &res);
    }
    if (res && u8) {
        strncpy(out_utf8, u8, (size_t)out_cap - 1);
        out_utf8[out_cap - 1] = '\0';
        free(u8);
        return 1;
    }
    return 0;
}

WV2_EXPORT void wv2_show(void *handle) {
    Wv2Host *host = (Wv2Host *)handle;
    if (!host || !host->hwnd || host->destroyed) return;
    PostMessageW(host->hwnd, WM_WV2_SHOW, 0, 0);
}

WV2_EXPORT void wv2_hide(void *handle) {
    Wv2Host *host = (Wv2Host *)handle;
    if (!host || !host->hwnd || host->destroyed) return;
    PostMessageW(host->hwnd, WM_WV2_HIDE, 0, 0);
}

WV2_EXPORT void wv2_destroy(void *handle) {
    Wv2Host *host = (Wv2Host *)handle;
    if (!host || !host->hwnd || host->destroyed) return;
    PostMessageW(host->hwnd, WM_WV2_DESTROY, 0, 0);
}

WV2_EXPORT void wv2_free(void *handle) {
    Wv2Host *host = (Wv2Host *)handle;
    if (!host) return;
    flush_pending_scripts(host);
    if (host->banner_font) DeleteObject(host->banner_font);
    if (host->banner_brush) DeleteObject(host->banner_brush);
    if (host->bg_brush) DeleteObject(host->bg_brush);
    if (host->icon_small) DestroyIcon(host->icon_small);
    if (host->icon_big) DestroyIcon(host->icon_big);
    if (host->loader_mod) FreeLibrary(host->loader_mod);
    free(host->initial_url);
    free(host->virtual_host);
    free(host->virtual_folder);
    free(host->user_data_dir);
    free(host->browser_args);
    free(host->init_script);
    free(host);
}

/* --- Modern Windows IFileOpenDialog / IFileSaveDialog helpers --- */

static void set_dialog_initial_folder(IFileDialog *dlg, const wchar_t *initial_dir) {
    if (!initial_dir || !initial_dir[0]) return;
    IShellItem *folder = NULL;
    if (SUCCEEDED(SHCreateItemFromParsingName(initial_dir, NULL, &IID_IShellItem, (void **)&folder)) && folder) {
        IFileDialog_SetFolder(dlg, folder);
        IShellItem_Release(folder);
    }
}

WV2_EXPORT int wv2_pick_folder(intptr_t owner_hwnd, const wchar_t *title, const wchar_t *initial_dir, wchar_t *out_buf, int out_cap) {
    if (!out_buf || out_cap <= 0) return 0;
    out_buf[0] = L'\0';
    HRESULT hr_com = CoInitializeEx(NULL, COINIT_APARTMENTTHREADED | COINIT_DISABLE_OLE1DDE);
    int did_init = SUCCEEDED(hr_com);

    int ok = 0;
    IFileOpenDialog *dlg = NULL;
    if (SUCCEEDED(CoCreateInstance(&CLSID_FileOpenDialog, NULL, CLSCTX_INPROC_SERVER, &IID_IFileOpenDialog, (void **)&dlg)) && dlg) {
        DWORD opts = 0;
        if (SUCCEEDED(IFileOpenDialog_GetOptions(dlg, &opts))) {
            IFileOpenDialog_SetOptions(dlg, opts | FOS_PICKFOLDERS | FOS_FORCEFILESYSTEM | FOS_PATHMUSTEXIST);
        }
        if (title && title[0]) IFileOpenDialog_SetTitle(dlg, title);
        set_dialog_initial_folder((IFileDialog *)dlg, initial_dir);
        if (SUCCEEDED(IFileOpenDialog_Show(dlg, (HWND)owner_hwnd))) {
            IShellItem *item = NULL;
            if (SUCCEEDED(IFileOpenDialog_GetResult(dlg, &item)) && item) {
                PWSTR path = NULL;
                if (SUCCEEDED(IShellItem_GetDisplayName(item, SIGDN_FILESYSPATH, &path)) && path) {
                    wcsncpy(out_buf, path, (size_t)out_cap - 1);
                    out_buf[out_cap - 1] = L'\0';
                    CoTaskMemFree(path);
                    ok = 1;
                }
                IShellItem_Release(item);
            }
        }
        IFileOpenDialog_Release(dlg);
    }

    if (did_init) CoUninitialize();
    return ok;
}

WV2_EXPORT int wv2_open_file(
    intptr_t owner_hwnd,
    const wchar_t *title,
    const wchar_t *initial_dir,
    const wchar_t *filter_name,
    const wchar_t *filter_spec,
    wchar_t *out_buf,
    int out_cap
) {
    if (!out_buf || out_cap <= 0) return 0;
    out_buf[0] = L'\0';
    HRESULT hr_com = CoInitializeEx(NULL, COINIT_APARTMENTTHREADED | COINIT_DISABLE_OLE1DDE);
    int did_init = SUCCEEDED(hr_com);

    int ok = 0;
    IFileOpenDialog *dlg = NULL;
    if (SUCCEEDED(CoCreateInstance(&CLSID_FileOpenDialog, NULL, CLSCTX_INPROC_SERVER, &IID_IFileOpenDialog, (void **)&dlg)) && dlg) {
        DWORD opts = 0;
        if (SUCCEEDED(IFileOpenDialog_GetOptions(dlg, &opts))) {
            IFileOpenDialog_SetOptions(dlg, opts | FOS_FORCEFILESYSTEM | FOS_FILEMUSTEXIST);
        }
        if (title && title[0]) IFileOpenDialog_SetTitle(dlg, title);
        if (filter_name && filter_spec) {
            COMDLG_FILTERSPEC specs[2] = {
                {filter_name, filter_spec},
                {L"Все файлы (*.*)", L"*.*"}
            };
            IFileOpenDialog_SetFileTypes(dlg, 2, specs);
        }
        set_dialog_initial_folder((IFileDialog *)dlg, initial_dir);
        if (SUCCEEDED(IFileOpenDialog_Show(dlg, (HWND)owner_hwnd))) {
            IShellItem *item = NULL;
            if (SUCCEEDED(IFileOpenDialog_GetResult(dlg, &item)) && item) {
                PWSTR path = NULL;
                if (SUCCEEDED(IShellItem_GetDisplayName(item, SIGDN_FILESYSPATH, &path)) && path) {
                    wcsncpy(out_buf, path, (size_t)out_cap - 1);
                    out_buf[out_cap - 1] = L'\0';
                    CoTaskMemFree(path);
                    ok = 1;
                }
                IShellItem_Release(item);
            }
        }
        IFileOpenDialog_Release(dlg);
    }

    if (did_init) CoUninitialize();
    return ok;
}

WV2_EXPORT int wv2_save_file(
    intptr_t owner_hwnd,
    const wchar_t *title,
    const wchar_t *initial_dir,
    const wchar_t *default_name,
    const wchar_t *filter_name,
    const wchar_t *filter_spec,
    wchar_t *out_buf,
    int out_cap
) {
    if (!out_buf || out_cap <= 0) return 0;
    out_buf[0] = L'\0';
    HRESULT hr_com = CoInitializeEx(NULL, COINIT_APARTMENTTHREADED | COINIT_DISABLE_OLE1DDE);
    int did_init = SUCCEEDED(hr_com);

    int ok = 0;
    IFileSaveDialog *dlg = NULL;
    if (SUCCEEDED(CoCreateInstance(&CLSID_FileSaveDialog, NULL, CLSCTX_INPROC_SERVER, &IID_IFileSaveDialog, (void **)&dlg)) && dlg) {
        DWORD opts = 0;
        if (SUCCEEDED(IFileSaveDialog_GetOptions(dlg, &opts))) {
            IFileSaveDialog_SetOptions(dlg, opts | FOS_FORCEFILESYSTEM | FOS_OVERWRITEPROMPT);
        }
        if (title && title[0]) IFileSaveDialog_SetTitle(dlg, title);
        if (default_name && default_name[0]) IFileSaveDialog_SetFileName(dlg, default_name);
        if (filter_name && filter_spec) {
            COMDLG_FILTERSPEC specs[2] = {
                {filter_name, filter_spec},
                {L"Все файлы (*.*)", L"*.*"}
            };
            IFileSaveDialog_SetFileTypes(dlg, 2, specs);
            IFileSaveDialog_SetDefaultExtension(dlg, L"txt");
        }
        set_dialog_initial_folder((IFileDialog *)dlg, initial_dir);
        if (SUCCEEDED(IFileSaveDialog_Show(dlg, (HWND)owner_hwnd))) {
            IShellItem *item = NULL;
            if (SUCCEEDED(IFileSaveDialog_GetResult(dlg, &item)) && item) {
                PWSTR path = NULL;
                if (SUCCEEDED(IShellItem_GetDisplayName(item, SIGDN_FILESYSPATH, &path)) && path) {
                    wcsncpy(out_buf, path, (size_t)out_cap - 1);
                    out_buf[out_cap - 1] = L'\0';
                    CoTaskMemFree(path);
                    ok = 1;
                }
                IShellItem_Release(item);
            }
        }
        IFileSaveDialog_Release(dlg);
    }

    if (did_init) CoUninitialize();
    return ok;
}
