/*
 * elf_worker.cpp (v3.0) - the program of the swarm for every computer. One file, nothing to install.
 *
 *   Windows   ElfSwarm.exe opens a window that shows what this computer is doing (elf_window.hpp). If the host lies next to
 *             it (host_server.py), it can also be the host.
 *   macOS     runs in the terminal; the web page of the host shows every computer.
 *
 *   --host ADDRESS --port 18765   the host to compute for; without it the window asks, the terminal looks for it
 *   --threads N --name NAME       default: all but two threads, name of the computer
 *   --key KEY                     only for a host behind a public address
 *   --console                     Windows: no window, text only          --max-tasks N   ends after so many tasks
 *   --serve                       Windows: be the host here and compute  --bench FILE    solves one task from a file
 *   --at X,Y                      Windows: where the window opens
 */
#include "elf_worker.hpp"

struct Options {
    std::string host, name, key, bench;
    int port = 18765, threads = 0, max_tasks = 0, x = INT32_MIN, y = INT32_MIN;
    bool console = false, serve = false;
};

static int usual_threads() {
    const int n = (int)std::thread::hardware_concurrency();
    return std::max(1, (n > 0 ? n : 4) - 2);
}

static std::atomic<bool> g_stop{false};
#ifdef _WIN32
static BOOL WINAPI on_console_signal(DWORD kind) {
    if (kind != CTRL_C_EVENT && kind != CTRL_BREAK_EVENT && kind != CTRL_CLOSE_EVENT) return FALSE;
    g_stop = true;
    return TRUE;
}
#else
static void on_signal(int) { g_stop = true; }
#endif

static std::string clock_text() {
    const std::time_t t = std::time(nullptr);
    std::tm lt{};
#ifdef _WIN32
    localtime_s(&lt, &t);
#else
    localtime_r(&t, &lt);
#endif
    char buf[16];
    std::snprintf(buf, sizeof(buf), "%02d:%02d:%02d", lt.tm_hour, lt.tm_min, lt.tm_sec);
    return buf;
}

static void log_line(const std::string& text) {
    static std::mutex m;
    std::lock_guard<std::mutex> lk(m);
    std::printf("[%s] %s\n", clock_text().c_str(), text.c_str());
    std::fflush(stdout);
}

#ifdef _WIN32
#include "elf_window.hpp"
#endif

static int run_bench(const std::string& file) {
    std::ifstream f(file);
    std::stringstream text;
    text << f.rdbuf();
    mjson::Value j;
    elf::Puzzle pz;
    std::vector<elf::Instr> program;
    if (!mjson::parse(text.str(), j) || !parse_program_json(j.at("program"), program)) {
        std::fprintf(stderr, "cannot read the task in %s\n", file.c_str());
        return 1;
    }
    pz.id = j.at("puzzle_id").as_str("bench");
    pz.registers = (int)j.at("registers").as_i64(48);
    pz.limit = j.at("limit").as_u64(1000000000000000000ULL);
    for (const auto& x : j.at("start").arr) pz.start.push_back(x.as_u64());
    for (const auto& x : j.at("targets").arr) pz.targets.push_back(x.as_u64());
    elf::SolveParams sp;
    sp.strategy = j.at("strategy").as_str("mitm_lns");
    sp.seconds = j.at("seconds").as_double(5.0);
    sp.seed_start = j.at("seed").as_u64(42);
    sp.holdout_k = (int)j.at("holdout_k").as_i64(2);
    elf::ElfSolver solver;
    auto res = solver.solve(pz, program, {}, sp, &g_stop);
    std::printf("BENCH id=%s strategy=%s start=%d best=%d improved=%d moves=%llu rate=%.0f/s sched_ok=%llu elites=%zu bnb=%llu sec=%.2f\n", pz.id.c_str(), sp.strategy.c_str(), res.start_len, res.best_len,
                (int)res.improved, (unsigned long long)res.moves_evaluated, res.elapsed_sec > 0 ? (double)res.moves_evaluated / res.elapsed_sec : 0.0, (unsigned long long)res.schedules_ok, res.elites.size(),
                (unsigned long long)res.bnb_rescues, res.elapsed_sec);
    return 0;
}

static int run_console(Options& o, bool asked) {
    auto saved = load_settings();
    const HardwareInfo hw = probe_hardware();
    std::printf("Elf 蜂群计算端 3.0    %s，%u 线程，%s%s\n", o.name.c_str(), std::thread::hardware_concurrency(), hw.gpu_name.c_str(), hw.vram_mb > 0 ? (" (" + std::to_string(hw.vram_mb) + " MB)").c_str() : "");
    std::fflush(stdout);
    if (o.host.empty()) {
        const auto found = discover_lan_host(18766, 1200);
        if (found.found) o.port = found.port;
        else if (!saved["host"].empty() && std::atoi(saved["port"].c_str()) > 0) o.port = std::atoi(saved["port"].c_str());
        const std::string guess = found.found ? found.ip : !saved["host"].empty() ? saved["host"] : "127.0.0.1";
        if (found.found) std::printf("在局域网里找到主机 %s:%d，总分 %d 步\n", found.ip.c_str(), found.port, found.score);
        std::printf("主机的地址 [直接回车用 %s]: ", guess.c_str());
        std::fflush(stdout);
        std::string line;
        if (std::getline(std::cin, line)) while (!line.empty() && (line.back() == '\r' || line.back() == ' ')) line.pop_back();
        const size_t colon = line.find(':');
        if (colon != std::string::npos) o.port = std::atoi(line.substr(colon + 1).c_str());
        o.host = line.empty() ? guess : line.substr(0, colon);
        if (!asked && o.threads <= 0) {
            std::printf("用几个线程 [直接回车用 %d]: ", usual_threads());
            std::fflush(stdout);
            if (std::getline(std::cin, line) && !line.empty()) o.threads = std::atoi(line.c_str());
        }
    }
    if (o.threads <= 0) o.threads = usual_threads();
    save_settings({{"host", o.host}, {"port", std::to_string(o.port)}, {"threads", std::to_string(o.threads)}, {"key", g_key}});

    be_polite();
    Worker w;
    w.host = o.host; w.port = o.port; w.name = o.name; w.hw = hw; w.max_tasks = o.max_tasks;
    w.say = [](Worker::Kind kind, const std::string& text) { log_line((kind == Worker::WIN ? "★★★ " : kind == Worker::TROUBLE ? "注意：" : "") + text); };
    log_line("正在连接主机 http://" + o.host + ":" + std::to_string(o.port) + "    按 Ctrl+C 退出");
    w.start(o.threads);
    while (!g_stop && !w.stopped()) sleep_ms(100);
    w.finish();
    log_line("已退出。");
    return 0;
}

int main(int argc, char** argv) {
    Options o;
    const std::vector<std::string> args = utf8_args(argc, argv);
    const int n = (int)args.size();
    for (int i = 1; i < n; ++i) {
        const std::string& a = args[(size_t)i];
        auto next = [&]() -> std::string { return i + 1 < n ? args[(size_t)++i] : ""; };
        if (a == "--host") o.host = next();
        else if (a == "--port") o.port = std::atoi(next().c_str());
        else if (a == "--threads") o.threads = std::atoi(next().c_str());
        else if (a == "--name") o.name = next();
        else if (a == "--max-tasks") o.max_tasks = std::atoi(next().c_str());
        else if (a == "--bench") o.bench = next();
        else if (a == "--key") o.key = next();
        else if (a == "--console") o.console = true;
        else if (a == "--serve") o.serve = true;
        else if (a == "--at") std::sscanf(next().c_str(), "%d,%d", &o.x, &o.y);
    }
    if (o.name.empty()) o.name = get_hostname_str();
#ifdef _WIN32
    WSADATA wsa{};
    if (WSAStartup(MAKEWORD(2, 2), &wsa) != 0) return 1;
    int code;
    if (o.console || !o.bench.empty()) {
        // This is a program with windows: it has to look for the console it was started from, unless its output goes somewhere else.
        if (!GetStdHandle(STD_OUTPUT_HANDLE) && AttachConsole(ATTACH_PARENT_PROCESS)) {
            (void)!std::freopen("CONOUT$", "w", stdout);
            (void)!std::freopen("CONIN$", "r", stdin);
        }
        SetConsoleOutputCP(65001);
        SetConsoleCP(65001);
        SetConsoleCtrlHandler(on_console_signal, TRUE);
        g_key = o.key.empty() ? load_settings()["key"] : o.key;
        code = o.bench.empty() ? run_console(o, n > 2) : run_bench(o.bench);
    } else {
        code = elfwin::run_window(o);
    }
    WSACleanup();
    return code;
#else
    std::signal(SIGINT, on_signal);
    std::signal(SIGTERM, on_signal);
    std::signal(SIGPIPE, SIG_IGN);
    g_key = o.key.empty() ? load_settings()["key"] : o.key;
    return o.bench.empty() ? run_console(o, n > 1) : run_bench(o.bench);
#endif
}
