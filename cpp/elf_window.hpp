/*
 * elf_window.hpp - the window of the program on Windows: what this computer is doing, what it has won, and the few settings
 * it needs. Drawn with Direct2D, no other library. If the host (host_server.py) lies next to the program, it can start the
 * host as well, without a console window; the host ends together with the program.
 */
#pragma once

#include <commctrl.h>
#include <d2d1.h>
#include <dwmapi.h>
#include <dwrite.h>
#include <shellapi.h>
#include <shlobj.h>

#include <cmath>
#include <deque>

namespace elfwin {

using std::string;
using std::wstring;

static wstring wide(const string& s) {
    const int n = MultiByteToWideChar(CP_UTF8, 0, s.data(), (int)s.size(), nullptr, 0);
    wstring w((size_t)n, L'\0');
    MultiByteToWideChar(CP_UTF8, 0, s.data(), (int)s.size(), w.data(), n);
    return w;
}
static string narrow(const wstring& w) {
    const int n = WideCharToMultiByte(CP_UTF8, 0, w.data(), (int)w.size(), nullptr, 0, nullptr, nullptr);
    string s((size_t)n, '\0');
    WideCharToMultiByte(CP_UTF8, 0, w.data(), (int)w.size(), s.data(), n, nullptr, nullptr);
    return s;
}
static wstring grouped(int64_t v) {                                                // 123456 -> 123,456
    wstring s = std::to_wstring(v < 0 ? -v : v);
    for (int i = (int)s.size() - 3; i > 0; i -= 3) s.insert((size_t)i, L",");
    return v < 0 ? L"-" + s : s;
}
static wstring short_number(double v) {                                            // 21300 -> 2.1 万, with a space after a bare number
    wchar_t b[48];
    if (v >= 1e8) std::swprintf(b, 48, L"%.1f 亿", v / 1e8);
    else if (v >= 1e4) std::swprintf(b, 48, L"%.1f 万", v / 1e4);
    else std::swprintf(b, 48, L"%.0f ", v);
    return b;
}
static bool exists(const wstring& p) { return GetFileAttributesW(p.c_str()) != INVALID_FILE_ATTRIBUTES; }

static const wchar_t* strategy_name(const string& s) {
    return s == "core_holdout" ? L"拆开重建" : s == "mitm_lns" ? L"局部重算" : s == "sa_walk" ? L"模拟退火" : s == "recombine" ? L"拼接旧解" : s == "register_rescue" ? L"装进寄存器" : L"搜索";
}
static const wchar_t* kind_name(const string& s) {
    return s == "i40" ? L"40 位" : s == "i50" ? L"50 位" : s == "i60" ? L"60 位" : s == "mix40" ? L"混合 40" : s == "mix50" ? L"混合 50" : s == "mix60" ? L"混合 60" : s == "done" ? L"近极限" : L"";
}

// ---------------------------------------------------------------------------------------------------------------------
// The host on this computer
// ---------------------------------------------------------------------------------------------------------------------
class HostProcess {
public:
    int port = 18765;

    // Looks for host_server.py next to the program and in its folder "app".
    static wstring folder() {
        wchar_t me[MAX_PATH * 4] = {0};
        GetModuleFileNameW(nullptr, me, MAX_PATH * 4);
        wstring dir(me);
        dir.resize(dir.find_last_of(L"\\/"));
        for (const wstring& d : {dir, dir + L"\\app", dir + L"\\..", dir + L"\\..\\elf-swarm"})
            if (exists(d + L"\\host_server.py")) {
                wchar_t full[MAX_PATH * 4] = {0};
                GetFullPathNameW(d.c_str(), MAX_PATH * 4, full, nullptr);
                return full;
            }
        return L"";
    }

    bool answers() const { return http_request("127.0.0.1", port, "GET", "/api/ping", "", 3000).status == 200; }

    // Starts the host unless it is running. Returns what went wrong, or an empty text.
    wstring start(const std::atomic<bool>& stop) {
        if (answers()) return L"";
        if (http_request("127.0.0.1", port, "GET", "/api/status", "", 3000).status == 200)
            return L"这台电脑上还开着旧版的主机，它占着同一个端口。\n\n请先关掉旧主机和旧计算程序的黑色窗口，再点“再试一次”。\n\n旧主机里的解不会丢：启动以后，在网页的“部署”里可以把它的 best.csv 合并进来。";
        const wstring dir = folder();
        if (dir.empty()) return L"没有找到主机程序（host_server.py）。请把整个压缩包解压出来，再运行里面的 ElfSwarm.exe。";
        const wstring python = find_python(dir);
        if (python.empty()) return L"没有找到 Python 3.10 或更新的版本。用主机网页上“带到另一台电脑”生成的压缩包，里面自带 Python。";
        CreateDirectoryW((dir + L"\\state").c_str(), nullptr);
        const wstring log = dir + L"\\state\\host.log";
        SECURITY_ATTRIBUTES sa{sizeof(sa), nullptr, TRUE};
        HANDLE out = CreateFileW(log.c_str(), GENERIC_WRITE, FILE_SHARE_READ | FILE_SHARE_WRITE, &sa, CREATE_ALWAYS, FILE_ATTRIBUTE_NORMAL, nullptr);
        job_ = CreateJobObjectW(nullptr, nullptr);
        JOBOBJECT_EXTENDED_LIMIT_INFORMATION lim{};
        lim.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
        SetInformationJobObject(job_, JobObjectExtendedLimitInformation, &lim, sizeof(lim));
        STARTUPINFOW si{};
        si.cb = sizeof(si);
        si.dwFlags = STARTF_USESTDHANDLES;
        si.hStdOutput = si.hStdError = out;
        wstring line = python + L" -X utf8 \"" + dir + L"\\host_server.py\" --port " + std::to_wstring(port);
        const BOOL ok = CreateProcessW(nullptr, line.data(), nullptr, nullptr, TRUE, CREATE_NO_WINDOW | CREATE_SUSPENDED, nullptr, dir.c_str(), &si, &pi_);
        if (out != INVALID_HANDLE_VALUE) CloseHandle(out);
        if (!ok) return L"主机没有启动成功（错误 " + std::to_wstring(GetLastError()) + L"）。";
        AssignProcessToJobObject(job_, pi_.hProcess);
        ResumeThread(pi_.hThread);
        for (int i = 0; i < 600 && !stop; ++i) {
            if (answers()) return L"";
            if (WaitForSingleObject(pi_.hProcess, 200) == WAIT_OBJECT_0) {
                std::ifstream f(log.c_str(), std::ios::binary);
                std::stringstream text;
                text << f.rdbuf();
                string t = text.str();
                while (!t.empty() && std::isspace((unsigned char)t.back())) t.pop_back();
                if (t.size() > 700) t = t.substr(t.find('\n', t.size() - 700) + 1);
                close();
                return L"主机没有启动成功：\n" + wide(t);
            }
        }
        return stop ? L"" : L"主机启动太慢，记录在 state\\host.log。";
    }

    bool mine() const { return pi_.hProcess != nullptr; }

    void stop() {
        if (!mine()) return;
        http_request("127.0.0.1", port, "POST", "/api/own/stop", "{}", 3000);
        if (WaitForSingleObject(pi_.hProcess, 6000) != WAIT_OBJECT_0) TerminateProcess(pi_.hProcess, 1);
        close();
    }

private:
    PROCESS_INFORMATION pi_{};
    HANDLE job_ = nullptr;

    void close() {
        if (pi_.hThread) CloseHandle(pi_.hThread);
        if (pi_.hProcess) CloseHandle(pi_.hProcess);
        if (job_) CloseHandle(job_);
        pi_ = {};
        job_ = nullptr;
    }

    static bool good_python(const wstring& command) {
        wstring line = command + L" -c \"import sys; sys.exit(sys.version_info < (3, 10))\"";
        STARTUPINFOW si{};
        si.cb = sizeof(si);
        PROCESS_INFORMATION p{};
        if (!CreateProcessW(nullptr, line.data(), nullptr, nullptr, FALSE, CREATE_NO_WINDOW, nullptr, nullptr, &si, &p)) return false;
        DWORD code = 1;
        if (WaitForSingleObject(p.hProcess, 15000) == WAIT_OBJECT_0) GetExitCodeProcess(p.hProcess, &code); else TerminateProcess(p.hProcess, 1);
        CloseHandle(p.hThread);
        CloseHandle(p.hProcess);
        return code == 0;
    }
    static wstring find_python(const wstring& dir) {
        const wstring own = dir + L"\\python\\python.exe";
        if (exists(own)) return L"\"" + own + L"\"";
        for (const wchar_t* c : {L"python.exe", L"py.exe -3"}) if (good_python(c)) return c;
        return L"";
    }
};

// ---------------------------------------------------------------------------------------------------------------------
// Drawing
// ---------------------------------------------------------------------------------------------------------------------
struct Colors { UINT32 back, card, line, text, dim, accent, on_accent, good, bad, warn, track, honey; };
static const Colors LIGHT{0xF4F5F8, 0xFFFFFF, 0xE1E5EC, 0x191D26, 0x606A7C, 0x2370CD, 0xFFFFFF, 0x0B7A1C, 0xC63334, 0x9A6200, 0xD9E6F7, 0xE2931B};
static const Colors DARK{0x14171D, 0x1D2129, 0x2D333E, 0xECEEF3, 0x9AA4B5, 0x338CED, 0xFFFFFF, 0x4CC864, 0xF0797A, 0xF0B95B, 0x26364B, 0xF0AC3C};

struct Box { float x, y, w, h; float right() const { return x + w; } float bottom() const { return y + h; } bool has(float px, float py) const { return px >= x && px < x + w && py >= y && py < y + h; } };

class Painter {
public:
    Colors c = LIGHT;

    bool open() {
        return SUCCEEDED(D2D1CreateFactory(D2D1_FACTORY_TYPE_SINGLE_THREADED, __uuidof(ID2D1Factory), nullptr, (void**)&d2_)) &&
               SUCCEEDED(DWriteCreateFactory(DWRITE_FACTORY_TYPE_SHARED, __uuidof(IDWriteFactory), (IUnknown**)&dw_));
    }
    void drop() { if (brush_) brush_->Release(); if (rt_) rt_->Release(); brush_ = nullptr; rt_ = nullptr; }
    void resize(UINT w, UINT h) { if (rt_) { D2D1_SIZE_U s{w, h}; rt_->Resize(&s); } }

    bool begin(HWND wnd, float dpi) {
        if (!rt_) {
            RECT r;
            GetClientRect(wnd, &r);
            D2D1_RENDER_TARGET_PROPERTIES p{};
            D2D1_HWND_RENDER_TARGET_PROPERTIES h{wnd, {(UINT32)r.right, (UINT32)r.bottom}, D2D1_PRESENT_OPTIONS_NONE};
            if (FAILED(d2_->CreateHwndRenderTarget(&p, &h, &rt_))) return false;
            D2D1_COLOR_F k{0, 0, 0, 1};
            rt_->CreateSolidColorBrush(&k, nullptr, &brush_);
        }
        rt_->SetDpi(dpi, dpi);
        rt_->BeginDraw();
        const D2D1_COLOR_F b = color(c.back, 1);
        rt_->Clear(&b);
        return true;
    }
    void end() { if (rt_->EndDraw() == (HRESULT)D2DERR_RECREATE_TARGET) drop(); }

    void box(const Box& b, UINT32 fill, float round = 0, float alpha = 1) {
        const D2D1_ROUNDED_RECT r{{b.x, b.y, b.right(), b.bottom()}, round, round};
        rt_->FillRoundedRectangle(&r, ink(fill, alpha));
    }
    void frame(const Box& b, UINT32 line, float round = 0, float width = 1) {
        const D2D1_ROUNDED_RECT r{{b.x + width / 2, b.y + width / 2, b.right() - width / 2, b.bottom() - width / 2}, round, round};
        rt_->DrawRoundedRectangle(&r, ink(line, 1), width, nullptr);
    }
    void dot(float x, float y, float r, UINT32 fill, float alpha = 1) {
        const D2D1_ELLIPSE e{{x, y}, r, r};
        rt_->FillEllipse(&e, ink(fill, alpha));
    }
    void bar(const Box& b, float part, UINT32 fill) {
        box(b, c.track, b.h / 2);
        const float w = b.w * std::max(0.f, std::min(1.f, part));
        if (w > b.h) box({b.x, b.y, w, b.h}, fill, b.h / 2);
    }
    // A cell of a honeycomb with a corner on top.
    void cell(float cx, float cy, float r, UINT32 fill, float alpha = 1) {
        ID2D1PathGeometry* g = nullptr;
        ID2D1GeometrySink* s = nullptr;
        if (FAILED(d2_->CreatePathGeometry(&g))) return;
        g->Open(&s);
        auto corner = [&](int k) { const float a = (float)(3.14159265 / 180 * (60 * k - 90)); return D2D1_POINT_2F{cx + r * std::cos(a), cy + r * std::sin(a)}; };
        s->BeginFigure(corner(0), D2D1_FIGURE_BEGIN_FILLED);
        for (int k = 1; k < 6; ++k) s->AddLine(corner(k));
        s->EndFigure(D2D1_FIGURE_END_CLOSED);
        s->Close();
        rt_->FillGeometry(g, ink(fill, alpha), nullptr);
        s->Release();
        g->Release();
    }
    void logo(float cx, float cy, float r) {
        cell(cx, cy, r, c.honey);
        for (int k = 0; k < 6; ++k) cell(cx + r * .55f * (float)std::cos(k * 1.0471976), cy + r * .55f * (float)std::sin(k * 1.0471976), r * .27f, 0xFFE2A0, .7f);
        cell(cx, cy, r * .27f, 0xFFFAEE);
    }

    enum Align { LEFT, CENTER, RIGHT };
    float text(const wstring& s, const Box& b, float size, UINT32 col, Align al = LEFT, bool strong = false, bool wrap = false, bool middle = true) {
        IDWriteTextLayout* l = layout(s, b.w, b.h, size, al, strong, wrap, middle);
        if (!l) return 0;
        rt_->DrawTextLayout({b.x, b.y}, l, ink(col, 1), D2D1_DRAW_TEXT_OPTIONS_CLIP);
        DWRITE_TEXT_METRICS m{};
        l->GetMetrics(&m);
        l->Release();
        return wrap ? m.height : m.width;
    }
    float width(const wstring& s, float size, bool strong = false) {
        IDWriteTextLayout* l = layout(s, 4000, 100, size, LEFT, strong, false, false);
        if (!l) return 0;
        DWRITE_TEXT_METRICS m{};
        l->GetMetrics(&m);
        l->Release();
        return m.widthIncludingTrailingWhitespace;
    }
    void clip(const Box& b) { const D2D1_RECT_F r{b.x, b.y, b.right(), b.bottom()}; rt_->PushAxisAlignedClip(&r, D2D1_ANTIALIAS_MODE_ALIASED); }
    void unclip() { rt_->PopAxisAlignedClip(); }

private:
    ID2D1Factory* d2_ = nullptr;
    IDWriteFactory* dw_ = nullptr;
    ID2D1HwndRenderTarget* rt_ = nullptr;
    ID2D1SolidColorBrush* brush_ = nullptr;
    std::map<std::pair<int, bool>, IDWriteTextFormat*> fonts_;

    static D2D1_COLOR_F color(UINT32 v, float a) { return {(float)(v >> 16 & 255) / 255, (float)(v >> 8 & 255) / 255, (float)(v & 255) / 255, a}; }
    ID2D1Brush* ink(UINT32 v, float a) { const D2D1_COLOR_F k = color(v, a); brush_->SetColor(&k); return brush_; }
    IDWriteTextLayout* layout(const wstring& s, float w, float h, float size, Align al, bool strong, bool wrap, bool middle) {
        IDWriteTextFormat*& f = fonts_[{(int)(size * 4), strong}];
        if (!f && FAILED(dw_->CreateTextFormat(L"Segoe UI", nullptr, strong ? DWRITE_FONT_WEIGHT_SEMI_BOLD : DWRITE_FONT_WEIGHT_NORMAL, DWRITE_FONT_STYLE_NORMAL, DWRITE_FONT_STRETCH_NORMAL, size, L"zh-cn", &f))) return nullptr;
        IDWriteTextLayout* l = nullptr;
        if (FAILED(dw_->CreateTextLayout(s.c_str(), (UINT32)s.size(), f, std::max(1.f, w), std::max(1.f, h), &l))) return nullptr;
        l->SetTextAlignment(al == LEFT ? DWRITE_TEXT_ALIGNMENT_LEADING : al == CENTER ? DWRITE_TEXT_ALIGNMENT_CENTER : DWRITE_TEXT_ALIGNMENT_TRAILING);
        l->SetWordWrapping(wrap ? DWRITE_WORD_WRAPPING_WRAP : DWRITE_WORD_WRAPPING_NO_WRAP);
        if (middle) l->SetParagraphAlignment(DWRITE_PARAGRAPH_ALIGNMENT_CENTER);
        if (!wrap) {                                                               // too long: ends in …
            DWRITE_TRIMMING t{DWRITE_TRIMMING_GRANULARITY_CHARACTER, 0, 0};
            IDWriteInlineObject* dots = nullptr;
            if (SUCCEEDED(dw_->CreateEllipsisTrimmingSign(f, &dots))) { l->SetTrimming(&t, dots); dots->Release(); }
        }
        return l;
    }
};

// ---------------------------------------------------------------------------------------------------------------------
// The window
// ---------------------------------------------------------------------------------------------------------------------
enum { TRAY = WM_APP + 1, HOST_READY, FOUND, SAID, GONE };
enum Button { NONE, HOST_HERE, JOIN, JOIN_FOUND, PAUSE, LESS, MORE, PAGE, SETUP, QUIT, FIREWALL, BACK, AUTOSTART, SHOW };

class Window {
public:
    explicit Window(Options& o) : o_(o) {}

    int run() {
        wchar_t me[MAX_PATH * 4] = {0};
        GetModuleFileNameW(nullptr, me, MAX_PATH * 4);
        exe_ = me;
        title_ = L"Elf 蜂群";
        if (o_.host.empty() && !o_.serve) {                                        // started twice: brings the first window to the front
            wstring lock = L"Local\\ElfSwarm" + std::to_wstring(std::hash<wstring>{}(exe_));
            CreateMutexW(nullptr, FALSE, lock.c_str());
            if (GetLastError() == ERROR_ALREADY_EXISTS) {
                if (HWND old = FindWindowW(L"ElfSwarmWindow", nullptr)) { ShowWindow(old, SW_SHOW); ShowWindow(old, SW_RESTORE); SetForegroundWindow(old); }
                return 0;
            }
        }
        choose_folder();
        saved_ = load_settings();
        g_key = o_.key.empty() ? saved_["key"] : o_.key;
        if (o_.threads <= 0) o_.threads = std::atoi(saved_["threads"].c_str());
        if (o_.threads <= 0) o_.threads = usual_threads();
        hw_ = probe_hardware();
        host_.port = o_.port;
        can_host_ = !HostProcess::folder().empty();

        CoInitializeEx(nullptr, COINIT_APARTMENTTHREADED);
        INITCOMMONCONTROLSEX cc{sizeof(cc), ICC_STANDARD_CLASSES};
        InitCommonControlsEx(&cc);
        if (!p_.open()) return 1;
        HINSTANCE inst = GetModuleHandleW(nullptr);
        WNDCLASSEXW wc{};
        wc.cbSize = sizeof(wc);
        wc.style = CS_HREDRAW | CS_VREDRAW;
        wc.lpfnWndProc = [](HWND h, UINT m, WPARAM a, LPARAM b) -> LRESULT {
            if (m == WM_NCCREATE) SetWindowLongPtrW(h, GWLP_USERDATA, (LONG_PTR)((CREATESTRUCTW*)b)->lpCreateParams);
            auto* w = (Window*)GetWindowLongPtrW(h, GWLP_USERDATA);
            return w ? w->on(h, m, a, b) : DefWindowProcW(h, m, a, b);
        };
        wc.hInstance = inst;
        wc.hIcon = LoadIconW(inst, MAKEINTRESOURCEW(1));
        wc.hCursor = LoadCursorW(nullptr, IDC_ARROW);
        wc.lpszClassName = L"ElfSwarmWindow";
        RegisterClassExW(&wc);
        const float s = (float)GetDpiForSystem() / 96;
        const bool placed = o_.x != INT32_MIN;
        wnd_ = CreateWindowExW(placed ? WS_EX_NOACTIVATE : 0, wc.lpszClassName, title_.c_str(), WS_OVERLAPPEDWINDOW | WS_CLIPCHILDREN, placed ? o_.x : CW_USEDEFAULT, placed ? o_.y : CW_USEDEFAULT, (int)(1040 * s), (int)(760 * s), nullptr, nullptr, inst, this);
        if (!wnd_) return 1;
        dpi_ = (float)GetDpiForWindow(wnd_);
        make_edits();
        theme();
        tray(NIM_ADD);
        const string role = saved_["role"];
        if (!o_.host.empty()) { remember("join", o_.host, o_.port); join(o_.host, o_.port); }
        else if (o_.serve || (role == "host" && can_host_)) serve();
        else if (role == "join" && !saved_["host"].empty()) join(saved_["host"], std::max(1, std::atoi(saved_["port"].c_str())));
        else setup();
        ShowWindow(wnd_, placed ? SW_SHOWNOACTIVATE : SW_SHOW);
        SetTimer(wnd_, 1, 250, nullptr);
        MSG m;
        while (GetMessageW(&m, nullptr, 0, 0) > 0) {
            TranslateMessage(&m);
            DispatchMessageW(&m);
        }
        return 0;
    }

private:
    enum Screen { CHOICE, STARTING, WORK, CLOSING };
    struct Line { wstring at, text; int kind; };
    struct Hot { Box b; int id; };

    Options& o_;
    Painter p_;
    HostProcess host_;
    std::unique_ptr<Worker> w_;
    HardwareInfo hw_;
    std::map<string, string> saved_;
    HWND wnd_ = nullptr, address_ = nullptr, keybox_ = nullptr;
    HFONT font_ = nullptr;
    HBRUSH edit_back_ = nullptr;
    wstring exe_, title_, trouble_, note_;
    int screen_ = CHOICE, hover_ = NONE, focus_ = -1;
    bool can_host_ = false, serving_ = false, want_key_ = false, taskbar_told_ = false, shown_focus_ = false;
    float dpi_ = 96;
    std::vector<Hot> hot_;
    std::mutex lines_mtx_;
    std::deque<Line> lines_;
    DiscoveredHost found_;
    std::atomic<bool> stop_{false};
    std::vector<std::thread> helpers_;
    std::ofstream log_;
    UINT taskbar_made_ = RegisterWindowMessageW(L"TaskbarCreated");

    // Settings lie next to the program; if that folder is protected, with the other data of the user.
    void choose_folder() {
        wstring dir = exe_.substr(0, exe_.find_last_of(L"\\/"));
        const wstring probe = dir + L"\\elf_worker.tmp";
        HANDLE f = CreateFileW(probe.c_str(), GENERIC_WRITE, 0, nullptr, CREATE_ALWAYS, FILE_FLAG_DELETE_ON_CLOSE, nullptr);
        if (f != INVALID_HANDLE_VALUE) CloseHandle(f);
        else {
            wchar_t base[MAX_PATH] = {0};
            SHGetFolderPathW(nullptr, CSIDL_LOCAL_APPDATA, nullptr, 0, base);
            dir = wstring(base) + L"\\ElfSwarm";
            CreateDirectoryW(dir.c_str(), nullptr);
        }
        SetCurrentDirectoryW(dir.c_str());
        WIN32_FILE_ATTRIBUTE_DATA a{};
        if (GetFileAttributesExW(L"ElfSwarm.log", GetFileExInfoStandard, &a) && a.nFileSizeLow > (4u << 20)) DeleteFileW(L"ElfSwarm.log");
        log_.open("ElfSwarm.log", std::ios::app);
    }

    // Comes from any thread.
    void say(int kind, const string& text) {
        {
            std::lock_guard<std::mutex> lk(lines_mtx_);
            log_ << clock_text() << " " << text << std::endl;
            if (kind == Worker::TASK) return;
            lines_.push_front({wide(clock_text().substr(0, 5)), wide(text), kind});
            while (lines_.size() > 200) lines_.pop_back();
        }
        PostMessageW(wnd_, SAID, (WPARAM)kind, 0);
    }

    // ---- what the program can do
    void setup() {
        screen_ = CHOICE;
        trouble_.clear();
        SetWindowTextW(address_, wide(saved_["host"]).c_str());
        SetWindowTextW(keybox_, wide(g_key).c_str());
        layout_edits();
        look();
    }
    void look() {                                                                  // for a host in the local network
        helpers_.emplace_back([this] {
            for (int i = 0; i < 40 && !stop_ && screen_ == CHOICE; ++i) {
                auto d = discover_lan_host(18766, 1200);
                if (d.found) PostMessageW(wnd_, FOUND, 0, (LPARAM) new DiscoveredHost(d));
                if (!d.version.empty()) return;                                    // only an old one: a new one may still come
                for (int k = 0; k < 20 && !stop_; ++k) sleep_ms(100);
            }
        });
    }
    void serve() {
        screen_ = STARTING;
        trouble_.clear();
        layout_edits();
        helpers_.emplace_back([this] { PostMessageW(wnd_, HOST_READY, 0, (LPARAM) new wstring(host_.start(stop_))); });
    }
    void join(const string& host, int port) {
        w_ = std::make_unique<Worker>();
        w_->host = host; w_->port = port; w_->name = o_.name; w_->hw = hw_; w_->max_tasks = o_.max_tasks;
        w_->say = [this](Worker::Kind k, const string& t) { say(k, t); };
        be_polite();
        SetThreadPriority(GetCurrentThread(), THREAD_PRIORITY_HIGHEST);             // the window itself stays quick
        w_->start(o_.threads);
        awake(true);
        screen_ = WORK;
        layout_edits();
    }
    void remember(const string& role, const string& host, int port) {
        save_settings({{"role", role}, {"host", host}, {"port", std::to_string(port)}, {"threads", std::to_string(o_.threads)}, {"key", g_key}});
        saved_ = load_settings();
    }
    void leave_work() {                                                            // back to the choice
        awake(false);
        auto w = std::move(w_);
        w->stop();
        serving_ = false;
        helpers_.emplace_back([this, w = std::shared_ptr<Worker>(std::move(w))]() mutable { w->finish(); w.reset(); host_.stop(); });
    }
    static void awake(bool on) { SetThreadExecutionState(ES_CONTINUOUS | (on ? ES_SYSTEM_REQUIRED : 0)); }                     // the computer may switch off its screen, but not go to sleep

    void quit() {
        if (screen_ == CLOSING) return;
        screen_ = CLOSING;
        stop_ = true;
        layout_edits();
        InvalidateRect(wnd_, nullptr, FALSE);
        awake(false);
        std::thread([this] {
            if (w_) w_->finish();
            for (auto& t : helpers_) if (t.joinable()) t.join();
            host_.stop();
            PostMessageW(wnd_, GONE, 0, 0);
        }).detach();
    }
    void ask_quit() {
        if (screen_ != WORK) return quit();
        TASKDIALOG_BUTTON b[] = {{101, L"在后台继续计算\n窗口收到右下角的托盘图标里，点图标随时能再打开"}, {102, L"停止计算并退出\n算到一半的任务会交还给主机，不会丢结果"}};
        TASKDIALOGCONFIG t{};
        t.cbSize = sizeof(t);
        t.hwndParent = wnd_;
        t.hInstance = GetModuleHandleW(nullptr);
        t.dwFlags = TDF_USE_COMMAND_LINKS | TDF_ALLOW_DIALOG_CANCELLATION | TDF_POSITION_RELATIVE_TO_WINDOW;
        t.pszWindowTitle = title_.c_str();
        t.pszMainInstruction = L"要停止计算吗？";
        t.pszContent = host_.mine() ? L"这台电脑还是主机：退出以后，其他电脑也会停下来等它。" : nullptr;
        t.cButtons = 2;
        t.pButtons = b;
        int pressed = 0;
        if (FAILED(TaskDialogIndirect(&t, &pressed, nullptr, nullptr))) pressed = MessageBoxW(wnd_, L"停止计算并退出？选“否”就在后台继续。", title_.c_str(), MB_YESNOCANCEL) == IDYES ? 102 : 101;
        if (pressed == 101) ShowWindow(wnd_, SW_HIDE);
        if (pressed == 102) quit();
    }
    void act(int id) {
        switch (id) {
        case HOST_HERE: serve(); break;
        case JOIN_FOUND: remember("join", found_.ip, found_.port); join(found_.ip, found_.port); break;
        case JOIN: {
            wchar_t a[256] = {0}, k[256] = {0};
            GetWindowTextW(address_, a, 255);
            GetWindowTextW(keybox_, k, 255);
            string host = narrow(a), key = narrow(k);
            for (string* s : {&host, &key}) { while (!s->empty() && std::isspace((unsigned char)s->back())) s->pop_back(); while (!s->empty() && std::isspace((unsigned char)s->front())) s->erase(0, 1); }
            if (host.rfind("http://", 0) == 0) host = host.substr(7);
            host = host.substr(0, host.find('/'));
            int port = 18765;
            if (const size_t c = host.find(':'); c != string::npos) { port = std::atoi(host.c_str() + c + 1); host.resize(c); }
            if (host.empty() || port <= 0) { trouble_ = L"请先填主机的地址，例如 192.168.1.10"; break; }
            g_key = key;
            remember("join", host, port);
            join(host, port);
            break;
        }
        case PAUSE: if (w_) { w_->set_pause(!w_->paused()); awake(!w_->paused()); } break;
        case LESS: case MORE:
            if (w_) {
                w_->set_threads(w_->threads() + (id == MORE ? 1 : -1) * (GetKeyState(VK_SHIFT) < 0 ? 4 : 1));
                o_.threads = w_->threads();
                save_settings({{"threads", std::to_string(o_.threads)}});
            }
            break;
        case PAGE: {
            const string h = w_ ? w_->host : "127.0.0.1";
            ShellExecuteW(wnd_, L"open", wide("http://" + h + ":" + std::to_string(w_ ? w_->port : 18765) + "/").c_str(), nullptr, nullptr, SW_SHOWNORMAL);
            break;
        }
        case SETUP:
            if (host_.mine() && w_ && w_->team().computers > 1 && MessageBoxW(wnd_, L"这台电脑是主机。换掉以后主机会停下，其他电脑也会停下来等它。\n\n要继续吗？", title_.c_str(), MB_YESNO | MB_ICONWARNING | MB_DEFBUTTON2) != IDYES) break;
            leave_work();
            setup();
            break;
        case QUIT: ask_quit(); break;
        case BACK: setup(); break;
        case FIREWALL: open_firewall(); break;
        case AUTOSTART: set_autostart(!autostart()); break;
        case SHOW: ShowWindow(wnd_, SW_SHOW); ShowWindow(wnd_, SW_RESTORE); SetForegroundWindow(wnd_); break;
        default: break;
        }
        InvalidateRect(wnd_, nullptr, FALSE);
    }
    // Lets other computers of private networks reach the host. Windows asks for the rights of an administrator.
    void open_firewall() {
        const wstring from = L" profile=private,domain remoteip=localsubnet,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16,100.64.0.0/10";
        const wstring rule = L"netsh advfirewall firewall ", tcp = L"name=\"ElfSwarm Host TCP 18765\"", udp = L"name=\"ElfSwarm Discovery UDP 18766\"";
        // Whoever has once answered the question of Windows with "cancel" has got rules that block the Python of the package.
        const wstring python = HostProcess::folder() + L"\\python\\python.exe", unblock = exists(python) ? rule + L"delete rule name=all dir=in program=\"" + python + L"\" & " : L"";
        const wstring line = L"/c \"" + unblock + rule + L"delete rule " + tcp + L" & " + rule + L"delete rule " + udp + L" & " + rule + L"add rule " + tcp + L" dir=in action=allow protocol=TCP localport=18765" + from + L" && " + rule + L"add rule " + udp + L" dir=in action=allow protocol=UDP localport=18766" + from + L"\"";
        SHELLEXECUTEINFOW e{};
        e.cbSize = sizeof(e);
        e.fMask = SEE_MASK_NOCLOSEPROCESS;
        e.hwnd = wnd_;
        e.lpVerb = L"runas";
        e.lpFile = L"cmd.exe";
        e.lpParameters = line.c_str();
        e.nShow = SW_HIDE;
        if (!ShellExecuteExW(&e) || !e.hProcess) return say(Worker::NOTE, "没有改防火墙设置");
        helpers_.emplace_back([this, h = e.hProcess] {
            DWORD code = 1;
            WaitForSingleObject(h, 60000);
            GetExitCodeProcess(h, &code);
            CloseHandle(h);
            say(code ? Worker::TROUBLE : Worker::NOTE, code ? "防火墙没有设置成功" : "已允许局域网里的其他电脑连接这台主机");
        });
    }
    static constexpr const wchar_t* RUN = L"Software\\Microsoft\\Windows\\CurrentVersion\\Run";
    bool autostart() const {
        wchar_t v[MAX_PATH * 4] = {0};
        DWORD n = sizeof(v);
        return RegGetValueW(HKEY_CURRENT_USER, RUN, L"ElfSwarm", RRF_RT_REG_SZ, nullptr, v, &n) == ERROR_SUCCESS && wstring(v).find(exe_) != wstring::npos;
    }
    void set_autostart(bool on) {
        HKEY k;
        if (RegOpenKeyExW(HKEY_CURRENT_USER, RUN, 0, KEY_SET_VALUE, &k) != ERROR_SUCCESS) return;
        const wstring v = L"\"" + exe_ + L"\"";
        if (on) RegSetValueExW(k, L"ElfSwarm", 0, REG_SZ, (const BYTE*)v.c_str(), (DWORD)((v.size() + 1) * 2)); else RegDeleteValueW(k, L"ElfSwarm");
        RegCloseKey(k);
        say(Worker::NOTE, on ? "以后开机会自动开始计算" : "已取消开机自动启动");
    }

    // ---- messages
    LRESULT on(HWND h, UINT m, WPARAM a, LPARAM b) {
        const auto dip = [&](LPARAM v) { return D2D1_POINT_2F{(float)(short)LOWORD(v) * 96 / dpi_, (float)(short)HIWORD(v) * 96 / dpi_}; };
        if (m == taskbar_made_ && m) { tray(NIM_ADD); return 0; }                   // the taskbar has been restarted
        switch (m) {
        case WM_PAINT: { PAINTSTRUCT ps; BeginPaint(h, &ps); paint(); EndPaint(h, &ps); return 0; }
        case WM_ERASEBKGND: return 1;
        case WM_TIMER:
            if (IsWindowVisible(h) && !IsIconic(h)) InvalidateRect(h, nullptr, FALSE);
            if (screen_ == WORK && w_ && w_->stopped()) quit();                    // --max-tasks
            return 0;
        case WM_SIZE: p_.resize(LOWORD(b), HIWORD(b)); layout_edits(); InvalidateRect(h, nullptr, FALSE); return 0;
        case WM_GETMINMAXINFO: ((MINMAXINFO*)b)->ptMinTrackSize = {(LONG)(780 * dpi_ / 96), (LONG)(560 * dpi_ / 96)}; return 0;
        case WM_DPICHANGED: {
            dpi_ = (float)HIWORD(a);
            const RECT* r = (RECT*)b;
            make_edits();
            SetWindowPos(h, nullptr, r->left, r->top, r->right - r->left, r->bottom - r->top, SWP_NOZORDER | SWP_NOACTIVATE);
            return 0;
        }
        case WM_SETTINGCHANGE: theme(); return 0;
        case WM_MOUSEMOVE: {
            const auto q = dip(b);
            int now = NONE;
            for (const Hot& x : hot_) if (x.b.has(q.x, q.y)) now = x.id;
            if (now != hover_) { hover_ = now; InvalidateRect(h, nullptr, FALSE); }
            TRACKMOUSEEVENT t{sizeof(t), TME_LEAVE, h, 0};
            TrackMouseEvent(&t);
            return 0;
        }
        case WM_MOUSELEAVE: hover_ = NONE; InvalidateRect(h, nullptr, FALSE); return 0;
        case WM_SETCURSOR:
            if (LOWORD(b) == HTCLIENT && hover_ != NONE && (HWND)a == h) { SetCursor(LoadCursorW(nullptr, IDC_HAND)); return TRUE; }
            break;
        case WM_LBUTTONDOWN: {
            const auto q = dip(b);
            shown_focus_ = false;
            SetFocus(h);
            for (size_t i = 0; i < hot_.size(); ++i) if (hot_[i].b.has(q.x, q.y)) { focus_ = (int)i; act(hot_[i].id); break; }
            return 0;
        }
        case WM_KEYDOWN:
            if (a == VK_TAB && !hot_.empty()) {
                const int n = (int)hot_.size();
                focus_ = !shown_focus_ ? 0 : (focus_ + (GetKeyState(VK_SHIFT) < 0 ? n - 1 : 1)) % n;
                shown_focus_ = true;
            } else if ((a == VK_RETURN || a == VK_SPACE) && shown_focus_ && focus_ >= 0 && focus_ < (int)hot_.size()) act(hot_[(size_t)focus_].id);
            InvalidateRect(h, nullptr, FALSE);
            return 0;
        case WM_CTLCOLOREDIT: {
            SetTextColor((HDC)a, swap(p_.c.text));
            SetBkColor((HDC)a, swap(p_.c.back));
            return (LRESULT)edit_back_;
        }
        case FOUND: { std::unique_ptr<DiscoveredHost> d((DiscoveredHost*)b); found_ = *d; InvalidateRect(h, nullptr, FALSE); return 0; }
        case HOST_READY: {
            std::unique_ptr<wstring> t((wstring*)b);
            if (screen_ != STARTING) return 0;
            if (!t->empty()) { trouble_ = *t; say(Worker::TROUBLE, narrow(*t)); InvalidateRect(h, nullptr, FALSE); return 0; }
            serving_ = true;
            if (saved_["role"] != "host") say(Worker::NOTE, "Windows 如果问是否允许 python.exe 联网，请选“允许”，别的电脑才能加入");
            remember("host", "", host_.port);
            join("127.0.0.1", host_.port);
            if (o_.x == INT32_MIN && !o_.serve) act(PAGE);
            return 0;
        }
        case SAID:
            if (a == Worker::WIN && !IsWindowVisible(h)) balloon();
            InvalidateRect(h, nullptr, FALSE);
            return 0;
        case TRAY:
            if (LOWORD(b) == WM_LBUTTONUP || LOWORD(b) == WM_LBUTTONDBLCLK || LOWORD(b) == NIN_BALLOONUSERCLICK) act(SHOW);
            if (LOWORD(b) == WM_RBUTTONUP || LOWORD(b) == WM_CONTEXTMENU) menu();
            return 0;
        case WM_COMMAND: if (HIWORD(a) == 0 && !b) { LOWORD(a) == QUIT ? quit() : act(LOWORD(a)); return 0; } break;
        case WM_CLOSE: ask_quit(); return 0;
        case WM_QUERYENDSESSION: return TRUE;
        case WM_ENDSESSION: if (a) { stop_ = true; if (w_) w_->finish(); host_.stop(); } return 0;
        case GONE: tray(NIM_DELETE); DestroyWindow(h); return 0;
        case WM_DESTROY: PostQuitMessage(0); return 0;
        }
        return DefWindowProcW(h, m, a, b);
    }
    static COLORREF swap(UINT32 v) { return RGB(v >> 16 & 255, v >> 8 & 255, v & 255); }

    void theme() {
        DWORD light = 1, n = sizeof(light);
        RegGetValueW(HKEY_CURRENT_USER, L"Software\\Microsoft\\Windows\\CurrentVersion\\Themes\\Personalize", L"AppsUseLightTheme", RRF_RT_REG_DWORD, nullptr, &light, &n);
        wchar_t want[16] = {0};
        if (GetEnvironmentVariableW(L"ELF_SWARM_THEME", want, 15)) light = want[0] != L'd';        // light or dark: for looking at both
        p_.c = light ? LIGHT : DARK;
        BOOL dark = !light;
        DwmSetWindowAttribute(wnd_, 20, &dark, sizeof(dark));                      // the title bar
        if (edit_back_) DeleteObject(edit_back_);
        edit_back_ = CreateSolidBrush(swap(p_.c.back));
        InvalidateRect(wnd_, nullptr, TRUE);
    }
    void tray(DWORD what) {
        NOTIFYICONDATAW d{};
        d.cbSize = sizeof(d);
        d.hWnd = wnd_;
        d.uID = 1;
        d.uFlags = NIF_ICON | NIF_MESSAGE | NIF_TIP;
        d.uCallbackMessage = TRAY;
        d.hIcon = LoadIconW(GetModuleHandleW(nullptr), MAKEINTRESOURCEW(1));
        lstrcpynW(d.szTip, title_.c_str(), 127);
        Shell_NotifyIconW(what, &d);
    }
    void balloon() {
        NOTIFYICONDATAW d{};
        d.cbSize = sizeof(d);
        d.hWnd = wnd_;
        d.uID = 1;
        d.uFlags = NIF_INFO;
        d.dwInfoFlags = NIIF_USER;
        lstrcpynW(d.szInfoTitle, title_.c_str(), 63);
        { std::lock_guard<std::mutex> lk(lines_mtx_); for (const Line& l : lines_) if (l.kind == Worker::WIN) { lstrcpynW(d.szInfo, l.text.c_str(), 255); break; } }
        Shell_NotifyIconW(NIM_MODIFY, &d);
    }
    void menu() {
        HMENU m = CreatePopupMenu();
        AppendMenuW(m, MF_STRING, SHOW, L"打开窗口");
        if (screen_ == WORK) {
            AppendMenuW(m, MF_STRING, PAUSE, w_ && w_->paused() ? L"继续计算" : L"暂停计算");
            AppendMenuW(m, MF_STRING, PAGE, L"打开控制台网页");
            AppendMenuW(m, MF_STRING | (autostart() ? MF_CHECKED : 0), AUTOSTART, L"开机自动启动");
        }
        AppendMenuW(m, MF_SEPARATOR, 0, nullptr);
        AppendMenuW(m, MF_STRING, QUIT, L"停止计算并退出");
        SetMenuDefaultItem(m, SHOW, FALSE);
        POINT q;
        GetCursorPos(&q);
        SetForegroundWindow(wnd_);
        TrackPopupMenu(m, TPM_RIGHTBUTTON, q.x, q.y, 0, wnd_, nullptr);
        DestroyMenu(m);
    }

    // ---- the two fields to type in
    void make_edits() {
        if (font_) DeleteObject(font_);
        font_ = CreateFontW(-(int)(15 * dpi_ / 96), 0, 0, 0, FW_NORMAL, FALSE, FALSE, FALSE, DEFAULT_CHARSET, 0, 0, CLEARTYPE_QUALITY, 0, L"Segoe UI");
        for (HWND* e : {&address_, &keybox_}) {
            if (!*e) {
                *e = CreateWindowExW(0, L"EDIT", L"", WS_CHILD | WS_TABSTOP | ES_AUTOHSCROLL | (e == &keybox_ ? ES_PASSWORD : 0), 0, 0, 10, 10, wnd_, nullptr, GetModuleHandleW(nullptr), nullptr);
                SetWindowSubclass(*e, [](HWND h, UINT m, WPARAM a, LPARAM b, UINT_PTR, DWORD_PTR me) -> LRESULT {
                    auto* w = (Window*)me;
                    if (m == WM_KEYDOWN && a == VK_RETURN) { w->act(JOIN); return 0; }
                    if (m == WM_CHAR && (a == VK_RETURN || a == VK_TAB)) return 0;
                    if (m == WM_KEYDOWN && a == VK_TAB) { SetFocus(h == w->address_ ? w->keybox_ : w->wnd_); return 0; }
                    return DefSubclassProc(h, m, a, b);
                }, 1, (DWORD_PTR)this);
            }
            SendMessageW(*e, WM_SETFONT, (WPARAM)font_, TRUE);
        }
        SendMessageW(address_, EM_SETCUEBANNER, TRUE, (LPARAM)L"例如 192.168.1.10");
    }
    Box field(int k) const { const Box c = card(1); return {c.x + 24, c.y + 118 + 74.f * (float)k, c.w - 48, 38}; }
    Box card(int k) const {
        const float w = std::min(width() - 48, 920.f), x = (width() - w) / 2, one = can_host_ ? (w - 20) / 2 : std::min(w, 520.f);
        return can_host_ ? Box{x + (one + 20) * (float)k, 176, one, 340} : Box{(width() - one) / 2, 176, one, 340};
    }
    float width() const { RECT r; GetClientRect(wnd_, &r); return (float)r.right * 96 / dpi_; }
    float height() const { RECT r; GetClientRect(wnd_, &r); return (float)r.bottom * 96 / dpi_; }
    void layout_edits() {
        for (int k = 0; k < 2; ++k) {
            HWND e = k ? keybox_ : address_;
            if (!e) continue;
            const Box f = field(k);
            const float s = dpi_ / 96;
            SetWindowPos(e, nullptr, (int)((f.x + 12) * s), (int)((f.y + 9) * s), (int)((f.w - 24) * s), (int)(21 * s), SWP_NOZORDER | SWP_NOACTIVATE | (screen_ == CHOICE ? SWP_SHOWWINDOW : SWP_HIDEWINDOW));
        }
    }

    // ---- painting
    void button(const Box& b, int id, const wstring& label, bool main = false, bool on = true) {
        const bool over = hover_ == id && on, focused = shown_focus_ && focus_ == (int)hot_.size() && on;
        const Colors& c = p_.c;
        if (main) p_.box(b, c.accent, 8, on ? (over ? .88f : 1.f) : .4f);
        else { p_.box(b, over ? c.track : c.card, 8); p_.frame(b, over ? c.accent : c.line, 8); }
        if (focused) p_.frame({b.x - 3, b.y - 3, b.w + 6, b.h + 6}, c.accent, 11, 2);
        p_.text(label, b, 14, main ? c.on_accent : on ? c.text : c.dim, Painter::CENTER, main);
        if (on) hot_.push_back({b, id});
    }
    void paint() {
        if (!p_.begin(wnd_, dpi_)) return;
        hot_.clear();
        const Colors& c = p_.c;
        const float W = width();
        p_.logo(42, 40, 20);
        p_.text(title_, {74, 18, 400, 26}, 19, c.text, Painter::LEFT, true);
        p_.text(wide(o_.name) + L"　" + std::to_wstring(std::thread::hardware_concurrency()) + L" 线程" + (hw_.vram_mb > 0 ? L"　" + wide(hw_.gpu_name) : L""), {74, 42, W - 330, 20}, 13, c.dim);
        if (screen_ == CHOICE) paint_choice();
        else if (screen_ == STARTING) paint_starting();
        else if (screen_ == WORK) paint_work();
        else p_.text(L"正在停下来，把算到一半的任务交还给主机……", {0, 200, W, 40}, 16, c.dim, Painter::CENTER);
        p_.end();
    }
    void pill(const wstring& text, UINT32 color) {
        const float w = p_.width(text, 13.5f) + 42, x = width() - 24 - w;
        p_.box({x, 24, w, 32}, p_.c.card, 16);
        p_.frame({x, 24, w, 32}, p_.c.line, 16);
        p_.dot(x + 18, 40, 4.5f, color);
        p_.text(text, {x + 30, 24, w - 40, 32}, 13.5f, p_.c.text);
    }
    void paint_choice() {
        const Colors& c = p_.c;
        const float W = width();
        p_.text(can_host_ ? L"这台电脑要做什么？" : L"加入哪台主机？", {0, 96, W, 36}, 24, c.text, Painter::CENTER, true);
        p_.text(L"选一次就行，以后打开会直接开始。", {0, 132, W, 24}, 14, c.dim, Painter::CENTER);
        if (can_host_) {
            const Box a = card(0);
            p_.box(a, c.card, 14);
            p_.frame(a, c.line, 14);
            p_.text(L"当主机，并一起计算", {a.x + 24, a.y + 22, a.w - 48, 28}, 18, c.text, Painter::LEFT, true);
            p_.text(L"第一台电脑选这个。\n\n主机保存题目和最好的解，给所有电脑派活、校验结果，并打开控制台网页。AI 也是接入主机来指挥的。\n\n只有一台电脑时也选这个。", {a.x + 24, a.y + 58, a.w - 48, 190}, 14.5f, c.dim, Painter::LEFT, false, true, false);
            button({a.x + 24, a.bottom() - 66, a.w - 48, 42}, HOST_HERE, L"在这台电脑上开始", true);
        }
        const Box b = card(1);
        p_.box(b, c.card, 14);
        p_.frame(b, c.line, 14);
        p_.text(L"加入已有的主机", {b.x + 24, b.y + 22, b.w - 48, 28}, 18, c.text, Painter::LEFT, true);
        if (found_.found) p_.text(L"找到了主机 " + wide(found_.ip) + L"，总分 " + grouped(found_.score) + (found_.version.empty() ? L"（旧版，请先更新它）" : L""), {b.x + 24, b.y + 54, b.w - 48, 22}, 14, found_.version.empty() ? c.warn : c.good);
        else p_.text(L"正在局域网里寻找主机……也可以自己填。", {b.x + 24, b.y + 54, b.w - 48, 22}, 14, c.dim);
        const wchar_t* names[] = {L"主机的地址", L"密钥（只有从外网连接时才需要）"};
        for (int k = 0; k < 2; ++k) {
            const Box f = field(k);
            p_.text(names[k], {f.x, f.y - 24, f.w, 22}, 13, c.dim);
            p_.box(f, c.back, 8);
            p_.frame(f, GetFocus() == (k ? keybox_ : address_) ? c.accent : c.line, 8);
        }
        if (found_.found) {
            const float half = (b.w - 60) / 2;
            button({b.x + 24, b.bottom() - 66, half, 42}, JOIN_FOUND, L"加入找到的主机", true);
            button({b.x + 36 + half, b.bottom() - 66, half, 42}, JOIN, L"用上面的地址");
        } else button({b.x + 24, b.bottom() - 66, b.w - 48, 42}, JOIN, L"加入", !can_host_);
        if (!trouble_.empty()) p_.text(trouble_, {24, b.bottom() + 16, W - 48, 60}, 14, c.bad, Painter::CENTER, false, true, false);
    }
    void paint_starting() {
        const Colors& c = p_.c;
        const float W = width();
        if (trouble_.empty()) {
            const float t = (float)(GetTickCount64() % 1600) / 1600;
            for (int k = 0; k < 3; ++k) p_.cell(W / 2 - 44 + 44 * (float)k, 230, 16, c.honey, .35f + .65f * (float)std::max(0.0, std::sin(6.2832 * (t - k * .16))));
            p_.text(L"正在启动主机，读入题目和最好的解……", {0, 266, W, 40}, 16, c.dim, Painter::CENTER);
            return;
        }
        const float w = std::min(W - 48, 760.f), x = (W - w) / 2;
        p_.text(L"主机没有启动", {x, 110, w, 36}, 22, c.text, Painter::LEFT, true);
        p_.box({x, 156, w, height() - 250}, c.card, 12);
        p_.frame({x, 156, w, height() - 250}, c.line, 12);
        p_.text(trouble_, {x + 20, 172, w - 40, height() - 282}, 14, c.text, Painter::LEFT, false, true, false);
        button({x, height() - 74, 150, 42}, HOST_HERE, L"再试一次", true);
        button({x + 162, height() - 74, 150, 42}, BACK, L"返回");
    }
    void tile(const Box& b, const wstring& label, const wstring& value, const wstring& note, UINT32 color) {
        p_.box(b, p_.c.card, 12);
        p_.frame(b, p_.c.line, 12);
        p_.text(label, {b.x + 16, b.y + 12, b.w - 24, 20}, 13, p_.c.dim);
        p_.text(value, {b.x + 16, b.y + 32, b.w - 24, 38}, 27, color, Painter::LEFT, true);
        p_.text(note, {b.x + 16, b.y + 72, b.w - 24, 20}, 13, p_.c.dim);
    }
    void paint_work() {
        const Colors& c = p_.c;
        const float W = width(), H = height(), gap = 14, left = 24, full = W - 48;
        const auto t = w_->team();
        const auto cells = w_->cells();
        const int link = w_->link(), threads = w_->threads();
        const bool off = w_->paused() || t.paused;
        if (link == Worker::ONLINE) pill(w_->paused() ? L"已暂停" : t.paused ? L"主机让这台电脑先休息" : serving_ ? L"主机和计算都在运行" : L"已连接 " + wide(w_->host), off ? c.warn : c.good);
        else pill(link == Worker::DENIED ? L"主机要求密钥" : link == Worker::LOST ? L"和主机失去联系，正在重试" : L"正在连接 " + wide(w_->host) + L" ……", link == Worker::CONNECTING ? c.warn : c.bad);

        // numbers
        const float tw = (full - 3 * gap) / 4;
        float y = 82;
        tile({left, y, tw, 104}, L"全队总分（越少越好）", t.score ? grouped(t.score) : L"–", t.saved_24h ? L"24 小时省了 " + grouped(t.saved_24h) + L" 步" : L"24 小时内还没有省步", c.text);
        tile({left + (tw + gap), y, tw, 104}, L"这台电脑省下的步数", grouped(t.my_saved), t.my_wins ? L"找到更短的解 " + grouped(t.my_wins) + L" 次" : L"还没有，省一步很不容易", t.my_saved ? c.good : c.text);
        tile({left + 2 * (tw + gap), y, tw, 104}, L"这台电脑做完的任务", grouped(std::max<int64_t>(t.my_tasks, w_->tasks())), L"每秒尝试 " + short_number(w_->rate()) + L"次", c.text);
        tile({left + 3 * (tw + gap), y, tw, 104}, L"一起计算的电脑", t.computers ? grouped(t.computers) : L"–", grouped(t.threads) + L" 个线程" + (t.queen.empty() ? L"" : L"，蜂王 " + wide(t.queen)), c.text);
        y += 104 + gap;

        // what every thread is doing
        const float bottom = H - 78, side = std::max(250.f, full * .32f), list = full - side - gap;
        p_.box({left, y, list, bottom - y}, c.card, 12);
        p_.frame({left, y, list, bottom - y}, c.line, 12);
        int busy = 0;
        for (const auto& x : cells) busy += x.state == Worker::COMPUTES;
        p_.text(L"正在计算", {left + 16, y + 12, 200, 24}, 15, c.text, Painter::LEFT, true);
        p_.text(std::to_wstring(busy) + L" 个线程在算", {left + list - 216, y + 12, 200, 24}, 13, c.dim, Painter::RIGHT);
        const Box area{left + 16, y + 46, list - 32, bottom - y - 58};
        const int most = t.max_threads >= 0 ? std::min(threads, t.max_threads) : threads, n = std::max(1, threads);
        int columns = std::max(1, (int)((area.w + 12) / 168));
        float ch = 48;
        while (columns < n && ch * (float)((n + columns - 1) / columns) > area.h && ch > 30) ch -= 1;
        while (ch * (float)((n + columns - 1) / columns) > area.h && (area.w + 12) / (float)(columns + 1) > 96) ++columns;
        const float cw = (area.w + 12) / (float)columns - 12;
        const auto now = Clock::now();
        p_.clip(area);
        for (int i = 0; i < n && i < (int)cells.size(); ++i) {
            const auto& x = cells[(size_t)i];
            const float px = area.x + (cw + 12) * (float)(i % columns), py = area.y + ch * (float)(i / columns);
            if (py + ch > area.bottom() + 4) break;
            const double passed = std::chrono::duration<double>(now - x.since).count();
            const bool on = x.state == Worker::COMPUTES;
            const float line = ch > 40 ? 20.f : 17.f, size = ch > 40 ? 13.5f : 12.f;
            if (on) {
                const float a = p_.text(wide(x.puzzle), {px, py, cw, line}, size, c.text, Painter::LEFT, true);
                p_.text(cw > 150 ? wstring(kind_name(x.kind)) + L" " + strategy_name(x.strategy) : wstring(kind_name(x.kind)), {px + a + 8, py, cw - a - 8, line}, size - 1.5f, c.dim);
            } else p_.text(i >= most || off || x.state == Worker::RESTS ? L"休息" : L"等主机派活", {px, py, cw, line}, size, c.dim);
            p_.bar({px, py + line + 4, cw, 6}, on ? (float)(passed / std::max(1.0, x.seconds)) : 0, c.accent);
        }
        p_.unclip();

        // what has happened
        const Box e{left + list + gap, y, side, bottom - y};
        p_.box(e, c.card, 12);
        p_.frame(e, c.line, 12);
        p_.text(L"动态", {e.x + 16, y + 12, 200, 24}, 15, c.text, Painter::LEFT, true);
        p_.clip({e.x, y + 42, e.w, e.h - 50});
        {
            std::lock_guard<std::mutex> lk(lines_mtx_);
            float ly = y + 46;
            for (const Line& l : lines_) {
                if (ly > e.bottom() - 20) break;
                p_.text(l.at, {e.x + 16, ly, 44, 20}, 12.5f, c.dim, Painter::LEFT, false, false, false);
                if (l.kind == Worker::WIN) p_.dot(e.x + 64, ly + 9, 3.5f, c.good);
                if (l.kind == Worker::TROUBLE) p_.dot(e.x + 64, ly + 9, 3.5f, c.warn);
                ly += p_.text(l.text, {e.x + 76, ly, e.w - 92, 400}, 13, l.kind == Worker::WIN ? c.good : c.text, Painter::LEFT, l.kind == Worker::WIN, true, false) + 8;
            }
        }
        p_.unclip();

        // buttons
        const float by = H - 60;
        button({left, by, 116, 40}, PAUSE, w_->paused() ? L"继续计算" : L"暂停计算", w_->paused());
        p_.text(L"线程", {left + 134, by, 36, 40}, 14, c.dim);
        button({left + 174, by, 40, 40}, LESS, L"−", false, threads > 1);
        p_.text(std::to_wstring(threads), {left + 214, by, 44, 40}, 16, c.text, Painter::CENTER, true);
        button({left + 258, by, 40, 40}, MORE, L"+", false, threads < w_->most_threads());
        float bx = W - 24;
        bx -= 84; button({bx, by, 84, 40}, QUIT, L"退出");
        bx -= 96 + 10; button({bx, by, 96, 40}, SETUP, L"换主机");
        if (serving_) { bx -= 150 + 10; if (bx > left + 480) button({bx, by, 150, 40}, FIREWALL, L"允许别的电脑连接"); else bx += 160; }
        bx -= 130 + 10; button({bx, by, 130, 40}, PAGE, L"打开控制台", true);
    }
};

static int run_window(Options& o) { return Window(o).run(); }

}  // namespace elfwin
